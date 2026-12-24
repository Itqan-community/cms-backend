from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Exists, F, OuterRef, Q
from django.db.models.functions import Coalesce

from apps.content.models import (
    PUBLISHED_VERSION_CATEGORIES,
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetLanguage,
    AssetVersion,
    CategoryChoice,
    RecitationQuality,
    StatusChoice,
    served_newest_wins_version_q,
)

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

    from apps.users.models import User


def _default_language_available_q() -> Q:
    """For a query over an asset's rows: the asset's default language is available (READY)."""
    return Q(
        Exists(
            AssetLanguage.objects.filter(
                asset_id=OuterRef("asset_id"), language=OuterRef("asset__language"), status=StatusChoice.READY
            )
        )
    )


class DeveloperAccessRepository:
    def list_for_user(self, user: User, status: str | None = None) -> QuerySet[AssetAccessRequest]:
        """The user's own access requests, newest first, with the asset, its publisher and the grant joined."""
        qs = (
            AssetAccessRequest.objects.filter(developer_user=user)
            .select_related("asset", "asset__publisher", "asset__shelf", "access_grant")
            .order_by("-created_at", "-id")
        )
        if status:
            qs = qs.filter(status=status)
        return qs

    def latest_rejections(self, user: User, since: datetime, limit: int) -> QuerySet[AssetAccessRequest]:
        """The user's requests rejected since ``since`` that are still the newest request for their asset."""
        later_request = AssetAccessRequest.objects.filter(
            developer_user_id=OuterRef("developer_user_id"), asset_id=OuterRef("asset_id")
        ).filter(Q(created_at__gt=OuterRef("created_at")) | Q(created_at=OuterRef("created_at"), id__gt=OuterRef("id")))
        return (
            AssetAccessRequest.objects.filter(
                developer_user=user, status=AssetAccessRequest.StatusChoice.REJECTED, rejected_at__gte=since
            )
            .filter(~Exists(later_request))
            .select_related("asset")
            .order_by("-rejected_at", "-id")[:limit]
        )

    def grants_with_versions_since(self, user: User, since: datetime, now: datetime) -> QuerySet[AssetAccess]:
        """The user's active grants on available assets that published a version after the grant and since ``since``.

        A cheap pre-filter over the same sources as :meth:`published_renditions`,
        :meth:`newest_published_qualities` and :meth:`newest_served_versions`: the
        caller still checks the version the asset serves now.
        """
        published_after = Q(published_version__first_published_at__gte=since) & Q(
            published_version__first_published_at__gt=OuterRef("granted_at")
        )
        published_rendition = AssetLanguage.objects.filter(
            published_after,
            asset_id=OuterRef("asset_id"),
            language=OuterRef("asset__language"),
            status=StatusChoice.READY,
        )
        published_quality = RecitationQuality.objects.filter(
            published_after, asset_id=OuterRef("asset_id"), is_visible=True
        ).filter(_default_language_available_q())
        newer_version = (
            AssetVersion.objects.filter(
                served_newest_wins_version_q(CategoryChoice.TEXT),
                asset_id=OuterRef("asset_id"),
                asset_language__language=OuterRef("asset__language"),
                asset_language__status=StatusChoice.READY,
            )
            .annotate(published_at=Coalesce("first_published_at", "created_at"))
            .filter(published_at__gte=since, published_at__gt=OuterRef("granted_at"))
        )
        updated = (
            (Q(asset__category__in=PUBLISHED_VERSION_CATEGORIES) & Exists(published_rendition))
            | (Q(asset__category=CategoryChoice.RECITATION) & Exists(published_quality))
            | (
                ~Q(asset__category__in=[*PUBLISHED_VERSION_CATEGORIES, CategoryChoice.RECITATION])
                & Exists(newer_version)
            )
        )
        return (
            AssetAccess.objects.filter(user=user, asset__status=StatusChoice.READY)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .filter(updated)
            .select_related("asset")
        )

    def open_assets(self, asset_ids: list[int]) -> QuerySet[Asset]:
        """The open-access assets among ``asset_ids`` that consumers can see (READY)."""
        return Asset.objects.filter(id__in=asset_ids, is_open_access=True, status=StatusChoice.READY)

    def asset_categories_and_languages(self, asset_ids: list[int]) -> dict[int, tuple[str, str]]:
        """``{asset_id: (category, default language)}`` of the assets consumers can see (READY)."""
        return {
            asset_id: (category, language)
            for asset_id, category, language in Asset.objects.filter(
                id__in=asset_ids, status=StatusChoice.READY
            ).values_list("id", "category", "language")
        }

    def published_renditions(self, asset_ids: list[int]) -> QuerySet[AssetLanguage]:
        """Available (READY) language renditions of the assets that have an explicitly published version."""
        return AssetLanguage.objects.filter(
            asset_id__in=asset_ids, status=StatusChoice.READY, published_version__isnull=False
        ).select_related("published_version")

    def newest_published_qualities(self, asset_ids: list[int]) -> QuerySet[RecitationQuality]:
        """Per recitation, the visible quality whose published version was published last.

        A recitation serves its qualities' published versions (B40); the JSON export
        rows it downloads are named after the quality and never published themselves.
        """
        return (
            RecitationQuality.objects.filter(asset_id__in=asset_ids, is_visible=True, published_version__isnull=False)
            .filter(_default_language_available_q())
            .select_related("published_version")
            .order_by(
                "asset_id",
                F("published_version__first_published_at").desc(nulls_last=True),
                "-published_version__created_at",
                "-published_version_id",
            )
            .distinct("asset_id")
        )

    def newest_served_versions(self, asset_ids: list[int]) -> QuerySet[AssetVersion]:
        """Newest served version per asset (available default language) for the newest-wins
        categories other than recitations."""
        return (
            AssetVersion.objects.filter(
                served_newest_wins_version_q(CategoryChoice.TEXT),
                asset_id__in=asset_ids,
                asset_language__language=F("asset__language"),
                asset_language__status=StatusChoice.READY,
            )
            .order_by("asset_id", "-created_at", "-id")
            .distinct("asset_id")
        )
