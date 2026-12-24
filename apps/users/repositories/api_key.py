from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING

from django.db.models import OuterRef, Subquery

from apps.usage_tracking.models import UsageApp
from apps.usage_tracking.services.usage_apps import last_traffic_annotations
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
        return queryset.annotate(
            _app_id=Subquery(app.values("id")[:1]), app_slug_value=Subquery(app.values("slug")[:1])
        ).annotate(**last_traffic_annotations("_app_id"))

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
