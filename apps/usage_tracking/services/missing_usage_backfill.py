"""Recover the requests the Logpush import dropped until its new rules were deployed (one-time backfill).

Before that deploy the import did not know publisher-site calls, API calls served without a final slash,
and the newer audio file names. This re-reads the files already imported for a day, keeps only those
requests, adds the ones not stored yet and updates their rollups with `apply_added_events`, so everything
already counted (listening time above all) stays as it is. The edge counts R2 reconciliation stored
without them are recounted too.

A day is one log folder and one transaction, committed only when the totals moved by exactly what was
added. The monthly uniques of a month are rebuilt once the first day of the next one is finished, and
at the end. If a run stops or is killed, start again from the last finished day: that is always enough.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Iterable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
import logging
import re
from time import monotonic, sleep
from typing import NamedTuple

from django.conf import settings
from django.db import transaction
from django.db.models import Sum

from apps.usage_tracking.models import (
    AUDIO_KINDS,
    COUNTED_STATUSES,
    EVENT_COUNTED_KINDS,
    LogFileImport,
    TrafficDaily,
    TrafficEvent,
    TrafficHourly,
    TrafficKind,
    UniqueMeasure,
)
from apps.usage_tracking.repositories.traffic import (
    DJANGO_FOLDIN_JOB,
    LOGPUSH_JOB,
    MAINTENANCE_JOB,
    R2_RECONCILIATION_JOB,
    TrafficRepository,
    touched_hours,
)
from apps.usage_tracking.services.logpush_import import _build_client, build_events
from apps.usage_tracking.services.logpush_parser import TENANT_PREFIX, ParsedRequest, _api_routes, parse_line
from apps.usage_tracking.services.r2_logs_client import R2LogsClient
from apps.usage_tracking.services.traffic_maintenance import retention_cutoff

logger = logging.getLogger(__name__)

# The only audio names the import knew before its new rules. Never update them with `download_paths`.
_OLD_SURAH_RE = re.compile(r"^/media/uploads/assets/(?P<asset_id>\d+)/recitations/(?P<surah>\d{3})\.[A-Za-z0-9]+$")
_OLD_AYAH_RE = re.compile(
    r"^/media/uploads/assets/(?P<asset_id>\d+)/recitations/\d+/(?P<surah>\d{3})/ayah_\d{3}\.[A-Za-z0-9]+$"
)
# The jobs that write or rebuild the same events, rollups and R2 rows: never write alongside them.
_WRITER_JOBS = (LOGPUSH_JOB, DJANGO_FOLDIN_JOB, MAINTENANCE_JOB, R2_RECONCILIATION_JOB)
# How long to wait for those jobs, and for the import to finish its rollups.
_WAIT_SECONDS = 30 * 60
_WAIT_POLL_SECONDS = 5
# Seconds to wait before reading a file a second and a third time.
_READ_RETRY_PAUSES = (1, 3)
_RAY_ID_BATCH = 5000
# The monthly uniques recovered requests can change. Not DOWNLOADERS: only a hand-made `?download` URL
# on the newer audio names adds a download, and the command names those months.
_MEASURES = (UniqueMeasure.LISTENERS, UniqueMeasure.END_USERS)


class BackfillError(Exception):
    """Stops the run. Its text is shown to the operator: counts, days and kinds only."""


class Totals(NamedTuple):
    requests: int = 0
    bytes: int = 0
    sessions: int = 0
    listened_seconds: int = 0


DayKind = tuple[date, str]


@dataclass(frozen=True)
class DayResult:
    files: int  # imported files of the day, without the errored ones
    errored_files: int  # files the import itself recorded as unreadable; not read again
    missing_files: int  # files that could not be read now; any of them skips the day
    found: int = 0  # distinct events the dropped requests become
    stored: int = 0  # of those, already in the table
    inserted: int = 0
    new_by_kind: dict[str, int] = field(default_factory=dict)  # not stored yet: inserted, or would be
    # Daily requests of every kind, over the log day and the other days the new events change.
    requests_before: int = 0
    requests_after: int = 0
    play_changes: dict[date, int] = field(default_factory=dict)
    # Months of every event found, stored or not, so repeating a day can finish the uniques of a killed run.
    months: frozenset[date] = frozenset()
    download_months: frozenset[date] = frozenset()


def check_range(since: date, until: date, today: date) -> None:
    """Refuse days that are not over yet, and months whose raw events are (partly) purged."""
    if since > until:
        raise BackfillError("--since is after --until.")
    if until >= today:
        raise BackfillError("--until must be before today (UTC): today's files are still arriving.")
    # The whole first month is checked, not only its first day, because uniques are rebuilt per month.
    if since.replace(day=1) < retention_cutoff(today):
        raise BackfillError(f"The raw events before {retention_cutoff(today)} were purged; start on or after it.")


def was_dropped(request: ParsedRequest) -> bool:
    """Whether the import's old rules, in use until the new ones were deployed, left this request out.

    `path` is cut at 512 characters, so a longer slash URL looks dropped although it was kept. That is
    harmless: it is stored under the same ray id, so it is not new.
    """
    if request.kind == TrafficKind.API_CALL:
        return request.endpoint.startswith(TENANT_PREFIX) or not request.path.endswith("/")
    if request.surah is None:
        return False  # an asset version's file: its rule did not change
    return not (_OLD_SURAH_RE.match(request.path) or _OLD_AYAH_RE.match(request.path))


def backfill_day(day: date, *, apply: bool, workers: int) -> DayResult:
    """Add the dropped requests of one log folder; without `apply`, only report them.

    Changes nothing when a file cannot be read. Raises BackfillError, with the day rolled back, when the
    day cannot be written safely.
    """
    repo = TrafficRepository()
    play_window = timedelta(minutes=settings.ASSET_DOWNLOAD_PLAY_WINDOW_MINUTES)
    imported = LogFileImport.objects.filter(key__startswith=f"{settings.USAGE_LOGS_PREFIX}{day:%Y%m%d}/")
    keys = list(imported.filter(error="").order_by("key").values_list("key", flat=True))
    errored = imported.exclude(error="").count()

    requests, missing = _read_dropped_requests(keys, workers)
    if missing:
        return DayResult(files=len(keys), errored_files=errored, missing_files=missing)
    # The same ray id can be in two files; like the import, the first one counts.
    events: dict[str, TrafficEvent] = {}
    for event in build_events(requests):
        events.setdefault(event.ray_id, event)
    del requests

    if apply:
        with _locked_transaction(repo, _WRITER_JOBS, after_rollups=True):
            new = _not_stored(events)
            before, after = _add(repo, day, new, play_window)
    else:
        new = _not_stored(events)
        before = after = _daily_totals(_affected_days(day, new, play_window))

    return DayResult(
        files=len(keys),
        errored_files=errored,
        missing_files=0,
        found=len(events),
        stored=len(events) - len(new),
        inserted=len(new) if apply else 0,
        new_by_kind=dict(sorted(Counter(event.kind for event in new).items())),
        requests_before=sum(totals.requests for totals in before.values()),
        requests_after=sum(totals.requests for totals in after.values()),
        play_changes=_play_changes(before, after),
        months=frozenset(_month(event) for event in events.values()),
        download_months=frozenset(
            _month(event) for event in events.values() if event.kind == TrafficKind.GALLERY_DOWNLOAD
        ),
    )


def rebuild_uniques(months: Iterable[date]) -> list[date]:
    """Rebuild the monthly uniques recovered requests can change; returns the months rebuilt.

    All months or none, in one transaction that holds off maintenance, which writes them too. Leaves out
    months whose raw events were purged: rebuilding those would erase their counts.
    """
    repo = TrafficRepository()
    with _locked_transaction(repo, (MAINTENANCE_JOB,)):
        cutoff = retention_cutoff(datetime.now(UTC).date())
        kept = sorted(month for month in months if month >= cutoff)
        for month in kept:
            repo.rebuild_month_uniques(month, measures=_MEASURES)
    return kept


def total_problems(
    before: dict[DayKind, Totals], after: dict[DayKind, Totals], added: list[TrafficEvent], play_window: timedelta
) -> list[str]:
    """What moved in the daily totals other than what `added` explains; empty when all is well.

    One added request changes the plays by one more, none, or one less: it can join two plays into one.
    Shortly before midnight it can also take over a play already counted on the next day.
    """
    requests: Counter[DayKind] = Counter()
    bytes_: Counter[DayKind] = Counter()
    play_limit: Counter[DayKind] = Counter()
    for event in added:
        if event.is_bot or event.status_class not in COUNTED_STATUSES:
            continue
        event_day = event.occurred_at.astimezone(UTC).date()
        requests[event_day, event.kind] += 1
        bytes_[event_day, event.kind] += event.bytes
        for reached in {event_day, (event.occurred_at + play_window).astimezone(UTC).date()}:
            play_limit[reached, event.kind] += 1

    problems = []
    for key in sorted({*before, *after, *requests}):
        old, new = before.get(key, Totals()), after.get(key, Totals())
        change = Totals(*(now - was for now, was in zip(new, old, strict=True)))
        limit = play_limit[key]
        is_expected = {
            "requests": change.requests == requests[key],
            "bytes": change.bytes == bytes_[key],
            "sessions": (
                change.sessions == requests[key] if key[1] in EVENT_COUNTED_KINDS else abs(change.sessions) <= limit
            ),
            "listened_seconds": change.listened_seconds >= 0 if requests[key] else change.listened_seconds == 0,
        }
        problems += [
            f"{key[0]} {key[1]}: {metric} went from {getattr(old, metric)} to {getattr(new, metric)}, with "
            f"{requests[key]} request(s) and {bytes_[key]} byte(s) added"
            for metric, expected in is_expected.items()
            if not expected
        ]
    return problems


def _read_dropped_requests(keys: list[str], workers: int) -> tuple[list[ParsedRequest], int]:
    """The dropped requests of these files, in file order, and how many files could not be read."""
    if not keys:
        return [], 0
    client = _build_client()
    _api_routes()  # built once here: the threads share its cache
    requests: list[ParsedRequest] = []
    missing = 0
    # The threads only read and parse; all database work stays in the calling thread.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for found in pool.map(lambda key: _dropped_requests(client, key), keys):
            if found is None:
                missing += 1
            else:
                requests += found
    return requests, missing


def _dropped_requests(client: R2LogsClient, key: str) -> list[ParsedRequest] | None:
    """The file's dropped requests, or None when no try could read it to its end."""
    for pause in (*_READ_RETRY_PAUSES, None):
        try:
            return [
                request
                for line in client.iter_lines(key)
                if (request := parse_line(line)) is not None and was_dropped(request)
            ]
        # Any failure is tried again: a cut connection can look like a corrupt file.
        except Exception as exc:  # noqa: BLE001
            if pause is None:
                logger.warning("backfill_missing_usage: could not read %s (%s)", key, type(exc).__name__)
            else:
                sleep(pause)
    return None


