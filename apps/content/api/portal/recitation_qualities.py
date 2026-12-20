import logging
from typing import Literal

from django.http import HttpResponse
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.utils.translation import gettext_lazy as _
from ninja import Field, Query, Schema
from pydantic import AwareDatetime

from apps.content.models import (
    Asset,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
)
from apps.content.repositories.recitation_timing_levels import RecitationTimingLevelRepository
from apps.content.services.admin.recitation_quality_generation_service import RecitationQualityGenerationService
from apps.content.services.admin.timing_file_export import (
    LEVEL_DEPTH,
    REVISION_SENTENCE_FIELDS,
    REVISION_SOURCE_FIELDS,
    REVISION_WORD_FIELDS,
    AyahTimingRow,
    ExportLevel,
    SentenceTimingRow,
    SurahTimings,
    TimingSourceMeta,
    WordTimingRow,
    build_export_zip,
    upload_revision,
)
from apps.content.services.admin.timing_file_format import riwayah_code_of
from apps.content.services.recitation_quality import RecitationQualityService
from apps.content.services.recitation_timing_levels import TimingLevelName, levels_from_flags
from apps.content.timing_coverage import TimingCoverageOut
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice
from apps.core.utils.consistent_reads import consistent_reads

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])
logger = logging.getLogger(__name__)


# --- Schemas ---


class QualityOut(TimingCoverageOut):
    id: int
    name: str
    name_ar: str | None = None
    name_en: str | None = None
    slug: str
    is_default: bool
    is_visible: bool
    published_version: str | None = Field(
        None, description="The version apps get (B40); null until a first version is published"
    )
    tracks_count: int = 0
    generated_from_id: int | None = Field(None, description="Set on a generated quality: the source quality's id")
    generated_bitrate_kbps: int | None = None
    source_bitrate_kbps: int | None = Field(
        None,
        description=(
            "Highest bitrate of the quality's uploaded tracks, in kbps: lower-bitrate copies are made "
            "only below it. Null for a generated quality, or while any uploaded file is unmeasured."
        ),
    )
    timing_levels: list[TimingLevelName] = Field(
        default_factory=list,
        description="Timing levels the draft tracks hold, coarsest first: `ayah`, `sentence`, `word`.",
    )
    generating_tracks_count: int = Field(0, description="Tracks whose lower-bitrate copies are being made")
    failed_generation_tracks_count: int = Field(0, description="Tracks whose lower-bitrate copies failed")
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @staticmethod
    def resolve_published_version(obj) -> str | None:
        version = obj.published_version if obj.published_version_id else None
        return version.name if version else None

    @staticmethod
    def resolve_tracks_count(obj) -> int:
        return getattr(obj, "tracks_count", 0)

    @staticmethod
    def resolve_source_bitrate_kbps(obj) -> int | None:
        return getattr(obj, "source_bitrate_kbps", None)

    @staticmethod
    def resolve_timing_levels(obj) -> list[TimingLevelName]:
        return levels_from_flags(
            (getattr(obj, "timed_ayahs_count", 0) or 0) > 0,
            bool(getattr(obj, "has_sentence_timings", False)),
            bool(getattr(obj, "has_word_timings", False)),
        )

    @staticmethod
    def resolve_generating_tracks_count(obj) -> int:
        return getattr(obj, "generating_tracks_count", 0)

    @staticmethod
    def resolve_failed_generation_tracks_count(obj) -> int:
        return getattr(obj, "failed_generation_tracks_count", 0)


class QualityCreateIn(Schema):
    name_ar: str = Field(default="", max_length=255)
    name_en: str = Field(default="", max_length=255)


class GenerateLowerQualitiesIn(Schema):
    bitrates_kbps: list[int] = Field(min_length=1, max_length=6, description="Target bitrates in kbps.")
    dry_run: bool = Field(default=False, description="Only count what would be queued (for a confirmation).")


