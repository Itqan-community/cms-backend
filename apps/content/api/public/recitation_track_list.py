import json
from typing import Literal

from django.core.cache import cache
from django.db.models import Q
from django.http import HttpResponse
from django.utils.translation import gettext_lazy as _
from ninja import Query, Schema
from pydantic import AwareDatetime, Field

from apps.content.api.recitation_audio_schemas import TrackAudioFieldsOut, track_audio_fields
from apps.content.api.recitation_timing_schemas import SentenceTimingEntryOut, WordTimingEntryOut
from apps.content.cache import (
    RECITATION_ASSET_META_CACHE_TTL,
    RECITATION_RESPONSE_CACHE_TTL,
    claim_recitation_generation,
    public_recitation_cache_control,
    quality_cache_token,
    recitation_asset_meta_cache_key,
    recitation_generation_cache_key,
    recitation_response_cache_key,
    recitation_response_generation,
)
from apps.content.repositories.recitation import RecitationRepository
from apps.content.repositories.recitation_timing_levels import with_timing_level_flags
from apps.content.services.asset_access import enforce_asset_access_on_public_api
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import reject_renamed_folder_param
from apps.content.services.recitation_timing_levels import (
    RecitationTimingLevelService,
    TimingLevelName,
    levels_of_track,
    parse_surah_filter,
)
from apps.content.services.recitation_version import RecitationVersionService
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.paginations import DEFAULT_PAGE_SIZE, PUBLIC_RECITATION_MAX_PAGE_SIZE
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.utils.consistent_reads import consistent_reads
from config.settings.base import CLOUDFLARE_R2_PUBLIC_BASE_URL

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class RecitationAyahTimingOut(Schema):
    ayah_key: str = Field(..., description="The ayah, as `surah:ayah`.", examples=["1:1"])
    start_ms: int = Field(..., description="Where the ayah starts, in ms from the start of `audio_url`.")
    end_ms: int = Field(..., description="Where the ayah ends, in ms from the start of `audio_url`.")
    duration_ms: int = Field(..., description="`end_ms - start_ms`.")


class RecitationSurahTrackOut(TrackAudioFieldsOut):
    surah_number: int = Field(..., description="The surah, 1-114.", examples=[1])
    surah_name: str = Field(..., description="Arabic name of the surah.", examples=["الفاتحة"])
    surah_name_en: str = Field(..., description="Transliterated name of the surah.", examples=["Al-Fatihah"])
    audio_url: str = Field(..., description="The surah's MP3. Every `*_ms` value counts from its start.")
    duration_ms: int = Field(..., description="Length of the audio in milliseconds.")
    size_bytes: int = Field(..., description="Size of the audio file in bytes.")
    revelation_order: int
    revelation_place: Literal["Makkah", "Madinah"]
    ayahs_count: int = Field(..., description="Number of ayahs in the surah.")
    ayahs_timings: list[RecitationAyahTimingOut] = Field(
        ..., description="When each ayah starts and ends, in play order. Empty when the surah has no timings."
    )
    timing_levels: list[TimingLevelName] = Field(
        default_factory=list,
        description=(
            "Timing levels this surah has, coarsest first: `ayah`, `sentence`, `word`. Empty without timings. "
            "Ask for `word` with `include_words=true` and `sentence` with `include_sentences=true`."
        ),
        examples=[["ayah", "sentence", "word"]],
    )
    words_timings: list[WordTimingEntryOut] | None = Field(
        None,
        description=(
            "Only with `include_words=true`: each recited word, in play order, repetitions included. "
            "Empty when the surah has no word timings (see `timing_levels`)."
        ),
    )
    sentences_timings: list[SentenceTimingEntryOut] | None = Field(
        None,
        description=(
            "Only with `include_sentences=true`: each sentence (breath group), in play order. "
            "Empty when the surah has no sentence timings (see `timing_levels`)."
        ),
    )


class RecitationSurahTrackPageOut(Schema):
    # The view writes pre-serialized bytes, so this only documents the shape it sends.
    results: list[RecitationSurahTrackOut]
    count: int = Field(
        ..., description="Number of surah tracks that match (all of the quality's tracks without `surah`)."
    )


