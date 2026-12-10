"""
Backfill the waveform peaks the portal's timestamp editor draws.

New uploads get their peaks from compute_track_waveform_peaks_task automatically. Run this
once after deploying to cover the tracks uploaded before that:

    python manage.py compute_waveform_peaks            # queue every track without peaks
    python manage.py compute_waveform_peaks --all      # recompute every track
    python manage.py compute_waveform_peaks --track 12 --track 13
    python manage.py compute_waveform_peaks --audio-fields   # only fill sha256/bitrate/... where missing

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

        parser.add_argument(
            "--audio-fields",
            action="store_true",
            help="Only fill the audio fields (sha256, bitrate, sample rate, channels) of tracks missing them; "
            "no waveform is decoded.",
        )

    def handle(self, *args: Any, **options: Any) -> None:
        repo = RecitationTrackRepository()
        if options["audio_fields"]:
            track_ids = options["track_ids"] or repo.get_track_ids_missing_audio_fields()
            for track_id in track_ids:
                compute_track_waveform_peaks_task.delay(track_id, audio_fields_only=True)
            self.stdout.write(self.style.SUCCESS(f"Queued audio fields for {len(track_ids)} track(s)."))
            return

        track_ids = options["track_ids"] or repo.get_track_ids_for_waveform_peaks(only_missing=not options["all"])

        for track_id in track_ids:
            compute_track_waveform_peaks_task.delay(track_id)

        self.stdout.write(self.style.SUCCESS(f"Queued waveform peaks for {len(track_ids)} track(s)."))