@contextmanager
def _locked_transaction(
    repo: TrafficRepository, jobs: tuple[str, ...], *, after_rollups: bool = False
) -> Iterator[None]:
    """Run the block in one transaction that holds these jobs' locks, all or none, until it ends.

    With `after_rollups`, also wait until every imported file is in the rollups. The transaction is
    rolled back before each wait, so nothing is held between tries. Only waiting is tried again: an
    error in the block rolls back and is raised. `durable` refuses an outer transaction, which would
    keep the locks and stay open while waiting.
    """
    deadline = monotonic() + _WAIT_SECONDS
    while True:
        with transaction.atomic(durable=True):
            problem = _reason_to_wait(repo, jobs, after_rollups)
            if problem is None:
                yield
                return
            transaction.set_rollback(True)
        if monotonic() >= deadline:
            raise BackfillError(problem)
        sleep(_WAIT_POLL_SECONDS)


def _reason_to_wait(repo: TrafficRepository, jobs: tuple[str, ...], after_rollups: bool) -> str | None:
    """Take the locks in the open transaction; returns None, or what the run could not get past."""
    minutes = _WAIT_SECONDS // 60
    if not repo.try_transaction_locks(jobs):
        return f"The usage jobs were busy for {minutes} minutes; run it again when they finish."
    # Checked under the import's lock, so no new file can become pending before the block ends.
    if after_rollups and (file_ids := repo.pending_rollups()[0]):
        return (
            f"{len(file_ids)} imported file(s) were still not in the rollups after {minutes} minutes; "
            "let the hourly import finish them first."
        )
    return None


