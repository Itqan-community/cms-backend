from datetime import datetime
import logging
from typing import Literal

from django.utils.translation import gettext_lazy as _
from ninja import Schema
from pydantic import Field

from apps.content.cache import invalidate_recitation_quality_cache
from apps.content.models import RecitationQuality
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.services.admin.asset_recitation_json_file_sync_service import sync_asset_recitations_json_file
from apps.content.services.admin.recitation_quality_generation_service import resolve_generation_bitrates
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import resolve_quality_for_asset
from apps.content.services.validate_recitation_tracks_upload_service import ValidateRecitationTracksUploadService
from apps.content.tasks import sync_recitations_json_task
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import check_permission, permission_class
from apps.core.permissions import PermissionChoice
from apps.mixins.recitations_helpers import extract_surah_number_from_mp3_filename

logger = logging.getLogger(__name__)

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class ValidateFileOut(Schema):
    filename: str
    status: Literal["valid", "skip", "invalid"]


class ValidateUploadIn(Schema):
    asset_id: int
    filenames: list[str]
    quality_id: int | None = None


class ValidateUploadOut(Schema):
    asset_id: int
    quality_id: int
    status: Literal["valid", "invalid"]
    message: str
    files: list[ValidateFileOut]


@router.post(
    "recitation-tracks/validate-upload/",
    response={
        200: ValidateUploadOut,
        400: NinjaErrorResponse[Literal["validation_error"]]
        | NinjaErrorResponse[Literal["generated_quality_read_only"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required(
    [
        permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)
        | permission_class(PermissionChoice.PORTAL_CREATE_RECITATION)
    ]
)
def validate_upload(request: Request, data: ValidateUploadIn):
    asset = RecitationService().get_recitation_for_upload(data.asset_id, publisher_q=request.publisher_q())
    quality = resolve_quality_for_asset(asset.id, data.quality_id)

    service = ValidateRecitationTracksUploadService()
    result = service.validate(asset_id=asset.id, filenames=data.filenames, quality_id=quality.id)

    return ValidateUploadOut(
        asset_id=result.asset_id,
        quality_id=quality.id,
        status=result.status,
        message=result.message,
        files=[ValidateFileOut(filename=f.filename, status=f.status) for f in result.files],
    )


class UploadStartIn(Schema):
    asset_id: int
    filename: str
    duration_ms: int | None = None
    size_bytes: int | None = None
    quality_id: int | None = None
    replace: bool = Field(
        False,
        description="Replace the surah's draft track in this quality. The old track and its timings stay until the "
        "upload finishes and are deleted when the new track is saved; the upload's key names that track, so a "
        "draft saved in the meantime is never deleted. Needs the delete-recitation permission.",
    )


class UploadStartOut(Schema):
    key: str
    upload_id: str
    content_type: str
    surah_number: int
    quality_id: int
    replaces_track_id: int | None = Field(
        None, description="With replace: the draft track finishing this upload deletes (none if the surah has none)."
    )


def _require_delete_permission(request: Request) -> None:
    """Replacing a track deletes the old one, which needs the same permission as deleting it in the portal."""
    check_permission(
        request.user, PermissionChoice.PORTAL_DELETE_RECITATION, raise_exception=True, publisher=request.publisher
    )


@router.post(
    "recitation-tracks/uploads/start/",
    response={
        200: UploadStartOut,
        400: NinjaErrorResponse[Literal["duplicate_track"]]
        | NinjaErrorResponse[Literal["invalid_filename"]]
        | NinjaErrorResponse[Literal["invalid_surah_number"]]
        | NinjaErrorResponse[Literal["generated_quality_read_only"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
        409: NinjaErrorResponse[Literal["duplicate_track"]],
        503: NinjaErrorResponse[Literal["upload_storage_unavailable"]],
    },
)
@permission_required(
    [
        permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)
        | permission_class(PermissionChoice.PORTAL_CREATE_RECITATION)
    ]
)
def start_upload(request: Request, data: UploadStartIn):
    asset = RecitationService().get_recitation_for_upload(data.asset_id, publisher_q=request.publisher_q())
    if data.replace:
        # Checked here too, so no bytes are uploaded for a replacement finish would refuse.
        _require_delete_permission(request)

    service = AssetRecitationAudioTracksDirectUploadService()
    result = service.start_upload(
        asset_id=asset.id, filename=data.filename, quality_id=data.quality_id, replace=data.replace
    )

    return UploadStartOut(
        key=result["key"],
        upload_id=result["uploadId"],
        content_type=result["contentType"],
        surah_number=result["surahNumber"],
        quality_id=result["qualityId"],
        replaces_track_id=result.get("replacesTrackId"),
    )


class UploadSignPartIn(Schema):
    key: str
    upload_id: str
    part_number: int


class UploadSignPartOut(Schema):
    url: str


@router.post(
    "recitation-tracks/uploads/sign-part/",
    response={
        200: UploadSignPartOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
        503: NinjaErrorResponse[Literal["upload_storage_unavailable"]],
    },
)
@permission_required(
    [
        permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)
        | permission_class(PermissionChoice.PORTAL_CREATE_RECITATION)
    ]
)
def sign_part(request: Request, data: UploadSignPartIn):
    service = AssetRecitationAudioTracksDirectUploadService()
    service.authorize_upload_key(data.key, publisher_q=request.publisher_q())

    result = service.sign_part(key=data.key, upload_id=data.upload_id, part_number=data.part_number)

    return UploadSignPartOut(url=result["url"])


class UploadPartIn(Schema):
    etag: str = Field(alias="ETag")
    part_number: int = Field(alias="PartNumber")


# The duration column's range (PostgreSQL integer): a larger value would fail only after the upload completes.
MAX_DB_INTEGER = 2_147_483_647


class Mp3LengthHeaderMissingExtra(Schema):
    """Details of a refused MP3 with no Xing/Info length header: the surah, and where to get the fix tool."""

    surah_number: int
    fix_url: str


class UploadFinishIn(Schema):
    asset_id: int
    filename: str
    key: str
    upload_id: str
    parts: list[UploadPartIn]
    # The column's range; 0 or omitted means "measure it on the server".
    duration_ms: int | None = Field(None, ge=0, le=MAX_DB_INTEGER)
    size_bytes: int | None = None
    quality_id: int | None = None
    generate_lower_qualities: bool | None = Field(
        None,
        description="Make lower-bitrate copies of this track on the server. Omitted: the recitation's default.",
    )
    generated_bitrates_kbps: list[int] | None = Field(
        None,
        description="MP3 bitrates for the copies (192, 128, 96, 64, 48, 32); those at or above the upload's own "
        "bitrate are skipped. Omitted: the recitation's default.",
        max_length=6,
    )


class UploadFinishOut(Schema):
    track_id: int
    asset_id: int
    quality_id: int
    surah_number: int
    size_bytes: int
    finished_at: datetime
    key: str
    generation_status: str = Field("", description='"pending" when lower-bitrate copies were queued, else ""')
    replaced_track_id: int | None = Field(None, description="The draft track this upload replaced, if any.")


@router.post(
    "recitation-tracks/uploads/finish/",
    response={
        200: UploadFinishOut,
        400: NinjaErrorResponse[Literal["duplicate_track"]]
        | NinjaErrorResponse[Literal["invalid_filename"]]
        | NinjaErrorResponse[Literal["invalid_surah_number"]]
        | NinjaErrorResponse[Literal["generated_quality_read_only"]]
        | NinjaErrorResponse[Literal["invalid_bitrate"]]
        | NinjaErrorResponse[Literal["upload_key_mismatch"]]
        | NinjaErrorResponse[Literal["mp3_length_header_missing"], Mp3LengthHeaderMissingExtra],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
        409: NinjaErrorResponse[Literal["duplicate_track"]],
        503: NinjaErrorResponse[Literal["upload_storage_unavailable"]],
    },
)
@permission_required(
    [
        permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)
        | permission_class(PermissionChoice.PORTAL_CREATE_RECITATION)
    ]
)
def finish_upload(request: Request, data: UploadFinishIn):
    asset = RecitationService().get_recitation_for_upload(data.asset_id, publisher_q=request.publisher_q())

    service = AssetRecitationAudioTracksDirectUploadService()
    parts_of_key = service.authorize_upload_key(
        data.key,
        publisher_q=request.publisher_q(),
        expected_asset_id=asset.id,
    )
    if parts_of_key.replaces_track_id:
        # Started as a replacement: finishing deletes the track the key names.
        _require_delete_permission(request)
    # The track goes where its storage key was opened for: the key was checked just above, the body was not.
    if (data.quality_id is not None and data.quality_id != parts_of_key.quality_id) or (
        extract_surah_number_from_mp3_filename(data.filename) != parts_of_key.surah_number
    ):
        raise ItqanError(
            "upload_key_mismatch",
            _(
                "This upload was started for another surah or quality: finish it with the file name and quality it was started with."
            ),
            status_code=400,
        )
    # Resolved before the multipart upload is completed, so an invalid bitrate leaves nothing behind.
    generation_bitrates = resolve_generation_bitrates(
        asset,
        resolve_quality_for_asset(asset.id, parts_of_key.quality_id),
        enabled=data.generate_lower_qualities,
        bitrates_kbps=data.generated_bitrates_kbps,
    )

    result = service.finish_upload(
        key=data.key,
        upload_id=data.upload_id,
        parts=[part.model_dump(by_alias=True) for part in data.parts],
        asset_id=asset.id,
        filename=data.filename,
        duration_ms=data.duration_ms,
        size_bytes=data.size_bytes,
        quality_id=parts_of_key.quality_id,
        generation_bitrates_kbps=generation_bitrates,
        # A replacement key's delete permission was checked above.
        allow_replace=True,
    )
    # The track (and any swap) is committed: what follows refreshes caches and exports, and must not turn
    # into an error that hides it. A failed rebuild is queued again instead.
    try:
        # A replaced draft's qualities: its own and those of its generated copies (as the delete endpoint does).
        if result.get("replacedQualityIds"):
            for quality in RecitationQuality.objects.filter(id__in=result["replacedQualityIds"]):
                invalidate_recitation_quality_cache(quality.asset_id, quality)
        sync_asset_recitations_json_file(asset.id, quality_id=result["qualityId"])
    except Exception:
        logger.exception(f"Refresh after upload finish failed [asset_id={asset.id}, track_id={result['trackId']}]")
        try:
            sync_recitations_json_task.delay(asset_id=asset.id, quality_id=result["qualityId"])
        except Exception:
            logger.exception(
                f"Could not queue the recitations JSON rebuild [asset_id={asset.id}, quality_id={result['qualityId']}]"
            )

    return UploadFinishOut(
        track_id=result["trackId"],
        asset_id=result["assetId"],
        quality_id=result["qualityId"],
        surah_number=result["surahNumber"],
        size_bytes=result["sizeBytes"],
        finished_at=result["finishedAt"],
        key=result["key"],
        generation_status=result.get("generationStatus", ""),
        replaced_track_id=(result.get("replacedTrackIds") or [None])[0],
    )


class UploadAbortIn(Schema):
    key: str
    upload_id: str


class UploadAbortOut(Schema):
    key: str
    upload_id: str
    aborted: bool


@router.post(
    "recitation-tracks/uploads/abort/",
    response={
        200: UploadAbortOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
        503: NinjaErrorResponse[Literal["upload_storage_unavailable"]],
    },
)
@permission_required(
    [
        permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)
        | permission_class(PermissionChoice.PORTAL_CREATE_RECITATION)
    ]
)
def abort_upload(request: Request, data: UploadAbortIn):
    service = AssetRecitationAudioTracksDirectUploadService()
    service.authorize_upload_key(data.key, publisher_q=request.publisher_q())

    result = service.abort_upload(key=data.key, upload_id=data.upload_id)

    return UploadAbortOut(key=data.key, upload_id=data.upload_id, aborted=result["aborted"])
