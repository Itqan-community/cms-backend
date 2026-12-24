from __future__ import annotations

from typing import TYPE_CHECKING, Any

from django.contrib.postgres.expressions import ArraySubquery
from django.db.models import Exists, F, Func, IntegerField, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce

from apps.content.models import AssetAccess, AssetAccessRequest, ContentIssueReport
from apps.usage_tracking.models import INSTALL_KINDS, TrafficDaily, TrafficKind, UsageApp
from apps.users.models import APIKey, Developer, User

if TYPE_CHECKING:
    from datetime import datetime


def _count(queryset: QuerySet) -> Coalesce:
    """``SELECT COUNT(*)`` of ``queryset`` as a scalar subquery."""
    counted = queryset.order_by().annotate(total=Func(F("id"), function="COUNT")).values("total")
    return Coalesce(Subquery(counted, output_field=IntegerField()), 0)


def _app_traffic(*kinds: str) -> Exists:
    """Any daily rollup row (counted traffic only) of the outer user's apps with one of ``kinds``."""
    apps = UsageApp.objects.filter(user_id=OuterRef(OuterRef("pk"))).values("id")
    return Exists(TrafficDaily.objects.filter(app_id__in=Subquery(apps), kind__in=kinds))


class DeveloperDashboardRepository:
    def summary(self, user: User, open_report_statuses: tuple[str, ...], now: datetime) -> dict[str, Any]:
        """The dashboard's counts, checklist flags and the user's app ids, in one query."""
        unexpired = Q(expires_at__isnull=True) | Q(expires_at__gt=now)
        access_requests = AssetAccessRequest.objects.filter(developer_user_id=OuterRef("pk"))
        keys = APIKey.objects.filter(user_id=OuterRef("pk"))
        return (
            User.objects.filter(pk=user.pk)
            .annotate(
                assets_with_access=_count(AssetAccess.objects.filter(unexpired, user_id=OuterRef("pk"))),
                pending_requests=_count(access_requests.filter(status=AssetAccessRequest.StatusChoice.PENDING)),
                open_reports=_count(
                    ContentIssueReport.objects.filter(reporter_id=OuterRef("pk"), status__in=open_report_statuses)
                ),
                active_keys=_count(keys.filter(Q(expiry_date__isnull=True) | Q(expiry_date__gt=now), revoked=False)),
                profile_completed=Exists(Developer.objects.filter(user_id=OuterRef("pk"), profile_completed=True)),
                has_api_key=Exists(keys),
                has_access=Exists(access_requests.filter(status=AssetAccessRequest.StatusChoice.APPROVED)),
                made_api_call=_app_traffic(TrafficKind.API_CALL),
                installed_with_cli=_app_traffic(*INSTALL_KINDS),
                app_ids=ArraySubquery(UsageApp.objects.filter(user_id=OuterRef("pk")).order_by("id").values("id")),
            )
            .values(
                "assets_with_access",
                "pending_requests",
                "open_reports",
                "active_keys",
                "profile_completed",
                "has_api_key",
                "has_access",
                "made_api_call",
                "installed_with_cli",
                "app_ids",
            )
            .get()
        )
