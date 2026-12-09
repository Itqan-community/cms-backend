"""
Copy the audio of recitation versions to their own content-addressed files.

Publishing a version queues this for that version automatically. Run it once after deploying
B40, for the 1.0 versions the migration created (they point at the live files until then):

    python manage.py freeze_recitation_versions           # queue one task for every unfrozen file
    python manage.py freeze_recitation_versions --now     # run here, not on the worker
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from apps.content.repositories.recitation_version import RecitationVersionRepository
from apps.content.services.recitation_version import freeze_audio_names
from apps.content.tasks import freeze_recitation_version_audio_task


class Command(BaseCommand):
    help = "Freeze (copy by sha256) the audio of recitation versions that still point at live files."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--now", action="store_true", help="Run in this process instead of queueing a task.")

    def handle(self, *args: Any, **options: Any) -> None:
        names = RecitationVersionRepository().unfrozen_audio_names()
        if options["now"]:
            frozen = freeze_audio_names(names)
            self.stdout.write(self.style.SUCCESS(f"Froze {frozen} version track(s) from {len(names)} file(s)."))
            return
        freeze_recitation_version_audio_task.delay()
        self.stdout.write(self.style.SUCCESS(f"Queued freezing of {len(names)} file(s)."))
