from typing import Literal

from django.utils.translation import gettext_lazy as _
from ninja import Field, Query, Schema
from ninja.pagination import paginate

from apps.content.cache import invalidate_recitation_quality_cache
from apps.content.models import Asset, CategoryChoice, RecitationSurahTrack
from apps.content.repositories.generation_state import INTERRUPTED_ERROR, generation_interrupted
from apps.content.services.admin.recitation_quality_generation_service import (
    RecitationQualityGenerationService,
    generation_error_message,
)
from apps.content.services.admin.recitation_waveform_peaks_service import WAVEFORM_PEAKS_PER_SECOND
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import find_quality_by_token
from apps.content.timing_coverage import TimingCoverageOut, track_reviewed_ayahs_expression, with_track_timing_coverage
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class RecitationTrackOut(TimingCoverageOut):
    id: int
    surah_number: int
    audio_url: str | None
    duration_ms: int
    size_bytes: int
    filename: str | None
    waveform_peaks_url: str | None
    waveform_peaks_per_second: int
    reviewed_ayahs_count: int = 0
    bitrate_kbps: int | None = None
    sample_rate_hz: int | None = None
    channels: int | None = None
    sha256: str = ""
    generated_from_id: int | None = Field(None, description="Set on a generated copy: the source track's id")
    timing_offset_ms: int = Field(0, description="Generated copy: ms added to the source's timings")
    generation_status: Literal["", "pending", "running", "done", "skipped", "failed"] = Field(
        "", description="Source track: state of the job making its lower-bitrate copies"
    )
    generation_bitrates_kbps: list[int] = []
    generation_error: str = Field("", description="Why the last copies failed, naming the surah; empty if none")

    @staticmethod
    def resolve_audio_url(obj: RecitationSurahTrack) -> str | None:
        if obj.audio_file:
            return obj.audio_file.url
        return None

    @staticmethod
    def resolve_waveform_peaks_url(obj: RecitationSurahTrack) -> str | None:
        # Portal-only editor input, not consumer traffic, so the signed storage URL is right here.
        if obj.waveform_peaks:
            return obj.waveform_peaks.url
        return None

    @staticmethod
    def resolve_waveform_peaks_per_second(obj: RecitationSurahTrack) -> int:
        return WAVEFORM_PEAKS_PER_SECOND

    @staticmethod
    def resolve_filename(obj: RecitationSurahTrack) -> str | None:
        return obj.original_filename

    @staticmethod
    def resolve_generation_status(obj: RecitationSurahTrack) -> str:
        if generation_interrupted(obj.generation_status, obj.updated_at):
            return RecitationSurahTrack.GenerationStatus.FAILED
        return obj.generation_status

    @staticmethod
    def resolve_generation_error(obj: RecitationSurahTrack) -> str:
        # Stored as an error code by the worker; worded here in the reader's language.
        if generation_interrupted(obj.generation_status, obj.updated_at):
            return generation_error_message(INTERRUPTED_ERROR, obj.surah_number)
        return generation_error_message(obj.generation_error, obj.surah_number)


@router.get(
    "recitations/{recitation_slug}/recitation-tracks/",
    response={
        200: list[RecitationTrackOut],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
@paginate
def list_tracks(request: Request, recitation_slug: str, quality: str | None = Query(None)):
    try:
        asset = Asset.objects.filter(request.publisher_q()).get(
            category=CategoryChoice.RECITATION, slug=recitation_slug
        )
    except Asset.DoesNotExist as exc:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset with slug {slug} not found.").format(slug=recitation_slug),
            status_code=404,
        ) from exc

    # Tracks always belong to exactly one quality, so scope to the requested variant
    # or the default. `quality` accepts a slug or a name; an unresolvable value 404s
    # rather than looking like an empty quality.
    if quality is not None:
        matched = find_quality_by_token(asset.id, quality)
        if matched is None:
            raise ItqanError(
                error_name="quality_not_found",
                message=_("Quality {quality} not found.").format(quality=quality),
                status_code=404,
            )
        quality_filter = {"quality_id": matched.id}
    else:
        quality_filter = {"quality__is_default": True}

    return with_track_timing_coverage(
        # The portal lists and edits the quality's draft (B40).
        RecitationSurahTrack.objects.filter(asset_id=asset.id, is_published=False, **quality_filter)
        .select_related("quality")
        .order_by("surah_number")
    ).annotate(reviewed_ayahs_count=track_reviewed_ayahs_expression())


class DeleteTracksIn(Schema):
    track_ids: list[int]


@router.delete(
    "recitation-tracks/",
    response={
        204: None,
        400: NinjaErrorResponse[Literal["track_not_found"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_DELETE_RECITATION)])
def delete_tracks(request: Request, data: DeleteTracksIn):
    """Delete surah tracks, with their timings, in one request (all of them or none).

    Their files are removed by a task, and the recitations JSON of each affected
    quality is rebuilt.
    """
    qualities = RecitationService().delete_tracks(data.track_ids, publisher_q=request.publisher_q("asset__publisher"))
    for quality in qualities:
        invalidate_recitation_quality_cache(quality.asset_id, quality)
    return 204, None


class GenerateQualitiesIn(Schema):
    track_ids: list[int] = Field(..., min_length=1, max_length=1000)
    bitrates_kbps: list[int] | None = Field(
        None, max_length=6, description="MP3 bitrates (192, 128, 96, 64, 48, 32); omitted: the recitation's default"
    )


class GenerateQualitiesOut(Schema):
    queued: int
    skipped_in_progress: int


@router.post(
    "recitation-tracks/generate-qualities/",
    response={
        202: GenerateQualitiesOut,
        400: NinjaErrorResponse[Literal["track_not_found"]] | NinjaErrorResponse[Literal["invalid_bitrate"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def generate_qualities(request: Request, data: GenerateQualitiesIn):
    """Queue the server-side lower-bitrate copies of uploaded tracks (retry a failure, or add them later).

    Each bitrate at or above a track's own is skipped. A copy that already exists is replaced.
    Tracks whose job is pending or running are left alone (`skipped_in_progress`).
    """
    result = RecitationQualityGenerationService().request_for_tracks(
        data.track_ids, request.publisher_q("asset__publisher"), data.bitrates_kbps
    )
    return 202, result
