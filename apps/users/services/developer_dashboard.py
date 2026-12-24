"""The signed-in developer's home page: everything above the fold in a fixed number of queries."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

from django.core.cache import cache
from django.utils import timezone

from apps.content.services.developer_access import DeveloperAccessService
from apps.content.services.developer_issue_reports import OPEN_STATUSES, DeveloperIssueReportService
from apps.usage_tracking.repositories.app_asset_usage import AppAssetUsageRepository
from apps.usage_tracking.repositories.failed_requests import FailedRequestsRepository
from apps.users.repositories.developer_dashboard import DeveloperDashboardRepository
from apps.users.services.api_key import ApiKeyService

if TYPE_CHECKING:
    from apps.content.models import Asset, AssetAccessRequest, ContentIssueReport
    from apps.content.services.developer_access import ServedVersion
    from apps.users.models import APIKey, User

ATTENTION_LIMIT = 10
RECENT_LIMIT = 5
REJECTION_WINDOW = timedelta(days=30)
NEW_VERSION_WINDOW = timedelta(days=30)
KEY_EXPIRY_WARNING = timedelta(days=14)
FAILED_REQUESTS_WINDOW = timedelta(days=7)
TOP_FAILED_ENDPOINTS = 5
FAILED_REQUESTS_CACHE_KEY = "developer-dashboard:failed-requests:{user_id}"
FAILED_REQUESTS_CACHE_TTL = 5 * 60  # seconds

COUNT_FIELDS = ("assets_with_access", "pending_requests", "open_reports", "active_keys")
CHECKLIST_FIELDS = ("profile_completed", "has_api_key", "has_access", "made_api_call", "installed_with_cli")


@dataclass
class AttentionItem:
    type: str
    created_at: datetime
    asset: Asset | None = None
    report_id: int | None = None
    key: APIKey | None = None
    rejection_reason: str | None = None
    version_name: str | None = None
    expires_at: datetime | None = None


@dataclass
class DeveloperDashboard:
    counts: dict[str, int]
    checklist: dict[str, bool]
    attention: list[AttentionItem]
    recent_access: list[AssetAccessRequest]
    recent_reports: list[ContentIssueReport]
    keys: list[APIKey]
    failed_requests: dict[str, Any] = field(default_factory=dict)


class DeveloperDashboardService:
    def __init__(
        self,
        repo: DeveloperDashboardRepository | None = None,
        access: DeveloperAccessService | None = None,
        reports: DeveloperIssueReportService | None = None,
        keys: ApiKeyService | None = None,
        failed_requests: FailedRequestsRepository | None = None,
        asset_usage: AppAssetUsageRepository | None = None,
    ) -> None:
        self.repo = repo or DeveloperDashboardRepository()
        self.access = access or DeveloperAccessService()
        self.reports = reports or DeveloperIssueReportService()
        self.keys = keys or ApiKeyService()
        self.failed_requests = failed_requests or FailedRequestsRepository()
        self.asset_usage = asset_usage or AppAssetUsageRepository()

    def get(self, user: User) -> DeveloperDashboard:
        now = timezone.now()
        summary = self.repo.summary(user, OPEN_STATUSES, now)
        keys = self.keys.list(user)

        recent_access = list(self.access.list(user)[:RECENT_LIMIT])
        followed = self._followed_assets(user, summary["app_ids"] or [], now)
        # One served-version lookup for both the recent rows and the followed assets.
        versions = self.access.latest_versions([row.asset_id for row in recent_access] + list(followed))
        for row in recent_access:
            row.latest_version = versions.get(row.asset_id)  # type: ignore[attr-defined]

        attention = [
            *self._rejections(user, now),
            *self._report_replies(user),
            *self._key_items(keys, now),
            *self._asset_updates(followed, versions, now),
        ]
        attention.sort(key=lambda item: item.created_at, reverse=True)

        return DeveloperDashboard(
            counts={name: summary[name] for name in COUNT_FIELDS},
            checklist={name: summary[name] for name in CHECKLIST_FIELDS},
            attention=attention[:ATTENTION_LIMIT],
            recent_access=recent_access,
            recent_reports=list(self.reports.list(user)[:RECENT_LIMIT]),
            keys=keys,
            failed_requests=self._failed_requests(user, summary["app_ids"] or [], now),
        )

    def _rejections(self, user: User, now: datetime) -> list[AttentionItem]:
        return [
            AttentionItem(
                type="access_rejected",
                created_at=request.rejected_at,
                asset=request.asset,
                rejection_reason=request.rejection_reason or None,
            )
            for request in self.access.repo.latest_rejections(user, now - REJECTION_WINDOW, ATTENTION_LIMIT)
        ]

    def _report_replies(self, user: User) -> list[AttentionItem]:
        return [
            AttentionItem(
                type="report_reply", created_at=report.last_activity_at, asset=report.asset, report_id=report.id
            )
            for report in self.reports.repo.awaiting_reply_for_user(user, OPEN_STATUSES, ATTENTION_LIMIT)
        ]

    @staticmethod
    def _key_items(keys: list[APIKey], now: datetime) -> list[AttentionItem]:
        items = []
        for key in keys:
            if key.revoked or key.expiry_date is None:
                continue
            if key.expiry_date <= now:
                items.append(AttentionItem("key_expired", key.expiry_date, key=key, expires_at=key.expiry_date))
            elif key.expiry_date <= now + KEY_EXPIRY_WARNING:
                # Dated when it entered the warning window (or when it was created, if later).
                since = max(key.expiry_date - KEY_EXPIRY_WARNING, key.created)
                items.append(AttentionItem("key_expiring", since, key=key, expires_at=key.expiry_date))
        return items

    def _followed_assets(self, user: User, app_ids: list[int], now: datetime) -> dict[int, tuple[Asset, datetime]]:
        """``{asset_id: (asset, since)}`` of the assets whose new versions the developer hears about.

        Held assets count from the grant (pre-filtered to those with a version since). Open
        assets need no grant: they count from the first request one of the developer's apps
        made for them through its key, on the API or with quran-pm. When both apply, the
        earlier date wins.
        """
        followed = {
            grant.asset_id: (grant.asset, grant.granted_at)
            for grant in self.access.repo.grants_with_versions_since(user, now - NEW_VERSION_WINDOW, now)
        }
        first_use = self.asset_usage.first_use_by_asset(app_ids)
        if first_use:
            for asset in self.access.repo.open_assets(list(first_use)):
                since = first_use[asset.pk]
                if asset.pk in followed:
                    since = min(since, followed[asset.pk][1])
                followed[asset.pk] = (asset, since)
        return followed

    @staticmethod
    def _asset_updates(
        followed: dict[int, tuple[Asset, datetime]], versions: dict[int, ServedVersion], now: datetime
    ) -> list[AttentionItem]:
        items = []
        for asset_id, (asset, since) in followed.items():
            version = versions.get(asset_id)
            if version is None:
                continue
            published_at = version.published_at
            if published_at <= since or published_at < now - NEW_VERSION_WINDOW:
                continue
            items.append(AttentionItem("asset_updated", published_at, asset=asset, version_name=version.name))
        return items

    def _failed_requests(self, user: User, app_ids: list[int], now: datetime) -> dict[str, Any]:
        # No apps, no events to read: skip the query.
        if not app_ids:
            return {"total": 0, "top": []}
        # Reading a week of raw events is the dashboard's heaviest query: computed at most
        # once per user every few minutes.
        key = FAILED_REQUESTS_CACHE_KEY.format(user_id=user.pk)
        block = cache.get(key)
        if block is None:
            rows = self.failed_requests.by_endpoint(app_ids, now - FAILED_REQUESTS_WINDOW)
            block = {"total": sum(row["count"] for row in rows), "top": rows[:TOP_FAILED_ENDPOINTS]}
            cache.set(key, block, FAILED_REQUESTS_CACHE_TTL)
        return block
