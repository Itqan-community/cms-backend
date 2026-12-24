from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from apps.content.models import PUBLISHED_VERSION_CATEGORIES, AssetAccessRequest, AssetVersion, CategoryChoice
from apps.content.repositories.developer_access import DeveloperAccessRepository

if TYPE_CHECKING:
    from datetime import datetime

    from django.db.models import QuerySet

    from apps.users.models import User


@dataclass(frozen=True)
class ServedVersion:
    """The version an asset serves, and when it was published (its creation, if never explicitly published)."""

    asset_id: int
    version_id: int
    name: str
    published_at: datetime

    @classmethod
    def of(cls, version: AssetVersion) -> ServedVersion:
        return cls(
            asset_id=version.asset_id,
            version_id=version.pk,
            name=version.name,
            published_at=version.first_published_at or version.created_at,
        )


class DeveloperAccessService:
    def __init__(self, repo: DeveloperAccessRepository | None = None) -> None:
        self.repo = repo or DeveloperAccessRepository()

    def list(self, user: User, status: str | None = None) -> QuerySet[AssetAccessRequest]:
        return self.repo.list_for_user(user, status)

    def latest_versions(self, asset_ids: list[int]) -> dict[int, ServedVersion]:
        """The version consumers are served per asset and when it was published, in a fixed number of queries.

        Published-version categories use the available default language's
        ``AssetLanguage.published_version``; recitations the published version of their
        visible quality published last (their downloads are per-quality JSON exports,
        never published themselves); the other categories the newest served version of
        the available default language, dated by its creation when it was never
        explicitly published. Assets consumers can't see (not READY) or with nothing
        served are absent.
        """
        ids = list(dict.fromkeys(asset_ids))
        if not ids:
            return {}
        info = self.repo.asset_categories_and_languages(ids)
        result: dict[int, ServedVersion] = {}

        published_ids = [i for i, (category, _lang) in info.items() if category in PUBLISHED_VERSION_CATEGORIES]
        if published_ids:
            for rendition in self.repo.published_renditions(published_ids):
                if rendition.language == info[rendition.asset_id][1]:
                    result[rendition.asset_id] = ServedVersion.of(rendition.published_version)

        recitation_ids = [i for i, (category, _lang) in info.items() if category == CategoryChoice.RECITATION]
        if recitation_ids:
            for quality in self.repo.newest_published_qualities(recitation_ids):
                result[quality.asset_id] = ServedVersion.of(quality.published_version)

        other_ids = [i for i in info if i not in published_ids and i not in recitation_ids]
        if other_ids:
            for version in self.repo.newest_served_versions(other_ids):
                result[version.asset_id] = ServedVersion.of(version)
        return result

    def attach_latest_versions(
        self, rows: list[AssetAccessRequest], versions: dict[int, ServedVersion] | None = None
    ) -> list[AssetAccessRequest]:
        """Set ``latest_version`` and ``install_name`` on each row (one batch for the whole page).

        ``versions`` reuses served versions the caller already looked up.
        """
        from apps.package_manager.services.package_registry import PackageRegistryService

        if versions is None:
            versions = self.latest_versions([row.asset_id for row in rows])
        names = PackageRegistryService().install_names(row.asset for row in rows)
        for row in rows:
            row.latest_version = versions.get(row.asset_id)  # type: ignore[attr-defined]
            row.install_name = names.get(row.asset_id)  # type: ignore[attr-defined]
        return rows