@router.get(
    "recitations/{asset_id}/",
    response={
        400: NinjaErrorResponse[Literal["folder_param_renamed"]] | NinjaErrorResponse[Literal["validation_error"]],
        200: RecitationSurahTrackPageOut,
        401: NinjaErrorResponse[Literal["authentication_required"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]]
        | NinjaErrorResponse[Literal["quality_not_found"]]
        | NinjaErrorResponse[Literal["version_not_found"]],
    },
    summary="List a recitation's surah tracks with their timings",
)
def list_recitation_tracks(
    request: Request,
    asset_id: int,
    page: int = Query(1, ge=1, le=114),
    page_size: int = Query(DEFAULT_PAGE_SIZE, ge=1),
    quality: str | None = Query(None),
    version: str | None = Query(
        None,
        description=(
            "A version number of the quality (e.g. `1.2`, see `/recitations/{asset_id}/versions/`): "
            "serves the audio and timings exactly as they were in that version. "
            "Omit it for the current tracks."
        ),
    ),
    surah: list[str] | None = Query(
        None,
        description=(
            "Only these surahs, by number (1-114), comma-separated and/or repeated: `surah=67` or "
            "`surah=1,112,113,114`. Pagination and `count` then apply to the matching tracks. "
            "Use it to fetch the one surah your app is about to play."
        ),
        examples=["67"],
    ),
    include_words: bool = Query(
        False,
        description=(
            "Add `words_timings` to each track: when each word is recited. Off by default because word "
            "timings are large (Al-Baqarah has over 6,000 words); combine with `surah=`."
        ),
    ),
    include_sentences: bool = Query(
        False,
        description="Add `sentences_timings` to each track: when each sentence (breath group) is recited.",
    ),
):
    """
    The surah tracks of one recitation: each surah's audio file and when each ayah is recited
    in it. Add `include_words=true` and/or `include_sentences=true` for word and sentence
    timings, and `surah=` to fetch only the surahs you need.

    Every timing is in milliseconds from the start of the track's `audio_url`, and every list
    is in play order (by `start_ms`), so the entry being recited at time `t` is the last one
    with `start_ms <= t`, as long as `t < end_ms`.
    """
    reject_renamed_folder_param(request)
    page_size = min(page_size, PUBLIC_RECITATION_MAX_PAGE_SIZE)
    surahs = parse_surah_filter(surah)
    if version is not None:
        return _list_version_tracks(
            request,
            asset_id,
            quality,
            version,
            page,
            page_size,
            surahs=surahs,
            words=include_words,
            sentences=include_sentences,
        )

    # Key on the *requested* quality rather than the resolved one: resolving it would
    # need a DB read before the cache lookup, defeating the warm-cache no-query
    # guarantee. quality_cache_token keeps the raw value safe to embed in a key.
    _resp_key = recitation_response_cache_key(
        asset_id,
        page,
        page_size,
        quality_cache_token(quality),
        surahs=surahs,
        words=include_words,
        sentences=include_sentences,
    )
    _meta_key = recitation_asset_meta_cache_key(asset_id)

    _generation_key = recitation_generation_cache_key(asset_id)

    # The generation is read before the DB, so a change committed meanwhile retires
    # whatever this request stores (see recitation_response_generation).
    cached = cache.get_many([_resp_key, _meta_key, _generation_key])
    cached_entry: tuple[int, bytes] | None = cached.get(_resp_key)
    cached_meta: dict | None = cached.get(_meta_key)
    generation, drawn = recitation_response_generation(cached.get(_generation_key))

    if (
        cached_entry is not None
        and cached_meta is not None
        and "is_open_access" in cached_meta
        and cached_entry[0] == generation
    ):
        cached_resp = cached_entry[1]
        is_open_access: bool = cached_meta["is_open_access"]
        if not is_open_access:
            enforce_asset_access_on_public_api(
                getattr(request, "user", None),
                asset_id=asset_id,
                is_open_access=is_open_access,
            )

        resp = HttpResponse(cached_resp, content_type="application/json")
        resp["Cache-Control"] = public_recitation_cache_control(is_open_access)
        return resp

    # Cache miss - hit DB, from one snapshot: publishing replaces a track and its timing
    # rows, and the track query and the timing queries must not straddle it.
    with consistent_reads():
        return _build_track_list(
            request,
            asset_id,
            quality,
            page,
            page_size,
            surahs,
            include_words,
            include_sentences,
            _resp_key,
            _meta_key,
            generation,
            drawn,
        )


