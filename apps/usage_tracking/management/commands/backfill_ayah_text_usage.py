"""Split ayah text calls imported before per-asset counting into one event per asset (QUESTIONS.md 119)."""

from datetime import date

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.usage_tracking.services.ayah_text_backfill import backfill_ayah_text


class Command(BaseCommand):
    help = (
        "Re-read the Logpush files imported for --since..--until and count each ayah text call once per asset "
        "it returned, then rebuild the affected rollups. A dry run unless --apply is given; safe to run twice."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--since", type=date.fromisoformat, required=True, help="First UTC day (YYYY-MM-DD).")
        parser.add_argument(
            "--until", type=date.fromisoformat, default=None, help="Last UTC day (YYYY-MM-DD); default today."
        )
        parser.add_argument("--apply", action="store_true", help="Write the changes (default: only report them).")

    def handle(self, *args, **options) -> None:
        until = options["until"] or timezone.now().date()
        result = backfill_ayah_text(options["since"], until, apply=options["apply"])
        if result is None:
            raise CommandError("The Logpush import, Django fold-in or maintenance is running; try again later.")
        verb = "Rebuilt" if options["apply"] else "Would rebuild"
        self.stdout.write(
            f"{verb} {result.calls} ayah text call(s) as {result.events} event(s) from {result.files} file(s); "
            f"{result.missing_files} file(s) could not be read."
        )
