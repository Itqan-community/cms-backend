"""Persistence for usage reports: traffic events, rollups, monthly uniques and job state."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable
from datetime import UTC, date, datetime, time, timedelta
from time import monotonic

from django.db import connection, transaction
from django.db.models import Count, Q, QuerySet, Sum
from django.db.models.functions import TruncHour

from apps.content.models import Asset, RecitationAyahTiming, RecitationSurahTrack
from apps.usage_tracking.models import (
    AUDIO_KINDS,
    COUNTED_STATUSES,
    EVENT_COUNTED_KINDS,
    FILE_SESSION_KINDS,
    INSTALL_KINDS,
    SESSION_STATUSES,
    TRAFFIC_DIMENSIONS,
    LogFileImport,
    R2ObjectReadsHourly,
    SearchEvent,
    TrafficDaily,
    TrafficEvent,
    TrafficHourly,
    TrafficKind,
    TrafficMonthlyUniques,
    TrafficSource,
    TrafficStatusClass,
    UniqueMeasure,
    UniqueScope,
    UsageImportState,
)
from apps.usage_tracking.services.download_paths import parse_range_clip_path

LOGPUSH_JOB = "logpush"
R2_RECONCILIATION_JOB = "r2_reconciliation"
MAINTENANCE_JOB = "maintenance"
DJANGO_FOLDIN_JOB = "django_foldin"
# Arbitrary constants identifying each job's Postgres advisory lock.
_LOCK_IDS = {
    LOGPUSH_JOB: 7_340_212_027,
    R2_RECONCILIATION_JOB: 7_340_212_028,
    MAINTENANCE_JOB: 7_340_212_029,
    DJANGO_FOLDIN_JOB: 7_340_212_030,
}
# Transaction-level advisory lock per rolled-up day: this base plus the day's ordinal.
_ROLLUP_DAY_LOCK_BASE = 7_340_300_000_000
_HOUR = timedelta(hours=1)
# Storage URLs are `<CDN host>/media/<file name>` (see `public_media_url`).
_MEDIA_PREFIX = "/media/"
_DIMENSION_COLUMNS = ", ".join(TRAFFIC_DIMENSIONS)
# The constant bitrates an MP3 can have, by its lowest sample rate (MPEG-1, MPEG-2, MPEG-2.5).
_MP3_BITRATES_KBPS = (
    (32_000, (32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)),
    (16_000, (8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)),
    (0, (8, 16, 24, 32, 40, 48, 56, 64)),
)
_METRICS = ("requests", "bytes", "sessions", "listened_seconds")

DimensionKey = tuple[object, ...]
# (kind, asset id); the asset is None for list calls and publisher-site calls.
KindAsset = tuple[str, int | None]


def floor_hour(value: datetime) -> datetime:
    return value.astimezone(UTC).replace(minute=0, second=0, microsecond=0)


def touched_hours(events: Iterable[TrafficEvent], play_window: timedelta) -> set[datetime]:
    """Hours whose rollups change when these events are added."""
    hours: set[datetime] = set()
    for event in events:
        hour = floor_hour(event.occurred_at)
        hours.add(hour)
        if event.kind in INSTALL_KINDS:
            # An earlier install moves "first of the day" out of later hours of the same day.
            day_end = datetime.combine(hour.date() + timedelta(days=1), time.min, tzinfo=UTC)
            next_hour = hour + _HOUR
            while next_hour < day_end:
                hours.add(next_hour)
                next_hour += _HOUR
        elif event.occurred_at >= hour + _HOUR - play_window:
            hours.add(hour + _HOUR)  # a play may continue into the next hour
    return hours


def _kind_asset_filter(pairs: set[KindAsset]) -> Q:
    """Rollup rows of exactly these pairs (`IN` alone never matches a NULL asset)."""
    assets_by_kind: dict[str, set[int | None]] = defaultdict(set)
    for kind, asset_id in pairs:
        assets_by_kind[kind].add(asset_id)
    condition = Q(pk__in=[])  # no pairs match nothing, not everything
    for kind, assets in assets_by_kind.items():
        matches_asset = Q(asset_id__in=assets - {None})
        if None in assets:
            matches_asset |= Q(asset_id__isnull=True)
        condition |= Q(kind=kind) & matches_asset
    return condition


def _month_start(month: date) -> datetime:
    return datetime(month.year, month.month, 1, tzinfo=UTC)


def _next_month(month: date) -> date:
    return date(month.year + month.month // 12, month.month % 12 + 1, 1)


# A file-kind request starts a session unless the same listener requested the same file within
# the window before it. The CTE reads `window` of context before the hour so a play that began
# in the previous hour is not counted again.
_FILE_SESSIONS_SQL = f"""
WITH ordered AS (
    SELECT {_DIMENSION_COLUMNS}, occurred_at,
           LAG(occurred_at) OVER (
               PARTITION BY listener_id, asset_id, kind, surah, asset_version_id
               ORDER BY occurred_at, ray_id
           ) AS previous_at
    FROM {{table}}
    WHERE occurred_at >= %(context_start)s AND occurred_at < %(end)s AND NOT is_bot
      AND status_class = ANY(%(statuses)s) AND kind = ANY(%(kinds)s)
)
SELECT {_DIMENSION_COLUMNS}, COUNT(*)
FROM ordered
WHERE occurred_at >= %(start)s AND (previous_at IS NULL OR occurred_at - previous_at > %(window)s)
GROUP BY {_DIMENSION_COLUMNS}
"""  # nosec B608 — only constant identifiers are interpolated

# An install (or update) counts once per install id, asset version and UTC day, in the hour of its first event.
# Requests without an install id (opted out) count individually.
_INSTALL_SESSIONS_SQL = f"""
SELECT {_DIMENSION_COLUMNS}, COUNT(*)
FROM (
    SELECT DISTINCT ON (COALESCE(NULLIF(install_id, ''), ray_id), asset_version_id) *
    FROM {{table}}
    WHERE occurred_at >= %(day_start)s AND occurred_at < %(end)s AND NOT is_bot
      AND kind = ANY(%(kinds)s) AND status_class = ANY(%(statuses)s)
    ORDER BY COALESCE(NULLIF(install_id, ''), ray_id), asset_version_id, occurred_at, ray_id
) first_of_day
WHERE occurred_at >= %(start)s
GROUP BY {_DIMENSION_COLUMNS}
"""  # nosec B608 — only constant identifiers are interpolated

_UNIQUES_SQL = """
SELECT {scope} AS scope_id, COUNT(DISTINCT {identity})
FROM {events} e LEFT JOIN {assets} a ON a.id = e.asset_id
WHERE e.occurred_at >= %(start)s AND e.occurred_at < %(end)s AND NOT e.is_bot
  AND e.status_class = ANY(%(statuses)s) AND e.kind = ANY(%(kinds)s)
