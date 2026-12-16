import json
from typing import Literal

from django.core.cache import cache
from django.db.models import Q
from django.http import HttpResponse
from django.utils.translation import gettext_lazy as _
from ninja import Query, Schema
from pydantic import AwareDatetime, Field

from apps.content.api.recitation_audio_schemas import TrackAudioFieldsOut, track_audio_fields
from apps.content.cache import (
    RECITATION_ASSET_META_CACHE_TTL,
    RECITATION_RESPONSE_CACHE_TTL,
    public_recitation_cache_control,
    quality_cache_token,
    recitation_asset_meta_cache_key,
    recitation_response_cache_key,
)
from apps.content.repositories.recitation import RecitationRepository
from apps.content.services.asset_access import enforce_asset_access_on_public_api
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import reject_renamed_folder_param
from apps.content.services.recitation_version import RecitationVersionService
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.paginations import DEFAULT_PAGE_SIZE, PUBLIC_RECITATION_MAX_PAGE_SIZE
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from config.settings.base import CLOUDFLARE_R2_PUBLIC_BASE_URL

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class RecitationAyahTimingOut(Schema):
    ayah_key: str
    start_ms: int
    end_ms: int
    duration_ms: int


class RecitationSurahTrackOut(TrackAudioFieldsOut):
    surah_number: int
    surah_name: str
    surah_name_en: str
    audio_url: str
    duration_ms: int
    size_bytes: int
    revelation_order: int
    revelation_place: Literal["Makkah", "Madinah"]
    ayahs_count: int
    ayahs_timings: list[RecitationAyahTimingOut]


class RecitationSurahTrackPageOut(Schema):
    # The view writes pre-serialized bytes, so this only documents the shape it sends.
    results: list[RecitationSurahTrackOut]
    count: int = Field(..., description="Number of surah tracks in the recitation, across all pages.")


@router.get(
    "recitations/{asset_id}/",
    response={
        400: NinjaErrorResponse[Literal["folder_param_renamed"]],
        200: RecitationSurahTrackPageOut,
        401: NinjaErrorResponse[Literal["authentication_required"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]]
        | NinjaErrorResponse[Literal["quality_not_found"]]
        | NinjaErrorResponse[Literal["version_not_found"]],
    },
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
            "serves the audio and ayah timings exactly as they were in that version. "
            "Omit it for the current tracks."
        ),
    ),
):
    reject_renamed_folder_param(request)
    page_size = min(page_size, PUBLIC_RECITATION_MAX_PAGE_SIZE)
    if version is not None:
        return _list_version_tracks(request, asset_id, quality, version, page, page_size)

    # Key on the *requested* quality rather than the resolved one: resolving it would
    # need a DB read before the cache lookup, defeating the warm-cache no-query
    # guarantee. quality_cache_token keeps the raw value safe to embed in a key.
    _resp_key = recitation_response_cache_key(asset_id, page, page_size, quality_cache_token(quality))
    _meta_key = recitation_asset_meta_cache_key(asset_id)

    cached_resp: bytes | None = cache.get(_resp_key)
    cached_meta: dict | None = cache.get(_meta_key)

    if cached_resp is not None and cached_meta is not None and "is_open_access" in cached_meta:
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

    # Cache miss - hit DB.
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

    all_results = []
    for track in tracks:
        audio_url = f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/{track.audio_file.name}"
        surah = QURAN_SURAHS[track.surah_number]
        all_results.append(
            {
                "surah_number": track.surah_number,
                "surah_name": surah["name"],
                "surah_name_en": surah["name_en"],
                "audio_url": audio_url,
                "duration_ms": track.duration_ms,
                "size_bytes": track.size_bytes,
                "revelation_order": surah["revelation_order"],
                "revelation_place": surah["revelation_place"],
                "ayahs_count": surah["ayahs_count"],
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
            }
        )

    total = len(all_results)
    offset = (page - 1) * page_size
    paginated = all_results[offset : offset + page_size]

    response_bytes = json.dumps({"results": paginated, "count": total}).encode()

    if offset < total:
        # Only cache pages that have content; out-of-range pages are not worth storing.
        cache.set(_resp_key, response_bytes, RECITATION_RESPONSE_CACHE_TTL)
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
    request: Request, asset_id: int, quality: str | None, version: str, page: int, page_size: int
) -> HttpResponse:
    """One published version of a quality, read from its frozen snapshot. Not cached
    server-side: pinned reads are rare."""
    asset = _public_asset(request, asset_id)
    service = RecitationVersionService()
    resolved = service.resolve_public_quality(asset.id, quality)
    tracks = service.public_tracks(service.public_version(resolved, version))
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
                "ayahs_timings": track["ayahs_timings"],
            }
        )
    offset = (page - 1) * page_size
    body = json.dumps({"results": results[offset : offset + page_size], "count": len(results)}).encode()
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
