"""Split ayah text calls imported before per-asset counting into one event per asset (QUESTIONS.md 119).

Until #626 the Logpush import stored a ``GET /ayahs/{ayah_key}/`` call as one API-call event with no
asset, and an event keeps only the path, not ``?assets=``. This re-reads the Logpush files already
imported for a range of days, rebuilds those calls with today's import code (one event per asset,
same ray ids, listener, app and channel), swaps them in for the old asset-less events, and rebuilds
the rollups of the hours they fall in. Running it twice changes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
import logging

from django.conf import settings
from django.db import transaction

from apps.usage_tracking.models import LogFileImport, TrafficEvent
from apps.usage_tracking.repositories.traffic import (
    DJANGO_FOLDIN_JOB,
    LOGPUSH_JOB,
    MAINTENANCE_JOB,
    TrafficRepository,
)
from apps.usage_tracking.services.logpush_import import _build_client, build_events, touched_hours
from apps.usage_tracking.services.logpush_parser import AYAH_TEXT_ENDPOINT, ParsedRequest, parse_line

logger = logging.getLogger(__name__)

# The jobs that write or rebuild the same events and rollups: never run alongside them.
_LOCKS = (LOGPUSH_JOB, DJANGO_FOLDIN_JOB, MAINTENANCE_JOB)


@dataclass(frozen=True)
class BackfillResult:
    files: int  # imported files in the range
    missing_files: int  # files the bucket no longer has (or could not be read)
    calls: int  # ayah text calls found
    events: int  # events those calls become


def _play_window() -> timedelta:
    return timedelta(minutes=settings.ASSET_DOWNLOAD_PLAY_WINDOW_MINUTES)


def _file_day(key: str) -> date | None:
    """`<prefix>YYYYMMDD/...` → that date; None for a key outside the prefix."""
    folder = key[len(settings.USAGE_LOGS_PREFIX) :][:8] if key.startswith(settings.USAGE_LOGS_PREFIX) else ""
    try:
        return datetime.strptime(folder, "%Y%m%d").date()
    except ValueError:
        return None


def _ayah_text_calls(lines) -> list[ParsedRequest]:
    calls = []
    for line in lines:
        request = parse_line(line)
        if request is not None and request.endpoint == AYAH_TEXT_ENDPOINT and request.asset_slugs:
            calls.append(request)
    return calls


def backfill_ayah_text(since: date, until: date, *, apply: bool) -> BackfillResult | None:
    """Re-split the ayah text calls of the files imported for ``since``..``until`` (UTC days).

    With ``apply`` False nothing is written: the result says what would change. Returns None when
    the Logpush import, the Django fold-in or maintenance is running.
    """
    repo = TrafficRepository()
    held: list[str] = []
    try:
        for job in _LOCKS:
            if not repo.try_lock(job):
                return None
            held.append(job)
        return _backfill(repo, since, until, apply=apply)
    finally:
        for job in reversed(held):
            repo.unlock(job)


def _backfill(repo: TrafficRepository, since: date, until: date, *, apply: bool) -> BackfillResult:
    client = _build_client()
    play_window = _play_window()
    keys = [
        key
        for key in LogFileImport.objects.filter(error="").order_by("key").values_list("key", flat=True)
        if (day := _file_day(key)) is not None and since <= day <= until
    ]
    files = missing = calls = events = 0
    hours: set[datetime] = set()
    for key in keys:
        files += 1
        try:
            found = _ayah_text_calls(client.iter_lines(key))
        except Exception:  # noqa: BLE001 - a file gone from the bucket must not stop the rest
            logger.warning("backfill_ayah_text: could not read %s", key, exc_info=True)
            missing += 1
            continue
        if not found:
            continue
        rebuilt = build_events(found)
        calls += len(found)
        events += len(rebuilt)
        if not apply:
            continue
        with transaction.atomic():
            # The old asset-less rows of these calls (and asset-less splits of an earlier run) go;
            # rows that already name their asset stay and are skipped on insert.
            TrafficEvent.objects.filter(ray_id__in=[event.ray_id for event in rebuilt], asset_id__isnull=True).delete()
            TrafficEvent.objects.bulk_create(rebuilt, ignore_conflicts=True, batch_size=2000)
        hours |= touched_hours(rebuilt, play_window)
    if apply and hours:
        repo.rebuild_hours(sorted(hours), play_window)
    logger.info(
        "backfill_ayah_text: %s files=%d missing=%d calls=%d events=%d hours=%d",
        "applied" if apply else "dry run",
        files,
        missing,
        calls,
        events,
        len(hours),
    )
    return BackfillResult(files=files, missing_files=missing, calls=calls, events=events)
