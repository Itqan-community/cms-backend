from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from django.db.models import Max, OuterRef, Subquery

from apps.usage_tracking.models import TrafficDaily, TrafficHourly, UsageApp
from apps.users.models import APIKey

if TYPE_CHECKING:
    from django.db.models import QuerySet


class ApiKeyRepository:
    def list_for_user(self, user) -> QuerySet[APIKey]:
        return self._with_app_info(APIKey.objects.filter(user=user))

    @staticmethod
    def _with_app_info(queryset: QuerySet[APIKey]) -> QuerySet[APIKey]:
        """Annotate each key with its app slug and latest rollup rows, so a list needs no per-key query."""
        app = UsageApp.objects.filter(api_key_id=OuterRef("pk"))
        app_id = Subquery(app.values("id")[:1])

        def latest(model, column: str) -> Subquery:
            rows = model.objects.filter(app_id=OuterRef("_app_id")).values("app_id").annotate(m=Max(column))
            return Subquery(rows.values("m")[:1])

        return queryset.annotate(_app_id=app_id, app_slug_value=Subquery(app.values("slug")[:1])).annotate(
            last_hourly=latest(TrafficHourly, "hour"), last_daily=latest(TrafficDaily, "day")
        )

    def get_for_user(self, user, key_id: str) -> APIKey | None:
        return APIKey.objects.filter(id=key_id, user=user).first()

    def name_exists_for_user(self, user, name: str, *, exclude_id: str | None = None) -> bool:
        qs = APIKey.objects.filter(user=user, name=name)
        if exclude_id is not None:
            qs = qs.exclude(id=exclude_id)
        return qs.exists()

    def create_for_user(self, user, name: str, expiry_date: datetime | None = None) -> tuple[APIKey, str]:
        api_key, raw_key = APIKey.objects.create_key(name=name, user=user, expiry_date=expiry_date)
        return api_key, raw_key

    def update(self, api_key: APIKey, fields: dict) -> APIKey:
        for attr, value in fields.items():
            setattr(api_key, attr, value)
        api_key.save(update_fields=list(fields.keys()))
        return api_key

    def delete(self, api_key: APIKey) -> None:
        api_key.delete()