GROUP BY 1
HAVING {scope} IS NOT NULL
"""  # nosec B608 — only constant identifiers are interpolated

# pg_locks splits a bigint advisory lock id in two halves and marks it with objsubid 1.
_LOCK_HELD_SQL = """
SELECT EXISTS (
    SELECT 1 FROM pg_locks
    WHERE locktype = 'advisory' AND granted AND objsubid = 1
      AND database = (SELECT oid FROM pg_database WHERE datname = current_database())
      AND ((classid::bigint << 32) | objid::bigint) = ANY(%s)
)
"""

_UNIQUE_SCOPES = {
    UniqueScope.ALL: "0",
    UniqueScope.ASSET: "e.asset_id",
    UniqueScope.PUBLISHER: "a.publisher_id",
    UniqueScope.APP: "e.app_id",
}
_UNIQUE_MEASURES: dict[str, tuple[tuple[str, ...], tuple[str, ...], str]] = {
    UniqueMeasure.LISTENERS: (AUDIO_KINDS, SESSION_STATUSES, "e.listener_id"),
    UniqueMeasure.DOWNLOADERS: (
        (TrafficKind.VERSION_FILE, TrafficKind.GALLERY_DOWNLOAD),
        SESSION_STATUSES,
        "e.listener_id",
    ),
    UniqueMeasure.INSTALLS: (
        INSTALL_KINDS,
        COUNTED_STATUSES,
        "COALESCE(NULLIF(e.install_id, ''), e.ray_id)",
    ),
    # Apps choose their own end-user ids, so the same id in two apps is two people (as in usage_reports).
    UniqueMeasure.END_USERS: (
        (TrafficKind.API_CALL,),
        COUNTED_STATUSES,
        "CASE WHEN e.end_user_id <> '' THEN COALESCE(e.app_id::text, '') || '|' || e.end_user_id END",
    ),
}


class TrafficRepository:
    # -- import bookkeeping -------------------------------------------------
    def imported_keys(self, keys: Iterable[str]) -> set[str]:
        return set(LogFileImport.objects.filter(key__in=list(keys)).values_list("key", flat=True))

    def store_file(self, key: str, events: list[TrafficEvent], error: str = "", hours: Iterable[datetime] = ()) -> None:
        """Insert a file's events and record the file in one transaction (re-runs never double-count).

        `hours` (the rollup hours the events touch) stay pending until `mark_rolled_up`.
        """
        hours = sorted(hours)
        record = LogFileImport(
            key=key,
            rows=len(events),
            error=error,
            first_hour=hours[0] if hours else None,
            last_hour=hours[-1] if hours else None,
            rolled_up=not hours,
        )
        with transaction.atomic():
            TrafficEvent.objects.bulk_create(events, ignore_conflicts=True, batch_size=2000)
            # A file another run stored first is kept as that run recorded it: its events are
            # the same rows, which ignore_conflicts above already skipped (Sentry 165370455).
            LogFileImport.objects.bulk_create([record], ignore_conflicts=True)

    def pending_rollups(self) -> tuple[list[int], set[datetime]]:
        """Files whose hours are not rebuilt yet, and every hour in their ranges."""
        ids: list[int] = []
        hours: set[datetime] = set()
        for file_id, first, last in LogFileImport.objects.filter(rolled_up=False).values_list(
            "id", "first_hour", "last_hour"
        ):
            ids.append(file_id)
            hour = first
            while hour <= last:
                hours.add(hour)
                hour += _HOUR
        return ids, hours

    def mark_rolled_up(self, file_ids: list[int]) -> None:
        LogFileImport.objects.filter(id__in=file_ids).update(rolled_up=True)

    # -- rollups -------------------------------------------------------------
    def rebuild_hour(self, hour: datetime, play_window: timedelta) -> None:
        """Replace the hour's rollup rows (and its day's) from events, atomically."""
        self.rebuild_hours([hour], play_window)

    def rebuild_hours(
        self, hours: Iterable[datetime], play_window: timedelta, deadline: float | None = None
    ) -> list[datetime]:
        """Replace the rollup rows of `hours` and of their days from events; returns the hours rebuilt.

        One transaction per day: its hours, then the day once (not once per hour). The transaction
        holds that day's advisory lock, so jobs rebuilding the same day (Logpush import, fold-in,
        `rebuild_rollups`) take turns instead of inserting the same rollup rows twice. Once
        `deadline` (a `time.monotonic()` value) passes, stops before the next day.
        """
        by_day: dict[date, set[datetime]] = defaultdict(set)
        for hour in hours:
            hour = floor_hour(hour)
            by_day[hour.date()].add(hour)
        rebuilt: list[datetime] = []
        for day in sorted(by_day):
            if deadline is not None and monotonic() >= deadline:
                break
            day_hours = sorted(by_day[day])
            with transaction.atomic():
                self._lock_day(day)
                for hour in day_hours:
                    self._rebuild_hourly(hour, play_window)
                self._rebuild_day(day)
            rebuilt.extend(day_hours)
        return rebuilt

    def apply_added_events(self, added: list[TrafficEvent], play_window: timedelta) -> None:
        """Update the rollups for events just inserted, without losing listening time already counted.

        Unlike `rebuild_hours`, which prices every event with today's tracks, this keeps the stored
        `listened_seconds` (their tracks may be replaced or deleted since) and adds only the seconds
        of `added`. Requests, bytes and sessions are recalculated: a late request can join, or move,
        a play already counted. Only rows of the (kind, asset) pairs in `added` change.

        `added` must hold only events the caller really inserted and has not applied before: passing
        an event that is already counted adds its listening time twice. The caller must also:

        - insert the events and call this in one transaction: events stored without their rollups
          would look already counted to a later run;
        - hold the import's lock and finish the pending rollups first (`pending_rollups`): their hours
          have no listening time stored yet;
        - never pass an event of an hour whose raw events were purged: its requests are recalculated
          from the events left;
        - call it once per day, with all of its events: added seconds are rounded on every call.

        Raises ValueError for installs, before changing anything: whether one counts depends on the
        same installation's events of both install kinds, so updating one pair's rows is not enough.

        One transaction per day, oldest first, under the same day lock as `rebuild_hours`.
        """
        if refused := {event.kind for event in added if event.kind in INSTALL_KINDS}:
            raise ValueError(f"apply_added_events cannot count installs: {', '.join(sorted(refused))}")
        events_by_pair: dict[KindAsset, list[TrafficEvent]] = defaultdict(list)
        ray_ids_by_hour: dict[datetime, list[str]] = defaultdict(list)
        for event in added:
            events_by_pair[(event.kind, event.asset_id)].append(event)
            ray_ids_by_hour[floor_hour(event.occurred_at)].append(event.ray_id)
        pairs_by_day: dict[date, dict[datetime, set[KindAsset]]] = defaultdict(lambda: defaultdict(set))
        for pair, events in events_by_pair.items():
            for hour in touched_hours(events, play_window):
                pairs_by_day[hour.date()][hour].add(pair)

        for day, pairs_by_hour in sorted(pairs_by_day.items()):
            with transaction.atomic():
                self._lock_day(day)
                for hour, pairs in sorted(pairs_by_hour.items()):
                    self._add_to_hourly(hour, play_window, pairs, ray_ids_by_hour.get(hour, []))
                day_pairs = _kind_asset_filter(set().union(*pairs_by_hour.values()))
                self._upsert(TrafficDaily, "day", self._daily_rows(day, day_pairs))

    def _lock_day(self, day: date) -> None:
        """Hold the day's rollup lock until the current transaction ends."""
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_xact_lock(%s)", [_ROLLUP_DAY_LOCK_BASE + day.toordinal()])

    def _rebuild_hourly(self, hour: datetime, play_window: timedelta) -> None:
        metrics = self._event_metrics(hour, play_window)
        for key, seconds in self._listened_seconds(hour, hour + _HOUR).items():
            metrics[key][3] += seconds
        TrafficHourly.objects.filter(hour=hour).delete()
        TrafficHourly.objects.bulk_create(self._hourly_rows(hour, metrics))

    def _add_to_hourly(
        self, hour: datetime, play_window: timedelta, pairs: set[KindAsset], added_ray_ids: list[str]
    ) -> None:
        """Update the hour's rows of `pairs`: stored listening seconds plus those of the added events.

        A stored row stays even when no event has its key any more, so its seconds are never lost.
        """
        metrics = self._event_metrics(hour, play_window)
        for key in list(metrics):
            dimensions = dict(zip(TRAFFIC_DIMENSIONS, key, strict=True))
            if (dimensions["kind"], dimensions["asset_id"]) not in pairs:
                del metrics[key]
        stored = TrafficHourly.objects.filter(_kind_asset_filter(pairs), hour=hour)
        for *key, seconds in stored.values_list(*TRAFFIC_DIMENSIONS, "listened_seconds"):
            metrics[tuple(key)][3] += seconds
        added = TrafficEvent.objects.filter(ray_id__in=added_ray_ids)
        for key, seconds in self._listened_seconds(hour, hour + _HOUR, added).items():
            metrics[key][3] += seconds
        self._upsert(TrafficHourly, "hour", self._hourly_rows(hour, metrics))

    def _upsert(self, model: type[TrafficHourly | TrafficDaily], period: str, rows: list) -> None:
        """Insert rollup rows, or update the metrics of those already stored, in one query.

        Not delete and insert: deleting runs one query per 100 rows, and new rows get new ids.
        """
        model.objects.bulk_create(
            rows, update_conflicts=True, unique_fields=[period, *TRAFFIC_DIMENSIONS], update_fields=_METRICS
        )

    def _event_metrics(self, hour: datetime, play_window: timedelta) -> dict[DimensionKey, list[int]]:
        """[requests, bytes, sessions, 0] per dimension key of the hour; callers fill in the listened seconds."""
        end = hour + _HOUR
        metrics: dict[DimensionKey, list[int]] = defaultdict(lambda: [0, 0, 0, 0])
        for row in self._totals(hour, end):
            entry = metrics[tuple(row[dimension] for dimension in TRAFFIC_DIMENSIONS)]
            entry[0] += row["total_requests"]
            entry[1] += row["total_bytes"] or 0
            if row["kind"] in EVENT_COUNTED_KINDS:
                entry[2] += row["total_requests"]
        for key, sessions in self._sessions(hour, end, play_window).items():
            metrics[key][2] += sessions
        return metrics

    def _hourly_rows(self, hour: datetime, metrics: dict[DimensionKey, list[int]]) -> list[TrafficHourly]:
        return [
            TrafficHourly(
                hour=hour,
                **dict(zip(TRAFFIC_DIMENSIONS, key, strict=True)),
                **dict(zip(_METRICS, values, strict=True)),
            )
            for key, values in metrics.items()
        ]

    def _totals(self, start: datetime, end: datetime):
        return (
            TrafficEvent.objects.filter(
                occurred_at__gte=start, occurred_at__lt=end, is_bot=False, status_class__in=COUNTED_STATUSES
            )
            .values(*TRAFFIC_DIMENSIONS)
            .annotate(total_requests=Count("id"), total_bytes=Sum("bytes"))
            .order_by()
        )

    def _listened_seconds(
        self, start: datetime, end: datetime, events: QuerySet[TrafficEvent] | None = None
    ) -> dict[DimensionKey, int]:
        """Seconds of audio delivered per dimension key: bytes x the requested file's time per byte.

        For a stored surah track or ayah file that is its duration / size.

        Counts every event of the period, or only those in `events`.

        A combined ayah-range clip has no row of its own and uses its surah track's bitrate.
        Other paths that are not a stored surah track or ayah file (renamed, deleted) add nothing.
        """
        if events is None:
            events = TrafficEvent.objects.all()
        rows = list(
            events.filter(
                occurred_at__gte=start,
                occurred_at__lt=end,
                is_bot=False,
                status_class__in=SESSION_STATUSES,
                kind__in=AUDIO_KINDS,
                bytes__gt=0,
            )
            .values(*TRAFFIC_DIMENSIONS, "path")
            .annotate(total_bytes=Sum("bytes"))
            .order_by()
        )
        ms_per_byte = self._ms_per_byte(rows)
        totals: dict[DimensionKey, float] = defaultdict(float)
        for row in rows:
            if rate := ms_per_byte.get(row["path"]):
                totals[tuple(row[dimension] for dimension in TRAFFIC_DIMENSIONS)] += row["total_bytes"] * rate / 1000
        return {key: round(seconds) for key, seconds in totals.items()}

    def _ms_per_byte(self, rows: list[dict]) -> dict[str, float]:
        """Milliseconds of audio per byte for each requested path (rows of path, asset_id, surah)."""
        names = {row["path"][len(_MEDIA_PREFIX) :] for row in rows if row["path"].startswith(_MEDIA_PREFIX)}
        assets = {row["asset_id"] for row in rows if row["asset_id"] is not None}
        surahs = {row["surah"] for row in rows if row["surah"] is not None}
        ms_per_byte = self._clip_ms_per_byte({row["path"] for row in rows})
        if names and assets and surahs:
            # Narrowed by (asset, surah) first: both are indexed, the file name is not.
            tracks = RecitationSurahTrack.objects.filter(asset_id__in=assets, surah_number__in=surahs)
            ayahs = RecitationAyahTiming.objects.filter(track__in=tracks)
            for queryset in (tracks, ayahs):
                for name, duration_ms, size_bytes in queryset.filter(
                    audio_file__in=names, size_bytes__gt=0, duration_ms__gt=0
                ).values_list("audio_file", "duration_ms", "size_bytes"):
                    ms_per_byte[_MEDIA_PREFIX + name] = duration_ms / size_bytes
        return ms_per_byte

    def _clip_ms_per_byte(self, paths: Iterable[str]) -> dict[str, float]:
        """Rates of the range clips in `paths`, in one query (none without clips)."""
        clips = {path: clip for path in paths if (clip := parse_range_clip_path(path))}
        if not clips:
            return {}
        tracks = {
            (asset_id, quality_id, surah): values
            for asset_id, quality_id, surah, *values in RecitationSurahTrack.objects.filter(
                asset_id__in={clip.asset_id for clip in clips.values()},
                quality_id__in={clip.quality_id for clip in clips.values()},
                surah_number__in={clip.surah for clip in clips.values()},
            )
            # The last row of a key wins: published over draft, then newest.
            .order_by("is_published", "id").values_list(
                "asset_id",
                "quality_id",
                "surah_number",
                "bitrate_kbps",
                "sample_rate_hz",
                "duration_ms",
                "size_bytes",
            )
        }
        return {
            path: rate
            for path, clip in clips.items()
            if (values := tracks.get((clip.asset_id, clip.quality_id, clip.surah)))
            and (rate := self._clip_rate(*values))
        }

    @staticmethod
    def _clip_rate(
        bitrate_kbps: int | None, sample_rate_hz: int | None, duration_ms: int, size_bytes: int
    ) -> float | None:
        """Milliseconds of audio per byte of a clip cut from a track with these values.

        A clip is encoded at its source's sample rate and the nearest bitrate that rate allows; an
        unknown one is taken as 32 kHz or more. The source's duration / size is only the fallback: its
        size includes the cover image, which clips do not carry.
        """
        if bitrate_kbps:
            sample_rate_hz = sample_rate_hz or 44_100
            allowed = next(rates for lowest, rates in _MP3_BITRATES_KBPS if sample_rate_hz >= lowest)
            return 8 / min(allowed, key=lambda standard: abs(standard - bitrate_kbps))
        return duration_ms / size_bytes if duration_ms and size_bytes else None

    def _sessions(self, hour: datetime, end: datetime, play_window: timedelta) -> dict[DimensionKey, int]:
        table = TrafficEvent._meta.db_table
        sessions: dict[DimensionKey, int] = defaultdict(int)
        with connection.cursor() as cursor:
            cursor.execute(
                _FILE_SESSIONS_SQL.format(table=table),
                {
                    "context_start": hour - play_window,
                    "start": hour,
                    "end": end,
                    "window": play_window,
                    "statuses": list(SESSION_STATUSES),
                    "kinds": list(FILE_SESSION_KINDS),
                },
            )
            for row in cursor.fetchall():
                sessions[tuple(row[:-1])] += int(row[-1])
            cursor.execute(
                _INSTALL_SESSIONS_SQL.format(table=table),
                {
                    "day_start": datetime.combine(hour.date(), time.min, tzinfo=UTC),
                    "start": hour,
                    "end": end,
                    "kinds": list(INSTALL_KINDS),
                    "statuses": list(COUNTED_STATUSES),
                },
            )
            for row in cursor.fetchall():
                sessions[tuple(row[:-1])] += int(row[-1])
        return sessions

    def _rebuild_day(self, day: date) -> None:
        TrafficDaily.objects.filter(day=day).delete()
        TrafficDaily.objects.bulk_create(self._daily_rows(day))

    def _daily_rows(self, day: date, only: Q = Q()) -> list[TrafficDaily]:
        """The day's rows, summed from its hourly rows (those matching `only`)."""
        day_start = datetime.combine(day, time.min, tzinfo=UTC)
        rows = (
            TrafficHourly.objects.filter(only, hour__gte=day_start, hour__lt=day_start + timedelta(days=1))
            .values(*TRAFFIC_DIMENSIONS)
            .annotate(
                total_requests=Sum("requests"),
                total_bytes=Sum("bytes"),
                total_sessions=Sum("sessions"),
                total_listened=Sum("listened_seconds"),
            )
            .order_by()
        )
        return [
            TrafficDaily(
                day=day,
                **{dimension: row[dimension] for dimension in TRAFFIC_DIMENSIONS},
                requests=row["total_requests"],
                bytes=row["total_bytes"],
                sessions=row["total_sessions"],
                listened_seconds=row["total_listened"],
            )
            for row in rows
        ]

    def rebuild_month_uniques(self, month: date, measures: Collection[str] | None = None) -> None:
        """Replace the month's unique counts from events; with `measures`, only the rows of those."""
        start, end = _month_start(month), _month_start(_next_month(month))
        rows: list[TrafficMonthlyUniques] = []
        with connection.cursor() as cursor:
            for measure in _UNIQUE_MEASURES if measures is None else measures:
                kinds, statuses, identity = _UNIQUE_MEASURES[measure]
                for scope, scope_expr in _UNIQUE_SCOPES.items():
                    sql = _UNIQUES_SQL.format(
                        scope=scope_expr,
                        identity=identity,
                        events=TrafficEvent._meta.db_table,
                        assets=Asset._meta.db_table,
                    )
                    cursor.execute(sql, {"start": start, "end": end, "kinds": list(kinds), "statuses": list(statuses)})
                    rows.extend(
                        TrafficMonthlyUniques(
                            month=start.date(), scope=scope, scope_id=int(scope_id), measure=measure, count=int(count)
                        )
                        for scope_id, count in cursor.fetchall()
                        if count
                    )
        with transaction.atomic():
            replaced = TrafficMonthlyUniques.objects.filter(month=start.date())
            if measures is not None:
                replaced = replaced.filter(measure__in=measures)
            replaced.delete()
            TrafficMonthlyUniques.objects.bulk_create(rows)

    def event_hours_since(self, start: datetime) -> list[datetime]:
        return list(
            TrafficEvent.objects.filter(occurred_at__gte=start)
            .annotate(hour=TruncHour("occurred_at", tzinfo=UTC))
            .values_list("hour", flat=True)
            .distinct()
            .order_by("hour")
        )

    def purge_events_before(self, cutoff: datetime) -> int:
        deleted, _ = TrafficEvent.objects.filter(occurred_at__lt=cutoff).delete()
        SearchEvent.objects.filter(occurred_at__lt=cutoff).delete()
        return deleted

    # -- reconciliation -------------------------------------------------------
    def edge_requests_by_object(self, hour: datetime) -> dict[str, int]:
        hour = floor_hour(hour)
        return self.edge_requests_by_hour_and_object(hour, hour + _HOUR).get(hour, {})

    def edge_requests_by_hour_and_object(
        self, start: datetime, end: datetime, paths: Collection[str] | None = None
    ) -> dict[datetime, dict[str, int]]:
        """Edge file requests per hour and path (of `paths`, if given) from `start`'s hour to `end`, in one query."""
        events = TrafficEvent.objects.filter(
            source=TrafficSource.EDGE,
            occurred_at__gte=floor_hour(start),
            occurred_at__lt=end,
            kind__in=FILE_SESSION_KINDS,
            status_class__in=(*SESSION_STATUSES, TrafficStatusClass.SUCCESS),
        )
        if paths is not None:
            events = events.filter(path__in=paths)
        rows = (
            events.annotate(hour=TruncHour("occurred_at", tzinfo=UTC))
            .values("hour", "path")
            .annotate(total=Count("id"))
            .order_by()
        )
        counts: dict[datetime, dict[str, int]] = defaultdict(dict)
        for row in rows:
            counts[row["hour"]][row["path"]] = row["total"]
        return counts

    def refresh_edge_requests(self, added: Iterable[TrafficEvent]) -> None:
        """Recount `edge_requests` of the stored R2 rows these inserted events belong to; adds no rows.

        For events stored after `reconcile_r2_reads` counted their hour. Hold its lock: a running
        reconciliation would write its older count back.
        """
        keys_by_hour: dict[datetime, set[str]] = defaultdict(set)
        for event in added:
            if event.kind in FILE_SESSION_KINDS:
                keys_by_hour[floor_hour(event.occurred_at)].add(event.path.removeprefix("/")[:512])
        changed: list[R2ObjectReadsHourly] = []
        for hour, keys in sorted(keys_by_hour.items()):
            rows = list(R2ObjectReadsHourly.objects.filter(hour=hour, object_key__in=keys))
            if not rows:
                continue
            paths = {f"/{row.object_key}" for row in rows}
            counts = self.edge_requests_by_hour_and_object(hour, hour + _HOUR, paths).get(hour, {})
            for row in rows:
                count = counts.get(f"/{row.object_key}", 0)
                if row.edge_requests != count:
                    row.edge_requests = count
                    changed.append(row)
        R2ObjectReadsHourly.objects.bulk_update(changed, ["edge_requests"], batch_size=1000)

    def replace_r2_reads(self, hour: datetime, rows: list[R2ObjectReadsHourly]) -> None:
        hour = floor_hour(hour)
        with transaction.atomic():
            R2ObjectReadsHourly.objects.filter(hour=hour).delete()
            # Upsert: a run that overlaps this one (a redelivered task) may have written the same hour after
            # the delete above; its rows hold the same counts (Sentry 168814668).
            R2ObjectReadsHourly.objects.bulk_create(
                rows,
                update_conflicts=True,
                unique_fields=["hour", "object_key"],
                update_fields=["asset_id", "reads", "edge_requests"],
            )
            state, _ = UsageImportState.objects.select_for_update().get_or_create(key=R2_RECONCILIATION_JOB)
            if state.watermark is None or hour + _HOUR > state.watermark:
                state.watermark = hour + _HOUR
                state.save(update_fields=["watermark", "updated_at"])

    # -- job state ------------------------------------------------------------
    def try_lock(self, job: str) -> bool:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_try_advisory_lock(%s)", [_LOCK_IDS[job]])
            return bool(cursor.fetchone()[0])

    def unlock(self, job: str) -> None:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_advisory_unlock(%s)", [_LOCK_IDS[job]])

    def try_transaction_locks(self, jobs: Collection[str]) -> bool:
        """Take these jobs' locks until the current transaction ends; False when any of them is busy.

        For work behind a transaction pooler, where a session lock (`try_lock`) can stay on a server
        connection the job no longer has. For the same reason a lock held by our own connection counts
        as busy: it can be the session lock of another job, and Postgres would grant it to us again.
        So call this once per transaction.

        After False some locks may be held: roll the transaction back.
        """
        if not connection.in_atomic_block:
            raise transaction.TransactionManagementError("try_transaction_locks needs an open transaction.")
        lock_ids = [_LOCK_IDS[job] for job in jobs]
        if self._any_lock_held(lock_ids):
            return False
        with connection.cursor() as cursor:
            for lock_id in lock_ids:
                cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [lock_id])
                if not cursor.fetchone()[0]:
                    return False
        return True

    def _any_lock_held(self, lock_ids: list[int]) -> bool:
        """Whether any server connection, ours included, holds one of these advisory locks."""
        with connection.cursor() as cursor:
            cursor.execute(_LOCK_HELD_SQL, [lock_ids])
            return bool(cursor.fetchone()[0])

    def get_state(self, key: str) -> UsageImportState:
        state, _ = UsageImportState.objects.get_or_create(key=key)
        return state

    def set_cursor(self, key: str, cursor: int, *, traffic_cursor: int) -> None:
        UsageImportState.objects.update_or_create(
            key=key, defaults={"cursor": cursor, "traffic_cursor": traffic_cursor}
        )

    def get_watermark(self, key: str) -> datetime | None:
        return UsageImportState.objects.filter(key=key).values_list("watermark", flat=True).first()

    def set_watermark(self, key: str, value: datetime) -> None:
        UsageImportState.objects.update_or_create(key=key, defaults={"watermark": value})

    def record_run(self, key: str, now: datetime, error: str) -> None:
        UsageImportState.objects.update_or_create(key=key, defaults={"last_run_at": now, "last_error": error})
