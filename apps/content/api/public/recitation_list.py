from typing import Annotated, Literal

from django.db.models import Q
from ninja import FilterLookup, FilterSchema, Query, Schema
from ninja.pagination import paginate
from pydantic import Field

from apps.content.api.recitation_audio_schemas import RecitationQualityOut, quality_rows
from apps.content.repositories.recitation import RecitationRepository
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import visible_asset_qualities
from apps.content.timing_level import TIMING_LEVEL_DESCRIPTION, TimingLevel, timing_level_annotations, timing_level_of
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.ordering_base import ordering
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.searching_base import searching
from apps.core.ninja_utils.tags import NinjaTag

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class RecitationPublisherOut(Schema):
    id: int
    name: str


class RecitationReciterOut(Schema):
    id: int
    name: str


class RecitationRiwayahOut(Schema):
    id: int
    name: str


class RecitationQiraahOut(Schema):
    id: int
    name: str
    bio: str


class RecitationListOut(Schema):
    id: int
    name: str
    description: str
    publisher: RecitationPublisherOut
    reciter: RecitationReciterOut
    riwayah: RecitationRiwayahOut | None = None
    qiraah: RecitationQiraahOut | None = None
    surahs_count: int
    qualities: list[RecitationQualityOut] = []
    timing_level: TimingLevel | None = Field(None, description=TIMING_LEVEL_DESCRIPTION)

    @staticmethod
    def resolve_publisher(obj):
        publisher = obj.publisher
        return {
            "id": publisher.id,
            "name": publisher.name,
        }  # django-modeltranslation chooses name_* based on active language (en or ar)

    @staticmethod
    def resolve_reciter(obj):
        return {"id": obj.reciter_id, "name": obj.reciter.name}

    @staticmethod
    def resolve_riwayah(obj):
        return {"id": obj.riwayah_id, "name": obj.riwayah.name}

    @staticmethod
    def resolve_surahs_count(obj):
        return getattr(obj, "surahs_count", 0)

    @staticmethod
    def resolve_qualities(obj):
        # Lets a consumer discover which ?quality= values this recitation accepts.
        return quality_rows(obj, visible_asset_qualities(obj))

    @staticmethod
    def resolve_timing_level(obj) -> TimingLevel | None:
        return timing_level_of(obj)


class RecitationFilter(FilterSchema):
    id: Annotated[list[int] | None, FilterLookup(q="id__in")] = None
    publisher_id: Annotated[list[int] | None, FilterLookup(q="publisher_id__in")] = None
    reciter_id: Annotated[list[int] | None, FilterLookup(q="reciter_id__in")] = None
    riwayah_id: Annotated[list[int] | None, FilterLookup(q="riwayah_id__in")] = None
    qiraah_id: Annotated[list[int] | None, FilterLookup(q="qiraah_id__in")] = None


@router.get(
    "recitations/",
    response={
        200: list[RecitationListOut],
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
    },
)
@paginate
@ordering(ordering_fields=["name", "created_at", "updated_at"])
@searching(
    search_fields=[
        "name",
        "description",
        "publisher__name",
        "reciter__name_en",
        "reciter__name_ar",
        "riwayah__name_en",
        "riwayah__name_ar",
        "qiraah__name_en",
        "qiraah__name_ar",
    ]
)
def list_recitations(request, filters: RecitationFilter = Query()):
    repo = RecitationRepository()
    service = RecitationService(repo)

    # Public API doesn't filter by publisher by default, so we pass an empty Q object
    qs = service.get_all_recitations(Q(in_public_api=True), filters, annotate_surahs_count=True)
    # Correlated subqueries in the list query; a hidden quality's timings are withdrawn.
    qs = qs.annotate(**timing_level_annotations(visible_qualities_only=True))

    return qs
