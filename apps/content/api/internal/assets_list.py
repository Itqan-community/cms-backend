import logging
from typing import Annotated, Literal

from django.db.models import Exists, OuterRef, Q
from ninja import FilterLookup, FilterSchema, Query, Schema
from ninja.pagination import paginate
from pydantic import Field

from apps.content.asset_tag_schemas import AssetTagOut, CategoryFilter
from apps.content.models import (
    Asset,
    AssetTemplateChoice,
    CategoryChoice,
    LicenseChoice,
    RecitationSurahTrack,
    StatusChoice,
    consumer_visible_q,
)
from apps.content.shelf_schemas import AssetShelfOut
from apps.content.timing_level import (
    TIMING_LEVEL_DESCRIPTION,
    TIMING_LEVELS_DESCRIPTION,
    TimingLevel,
    timing_level_annotations,
    timing_level_of,
    timing_levels_of,
)
from apps.core.ninja_utils.ordering_base import ordering
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.searching_base import searching
from apps.core.ninja_utils.tags import NinjaTag
from apps.usage_tracking.decorators.track_search import track_search
from apps.usage_tracking.models import SearchSurface

router = ItqanRouter(tags=[NinjaTag.ASSETS])
logger = logging.getLogger(__name__)


class ListAssetPublisherOut(Schema):
    id: int
    name: str


class ListAssetReciterOut(Schema):
    id: int
    name: str


class AssetMushafLayoutOut(Schema):
    id: int
    name: str
    page_count: int


class ListAssetOut(Schema):
    id: int
    category: str
    tags: list[AssetTagOut]
    name: str
    description: str
    publisher: ListAssetPublisherOut = Field(alias="publisher")
    reciter: ListAssetReciterOut | None = None
    license: LicenseChoice
    is_open_access: bool
    template: AssetTemplateChoice | None = None
    mushaf_layout: AssetMushafLayoutOut | None = None
    has_ayah_timings: bool
    timing_level: TimingLevel | None = Field(None, description=TIMING_LEVEL_DESCRIPTION)
    timing_levels: list[TimingLevel] = Field(default_factory=list, description=TIMING_LEVELS_DESCRIPTION)
    shelf: AssetShelfOut | None = Field(
        None,
        description="Set for a community package, published on a publisher's shelf without Itqan review: "
        "label it as unverified. Null for official assets.",
    )

    @staticmethod
    def resolve_timing_level(obj: Asset) -> TimingLevel | None:
        return timing_level_of(obj)

    @staticmethod
    def resolve_timing_levels(obj: Asset) -> list[TimingLevel]:
        return timing_levels_of(obj)


TimingLevelFilter = Literal["ayah", "sentence", "word", "none"]

# `?timing_level=` value -> the condition on the `timing_level_annotations` of the list.
_TIMING_LEVEL_Q: dict[str, Q] = {
    "ayah": Q(has_ayah_timings=True),
    "sentence": Q(has_sentence_timings=True),
    "word": Q(has_word_timings=True),
    "none": Q(has_ayah_timings=False, has_sentence_timings=False, has_word_timings=False),
}


def _other_categories_or(recitation_q: Q) -> Q:
    """A recitation filter narrows the recitations and leaves other categories alone, like
    ``tag`` does for text assets."""
    return ~Q(category=CategoryChoice.RECITATION) | (Q(category=CategoryChoice.RECITATION) & recitation_q)


class AssetFilter(FilterSchema):
    category: Annotated[list[CategoryFilter] | None, FilterLookup(q="category__in")] = None
    tag: list[str] | None = None
    license_code: Annotated[list[str] | None, FilterLookup(q="license__in")] = None
    publisher_id: Annotated[int | None, FilterLookup(q="publisher")] = None
    reciter_id: Annotated[int | None, FilterLookup(q="reciter")] = None
    is_open_access: Annotated[bool | None, FilterLookup(q="is_open_access")] = None
    timing_level: list[TimingLevelFilter] | None = Field(
        None,
        description="Recitations that have any of these timing levels (`none`: no timings at all). "
        "Only published timings of visible qualities count. Other categories are not filtered.",
    )
    riwayah_id: list[int] | None = Field(
        None, description="Recitations of any of these riwayahs. Other categories are not filtered."
    )
    qiraah_id: list[int] | None = Field(
        None, description="Recitations of any of these qiraahs. Other categories are not filtered."
    )
    bitrate_kbps: list[Annotated[int, Field(ge=1)]] | None = Field(
        None,
        description="Recitations with a visible, published track at any of these bitrates (kbps); "
        "`recitation-filters/` lists the bitrates in use. Other categories are not filtered.",
    )

    def filter_timing_level(self, value: list[str] | None) -> Q:
        if not value:
            return Q()
        levels = Q()
        for level in dict.fromkeys(value):
            levels |= _TIMING_LEVEL_Q[level]
        return _other_categories_or(levels)

    def filter_riwayah_id(self, value: list[int] | None) -> Q:
        if not value:
            return Q()
        return _other_categories_or(Q(riwayah_id__in=value))

    def filter_qiraah_id(self, value: list[int] | None) -> Q:
        if not value:
            return Q()
        return _other_categories_or(Q(qiraah_id__in=value))

    def filter_bitrate_kbps(self, value: list[int] | None) -> Q:
        if not value:
            return Q()
        # Same rows consumers are served: published tracks of visible qualities (B40).
        tracks = RecitationSurahTrack.objects.filter(
            asset=OuterRef("pk"), is_published=True, quality__is_visible=True, bitrate_kbps__in=value
        )
        return _other_categories_or(Q(Exists(tracks)))

    def filter_tag(self, value: list[str] | None) -> Q:
        """Narrow the text assets to these tags and leave other categories alone, so
        ``category=recitation&category=text&tag=tafsir`` lists recitations and tafsirs."""
        if not value:
            return Q()
        return ~Q(category=CategoryChoice.TEXT) | Q(tags__slug__in=value)


@router.get("assets/", response=list[ListAssetOut], auth=None)
@track_search(SearchSurface.ASSETS)
@paginate
@ordering(ordering_fields=["name", "category"])
@searching(search_fields=["name", "description", "publisher__name", "category", "tags__slug", "tags__name"])
def list_assets(request: Request, filters: AssetFilter = Query()):
    """
    Retrieve a paginated list of assets for the internal CMS.
    Optimized with select_related for publisher and reciter to prevent N+1 queries.
    """
    logger.info("Assets list requested")
    assets = (
        Asset.objects.select_related("publisher", "reciter", "mushaf_layout", "shelf")
        .prefetch_related("tags")
        .filter(request.publisher_q("publisher"))
        .filter(in_gallery=True)
        .exclude(status=StatusChoice.DRAFT)
        .filter(consumer_visible_q())
        # Only qualities consumers can see count; a hidden quality's timings are withdrawn.
        .annotate(**timing_level_annotations(visible_qualities_only=True))
    )
    assets = filters.filter(assets)
    # Tag filters and tag search join the tags, so an asset with two matching tags would
    # otherwise list twice.
    return assets.distinct()