def _not_stored(events: dict[str, TrafficEvent]) -> list[TrafficEvent]:
    stored = _stored_ray_ids(events)
    return [event for ray_id, event in events.items() if ray_id not in stored]


def _stored_ray_ids(ray_ids: Collection[str]) -> set[str]:
    ordered = list(ray_ids)
    stored: set[str] = set()
    for start in range(0, len(ordered), _RAY_ID_BATCH):
        batch = ordered[start : start + _RAY_ID_BATCH]
        stored.update(TrafficEvent.objects.filter(ray_id__in=batch).values_list("ray_id", flat=True))
    return stored


def _add(
    repo: TrafficRepository, day: date, new: list[TrafficEvent], play_window: timedelta
) -> tuple[dict[DayKind, Totals], dict[DayKind, Totals]]:
    """Insert the events, update their rollups and edge counts; returns the daily totals before and after.

    Runs in the caller's transaction and raises BackfillError when the totals do not add up.
    """
    days = _affected_days(day, new, play_window)
    before = _daily_totals(days)
    if not new:
        return before, before
    hourly = _hourly_totals(days)
    if before != hourly:
        differing = sorted({f"{key[0]} {key[1]}" for key, _ in before.items() ^ hourly.items()})
        raise BackfillError(f"The stored daily totals already differ from the hourly ones: {', '.join(differing)}.")

    # No `ignore_conflicts`: a row that is already there must stop the day, not pass unnoticed.
    TrafficEvent.objects.bulk_create(new, batch_size=2000)
    inserted = len(_stored_ray_ids([event.ray_id for event in new]))
    if inserted != len(new):
        raise BackfillError(f"Only {inserted} of {len(new)} new events were inserted.")
    repo.apply_added_events(new, play_window)
    # Reconciliation may already have counted these hours without the new events.
    repo.refresh_edge_requests(new)

    after = _daily_totals(days)
    if problems := total_problems(before, after, new, play_window):
        raise BackfillError(f"The totals do not add up: {'; '.join(problems)}.")
    return before, after


