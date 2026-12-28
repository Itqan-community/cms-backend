"""Failed requests of a developer's apps, read from the raw events."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.db.models import Count, Max

from apps.usage_tracking.models import TrafficEvent, TrafficStatusClass
from apps.usage_tracking.repositories.app_asset_usage import KEY_KINDS

if TYPE_CHECKING:
    from datetime import datetime

FAILED_STATUSES = (TrafficStatusClass.CLIENT_ERROR, TrafficStatusClass.SERVER_ERROR)


class FailedRequestsRepository:
    def by_endpoint(self, app_ids: list[int], since: datetime) -> list[dict[str, Any]]:
        """``{endpoint, status_class, count, last_seen_at}`` per endpoint and status class, most failures first.

        Bounded by the ``(app_id, occurred_at)`` index; bots are left out, and so are file
        requests, which name their app by a public tag rather than its key.
        """
        if not app_ids:
            return []
        return list(
            TrafficEvent.objects.filter(
                app_id__in=app_ids,
                occurred_at__gte=since,
                status_class__in=FAILED_STATUSES,
                is_bot=False,
                kind__in=KEY_KINDS,
            )
            .values("endpoint", "status_class")
            .annotate(count=Count("id"), last_seen_at=Max("occurred_at"))
            .order_by("-count", "-last_seen_at", "endpoint")
        )
