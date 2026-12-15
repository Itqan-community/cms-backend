"""
Withdraw the recitation JSON exports of qualities apps don't get (hidden, or never published).

Hiding, unpublishing or deleting a quality withdraws its export from then on. Run this once
after deploying to withdraw the exports written before that:

    python manage.py withdraw_unserved_recitation_exports

Each file is deleted from storage by a Celery task and its URL purged from the edge cache.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand

from apps.content.services.admin.asset_recitation_json_file_sync_service import withdraw_unserved_recitation_exports


class Command(BaseCommand):
    help = "Withdraw the recitation JSON exports of hidden or unpublished qualities."

    def handle(self, *args: Any, **options: Any) -> None:
        count = withdraw_unserved_recitation_exports()
        self.stdout.write(self.style.SUCCESS(f"Withdrew {count} recitation export(s)."))
