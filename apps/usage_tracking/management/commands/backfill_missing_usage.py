"""Recover the requests the Logpush import dropped until 2026-12-28 (one-time backfill)."""

from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta

from django.core.management.base import BaseCommand, CommandError

from apps.usage_tracking.services.missing_usage_backfill import (
    BackfillError,
    DayResult,
    backfill_day,
    check_range,
    rebuild_uniques,
)


def _days(since: date, until: date) -> Iterator[date]:
    for offset in range((until - since).days + 1):
        yield since + timedelta(days=offset)


class Command(BaseCommand):
    help = (
        "Re-read the Logpush files imported for --since..--until and add the requests the import used to drop: "
        "publisher-site calls, API calls without a final slash and the newer audio file names. A dry run unless "
        "--apply is given. One day at a time, each complete or untouched, so it is safe to stop and to run again. "
        "--apply also rebuilds the monthly unique listeners and end users of the range's months at the end: if a "
        "run is killed, run the same dates again to finish them."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--since", type=date.fromisoformat, required=True, help="First UTC day (YYYY-MM-DD).")
        parser.add_argument(
            "--until", type=date.fromisoformat, required=True, help="Last UTC day (YYYY-MM-DD), before today."
        )
        parser.add_argument("--apply", action="store_true", help="Write the changes (default: only report them).")
        parser.add_argument("--workers", type=int, default=4, help="Files read at the same time (default 4).")

    def handle(self, *args, **options) -> None:
        since, until, apply = options["since"], options["until"], options["apply"]
        try:
            check_range(since, until, datetime.now(UTC).date())
        except BackfillError as exc:
            raise CommandError(str(exc)) from exc

        results: dict[date, DayResult] = {}
        problems: list[str] = []
        cause: Exception | None = None
        for day in _days(since, until):
            try:
                results[day] = backfill_day(day, apply=apply, workers=options["workers"])
            except Exception as exc:  # noqa: BLE001 - whatever stopped it, the days before still need their uniques
                problems.append(f"Stopped at {day}; to go on, start again from that day. {self._describe(exc)}")
                cause = exc
                break
            self._print(self._day_line(day, results[day], apply=apply))

        if apply and results:
            try:
                self._rebuild_uniques(since, until, list(results.values()))
            except Exception as exc:  # noqa: BLE001 - reported below, with the days that also need attention
                problems.append(
                    f"The monthly uniques were not rebuilt, run the same dates again: {self._describe(exc)}"
                )
                cause = cause or exc
        if skipped := [str(day) for day, result in results.items() if result.missing_files]:
            problems.append(f"Skipped, with files that could not be read: {', '.join(skipped)}")
        if problems:
            raise CommandError("\n".join(problems)) from cause

    def _rebuild_uniques(self, since: date, until: date, results: list[DayResult]) -> None:
        # Every month of the range, also when nothing was inserted: an earlier run may have been killed
        # after its last day and before this step.
        months = {day.replace(day=1) for day in _days(since, until)}.union(*(result.months for result in results))
        rebuild_uniques(months)
        self._print(f"Rebuilt the monthly unique listeners and end users of {self._month_list(months)}.")
        if downloads := set().union(*(result.download_months for result in results)):
            self._print(
                f"Gallery downloads were recovered; the monthly unique downloaders were not rebuilt for "
                f"{self._month_list(downloads)}."
            )

    @staticmethod
    def _day_line(day: date, result: DayResult, *, apply: bool) -> str:
        files = f"{day}: {result.files} file(s), {result.missing_files} unreadable"
        if result.errored_files:
            files += f", {result.errored_files} not read (the import could not read them either)"
        if result.missing_files:
            return f"{files}; day skipped"
        kinds = ", ".join(f"{kind} {count}" for kind, count in result.new_by_kind.items())
        added = f"{result.inserted} inserted" if apply else f"{sum(result.new_by_kind.values())} would be inserted"
        line = f"{files}; {result.found} found, {result.stored} already stored, {added}"
        if kinds:
            line += f" ({kinds})"
        if apply:
            line += f"; requests {result.requests_before} -> {result.requests_after}"
            if result.play_changes:
                line += f"; plays {', '.join(f'{d} {change:+d}' for d, change in result.play_changes.items())}"
        return line

    @staticmethod
    def _month_list(months: set[date]) -> str:
        return ", ".join(f"{month:%Y-%m}" for month in sorted(months))

    @staticmethod
    def _describe(exc: Exception) -> str:
        # Only our own errors are known to hold no row values.
        return str(exc) if isinstance(exc, BackfillError) else f"{type(exc).__name__} (run with --traceback to see it)"

    def _print(self, line: str) -> None:
        self.stdout.write(line)
        self.stdout.flush()
