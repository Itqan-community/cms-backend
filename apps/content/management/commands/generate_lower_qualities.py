"""
Backfill generated (lower-bitrate) qualities for recitation tracks uploaded before the feature,
or before a recitation turned it on.

    python manage.py generate_lower_qualities                    # recitations with the default on, tracks never processed
    python manage.py generate_lower_qualities --asset 166        # one recitation (whether or not its default is on)
    python manage.py generate_lower_qualities --track 526 --bitrates 64,32
    python manage.py generate_lower_qualities --asset 166 --all  # also tracks already done, skipped, failed or interrupted
    python manage.py generate_lower_qualities --asset 166 --pending  # also tracks left pending with no job
    python manage.py generate_lower_qualities --dry-run

Jobs go to the "transcode" queue, consumed one at a time by the celery-transcode-worker, so
the command returns at once and uploads are never held up. Bitrates at or above a track's own
are skipped; existing copies are replaced.

A track stays "pending" without a job if this command stops between marking tracks and
queuing their jobs (or the broker loses them). Nothing can tell such a track from one still
waiting in the queue, so --pending re-queues them only when asked: run it when the
transcode queue is empty, or a waiting job runs twice (harmless, but wasted work).
"""

from __future__ import annotations

from typing import Any

from django.core.management.base import BaseCommand, CommandError, CommandParser
from django.db import transaction
from django.db.models import Q

from apps.content.models import RecitationSurahTrack
from apps.content.repositories.generation_state import generation_in_progress_q
from apps.content.repositories.recitation_generated_track import RecitationGeneratedTrackRepository
from apps.content.services.admin.recitation_quality_generation_service import (
    DEFAULT_GENERATED_BITRATES_KBPS,
    dispatch_generation,
    validate_bitrates,
)
from apps.core.ninja_utils.errors import ItqanError


class Command(BaseCommand):
    help = "Queue lower-bitrate copies (generated qualities) for existing recitation tracks."

    def add_arguments(self, parser: CommandParser) -> None:
        parser.add_argument("--asset", action="append", type=int, dest="asset_ids", help="Recitation asset id.")
        parser.add_argument("--track", action="append", type=int, dest="track_ids", help="Track id.")
        parser.add_argument("--bitrates", help="Comma-separated kbps, e.g. 128,64. Default: each recitation's own.")
        parser.add_argument(
            "--all", action="store_true", help="Include tracks already done, skipped, failed or interrupted."
        )
        parser.add_argument(
            "--pending",
            action="store_true",
            help="Also re-queue tracks left pending with no job. Use only when the transcode queue is empty.",
        )
        parser.add_argument("--dry-run", action="store_true", help="Only print how many tracks would be queued.")

    def handle(self, *args: Any, **options: Any) -> None:
        bitrates: list[int] | None = None
        if options["bitrates"]:
            try:
                bitrates = validate_bitrates([int(b) for b in options["bitrates"].split(",") if b.strip()])
            except (ValueError, ItqanError) as exc:
                raise CommandError(f"Invalid --bitrates: {options['bitrates']}") from exc

        # Draft tracks (B40): the copies are drafts, published with their source quality's version.
        qs = RecitationSurahTrack.objects.filter(
            is_published=False, generated_from__isnull=True, quality__generated_from__isnull=True
        ).exclude(audio_file="")
        if options["track_ids"]:
            qs = qs.filter(id__in=options["track_ids"])
        elif options["asset_ids"]:
            qs = qs.filter(asset_id__in=options["asset_ids"])
        else:
            qs = qs.filter(asset__generate_lower_qualities=True)
        in_progress = generation_in_progress_q()
        if options["pending"]:
            in_progress &= ~Q(generation_status=RecitationSurahTrack.GenerationStatus.PENDING)
        qs = qs.exclude(in_progress)
        if not options["all"]:
            statuses = [RecitationSurahTrack.GenerationStatus.NONE]
            if options["pending"]:
                statuses.append(RecitationSurahTrack.GenerationStatus.PENDING)
            qs = qs.filter(generation_status__in=statuses)

        if options["dry_run"]:
            self.stdout.write(f"Would queue {qs.count()} track(s).")
            return

        repo = RecitationGeneratedTrackRepository()
        by_bitrates: dict[tuple[int, ...], list[int]] = {}
        with transaction.atomic():
            # Claim the tracks under a row lock: one the portal queued meanwhile no longer matches
            # (Postgres rechecks the filter on the locked row) and keeps the portal's bitrates.
            rows = list(
                qs.select_for_update(of=("self",)).order_by("id").values_list("id", "asset__generated_bitrates_kbps")
            )
            for track_id, asset_bitrates in rows:
                chosen = bitrates or validate_bitrates(asset_bitrates or list(DEFAULT_GENERATED_BITRATES_KBPS))
                by_bitrates.setdefault(tuple(chosen), []).append(track_id)
            for chosen, ids in by_bitrates.items():
                repo.request_generation(ids, list(chosen))
        for ids in by_bitrates.values():
            for track_id in ids:
                dispatch_generation(track_id)

        self.stdout.write(self.style.SUCCESS(f"Queued lower qualities for {len(rows)} track(s)."))