class GenerateLowerQualitiesOut(Schema):
    queued: int = Field(description="Tracks queued (or, with dry_run, that would be queued).")
    skipped_in_progress: int = Field(description="Tracks whose generation job is already pending or running.")
    skipped_existing: int = Field(description="Tracks that already have a copy at every chosen bitrate.")
    skipped_upscale: int = Field(description="Tracks whose own bitrate is at or below every missing bitrate.")
    dry_run: bool


class TimingExportIn(Schema):
    level: ExportLevel = Field(
        "ayah",
        description="How deep the files go: `ayah`, `sentence` (adds breath groups) or `word` (adds words).",
    )


class QualityPatchIn(Schema):
    name_ar: str | None = Field(default=None, max_length=255)
    name_en: str | None = Field(default=None, max_length=255)
    is_visible: bool | None = None
    is_default: bool | None = None


# --- Helpers ---


def _get_recitation_or_404(request: Request, recitation_slug: str) -> Asset:
    """Resolve a recitation the caller's publisher is allowed to see."""
    try:
        return Asset.objects.filter(request.publisher_q()).get(slug=recitation_slug, category=CategoryChoice.RECITATION)
    except Asset.DoesNotExist as exc:
        raise ItqanError(
            error_name="recitation_not_found",
            message=_("Recitation with slug {slug} not found.").format(slug=recitation_slug),
            status_code=404,
        ) from exc


# --- Endpoints ---


