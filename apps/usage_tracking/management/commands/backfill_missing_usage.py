"""Recover the requests the Logpush import dropped until its new rules were deployed (one-time backfill)."""

from collections.abc import Iterable, Iterator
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


def _month(day: date) -> date:
    return day.replace(day=1)


def _month_list(months: Iterable[date]) -> str:
    return ", ".join(f"{month:%Y-%m}" for month in sorted(months))


class _UniquesError(Exception):
    """The monthly uniques could not be rebuilt; its cause says why."""


class Command(BaseCommand):
    help = (
        "Re-read the Logpush files imported for --since..--until and add the requests the import dropped "
        "until its new rules were deployed: publisher-site calls, API calls without a final slash and the newer "
        "audio file names. The last run must have --until on the deploy day (UTC), so it runs on the next UTC day "
        "or later. A dry run unless --apply is given. One day at a time, each complete or untouched; the monthly "
        "unique listeners and end users of a month are rebuilt once the first day of the next one is finished, and "
        "at the end. If a run stops or is killed, start again from the last finished day. Skipped days are named "
        "at the end: run those dates again. Keep the output: a killed run never prints that list, so search it for "
        "'day skipped'."
    )

    def add_arguments(self, parser) -> None:
        parser.add_argument("--since", type=date.fromisoformat, required=True, help="First UTC day (YYYY-MM-DD).")
        parser.add_argument(
            "--until", type=date.fromisoformat, required=True, help="Last UTC day (YYYY-MM-DD), before today."
        )
        parser.add_argument("--apply", action="store_true", help="Write the changes (default: only report them).")
        parser.add_argument("--workers", type=int, default=4, help="Files read at the same time (default 4).")

    def handle(self, *args, **options) -> None:
        since, until, apply, workers = (options[name] for name in ("since", "until", "apply", "workers"))
        if workers < 1:
            raise CommandError("--workers must be at least 1.")
        try:
            check_range(since, until, datetime.now(UTC).date())
        except BackfillError as exc:
            raise CommandError(str(exc)) from exc

        last_finished: date | None = None
        skipped: list[date] = []
        errored: dict[date, int] = {}
        download_months: set[date] = set()
        # Months whose uniques this run still has to rebuild. Each day answers for its own month and that of
        # the day before (a killed run may have left it), so its last finished day is enough to resume from.
        due: set[date] = set()
        problems: list[str] = []
        stop: Exception | None = None
        uniques_error: _UniquesError | None = None
        try:
            for day in _days(since, until):
                result = backfill_day(day, apply=apply, workers=workers)
                self._print(self._day_line(day, result, apply=apply))
                if result.missing_files:
                    skipped.append(day)
                else:
                    last_finished = day
                if result.errored_files:
                    errored[day] = result.errored_files
                if apply:
                    download_months |= result.download_months
                    due |= {_month(day), _month(day - timedelta(days=1)), *result.months}
                    # Before the next day is written, and after a skipped day too: resuming relies on it.
                    self._rebuild_uniques(due, before=_month(day))
        except _UniquesError as exc:
            stop = uniques_error = exc
        except Exception as exc:  # noqa: BLE001 - whatever stopped it, the finished days still need their uniques
            stop = exc
            problems.append(f"Stopped at {day}: {self._describe(exc)}")
        if uniques_error is None:
            try:
                self._rebuild_uniques(due)
            except _UniquesError as exc:
                stop, uniques_error = stop or exc, exc
        if uniques_error:
            problems.append(f"Stopped: the monthly uniques were not rebuilt. {self._describe(uniques_error.__cause__)}")
        if stop:
            problems.append(
                f"To go on, start again from the last finished day: --since {last_finished}."
                if last_finished
                else "No day was finished: start again with the same dates."
            )

        if download_months:
            self._print(
                "Gallery downloads were recovered; the monthly unique downloaders were not rebuilt for "
                f"{_month_list(download_months)}."
            )
        if errored:
            days = ", ".join(f"{day} ({count})" for day, count in errored.items())
            self._print(f"Files the import itself could not read, left out: {days}.")
        if skipped:
            days = ", ".join(map(str, skipped))
            problems.append(f"Skipped, because files could not be read: {days}. Run those dates again.")
        if problems:
            raise CommandError("\n".join(problems)) from stop

    def _rebuild_uniques(self, due: set[date], before: date | None = None) -> None:
        """Rebuild the due months (those before `before`, if given) and take them off `due`."""
        months = {month for month in due if before is None or month < before}
        if not months:
            return
        try:
            rebuilt = rebuild_uniques(months)
        except Exception as exc:
            raise _UniquesError from exc
        due -= months
        if rebuilt:
            self._print(f"Rebuilt the monthly unique listeners and end users of {_month_list(rebuilt)}.")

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
    def _describe(exc: Exception) -> str:
        # Only our own errors are known to hold no row values.
        return str(exc) if isinstance(exc, BackfillError) else f"{type(exc).__name__} (run with --traceback to see it)"

    def _print(self, line: str) -> None:
        self.stdout.write(line)
        self.stdout.flush()
