from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Exists, F, OuterRef, Q

from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetLanguage,
    AssetVersion,
    CategoryChoice,
    served_newest_wins_version_q,
)

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

    from apps.users.models import User


class DeveloperAccessRepository:
    def list_for_user(self, user: User, status: str | None = None) -> QuerySet[AssetAccessRequest]:
        """The user's own access requests, newest first, with the asset, its publisher and the grant joined."""
        qs = (
            AssetAccessRequest.objects.filter(developer_user=user)
            .select_related("asset", "asset__publisher", "access_grant")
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
        """The user's active grants whose asset has a version first published after the grant and since ``since``.

        A cheap pre-filter: the caller still checks the version the asset actually serves.
        """
        newer_version = AssetVersion.objects.filter(
            asset_id=OuterRef("asset_id"), first_published_at__gte=since, first_published_at__gt=OuterRef("granted_at")
        )
        return (
            AssetAccess.objects.filter(user=user)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=now))
            .filter(Exists(newer_version))
            .select_related("asset")
        )

    def asset_categories_and_languages(self, asset_ids: list[int]) -> dict[int, tuple[str, str]]:
        """``{asset_id: (category, default language)}``."""
        return {
            asset_id: (category, language)
            for asset_id, category, language in Asset.objects.filter(id__in=asset_ids).values_list(
                "id", "category", "language"
            )
        }

    def published_renditions(self, asset_ids: list[int]) -> QuerySet[AssetLanguage]:
        """Language renditions of the assets that have an explicitly published version."""
        return AssetLanguage.objects.filter(asset_id__in=asset_ids, published_version__isnull=False).select_related(
            "published_version"
        )

    def newest_served_versions(self, asset_ids: list[int], recitation_ids: list[int]) -> QuerySet[AssetVersion]:
        """Newest served version per asset (default language) for the newest-wins categories.

        ``asset_ids`` are the non-recitation assets, ``recitation_ids`` the recitations, which
        only serve their JSON export rows.
        """
        q = Q(pk__in=[])
        if asset_ids:
            q |= served_newest_wins_version_q(CategoryChoice.TEXT) & Q(asset_id__in=asset_ids)
        if recitation_ids:
            q |= served_newest_wins_version_q(CategoryChoice.RECITATION) & Q(asset_id__in=recitation_ids)
        return (
            AssetVersion.objects.filter(q, asset_language__language=F("asset__language"))
            .order_by("asset_id", "-created_at", "-id")
            .distinct("asset_id")
        )
