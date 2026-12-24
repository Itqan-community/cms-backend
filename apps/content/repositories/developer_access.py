from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import F, Q

from apps.content.models import (
    Asset,
    AssetAccessRequest,
    AssetLanguage,
    AssetVersion,
    CategoryChoice,
    served_newest_wins_version_q,
)

if TYPE_CHECKING:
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
