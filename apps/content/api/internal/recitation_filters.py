import logging

from ninja import Schema

from apps.content.services.gallery_recitation_filters import GalleryRecitationFilterService
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag

router = ItqanRouter(tags=[NinjaTag.ASSETS])
logger = logging.getLogger(__name__)


class RecitationFilterQiraahOut(Schema):
    id: int
    name: str
    count: int


class RecitationFilterRiwayahOut(Schema):
    id: int
    name: str
    qiraah_id: int
    count: int


class RecitationFilterBitrateOut(Schema):
    kbps: int
    count: int


class RecitationFiltersOut(Schema):
    riwayahs: list[RecitationFilterRiwayahOut]
    qiraahs: list[RecitationFilterQiraahOut]
    bitrates: list[RecitationFilterBitrateOut]


@router.get("recitation-filters/", response=RecitationFiltersOut, auth=None)
def recitation_filters(request: Request):
    """Riwayahs, qiraahs and track bitrates (highest first) used by the gallery's recitations, each
    with the number of recitations `assets/?riwayah_id=` / `?qiraah_id=` / `?bitrate_kbps=` would
    list. Only used values are returned."""
    logger.info("Gallery recitation filter options requested")
    return GalleryRecitationFilterService().options(request.publisher_q("publisher"))
