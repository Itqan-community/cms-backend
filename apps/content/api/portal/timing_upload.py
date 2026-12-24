from typing import Literal

from django.db import transaction
from django.utils.translation import gettext_lazy as _
from ninja import Field, File, Form, Schema, UploadedFile

from apps.content.cache import invalidate_recitation_tracks_cache
from apps.content.services.admin.asset_recitation_ayah_timestamps_upload_service import (
    ResultDict,
    bulk_upload_recitation_ayah_timestamps,
)
from apps.content.services.admin.asset_recitation_json_file_sync_service import sync_asset_recitations_json_file
from apps.content.services.admin.recitation_quality_generation_service import schedule_generated_timings_sync
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import resolve_quality_for_asset
from apps.core.mixins.storage import absolute_file_url
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class TimingUploadIn(Schema):
    asset_id: int
    quality_id: int | None = None


class TimingUploadOut(Schema):
    asset_id: int
    quality_id: int
    created_total: int
    updated_total: int
    skipped_total: int
    words_total: int = Field(0, description="Word timings stored (files with words replace the track's)")
    sentences_total: int = Field(0, description="Sentence (breath group) timings stored")
    words_skipped: int = Field(0, description="Word timings left out: a missing, non-numeric or negative time")
    sentences_skipped: int = Field(0, description="Sentence timings left out: no ayah, or an unusable time")
    missing_tracks: list[int]
    file_errors: list[str]
    warnings: list[str] = Field(
        default_factory=list,
        description="Uploaded but worth a look: e.g. timings running past the audio (an MP3 without a length header)",
    )
    synced_file_url: str | None
    synced_filename: str


# What the upload wrote; an error response reports 0, since its transaction rolls back.
_WRITE_COUNTS = ("created_total", "updated_total", "words_total", "sentences_total")


@router.post(
    "timing/upload/",
    response={
        200: TimingUploadOut,
        400: NinjaErrorResponse[Literal["upload_failed"], ResultDict]
        | NinjaErrorResponse[Literal["generated_quality_read_only"]]
        | NinjaErrorResponse[Literal["too_many_files"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPLOAD_TIMING)])
def upload_timing(
    request: Request,
    data: Form[TimingUploadIn],
    files: list[UploadedFile] = File(...),
):
    asset = RecitationService().get_recitation_for_upload(data.asset_id, publisher_q=request.publisher_q())
    quality = resolve_quality_for_asset(asset.id, data.quality_id)

    with transaction.atomic():
        stats = bulk_upload_recitation_ayah_timestamps(asset_id=asset.id, files=files, quality_id=quality.id)

        if stats["file_errors"]:
            raise ItqanError(
                error_name="upload_failed",
                message=_("One or more timing files could not be processed."),
                status_code=400,
                # The transaction rolls back, so nothing counted was saved.
                extra={**stats, **dict.fromkeys(_WRITE_COUNTS, 0)},
            )

        asset_version, filename = sync_asset_recitations_json_file(asset_id=asset.id, quality_id=quality.id)
        schedule_generated_timings_sync(quality_id=quality.id)

    # bulk_create/bulk_update bypass Django signals, so invalidate explicitly.
    invalidate_recitation_tracks_cache(asset.id)

    synced_file_url = absolute_file_url(request, asset_version.file_url)

    return TimingUploadOut(
        asset_id=asset.id,
        quality_id=quality.id,
        created_total=stats["created_total"],
        updated_total=stats["updated_total"],
        skipped_total=stats["skipped_total"],
        words_total=stats["words_total"],
        sentences_total=stats["sentences_total"],
        words_skipped=stats["words_skipped"],
        sentences_skipped=stats["sentences_skipped"],
        missing_tracks=stats["missing_tracks"],
        file_errors=stats["file_errors"],
        warnings=stats["warnings"],
        synced_file_url=synced_file_url,
        synced_filename=filename,
    )
