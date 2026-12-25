"""Which assets a developer's apps used (through their API key, on the API or with quran-pm), read from the rollups."""

from __future__ import annotations

from datetime import datetime, timedelta

from django.db.models import Min

from apps.usage_tracking.models import TrafficDaily, TrafficHourly, TrafficKind, UsageApp

ROLLUP_HOUR = timedelta(hours=1)
# Requests made with the app's key: API calls (attributed from a server-set header) and quran-pm
# installs. File downloads take their app from a public tag anyone can set, so they don't count.
KEY_KINDS = (TrafficKind.API_CALL, TrafficKind.CLI_INSTALL, TrafficKind.CLI_UPDATE)


class AppAssetUsageRepository:
    def first_use_by_asset(self, app_ids: list[int]) -> dict[int, datetime]:
        """``{asset_id: end of the hour of the apps' first request for it}``, bounded by the ``(app_id, hour)`` index.

        The rollup keeps hours, not request times: a version published inside that first hour
        may already have been there at the first request, so it does not count as newer.
        """
        if not app_ids:
            return {}
        rows = (
            TrafficHourly.objects.filter(app_id__in=app_ids, asset_id__isnull=False, kind__in=KEY_KINDS)
            .values("asset_id")
            .annotate(first_used_at=Min("hour"))
        )
        return {row["asset_id"]: row["first_used_at"] + ROLLUP_HOUR for row in rows}

    def user_emails_of_apps_using(self, asset_id: int, recent_since: datetime) -> list[str]:
        """Emails of the people whose apps ever used the asset.

        Reads the daily rollup (far fewer rows than the hourly one) plus the hours since
        ``recent_since``, which the daily rollup may not hold yet.
        """
        app_ids = set(
            TrafficDaily.objects.filter(asset_id=asset_id, app_id__isnull=False, kind__in=KEY_KINDS).values_list(
                "app_id", flat=True
            )
        ) | set(
            TrafficHourly.objects.filter(
                asset_id=asset_id, app_id__isnull=False, hour__gte=recent_since, kind__in=KEY_KINDS
            ).values_list("app_id", flat=True)
        )
        if not app_ids:
            return []
        return list(
            UsageApp.objects.filter(pk__in=app_ids, user__isnull=False).values_list("user__email", flat=True).distinct()
        )
