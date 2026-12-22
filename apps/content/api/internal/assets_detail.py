import logging

from django.shortcuts import get_object_or_404
from ninja import Schema
from pydantic import Field

from apps.content.asset_tag_schemas import AssetTagOut
from apps.content.models import (
    PUBLISHED_VERSION_CATEGORIES,
    Asset,
    AssetTemplateChoice,
    LicenseChoice,
    StatusChoice,
    UsageEvent,
    VersionStateChoice,
)
from apps.content.services.asset_access import AssetAccessStatus, get_access_status
from apps.content.shelf_schemas import AssetShelfOut
from apps.content.tasks import create_usage_event_task
from apps.content.timing_level import (
    TIMING_LEVEL_DESCRIPTION,
    TIMING_LEVELS_DESCRIPTION,
    TimingLevel,
    timing_level_annotations,
    timing_level_of,
    timing_levels_of,
)
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.ninja_utils.types import AbsoluteUrl
from apps.core.utils.client_ip import client_country, client_ip
from apps.mixins.helpers import run_task
from apps.package_manager.services.package_registry import PackageRegistryService

router = ItqanRouter(tags=[NinjaTag.ASSETS])
logger = logging.getLogger(__name__)


class DetailAssetSnapshotOut(Schema):
    image_url: AbsoluteUrl | None
    title: str
    description: str


class DetailAssetPublisherOut(Schema):
    id: int
    name: str
    description: str


class DetailAssetReciterOut(Schema):
    id: int
    name: str


class AssetMushafLayoutOut(Schema):
    id: int
    name: str
    page_count: int


class DetailAssetPackageLanguageOut(Schema):
    language: str
    is_source: bool


class DetailAssetPackageOut(Schema):
    slug: str = Field(..., description="The asset's name for the quran-pm CLI, as in `quran-pm add <slug>`.")
    languages: list[DetailAssetPackageLanguageOut] = Field(
        ..., description="Languages the CLI can install, source first; others need `--language <code>`."
    )


class DetailAssetOut(Schema):
    id: int
    category: str
    tags: list[AssetTagOut]
    name: str
    description: str
    long_description: str
    thumbnail_url: AbsoluteUrl | None
    publisher: DetailAssetPublisherOut = Field(alias="publisher")
    reciter: DetailAssetReciterOut | None = None
    license: LicenseChoice
    is_open_access: bool
    snapshots: list[DetailAssetSnapshotOut] = Field(default_factory=list, alias="previews")
    access_status: AssetAccessStatus | None
    available_languages: list[str]
    template: AssetTemplateChoice | None = None
    mushaf_layout: AssetMushafLayoutOut | None = None
    package: DetailAssetPackageOut | None = Field(
        None, description="How to install the asset with the quran-pm CLI; null when the CLI can't install it."
    )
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

    @staticmethod
    def resolve_package(obj: Asset) -> DetailAssetPackageOut | None:
        languages = PackageRegistryService().installable_languages(obj)
        if not languages:
            return None
        return DetailAssetPackageOut(
            slug=obj.slug,
            languages=[
                DetailAssetPackageLanguageOut(language=lang.language, is_source=lang.is_source) for lang in languages
            ],
        )

    @staticmethod
    def resolve_available_languages(obj: Asset) -> list[str]:
        """Language codes consumable by end users: the asset must be READY and each
        language rendition must be READY (marked available) with a published version.
        A DRAFT translation stays hidden until it is marked available."""
        if obj.status != StatusChoice.READY:
            return []
        if obj.category in PUBLISHED_VERSION_CATEGORIES:
            published = obj.languages.filter(status=StatusChoice.READY, published_version__isnull=False).values_list(
                "language", flat=True
            )
            return sorted(published)
        published = (
            obj.versions.filter(
                state=VersionStateChoice.PUBLISHED,
                asset_language__status=StatusChoice.READY,
            )
            .values_list("asset_language__language", flat=True)
            .distinct()
        )
        return sorted({lang for lang in published if lang})


@router.get("assets/{id}/", response=DetailAssetOut, auth=None)
def detail_assets(request: Request, id: int):
    """
    Retrieve details for a specific asset by its ID.
    Preloads publisher, reciter, and previews to optimize schema serialization.
    """
    logger.info(f"Asset detail requested [asset_id={id}]")
    asset = get_object_or_404(
        Asset.objects.select_related("publisher", "reciter", "mushaf_layout", "shelf")
        .prefetch_related("previews")
        .annotate(**timing_level_annotations(visible_qualities_only=True)),
        request.publisher_q("publisher"),
        in_gallery=True,
        id=id,
    )
    asset.access_status = get_access_status(request.user, asset)

    # Only create usage event for authenticated users
    if hasattr(request, "user") and request.user and request.user.is_authenticated:
        run_task(
            create_usage_event_task,
            {
                "developer_user_id": request.user.id,
                "usage_kind": UsageEvent.UsageKindChoice.VIEW,
                "asset_id": asset.id,
                # Gallery API calls are not imported from Logpush, so the usage reports get the country from here.
                "metadata": {"country": client_country(request)},
                "ip_address": client_ip(request),
                "user_agent": request.headers.get("User-Agent", ""),
                "effective_license": asset.license,
            },
        )

    return asset
