"""Deferred deletion of storage files (B40-245): see ``StorageDeletion``."""

from __future__ import annotations

from collections.abc import Iterable
from datetime import datetime, timedelta

from django.utils import timezone

from apps.content.models import StorageDeletion

# How long a replaced ayah slice stays downloadable.
REPLACED_SLICE_RETENTION = timedelta(days=15)


class StorageDeletionRepository:
    def defer(self, names: Iterable[str], *, keep_for: timedelta = REPLACED_SLICE_RETENTION) -> None:
        """Schedule ``names`` for deletion ``keep_for`` from now. A name already scheduled
        gets the later date: it was replaced again, so its URL is fresh in apps again."""
        names = sorted({name for name in names if name})
        if not names:
            return
        delete_after = timezone.now() + keep_for
        StorageDeletion.objects.bulk_create(
            [StorageDeletion(name=name, delete_after=delete_after) for name in names],
            update_conflicts=True,
            unique_fields=["name"],
            update_fields=["delete_after", "updated_at"],
        )

    def due(self, *, now: datetime, limit: int) -> list[str]:
        return list(
            StorageDeletion.objects.filter(delete_after__lte=now)
            .order_by("delete_after", "id")[:limit]
            .values_list("name", flat=True)
        )

    def forget(self, names: list[str], *, now: datetime) -> None:
        StorageDeletion.objects.filter(name__in=names, delete_after__lte=now).delete()
