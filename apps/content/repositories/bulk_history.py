from __future__ import annotations

from typing import TYPE_CHECKING

from django.utils import timezone

if TYPE_CHECKING:
    from collections.abc import Sequence

    from django.db.models import Model


def bulk_create_deletion_history(model: type[Model], instances: Sequence[Model]) -> None:
    """
    Write the ``-`` (deleted) history rows for ``instances`` in one bulk insert.

    For callers that raw-delete rows to skip the per-row ``post_delete`` signals:
    django-simple-history would otherwise write one audit insert per row.
    """
    if not instances:
        return
    history_model = model.history.model  # type: ignore[attr-defined]
    now = timezone.now()
    history_model.objects.bulk_create(
        [
            history_model(
                history_date=now,
                history_user=history_model.get_default_history_user(instance),
                history_change_reason="",
                history_type="-",
                **{field.attname: getattr(instance, field.attname) for field in history_model.tracked_fields},
            )
            for instance in instances
        ],
        batch_size=2000,
    )