def _build_track_list(
    request: Request,
    asset_id: int,
    quality: str | None,
    page: int,
    page_size: int,
    surahs: list[int] | None,
    include_words: bool,
    include_sentences: bool,
    _resp_key: str,
    _meta_key: str,
    generation: int,
    drawn: bool,
) -> HttpResponse:
    repo = RecitationRepository()
    service = RecitationService(repo)

    asset = repo.get_asset_object(asset_id, Q(in_public_api=True))
    if not asset:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset with id {id} not found.").format(id=asset_id),
            status_code=404,
        )

    enforce_asset_access_on_public_api(getattr(request, "user", None), asset)

    # Publisher is a property of the served Asset (select_related in get_asset_object).
    publisher_name = asset.publisher.name if asset.publisher_id else None
    asset_meta = {
        "name_ar": asset.name_ar,
        "publisher_id": asset.publisher_id,
        "publisher_name": publisher_name,
        "is_open_access": asset.is_open_access,
    }

    tracks = service.get_asset_tracks(
        asset_id,
        Q(asset__in_public_api=True),
        prefetch_timings=True,
        quality=quality,
        require_visible_quality=True,
    )
    if surahs is not None:
        tracks = tracks.filter(surah_number__in=surahs)
    tracks = with_timing_level_flags(tracks)

    all_results = []
    track_ids = []
    for track in tracks:
        audio_url = f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{track.audio_file.name}"
        surah_meta = QURAN_SURAHS[track.surah_number]
        track_ids.append(track.id)
        all_results.append(
            {
                "surah_number": track.surah_number,
                "surah_name": surah_meta["name"],
                "surah_name_en": surah_meta["name_en"],
                "audio_url": audio_url,
                "duration_ms": track.duration_ms,
                "size_bytes": track.size_bytes,
                "revelation_order": surah_meta["revelation_order"],
                "revelation_place": surah_meta["revelation_place"],
                "ayahs_count": surah_meta["ayahs_count"],
                **track_audio_fields(track),
                "ayahs_timings": [
                    {
                        "ayah_key": t.ayah_key,
                        "start_ms": t.start_ms,
                        "end_ms": t.end_ms,
                        "duration_ms": t.duration_ms,
                    }
                    for t in track.ayah_timings.all()
                ],
                "timing_levels": levels_of_track(track),
            }
        )

    total = len(all_results)
    offset = (page - 1) * page_size
    paginated = all_results[offset : offset + page_size]
    # Word and sentence rows are read for this page's tracks only.
    RecitationTimingLevelService().attach_live(
        paginated, track_ids[offset : offset + page_size], words=include_words, sentences=include_sentences
    )

    response_bytes = json.dumps({"results": paginated, "count": total}).encode()

    # Only cache pages that have content; out-of-range pages are not worth storing.
    if offset < total and claim_recitation_generation(asset_id, generation, drawn):
        cache.set(_resp_key, (generation, response_bytes), RECITATION_RESPONSE_CACHE_TTL)
    cache.set(_meta_key, asset_meta, RECITATION_ASSET_META_CACHE_TTL)

    resp = HttpResponse(response_bytes, content_type="application/json")
    resp["Cache-Control"] = public_recitation_cache_control(asset.is_open_access)
    return resp


def _public_asset(request: Request, asset_id: int):
    repo = RecitationRepository()
    asset = repo.get_asset_object(asset_id, Q(in_public_api=True))
    if not asset:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset with id {id} not found.").format(id=asset_id),
            status_code=404,
        )
    enforce_asset_access_on_public_api(getattr(request, "user", None), asset)
    return asset


def _list_version_tracks(
    request: Request,
    asset_id: int,
    quality: str | None,
    version: str,
    page: int,
    page_size: int,
    *,
    surahs: list[int] | None,
    words: bool,
    sentences: bool,
) -> HttpResponse:
    """One published version of a quality, read from its frozen snapshot. Not cached
    server-side: pinned reads are rare."""
    asset = _public_asset(request, asset_id)
    service = RecitationVersionService()
    resolved = service.resolve_public_quality(asset.id, quality)
    tracks = service.public_tracks(service.public_version(resolved, version))
    if surahs is not None:
        wanted = set(surahs)
        tracks = [t for t in tracks if t["surah_number"] in wanted]
    results = []
    for track in tracks:
        surah = QURAN_SURAHS[track["surah_number"]]
        results.append(
            {
                "surah_number": track["surah_number"],
                "surah_name": surah["name"],
                "surah_name_en": surah["name_en"],
                "audio_url": f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{track['audio_name']}",
                "duration_ms": track["duration_ms"],
                "size_bytes": track["size_bytes"],
                "revelation_order": surah["revelation_order"],
                "revelation_place": surah["revelation_place"],
                "ayahs_count": surah["ayahs_count"],
                # A frozen snapshot keeps ayahs in key order; serve them in play order.
                "ayahs_timings": sorted(track["ayahs_timings"], key=lambda t: (t["start_ms"], t["end_ms"])),
                "timing_levels": track["timing_levels"],
            }
        )
    offset = (page - 1) * page_size
    page_results = results[offset : offset + page_size]
    page_tracks = tracks[offset : offset + page_size]
    RecitationTimingLevelService().attach_frozen(
        page_results, [track["timings_data"] for track in page_tracks], words=words, sentences=sentences
    )
    body = json.dumps({"results": page_results, "count": len(results)}).encode()
    resp = HttpResponse(body, content_type="application/json")
    resp["Cache-Control"] = public_recitation_cache_control(asset.is_open_access)
    return resp


class RecitationVersionPublicOut(Schema):
    name: str = Field(..., description="Version number (`major.minor`); pass it as `?version=`.")
    label: str = Field("", description="Version name, in the request language")
    summary: str = Field("", description="What changed, in the request language")
    tracks_count: int = Field(0, description="Surahs in this version")
    created_at: AwareDatetime

    @staticmethod
    def resolve_label(obj) -> str:
        return obj.label or ""

    @staticmethod
    def resolve_summary(obj) -> str:
        return obj.summary or ""


@router.get(
    "recitations/{asset_id}/versions/",
    response={
        200: list[RecitationVersionPublicOut],
        401: NinjaErrorResponse[Literal["authentication_required"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
def list_recitation_versions(request: Request, asset_id: int, quality: str | None = Query(None)):
    """The numbered versions of one quality of a recitation (the default quality when omitted),
    newest first. Each is a frozen copy of the audio and timings, served by
    `/recitations/{asset_id}/?version=`."""
    asset = _public_asset(request, asset_id)
    service = RecitationVersionService()
    resolved = service.resolve_public_quality(asset.id, quality)
    return list(service.repo.public_versions(resolved.id))