@router.get(
    "recitations/{recitation_slug}/qualities/",
    response={
        200: list[QualityOut],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["recitation_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def list_qualities(request: Request, recitation_slug: str):
    asset = _get_recitation_or_404(request, recitation_slug)
    service = RecitationQualityService()
    return service.list_qualities(asset.id, annotate_tracks_count=True)


@router.post(
    "recitations/{recitation_slug}/qualities/",
    response={
        201: QualityOut,
        400: NinjaErrorResponse[Literal["quality_name_required"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["recitation_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_CREATE_RECITATION)])
def create_quality(request: Request, recitation_slug: str, data: QualityCreateIn):
    asset = _get_recitation_or_404(request, recitation_slug)
    service = RecitationQualityService()
    quality = service.create_quality(asset_id=asset.id, name_ar=data.name_ar, name_en=data.name_en)
    logger.info(
        f"Recitation quality created via portal [quality_id={quality.id}, asset_id={asset.id}, user_id={request.user.id}]"
    )
    return 201, quality


@router.patch(
    "recitations/{recitation_slug}/qualities/{quality_slug}/",
    response={
        200: QualityOut,
        400: NinjaErrorResponse[
            Literal[
                "quality_name_required",
                "cannot_hide_default_quality",
                "cannot_unset_default_quality",
                "cannot_set_hidden_quality_as_default",
            ]
        ],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["recitation_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def update_quality(request: Request, recitation_slug: str, quality_slug: str, data: QualityPatchIn):
    asset = _get_recitation_or_404(request, recitation_slug)
    service = RecitationQualityService()
    quality = service.update_quality(
        asset_id=asset.id,
        quality_slug=quality_slug,
        fields=data.model_dump(exclude_unset=True),
    )
    logger.info(
        f"Recitation quality updated via portal [quality_id={quality.id}, asset_id={asset.id}, user_id={request.user.id}]"
    )
    # Read back as the list shows it, so the bitrate and timing fields describe it the same way.
    return service.list_qualities(asset.id, annotate_tracks_count=True).get(pk=quality.id)


@router.delete(
    "recitations/{recitation_slug}/qualities/{quality_slug}/",
    response={
        204: None,
        400: NinjaErrorResponse[Literal["cannot_delete_default_quality"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["recitation_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_DELETE_RECITATION)])
def delete_quality(request: Request, recitation_slug: str, quality_slug: str):
    asset = _get_recitation_or_404(request, recitation_slug)
    service = RecitationQualityService()
    service.delete_quality(asset_id=asset.id, quality_slug=quality_slug)
    logger.info(
        f"Recitation quality deleted via portal [asset_id={asset.id}, slug={quality_slug}, user_id={request.user.id}]"
    )
    return 204, None


@router.post(
    "recitations/{recitation_slug}/qualities/{quality_slug}/generate-lower-qualities/",
    response={
        200: GenerateLowerQualitiesOut,
        202: GenerateLowerQualitiesOut,
        400: NinjaErrorResponse[Literal["generated_quality_read_only"]]
        | NinjaErrorResponse[Literal["invalid_bitrate"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["recitation_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def generate_lower_qualities(request: Request, recitation_slug: str, quality_slug: str, data: GenerateLowerQualitiesIn):
    """Queue lower-bitrate copies for the already uploaded tracks of a quality.

    Only tracks missing a copy at a chosen bitrate are queued, each for its missing bitrates;
    bitrates at or above a track's own are skipped, and tracks whose job is pending or running
    are left alone, so a second call queues nothing new. Once every uploaded track is measured, a
    bitrate at or above all of them (`source_bitrate_kbps`) is refused with `invalid_bitrate`: no
    copy could be made at it. `dry_run` answers 200 with the counts
    only; a real run answers 202.
    """
    asset = _get_recitation_or_404(request, recitation_slug)
    result = RecitationQualityGenerationService().request_for_quality(
        asset.id, quality_slug, data.bitrates_kbps, dry_run=data.dry_run
    )
    if not data.dry_run:
        logger.info(
            f"Generate lower qualities requested via portal [asset_id={asset.id}, quality={quality_slug}, "
            f"bitrates={data.bitrates_kbps}, queued={result['queued']}, user_id={request.user.id}]"
        )
    return (200 if data.dry_run else 202), result


def _ayah_number(ayah_key: str) -> int:
    return int(ayah_key.split(":")[1])


@router.get(
    "recitations/{recitation_slug}/qualities/{quality_slug}/timings/export/",
    response={
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["recitation_not_found"]]
        | NinjaErrorResponse[Literal["quality_not_found"]]
        | NinjaErrorResponse[Literal["timings_not_found"]],
    },
    openapi_extra={
        "responses": {
            200: {
                "description": "A zip of Munajjam v2 files, one per surah, plus khatmah_manifest.json.",
                "content": {"application/zip": {"schema": {"type": "string", "format": "binary"}}},
            }
        }
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def export_quality_timings(request: Request, recitation_slug: str, quality_slug: str, data: Query[TimingExportIn]):
    """Download a quality's timings (the draft being edited) in the format the timing upload reads.

    Every surah with timings at those levels gets a Munajjam v2 file holding the levels down to
    `level`, and the zip carries `khatmah_manifest.json`, so it can be edited and uploaded again as
    it is. Each file carries `fanar_revision`: uploading it after the surah's timings changed is
    refused, as a stale save in the timing editor is.
    """
    asset = _get_recitation_or_404(request, recitation_slug)
    try:
        quality = RecitationQuality.objects.get(asset_id=asset.id, slug=quality_slug)
    except RecitationQuality.DoesNotExist as exc:
        raise ItqanError(
            error_name="quality_not_found",
            message=_("Quality with slug {slug} not found.").format(slug=quality_slug),
            status_code=404,
        ) from exc

    depth = LEVEL_DEPTH[data.level]
    # One snapshot for every read, so the zip never mixes levels from before and after a save.
    with consistent_reads():
        tracks = list(
            RecitationSurahTrack.objects.filter(quality=quality, is_published=False)
            .order_by("surah_number")
            .values_list("id", "surah_number", "audio_file")
        )
        track_ids = [track_id for track_id, _surah, _audio in tracks]
        ayah_objects: dict[int, list[RecitationAyahTiming]] = {}
        for row in RecitationAyahTiming.objects.filter(track_id__in=track_ids).only(
            "track_id", "ayah_key", "start_ms", "end_ms", "confidence"
        ):
            ayah_objects.setdefault(row.track_id, []).append(row)
        # Every level is read whatever the download holds: the revision covers them all.
        word_dicts: dict[int, list[dict]] = {}
        for row in RecitationWordTiming.objects.filter(track_id__in=track_ids).values(
            "track_id", *REVISION_WORD_FIELDS
        ):
            word_dicts.setdefault(row.pop("track_id"), []).append(row)
        sentence_dicts: dict[int, list[dict]] = {}
        for row in (
            RecitationSentenceTiming.objects.filter(track_id__in=track_ids)
            .order_by("index")
            .values("track_id", *REVISION_SENTENCE_FIELDS)
        ):
            sentence_dicts.setdefault(row.pop("track_id"), []).append(row)
        # A track goes in when it has something at the levels asked for: sentences can come alone.
        timed = [
            (track_id, surah, audio)
            for track_id, surah, audio in tracks
            if track_id in ayah_objects or (depth >= 1 and track_id in sentence_dicts)
        ]
        if not timed:
            raise ItqanError(
                error_name="timings_not_found",
                message=_("This quality has no timings to download."),
                status_code=404,
            )
        timed_ids = [track_id for track_id, _surah, _audio in timed]
        source_rows = {
            row.pop("track_id"): row
            for row in RecitationTimingSource.objects.filter(track_id__in=timed_ids).values(
                "track_id", *REVISION_SOURCE_FIELDS
            )
        }
    texts = RecitationTimingLevelRepository().ayah_texts({surah for _track, surah, _audio in timed})

    revisions: dict[int, str] = {}
    track_audio = {track_id: str(audio or "") for track_id, _surah, audio in timed}
    sources: dict[int, TimingSourceMeta] = {}
    ayahs: dict[int, list[AyahTimingRow]] = {}
    words: dict[int, list[WordTimingRow]] = {}
    sentences: dict[int, list[SentenceTimingRow]] = {}
    for track_id in timed_ids:
        track_ayahs = ayah_objects.get(track_id, [])
        track_words = sorted(word_dicts.get(track_id, []), key=lambda w: (_ayah_number(w["ayah_key"]), w["order"]))
        track_sentences = sentence_dicts.get(track_id, [])
        source_row = source_rows.get(track_id)
        revisions[track_id] = upload_revision(
            [(a.ayah_key, a.start_ms, a.end_ms, a.confidence) for a in track_ayahs],
            track_words,
            track_sentences,
            source_row,
            track_audio[track_id],
        )
        sources[track_id] = TimingSourceMeta(
            **{f: source_row[f] for f in TimingSourceMeta.__dataclass_fields__} if source_row else {}
        )
        ayahs[track_id] = [
            AyahTimingRow(_ayah_number(a.ayah_key), a.start_ms, a.end_ms, a.confidence) for a in track_ayahs
        ]
        words[track_id] = [
            WordTimingRow(
                _ayah_number(w["ayah_key"]),
                w["order"],
                w["text"],
                w["start_ms"],
                w["end_ms"],
                w["confidence"],
                w["repetition_type"],
                w["position"],
            )
            for w in track_words
        ]
        sentences[track_id] = [SentenceTimingRow(**s) for s in track_sentences]

    surahs = [
        SurahTimings(
            surah_number=surah,
            audio_name=(audio or "").rsplit("/", 1)[-1],
            ayahs=ayahs[track_id],
            ayah_texts=texts.get(surah, {}),
            words=words[track_id],
            sentences=sentences[track_id],
            source=sources[track_id],
            revision=revisions[track_id],
        )
        for track_id, surah, audio in timed
    ]
    reciter = asset.reciter
    reciter_code = reciter.slug if reciter else ""
    content = build_export_zip(surahs, data.level, riwayah_code_of(asset.riwayah), reciter_code, timezone.now())
    filename = f"{asset.slug}_{quality.slug}_{data.level}_timings.zip"
    response = HttpResponse(content, content_type="application/zip")
    response["Content-Disposition"] = content_disposition_header(as_attachment=True, filename=filename)
    return response
