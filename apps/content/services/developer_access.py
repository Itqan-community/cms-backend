from __future__ import annotations

from typing import TYPE_CHECKING

from apps.content.models import PUBLISHED_VERSION_CATEGORIES, AssetAccessRequest, AssetVersion, CategoryChoice
from apps.content.repositories.developer_access import DeveloperAccessRepository

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.users.models import User


class DeveloperAccessService:
    def __init__(self, repo: DeveloperAccessRepository | None = None) -> None:
        self.repo = repo or DeveloperAccessRepository()

    def list(self, user: User, status: str | None = None) -> QuerySet[AssetAccessRequest]:
        return self.repo.list_for_user(user, status)

    def latest_versions(self, asset_ids: list[int]) -> dict[int, AssetVersion]:
        """The version consumers are served per asset, in a fixed number of queries.

        Mirrors ``Asset.get_published_version``: published-version categories use the
        default language's ``AssetLanguage.published_version``; the others the newest
        served version of the default language. Assets with nothing served are absent.
        """
        ids = list(dict.fromkeys(asset_ids))
        if not ids:
            return {}
        info = self.repo.asset_categories_and_languages(ids)
        result: dict[int, AssetVersion] = {}

        published_ids = [i for i, (category, _lang) in info.items() if category in PUBLISHED_VERSION_CATEGORIES]
        if published_ids:
            for rendition in self.repo.published_renditions(published_ids):
                if rendition.language == info[rendition.asset_id][1]:
                    result[rendition.asset_id] = rendition.published_version

        recitation_ids = [i for i, (category, _lang) in info.items() if category == CategoryChoice.RECITATION]
        other_ids = [i for i in info if i not in published_ids and i not in recitation_ids]
        if other_ids or recitation_ids:
            for version in self.repo.newest_served_versions(other_ids, recitation_ids):
                result[version.asset_id] = version
        return result

    def attach_latest_versions(self, rows: list[AssetAccessRequest]) -> list[AssetAccessRequest]:
        """Set ``latest_version`` on each row (one batch for the whole page)."""
        versions = self.latest_versions([row.asset_id for row in rows])
        for row in rows:
            row.latest_version = versions.get(row.asset_id)  # type: ignore[attr-defined]
        return rows
