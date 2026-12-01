"""
Backfill the waveform peaks the portal's timestamp editor draws.

New uploads get their peaks from compute_track_waveform_peaks_task automatically. Run this
once after deploying to cover the tracks uploaded before that:

    python manage.py compute_waveform_peaks            # queue every track without peaks
    python manage.py compute_waveform_peaks --all      # recompute every track
    python manage.py compute_waveform_peaks --track 12 --track 13

Tasks are queued on Celery, so the command returns at once; the worker does the decoding.
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandParser

from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.tasks import compute_track_waveform_peaks_task


class Command(BaseCommand):
    help = "Queue waveform-peak computation for recitation tracks (default: tracks that have none yet)."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--all", action="store_true", help="Recompute tracks that already have peaks too.")
        parser.add_argument(
            "--track",
            action="append",
            type=int,
            dest="track_ids",
            help="Only this track id (repeatable). Queued whether or not it has peaks.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        track_ids = options["track_ids"] or RecitationTrackRepository().get_track_ids_for_waveform_peaks(
            only_missing=not options["all"]
        )

        for track_id in track_ids:
            compute_track_waveform_peaks_task.delay(track_id)

        self.stdout.write(self.style.SUCCESS(f"Queued waveform peaks for {len(track_ids)} track(s)."))