def _affected_days(day: date, new: list[TrafficEvent], play_window: timedelta) -> list[date]:
    return sorted({day, *(hour.date() for hour in touched_hours(new, play_window))})


def _daily_totals(days: list[date]) -> dict[DayKind, Totals]:
    rows = _sum_by_kind(TrafficDaily.objects.filter(day__in=days), "day")
    return {(day, kind): totals for day, kind, totals in rows}


def _hourly_totals(days: list[date]) -> dict[DayKind, Totals]:
    totals: dict[DayKind, Totals] = {}
    for day in days:
        start = datetime.combine(day, time.min, tzinfo=UTC)
        hours = TrafficHourly.objects.filter(hour__gte=start, hour__lt=start + timedelta(days=1))
        totals.update({(day, kind): kind_totals for kind, kind_totals in _sum_by_kind(hours)})
    return totals


def _sum_by_kind(rows, *group: str) -> list[tuple]:
    """(*group, kind, Totals) of these rollup rows."""
    sums = rows.order_by().values_list(*group, "kind").annotate(*(Sum(metric) for metric in Totals._fields))
    split = len(group) + 1
    return [(*row[:split], Totals(*map(int, row[split:]))) for row in sums]


def _play_changes(before: dict[DayKind, Totals], after: dict[DayKind, Totals]) -> dict[date, int]:
    changes: Counter[date] = Counter()
    for sign, totals in ((1, after), (-1, before)):
        for (day, kind), kind_totals in totals.items():
            if kind in AUDIO_KINDS:
                changes[day] += sign * kind_totals.sessions
    return dict(sorted(changes.items()))


def _month(event: TrafficEvent) -> date:
    return event.occurred_at.astimezone(UTC).date().replace(day=1)
