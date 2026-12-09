from typing import Literal

from django.db import transaction
from ninja import Query, Schema

from apps.content.cache import invalidate_recitation_quality_cache
from apps.content.services.admin.asset_recitation_json_file_sync_service import sync_asset_recitations_json_file
from apps.content.services.admin.recitation_quality_generation_service import schedule_generated_timings_sync
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import resolve_quality_for_asset
from apps.core.mixins.storage import absolute_file_url
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class TimingDeleteIn(Schema):
    asset_id: int
    quality_id: int | None = None


class TimingDeleteOut(Schema):
    asset_id: int
    quality_id: int
    deleted_total: int
    synced_file_url: str | None
    synced_filename: str


@router.delete(
    "timing/",
    response={
        200: TimingDeleteOut,
        400: NinjaErrorResponse[Literal["generated_quality_read_only"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPLOAD_TIMING)])
def delete_timing(request: Request, data: Query[TimingDeleteIn]):
    """Delete every ayah timing of one quality (the default one when ``quality_id`` is omitted).

    The surah tracks stay. The quality's recitations JSON is rebuilt without timings,
    and the public recitation caches are cleared.
    """
    service = RecitationService()
    asset = service.get_recitation_for_upload(data.asset_id, publisher_q=request.publisher_q())
    quality = resolve_quality_for_asset(asset.id, data.quality_id)

    with transaction.atomic():
        deleted_total = service.delete_ayah_timings(asset.id, quality.id)
        asset_version, filename = sync_asset_recitations_json_file(asset_id=asset.id, quality_id=quality.id)
        schedule_generated_timings_sync(quality_id=quality.id)

    invalidate_recitation_quality_cache(asset.id, quality)

    return TimingDeleteOut(
        asset_id=asset.id,
        quality_id=quality.id,
        deleted_total=deleted_total,
        synced_file_url=absolute_file_url(request, asset_version.file_url),
        synced_filename=filename,
    )
