"""Usage reports: one engine behind the publisher, admin, developer and public report scopes.

Additive metrics (plays, downloads, requests, ...) read the hourly/daily rollups; unique
metrics read traffic events, or the monthly uniques once the range reaches past retention.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
import csv
from dataclasses import asdict, dataclass, field
from datetime import UTC, date, datetime, timedelta
import hashlib
import json
from typing import Any, Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from django.conf import settings
from django.core.cache import cache
from django.db.models import Q, QuerySet
from django.http import HttpResponse
from django.utils.http import content_disposition_header
from django.utils.translation import get_language, gettext_lazy as _

from apps.content.models import Asset, AssetAccessRequest, CategoryChoice
from apps.core.ninja_utils.errors import ItqanError
from apps.usage_tracking.models import (
    AUDIO_KINDS,
    COUNTED_STATUSES,
    INSTALL_KINDS,
    SESSION_STATUSES,
    TrafficChannel,
    TrafficKind,
    UniqueMeasure,
    UniqueScope,
)
from apps.usage_tracking.repositories import usage_reports as repo
from apps.usage_tracking.repositories.search_events import SearchEventRepository
from apps.usage_tracking.repositories.usage_reports import Period
from apps.usage_tracking.services.search_terms import load_entities, match_entity, match_out

Metric = Literal[
    "plays",
    "downloads",
    "installs",
    "updates",
    "api_calls",
    "public_api_calls",
    "usage",
    "requests",
    "bytes",
    "unique_listeners",
    "unique_downloaders",
    "unique_end_users",
    "views",
    "listening_seconds",
]
Granularity = Literal["hour", "day", "week", "month"]
# Buckets of the charts that never go hourly (listener growth, unseen traffic).
SeriesGranularity = Literal["day", "week", "month"]

MAX_RANGE_DAYS = 3660
MAX_HOURLY_DAYS = 31
# Longer daily series are unreadable; weekly or monthly buckets cover them.
MAX_DAILY_DAYS = 186
EARLIEST_START_DATE = date(2000, 1, 1)
# Leaves room for "end of day" / "next month" arithmetic without overflowing `date.max`.
LATEST_END_DATE = date(9999, 11, 30)

DOWNLOAD_KINDS: tuple[str, ...] = (TrafficKind.VERSION_FILE, TrafficKind.GALLERY_DOWNLOAD)
# The quran-pm CLI's package registry: the calls behind an install, counted by `installs`/`updates`.
REGISTRY_CALLS = Q(kind=TrafficKind.API_CALL, endpoint__startswith="/packages/")
# The file a CLI install downloads after resolving it.
CLI_FILE_DOWNLOADS = Q(kind=TrafficKind.VERSION_FILE, channel=TrafficChannel.CLI)
# A registry resolve from another client (a script calling /packages/ without the CLI) still records
# an install, and its file download carries the same non-CLI channel. That use counts by its file.
NON_CLI_INSTALLS = Q(kind__in=(TrafficKind.CLI_INSTALL, TrafficKind.CLI_UPDATE)) & ~Q(channel=TrafficChannel.CLI)
# Calls from publishers' own sites: one page view makes several, and search bots crawling those sites
# look like normal calls, so they are API calls but not uses of the content.
PUBLISHER_SITE_CALLS = Q(kind=TrafficKind.API_CALL, channel=TrafficChannel.PUBLISHER_SITE)
# Downloads and installs, each use once: a CLI install's file is part of the install, and an install
# from another client counts by its file download (as in the `usage` metric).
DOWNLOADS_AND_INSTALLS = repo.kinds_q((*DOWNLOAD_KINDS, *INSTALL_KINDS)) & ~(CLI_FILE_DOWNLOADS | NON_CLI_INSTALLS)


@dataclass(frozen=True, slots=True)
class RollupMetric:
    field: str  # TrafficHourly/TrafficDaily column summed
    kinds: tuple[str, ...] | None  # None: every kind
    exclude: Q | None = None  # rows of those kinds left out

    def q(self) -> Q:
        q = repo.kinds_q(self.kinds)
        return q & ~self.exclude if self.exclude is not None else q


@dataclass(frozen=True, slots=True)
class UniqueMetric:
    kinds: tuple[str, ...]
    statuses: tuple[str, ...]
    identity: str  # TrafficEvent column counted distinct
    measure: str  # TrafficMonthlyUniques.measure


ROLLUP_METRICS: dict[str, RollupMetric] = {
    "plays": RollupMetric("sessions", tuple(AUDIO_KINDS)),
    "downloads": RollupMetric("sessions", DOWNLOAD_KINDS),
    "installs": RollupMetric("sessions", (TrafficKind.CLI_INSTALL,)),
    "updates": RollupMetric("sessions", (TrafficKind.CLI_UPDATE,)),
    "api_calls": RollupMetric("sessions", (TrafficKind.API_CALL,)),
    "public_api_calls": RollupMetric("sessions", (TrafficKind.API_CALL,), exclude=REGISTRY_CALLS),
    # Every use of the content once: a CLI install's registry calls and file are part of the install;
    # an install from another client counts by its file download instead. Publisher-site calls are left out.
    "usage": RollupMetric(
        "sessions", None, exclude=REGISTRY_CALLS | CLI_FILE_DOWNLOADS | NON_CLI_INSTALLS | PUBLISHER_SITE_CALLS
    ),
    "views": RollupMetric("sessions", (TrafficKind.VIEW,)),
    "requests": RollupMetric("requests", None),
    "bytes": RollupMetric("bytes", None),
    "listening_seconds": RollupMetric("listened_seconds", tuple(AUDIO_KINDS)),
}
UNIQUE_METRICS: dict[str, UniqueMetric] = {
    "unique_listeners": UniqueMetric(
        tuple(AUDIO_KINDS), tuple(SESSION_STATUSES), "listener_id", UniqueMeasure.LISTENERS
    ),
    "unique_downloaders": UniqueMetric(
        DOWNLOAD_KINDS, tuple(SESSION_STATUSES), "listener_id", UniqueMeasure.DOWNLOADERS
    ),
    "unique_end_users": UniqueMetric(
        (TrafficKind.API_CALL,), tuple(COUNTED_STATUSES), "end_user_id", UniqueMeasure.END_USERS
    ),
}

METRIC_DEFINITIONS = {
    "plays": _(
        "A listener's first request for an audio file after at least 5 minutes without one. "
        "Seeking and buffering inside a play are not counted again."
    ),
    "downloads": _("Version files and gallery downloads, counted like plays: repeats within 5 minutes count once."),
    "installs": _(
        "Packages installed with the quran-pm CLI, once per installation, version and day. "
        "Installs of another version than the installation had before count as updates."
    ),
    "updates": _(
        "quran-pm CLI installs of another version than the installation had before, "
        "once per installation, version and day."
    ),
    "api_calls": _(
        "Successful API calls for this content, from the public API and from publisher sites, "
        "including responses served from the CDN cache."
    ),
    "public_api_calls": _("Public API and publisher site calls, without the quran-pm CLI's package registry calls."),
    "usage": _(
        "Every use of the content: plays, downloads, CLI installs and updates, public API calls and gallery views. "
        "Calls from publisher sites are not included."
    ),
    "views": _("Asset pages opened by signed-in users in the gallery."),
    "requests": _("Every successful request for an asset file or API route, including partial requests."),
    "bytes": _("Bytes delivered to clients."),
    "unique_listeners": _("Distinct devices and networks that played audio in the period (estimate)."),
    "unique_downloaders": _("Distinct devices and networks that downloaded files in the period (estimate)."),
    "unique_end_users": _("Distinct end users reported by apps through the X-External-User-Id header."),
    "listening_seconds": _(
        "Seconds of audio delivered, from the bytes sent and each file's length (estimate). "
        "Apps that download a whole file before playing count its full length."
    ),
}

DISCLAIMERS = {
    "lower_bound": _(
        "Counts are lower bounds: apps and browsers cache files locally and some content is re-hosted, "
        "so that usage never reaches Fanar."
    ),
    "uniques_estimated": _(
        "Unique counts are estimates: people sharing a network may count as one, "
        "and one person on several networks may count more than once."
    ),
    "hourly_delay": _("Reports are updated hourly; the latest hours may still be incomplete."),
}


@dataclass(frozen=True, slots=True)
class ReportFilters:
    start_date: date
    end_date: date
    asset_id: int | None = None
    category: str | None = None
    kind: str | None = None
    channel: str | None = None
    platform: str | None = None
    app: int | None = None
    country: str | None = None
    language: str | None = None
    version_id: int | None = None
    surah: int | None = None
    reciter_id: int | None = None
    riwayah_id: int | None = None
    qiraah_id: int | None = None


def range_days(start: date, end: date) -> int:
    return (end - start).days + 1


def validate_filters(filters: ReportFilters, *, granularity: str = "day") -> None:
    if filters.end_date < filters.start_date:
        raise ItqanError("invalid_range", _("The end date must not be before the start date."), 400)
    if filters.start_date < EARLIEST_START_DATE or filters.end_date > LATEST_END_DATE:
        raise ItqanError("invalid_range", _("The dates are out of the supported range."), 400)
    days = range_days(filters.start_date, filters.end_date)
    if days > MAX_RANGE_DAYS:
        raise ItqanError(
            "range_too_large",
            _("Reports are limited to {days} days per request.").format(days=MAX_RANGE_DAYS),
            400,
        )
    if granularity == "hour" and days > MAX_HOURLY_DAYS:
        raise ItqanError(
            "range_too_large",
            _("Hourly reports are limited to {days} days.").format(days=MAX_HOURLY_DAYS),
            400,
        )


def check_granularity(filters: ReportFilters, granularity: str) -> None:
    """Reject series buckets too fine for the range (the CSV export accepts any day range)."""
    if granularity == "day" and range_days(filters.start_date, filters.end_date) > MAX_DAILY_DAYS:
        raise ItqanError(
            "invalid_granularity",
            _("Daily series are limited to {days} days. Choose weekly or monthly buckets.").format(days=MAX_DAILY_DAYS),
            400,
        )


def metric_kinds(metric: str) -> tuple[str, ...] | None:
    if metric in UNIQUE_METRICS:
        return UNIQUE_METRICS[metric].kinds
    return ROLLUP_METRICS[metric].kinds


def check_metric_kind(metric: str, filters: ReportFilters) -> None:
    kinds = metric_kinds(metric)
    if filters.kind and kinds is not None and filters.kind not in kinds:
        raise ItqanError(
            "invalid_metric_for_kind",
            _("The metric {metric} does not apply to {kind} traffic.").format(metric=metric, kind=filters.kind),
            400,
        )


def previous_period(start: date, end: date) -> tuple[date, date]:
    length = timedelta(days=range_days(start, end))
    return start - length, end - length


def parse_tz(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise ItqanError("invalid_timezone", _("Unknown time zone."), 400) from None


# ---------------------------------------------------------------------------------------------
# Scopes
# ---------------------------------------------------------------------------------------------

SPLIT_DIMENSIONS = frozenset(repo.DIMENSION_COLUMNS) | {"reciter", "riwayah", "qiraah"}
BREAKDOWN_DIMENSIONS = SPLIT_DIMENSIONS | {"hour_of_week"}
ADMIN_DIMENSIONS = BREAKDOWN_DIMENSIONS | {"publisher"}
PRIVACY_FLOOR = 3
# Series key of the folded rest when splitting; cannot clash with a real value (channel "other").
OTHER_KEY = "__other__"
# Kinds whose sessions make an app "integrating" (spec §8). CLI installs and updates count when the
# CLI sent the app's API key (`quran-pm login`), the only way text assets show which app uses them.
APP_KINDS: tuple[str, ...] = (*AUDIO_KINDS, *DOWNLOAD_KINDS, *INSTALL_KINDS, TrafficKind.API_CALL)


@dataclass(frozen=True)
class ReportScope:
    """Who is asking and what they may see."""

    name: str  # "publisher" | "admin" | "developer"
    cache_key: str
    assets: QuerySet | None = None  # visible assets (None: every row, assigned to an asset or not)
    app_ids: tuple[int, ...] | None = None  # visible apps (None: any)
    publisher_ids: tuple[int, ...] | None = None  # for monthly uniques (None: all publishers)
    privacy_floor: bool = False
    dimensions: frozenset[str] = field(default=BREAKDOWN_DIMENSIONS)

    def q(self) -> Q:
        q = Q()
        if self.assets is not None:
            q &= Q(asset_id__in=self.assets.values("id"))
        if self.app_ids is not None:
            q &= Q(app_id__in=list(self.app_ids))
        return q


def admin_scope(publisher_id: int | None) -> ReportScope:
    if publisher_id is None:
        return ReportScope(name="admin", cache_key="all", dimensions=ADMIN_DIMENSIONS)
    return ReportScope(
        name="admin",
        cache_key=f"publisher:{publisher_id}",
        assets=Asset.objects.filter(publisher_id=publisher_id),
        publisher_ids=(publisher_id,),
        dimensions=ADMIN_DIMENSIONS,
    )


def publisher_scope(assets: QuerySet, publisher_ids: tuple[int, ...] | None) -> ReportScope:
    """`publisher_ids=None` means every publisher (Itqan staff without `X-Tenant`)."""
    key = "all" if publisher_ids is None else ",".join(map(str, sorted(publisher_ids)))
    return ReportScope(name="publisher", cache_key=key, assets=assets, publisher_ids=publisher_ids)


def developer_scope(user_id: int, app_ids: tuple[int, ...]) -> ReportScope:
    return ReportScope(
        name="developer",
        cache_key=f"user:{user_id}:{','.join(map(str, sorted(app_ids)))}",
        app_ids=app_ids,
        privacy_floor=True,
    )


# ---------------------------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------------------------


def cache_seconds() -> int:
    return settings.USAGE_REPORTS_CACHE_SECONDS


def cached(namespace: str, identity: list[Any], compute: Callable[[], Any], seconds: int | None = None) -> Any:
    """Cache `compute()` under every value that shapes the response, including the language."""
    seconds = cache_seconds() if seconds is None else seconds
    if seconds <= 0:
        return compute()
    raw = json.dumps([namespace, get_language(), identity], default=str, sort_keys=True)
    key = f"usage-report:v2:{namespace}:{hashlib.sha256(raw.encode()).hexdigest()}"
    value = cache.get(key)
    if value is None:
        value = compute()
        cache.set(key, value, seconds)
    return value


def _cached(scope: ReportScope, report: str, params: dict[str, Any], compute: Callable[[], Any]) -> Any:
    return cached(report, [scope.name, scope.cache_key, params], compute)


def retention_cutoff(today: date | None = None) -> date:
    """First day still kept in `TrafficEvent` (the nightly purge keeps whole months)."""
    month = (today or datetime.now(UTC).date()).replace(day=1)
    years, index = divmod(month.month - 1 - settings.USAGE_EVENT_RETENTION_MONTHS, 12)
    return date(month.year + years, index + 1, 1)


def _filters_q(filters: ReportFilters) -> Q:
    q = Q()
    if filters.asset_id is not None:
        q &= Q(asset_id=filters.asset_id)
    if filters.category:
        q &= Q(asset_id__in=Asset.objects.filter(category=filters.category).values("id"))
    for value, column in (
        (filters.reciter_id, "reciter_id"),
        (filters.riwayah_id, "riwayah_id"),
        (filters.qiraah_id, "qiraah_id"),
    ):
        if value is not None:
            q &= Q(asset_id__in=Asset.objects.filter(**{column: value}).values("id"))
    for value, column in (
        (filters.kind, "kind"),
        (filters.channel, "channel"),
        (filters.platform, "platform"),
        (filters.app, "app_id"),
        (filters.country, "country"),
        (filters.language, "language"),
        (filters.version_id, "asset_version_id"),
        (filters.surah, "surah"),
    ):
        if value is not None and value != "":
            q &= Q(**{column: value})
    return q


def _base_q(scope: ReportScope, filters: ReportFilters) -> Q:
    return scope.q() & _filters_q(filters)


def check_scope(scope: ReportScope, filters: ReportFilters) -> str | None:
    """Reject filters outside the scope; returns the filtered asset's category, if any."""
    category = None
    if filters.asset_id is not None:
        assets = scope.assets if scope.assets is not None else Asset.objects.all()
        category = assets.filter(id=filters.asset_id).values_list("category", flat=True).first()
        if category is None and scope.assets is not None:
            raise ItqanError("asset_not_found", _("Asset does not exist."), 404)
    if filters.app is not None and scope.app_ids is not None and filters.app not in scope.app_ids:
        raise ItqanError("app_not_found", _("App does not exist."), 404)
    return category


def check_dimension(scope: ReportScope, dimension: str | None, allowed: frozenset[str]) -> None:
    if dimension is not None and (dimension not in allowed or dimension not in scope.dimensions):
        raise ItqanError("invalid_dimension", _("This report cannot be split by {name}.").format(name=dimension), 400)


def _change(value: int | None, previous: int | None) -> float | None:
    if value is None or not previous:
        return None
    return round((value - previous) / previous, 4)


def _unique_spec(metric: str) -> tuple[tuple[str, ...], tuple[str, ...], str]:
    spec = UNIQUE_METRICS[metric]
    return spec.kinds, spec.statuses, spec.identity


def _monthly_scope(scope: ReportScope, filters: ReportFilters) -> tuple[str, tuple[int, ...] | None] | None:
    """The stored monthly-uniques scope matching these filters, or None when none matches."""
    others = asdict(filters)
    for name in ("start_date", "end_date", "asset_id", "app"):
        others.pop(name)
    if any(value not in (None, "") for value in others.values()):
        return None
    if filters.asset_id is not None:
        # Asset uniques count every app's listeners; no stored scope is per asset *and* app.
        if filters.app is not None or scope.app_ids is not None:
            return None
        return UniqueScope.ASSET, (filters.asset_id,)
    if filters.app is not None:
        return UniqueScope.APP, (filters.app,)
    if scope.app_ids is not None:
        return UniqueScope.APP, scope.app_ids
    if scope.publisher_ids is not None:
        return UniqueScope.PUBLISHER, scope.publisher_ids
    if scope.assets is not None:
        return None
    return UniqueScope.ALL, (0,)


def _period_uniques(
    scope: ReportScope, filters: ReportFilters, base_q: Q, periods: dict[str, Period]
) -> tuple[dict[str, dict[str, int | None]], dict[str, str]]:
    """Unique metrics per period, and how each period was counted."""
    cutoff = retention_cutoff()
    exact = {name: period for name, period in periods.items() if period.start >= cutoff}
    specs = {metric: _unique_spec(metric) for metric in UNIQUE_METRICS}
    values: dict[str, dict[str, int | None]] = dict(repo.unique_totals(base_q, exact, specs))
    basis = dict.fromkeys(exact, "events")
    monthly = _monthly_scope(scope, filters)
    for name, period in periods.items():
        if name in exact:
            continue
        if monthly is None:
            values[name] = dict.fromkeys(UNIQUE_METRICS)
            basis[name] = "unavailable"
            continue
        values[name] = {
            metric: sum(repo.monthly_uniques(*monthly, spec.measure, period.start, period.end).values())
            for metric, spec in UNIQUE_METRICS.items()
        }
        basis[name] = "monthly"
    return values, basis


def disclaimers() -> list[dict[str, str]]:
    return [{"code": code, "text": str(text)} for code, text in DISCLAIMERS.items()]


def _labels(dimension: str, keys: list[str]) -> dict[str, str]:
    if dimension not in ("asset", "app", "publisher", "version", "reciter", "riwayah", "qiraah"):
        return {}
    raw = [int(key) for key in keys if key.isdigit()]
    return {str(key): label for key, label in repo.labels(dimension, raw).items()}


# ---------------------------------------------------------------------------------------------
# Summary
# ---------------------------------------------------------------------------------------------


def summary(scope: ReportScope, filters: ReportFilters) -> dict[str, Any]:
    validate_filters(filters)
    category = check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        base_q = _base_q(scope, filters)
        previous = Period(*previous_period(filters.start_date, filters.end_date))
        periods = {"current": Period(filters.start_date, filters.end_date), "previous": previous}
        totals = repo.rollup_totals(
            base_q,
            periods,
            {metric: (spec.field, spec.q()) for metric, spec in ROLLUP_METRICS.items()},
            APP_KINDS,
            TrafficChannel.APP_UNIDENTIFIED,
        )
        uniques, basis = _period_uniques(scope, filters, base_q, periods)
        metrics = {}
        for metric in METRIC_DEFINITIONS:
            source = uniques if metric in UNIQUE_METRICS else totals
            value, before = source["current"].get(metric), source["previous"].get(metric)
            if metric in UNIQUE_METRICS and basis["previous"] != basis["current"]:
                before = None  # exact and month-summed uniques are not comparable
            metrics[metric] = {"value": value, "previous": before, "change": _change(value, before)}
        apps_now, apps_before = totals["current"]["apps"], totals["previous"]["apps"]
        return {
            "period": {"start_date": filters.start_date, "end_date": filters.end_date},
            "previous_period": {"start_date": previous.start, "end_date": previous.end},
            "metrics": metrics,
            "integrating_apps": {"value": apps_now, "previous": apps_before, "change": _change(apps_now, apps_before)},
            "unidentified_apps": totals["current"]["unidentified"] > 0,
            "latest_version_share": _latest_version_share(base_q, filters, category),
            "uniques_basis": basis["current"],
            "definitions": {metric: str(text) for metric, text in METRIC_DEFINITIONS.items()},
            "disclaimers": disclaimers(),
            "data_updated_at": repo.data_updated_at(),
        }

    return _cached(scope, "summary", asdict(filters), compute)


def _latest_version_share(base_q: Q, filters: ReportFilters, category: str | None) -> float | None:
    """Share of downloads + installs (each use once) on the versions consumers are served now (one asset only)."""
    if filters.asset_id is None or category is None:
        return None
    latest = repo.latest_version_ids(filters.asset_id, category)
    sessions = repo.version_sessions(base_q, Period(filters.start_date, filters.end_date), DOWNLOADS_AND_INSTALLS)
    total = sum(value for version, value in sessions.items() if version is not None)
    if not total:
        return None
    return round(sum(value for version, value in sessions.items() if version in latest) / total, 4)


# ---------------------------------------------------------------------------------------------
# Timeseries
# ---------------------------------------------------------------------------------------------

Bucket = date | datetime


def bucket_starts(start: date, end: date, granularity: str) -> list[Bucket]:
    if granularity == "hour":
        first = repo.day_start(start)
        return [first + timedelta(hours=offset) for offset in range(range_days(start, end) * 24)]
    if granularity == "day":
        return [start + timedelta(days=offset) for offset in range(range_days(start, end))]
    buckets: list[Bucket] = []
    if granularity == "week":
        current = start - timedelta(days=start.weekday())
        while current <= end:
            buckets.append(current)
            current += timedelta(days=7)
        return buckets
    current = start.replace(day=1)
    while current <= end:
        buckets.append(current)
        current = (current + timedelta(days=32)).replace(day=1)
    return buckets


def partial_buckets(start: date, end: date, granularity: str, buckets: list[Bucket]) -> list[str]:
    """Week (ISO, Monday to Sunday) and month buckets the range cuts: only the first and last can be."""
    if granularity not in ("week", "month") or not buckets:
        return []
    if granularity == "week":
        first_cut = start.weekday() != 0
        last_cut = end.weekday() != 6
    else:
        first_cut = start.day != 1
        last_cut = (end + timedelta(days=1)).day != 1
    partial = []
    if first_cut:
        partial.append(buckets[0].isoformat())
    if last_cut and (len(buckets) > 1 or not first_cut):
        partial.append(buckets[-1].isoformat())
    return partial


def _points(buckets: list[Bucket], values: dict[Any, int | None]) -> list[dict[str, Any]]:
    return [{"t": bucket.isoformat(), "value": values.get(bucket, 0)} for bucket in buckets]


def _bucket_day(bucket: Bucket) -> date:
    return bucket.date() if isinstance(bucket, datetime) else bucket


def _total_values(
    scope: ReportScope,
    filters: ReportFilters,
    base_q: Q,
    metric: str,
    granularity: str,
    period: Period,
    buckets: list[Bucket],
) -> dict[Any, int | None]:
    if metric not in UNIQUE_METRICS:
        spec = ROLLUP_METRICS[metric]
        rows = repo.rollup_series(base_q, period, spec.field, spec.q(), granularity, None)
        return {bucket: value for bucket, _key, value in rows}
    # Unique metrics: exact distincts inside retention; monthly uniques (month buckets) or None before.
    cutoff = retention_cutoff()
    values: dict[Any, int | None] = {}
    if period.end >= cutoff:
        exact = Period(max(period.start, cutoff), period.end)
        for bucket, _key, value in repo.unique_series(base_q, exact, _unique_spec(metric), granularity):
            values[bucket] = value
    old = [bucket for bucket in buckets if _bucket_day(bucket) < cutoff]
    if old:
        monthly = _monthly_scope(scope, filters) if granularity == "month" else None
        stored = (
            repo.monthly_uniques(*monthly, UNIQUE_METRICS[metric].measure, period.start, period.end) if monthly else {}
        )
        for bucket in old:
            values[bucket] = stored.get(bucket, 0) if monthly else None
    return values


def _split_series(
    base_q: Q,
    metric: str,
    granularity: str,
    split_by: str,
    top: int,
    period: Period,
    buckets: list[Bucket],
) -> list[dict[str, Any]]:
    """Top-N keys by range total, plus OTHER_KEY (a true distinct over the rest for unique metrics)."""
    by_key: dict[str, dict[Any, int]] = defaultdict(dict)
    if metric in UNIQUE_METRICS:
        spec = _unique_spec(metric)
        groups = repo.unique_groups(base_q, period, spec, split_by, UTC)
        ranked = sorted(groups, key=lambda key: (-groups[key][1], key))
        top_keys, has_rest = ranked[:top], len(ranked) > top
        raw_top = [groups[key][0] for key in top_keys]
        for bucket, key, value in repo.unique_series(base_q, period, spec, granularity, split_by, only_keys=raw_top):
            by_key[key][bucket] = value
        if has_rest:
            for bucket, _key, value in repo.unique_series(
                base_q, period, spec, granularity, split_by, exclude_keys=raw_top, group=False
            ):
                by_key[OTHER_KEY][bucket] = value
    else:
        rollup = ROLLUP_METRICS[metric]
        rows = repo.rollup_series(base_q, period, rollup.field, rollup.q(), granularity, split_by)
        totals: dict[str, int] = defaultdict(int)
        for _bucket, key, value in rows:
            totals[key] += value
        ranked = sorted(totals, key=lambda key: (-totals[key], key))
        top_keys, has_rest = ranked[:top], len(ranked) > top
        kept = set(top_keys)
        for bucket, key, value in rows:
            target = key if key in kept else OTHER_KEY
            by_key[target][bucket] = by_key[target].get(bucket, 0) + value
    keys = top_keys + ([OTHER_KEY] if has_rest else [])
    label_map = _labels(split_by, top_keys)
    return [{"key": key, "label": label_map.get(key), "points": _points(buckets, by_key.get(key, {}))} for key in keys]


def timeseries(
    scope: ReportScope,
    filters: ReportFilters,
    *,
    metric: str,
    granularity: str = "day",
    split_by: str | None = None,
    top: int = 8,
    compare: bool = False,
) -> dict[str, Any]:
    validate_filters(filters, granularity=granularity)
    check_granularity(filters, granularity)
    check_metric_kind(metric, filters)
    check_dimension(scope, split_by, scope.dimensions - {"hour_of_week"})
    check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        base_q = _base_q(scope, filters)
        period = Period(filters.start_date, filters.end_date)
        buckets = bucket_starts(period.start, period.end, granularity)
        if split_by:
            series = _split_series(base_q, metric, granularity, split_by, top, period, buckets)
        else:
            values = _total_values(scope, filters, base_q, metric, granularity, period, buckets)
            series = [{"key": "all", "label": None, "points": _points(buckets, values)}]
        previous = None
        if compare:
            before = Period(*previous_period(period.start, period.end))
            before_buckets = bucket_starts(before.start, before.end, granularity)
            previous = _points(
                before_buckets, _total_values(scope, filters, base_q, metric, granularity, before, before_buckets)
            )
        return {
            "metric": metric,
            "granularity": granularity,
            "partial_buckets": partial_buckets(period.start, period.end, granularity, buckets),
            "series": series,
            "previous": previous,
            "data_updated_at": repo.data_updated_at(),
        }

    params = {**asdict(filters), "metric": metric, "g": granularity, "split": split_by, "top": top, "cmp": compare}
    return _cached(scope, "timeseries", params, compute)


# ---------------------------------------------------------------------------------------------
# Breakdown
# ---------------------------------------------------------------------------------------------


def _groups(
    base_q: Q,
    period: Period,
    metric: str,
    by: str,
    zone: ZoneInfo,
    limit: int | None = None,
    only_keys: list[Any] | None = None,
) -> dict[str, tuple[Any, int]]:
    if metric in UNIQUE_METRICS:
        return repo.unique_groups(base_q, period, _unique_spec(metric), by, zone, limit=limit, only_keys=only_keys)
    spec = ROLLUP_METRICS[metric]
    groups = repo.rollup_groups(base_q, period, spec.field, spec.q(), by, zone)
    if only_keys is not None:
        wanted = set(only_keys)
        groups = {key: value for key, value in groups.items() if value[0] in wanted}
    return groups


def breakdown(
    scope: ReportScope,
    filters: ReportFilters,
    *,
    metric: str,
    by: str,
    limit: int = 10,
    compare: bool = False,
    tz: str = "UTC",
    order: str = "value",
) -> dict[str, Any]:
    """`order="growth"` ranks by current − previous (largest first) and implies `compare`."""
    validate_filters(filters)
    check_metric_kind(metric, filters)
    check_dimension(scope, by, scope.dimensions)
    zone = parse_tz(tz)
    check_scope(scope, filters)
    if order == "growth" and by == "hour_of_week":
        raise ItqanError("invalid_dimension", _("The hour-of-week breakdown cannot be ordered by growth."), 400)
    by_growth = order == "growth"
    compare = compare or by_growth

    def compute() -> dict[str, Any]:
        base_q = _base_q(scope, filters)
        period = Period(filters.start_date, filters.end_date)
        is_unique = metric in UNIQUE_METRICS
        top_only = is_unique and by != "hour_of_week" and not by_growth
        groups = _groups(base_q, period, metric, by, zone, limit=limit if top_only else None)
        before: dict[str, tuple[Any, int]] = {}
        if by_growth:
            # Every previous value is needed to rank, including keys absent from this period.
            before = _groups(base_q, Period(*previous_period(period.start, period.end)), metric, by, zone)
            for key, (raw, _value) in before.items():
                groups.setdefault(key, (raw, 0))
            ranked = sorted(groups, key=lambda key: (-(groups[key][1] - before.get(key, (None, 0))[1]), key))[:limit]
        elif by == "hour_of_week":
            ranked = sorted(groups, key=lambda key: tuple(int(part) for part in key.split("-")))
        else:
            ranked = sorted(groups, key=lambda key: (-groups[key][1], key))[:limit]
        if compare and ranked and not by_growth:
            before = _groups(
                base_q,
                Period(*previous_period(period.start, period.end)),
                metric,
                by,
                zone,
                only_keys=[groups[key][0] for key in ranked],
            )
        total = None if is_unique else sum(value for _raw, value in groups.values())
        other = None
        if total is not None and by != "hour_of_week":
            other = total - sum(groups[key][1] for key in ranked)
        label_map = _labels(by, ranked)
        items: list[dict[str, Any]] = [
            {
                "key": key,
                "label": label_map.get(key),
                "value": groups[key][1],
                "previous": before.get(key, (None, 0))[1] if compare else None,
            }
            for key in ranked
        ]
        if scope.privacy_floor:
            # Count listeners over the rows the value is built from, exclusions included.
            spec = ROLLUP_METRICS.get(metric)
            listener_q = base_q & ~spec.exclude if spec is not None and spec.exclude is not None else base_q
            listeners = repo.listeners_per_group(listener_q, period, metric_kinds(metric), by, zone)
            listeners_before = (
                repo.listeners_per_group(
                    listener_q, Period(*previous_period(period.start, period.end)), metric_kinds(metric), by, zone
                )
                if compare
                else {}
            )
            for item in items:
                if listeners.get(item["key"], 0) < PRIVACY_FLOOR:
                    item["value"] = f"<{PRIVACY_FLOOR}"
                    item["previous"] = None
                elif compare and listeners_before.get(item["key"], 0) < PRIVACY_FLOOR:
                    item["previous"] = None
            # Total minus the visible values would reveal the hidden ones.
            other = total = None
        return {
            "metric": metric,
            "by": by,
            "items": items,
            "other": other,
            "total": total,
            "data_updated_at": repo.data_updated_at(),
        }

    params = {**asdict(filters), "metric": metric, "by": by, "limit": limit, "cmp": compare, "tz": tz, "order": order}
    return _cached(scope, "breakdown", params, compute)


# ---------------------------------------------------------------------------------------------
# Listener growth, cohorts and spread (recitations; traffic events only, so within retention)
# ---------------------------------------------------------------------------------------------

MAX_COHORT_DAYS = 26 * 7
FIRST_SEEN_DIMENSIONS = ("country", "app")
_LISTENERS = UNIQUE_METRICS["unique_listeners"]


def _clamp_to_retention(filters: ReportFilters) -> tuple[Period, date | None]:
    """The requested period starting no earlier than the retention cutoff, and the cutoff when clamped."""
    cutoff = retention_cutoff()
    if filters.end_date < cutoff:
        raise ItqanError(
            "range_before_retention",
            _("Listener reports only cover the last {months} months.").format(
                months=settings.USAGE_EVENT_RETENTION_MONTHS
            ),
            400,
        )
    if filters.start_date >= cutoff:
        return Period(filters.start_date, filters.end_date), None
    return Period(cutoff, filters.end_date), cutoff


def listeners(scope: ReportScope, filters: ReportFilters, *, granularity: str = "day") -> dict[str, Any]:
    """New, returning and cumulative listeners per day, week or month.

    First seen counts from the retention cutoff, so listeners active before it look new.
    """
    validate_filters(filters)
    check_granularity(filters, granularity)
    check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        base_q = _base_q(scope, filters)
        period, clamped = _clamp_to_retention(filters)
        cutoff = retention_cutoff()
        buckets = bucket_starts(period.start, period.end, granularity)
        before, new = repo.new_listeners(base_q, cutoff, period, _LISTENERS.kinds, _LISTENERS.statuses, granularity)
        active = {
            bucket: value
            for bucket, _key, value in repo.unique_series(base_q, period, _unique_spec("unique_listeners"), granularity)
        }
        points = []
        cumulative = before
        for bucket in buckets:
            fresh = new.get(bucket, 0)
            cumulative += fresh
            points.append(
                {
                    "t": bucket.isoformat(),
                    "new": fresh,
                    "returning": max(active.get(bucket, 0) - fresh, 0),
                    "cumulative": cumulative,
                }
            )
        return {
            "granularity": granularity,
            "partial_buckets": partial_buckets(period.start, period.end, granularity, buckets),
            "points": points,
            "clamped_start": clamped,
            "data_updated_at": repo.data_updated_at(),
        }

    return _cached(scope, "listeners", {**asdict(filters), "g": granularity}, compute)


def cohorts(scope: ReportScope, filters: ReportFilters) -> dict[str, Any]:
    """Weekly cohorts (week first seen, inside the range) and the share of each still active per week."""
    validate_filters(filters)
    if range_days(filters.start_date, filters.end_date) > MAX_COHORT_DAYS:
        raise ItqanError(
            "range_too_large",
            _("Cohort reports are limited to {days} days.").format(days=MAX_COHORT_DAYS),
            400,
        )
    check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        period, clamped = _clamp_to_retention(filters)
        rows = repo.listener_cohorts(
            _base_q(scope, filters), retention_cutoff(), period, _LISTENERS.kinds, _LISTENERS.statuses
        )
        active: dict[date, dict[int, int]] = defaultdict(dict)
        for cohort, week, count in rows:
            active[cohort][(week - cohort).days // 7] = count
        weeks = bucket_starts(period.start, period.end, "week")
        result = []
        for cohort in weeks:
            size = active.get(cohort, {}).get(0, 0)
            if not size:
                continue
            offsets = range((weeks[-1] - cohort).days // 7 + 1)
            result.append(
                {
                    "week": cohort,
                    "size": size,
                    "retention": [round(active[cohort].get(offset, 0) / size, 4) for offset in offsets],
                }
            )
        return {"cohorts": result, "clamped_start": clamped, "data_updated_at": repo.data_updated_at()}

    return _cached(scope, "cohorts", asdict(filters), compute)


def first_seen(scope: ReportScope, filters: ReportFilters, *, by: str, limit: int = 50) -> dict[str, Any]:
    """When each country or app first played this content (since the retention cutoff), newest first."""
    validate_filters(filters)
    check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        base_q = _base_q(scope, filters)
        period, clamped = _clamp_to_retention(filters)
        rows = repo.first_seen(base_q, retention_cutoff(), period.end, _LISTENERS.kinds, _LISTENERS.statuses, by, limit)
        plays = repo.rollup_groups(base_q, period, "sessions", ROLLUP_METRICS["plays"].q(), by, UTC)
        label_map = _labels(by, [str(raw) for raw, _first in rows])
        return {
            "by": by,
            "items": [
                {
                    "key": str(raw),
                    "label": label_map.get(str(raw)),
                    "first_seen": first.date(),
                    # Unknown when the range starts before the events kept: everything looks new.
                    "new": None if clamped else first.date() >= period.start,
                    "plays": plays.get(str(raw), (raw, 0))[1],
                }
                for raw, first in rows
            ],
            "clamped_start": clamped,
            "data_updated_at": repo.data_updated_at(),
        }

    return _cached(scope, "first_seen", {**asdict(filters), "by": by, "limit": limit}, compute)


# ---------------------------------------------------------------------------------------------
# Gallery search terms and recitation coverage (spec §21.4, §21.5)
# ---------------------------------------------------------------------------------------------

SEARCH_TERMS_FLOOR = 3
COVERAGE_DEMAND_DAYS = 90
ALL_SURAHS = frozenset(range(1, 115))


def search_terms(start_date: date, end_date: date, *, zero_results: bool = False, limit: int = 50) -> dict[str, Any]:
    """Gallery searches by every visitor (not only those that found the caller's content), recorded live.

    Terms searched by fewer than `SEARCH_TERMS_FLOOR` distinct searchers are never returned.
    """
    validate_filters(ReportFilters(start_date=start_date, end_date=end_date))

    def compute() -> dict[str, Any]:
        period = Period(start_date, end_date)
        rows = SearchEventRepository().terms(
            repo.day_start(period.start),
            repo.day_start(period.end + timedelta(days=1)),
            min_searchers=SEARCH_TERMS_FLOOR,
            limit=limit,
            zero_results_only=zero_results,
        )
        entities = load_entities() if rows else []
        return {
            "items": [
                {
                    "term": row["term"],
                    "searchers": row["searchers"],
                    "searches": row["searches"],
                    "zero_results": row["zero_results"],
                    "latest_results": row["latest_results"],
                    "match": match_out(match_entity(row["term"], entities)),
                }
                for row in rows
            ]
        }

    # Every scope sees the same searches; the cache is shared.
    return cached("search_terms", [start_date, end_date, zero_results, limit], compute)


def recitation_coverage(
    scope: ReportScope,
    *,
    asset_id: int | None = None,
    reciter_id: int | None = None,
    riwayah_id: int | None = None,
    qiraah_id: int | None = None,
    incomplete_only: bool = True,
    limit: int = 50,
) -> dict[str, Any]:
    """Recitations in scope with their missing surahs, ordered by platform-wide demand, and timing coverage."""
    assets = (scope.assets if scope.assets is not None else Asset.objects.all()).filter(
        category=CategoryChoice.RECITATION
    )
    if asset_id is not None and not assets.filter(id=asset_id).exists():
        raise ItqanError("asset_not_found", _("Asset does not exist."), 404)
    for value, column in (
        (asset_id, "id"),
        (reciter_id, "reciter_id"),
        (riwayah_id, "riwayah_id"),
        (qiraah_id, "qiraah_id"),
    ):
        if value is not None:
            assets = assets.filter(**{column: value})

    def compute() -> dict[str, Any]:
        rows = repo.recitation_coverage(assets)
        if incomplete_only:
            rows = [row for row in rows if len(row["surahs"]) < len(ALL_SURAHS)]
        rows = rows[:limit]
        demand = repo.surah_plays(datetime.now(UTC).date() - timedelta(days=COVERAGE_DEMAND_DAYS)) if rows else {}
        items = []
        for row in rows:
            missing = sorted(ALL_SURAHS - set(row["surahs"]))
            items.append(
                {
                    "asset_id": row["id"],
                    "name": row["name"],
                    "surahs": len(row["surahs"]),
                    "missing": missing,
                    "missing_by_demand": sorted(missing, key=lambda surah: (-demand.get(surah, 0), surah)),
                    "timed_share": round(row["timed_tracks"] / row["tracks"], 4) if row["tracks"] else None,
                }
            )
        return {"items": items, "demand_days": COVERAGE_DEMAND_DAYS, "data_updated_at": repo.data_updated_at()}

    params = {
        "asset": asset_id,
        "reciter": reciter_id,
        "riwayah": riwayah_id,
        "qiraah": qiraah_id,
        "incomplete": incomplete_only,
        "limit": limit,
    }
    return _cached(scope, "recitation_coverage", params, compute)


# ---------------------------------------------------------------------------------------------
# Text-asset reports: CLI installs and updates per version, access requests
# ---------------------------------------------------------------------------------------------

ACCESS_REQUEST_TOP_ASSETS = 10


def cli_versions(scope: ReportScope, filters: ReportFilters, *, limit: int = 50) -> dict[str, Any]:
    """CLI installs and updates per asset version in the range, most used first."""
    validate_filters(filters)
    check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        rows = repo.install_versions(_base_q(scope, filters), Period(filters.start_date, filters.end_date), limit)
        versions = repo.version_details(row["asset_version_id"] for row in rows)
        assets = _labels("asset", [str(row["asset_id"]) for row in rows if row["asset_id"] is not None])
        items = []
        for row in rows:
            version = versions.get(row["asset_version_id"], {})
            items.append(
                {
                    "asset_id": row["asset_id"],
                    "asset": assets.get(str(row["asset_id"])),
                    "version_id": row["asset_version_id"],
                    "version": version.get("name"),
                    "language": version.get("asset_language__language"),
                    "installs": int(row["installs"]),
                    "updates": int(row["updates"]),
                }
            )
        return {"items": items, "data_updated_at": repo.data_updated_at()}

    return _cached(scope, "cli_versions", {**asdict(filters), "limit": limit}, compute)


def _access_request_q(scope: ReportScope, filters: ReportFilters) -> Q:
    q = Q()
    if scope.assets is not None:
        q &= Q(asset_id__in=scope.assets.values("id"))
    if filters.asset_id is not None:
        q &= Q(asset_id=filters.asset_id)
    if filters.category:
        q &= Q(asset__category=filters.category)
    return q


def access_requests(scope: ReportScope, filters: ReportFilters, *, granularity: str = "day") -> dict[str, Any]:
    """Access requests created in the range: total vs the previous period, statuses, buckets and top assets.

    Only the dates, asset and category apply: requests have no channel, platform, app or country.
    """
    validate_filters(filters)
    check_granularity(filters, granularity)
    check_scope(scope, filters)

    def compute() -> dict[str, Any]:
        asset_q = _access_request_q(scope, filters)
        period = Period(filters.start_date, filters.end_date)
        periods = {"current": period, "previous": Period(*previous_period(period.start, period.end))}
        counts = repo.access_request_counts(asset_q, periods)
        buckets = bucket_starts(period.start, period.end, granularity)
        series = repo.access_request_series(asset_q, period, granularity)
        value, before = counts["current"], counts["previous"]
        top = repo.access_request_assets(asset_q, period, ACCESS_REQUEST_TOP_ASSETS)
        names = _labels("asset", [str(row["asset_id"]) for row in top])
        return {
            "total": {"value": value, "previous": before, "change": _change(value, before)},
            "statuses": {status: counts[f"status_{status}"] for status in AssetAccessRequest.StatusChoice.values},
            "granularity": granularity,
            "partial_buckets": partial_buckets(period.start, period.end, granularity, buckets),
            "points": _points(buckets, series),
            "assets": [
                {"key": str(row["asset_id"]), "label": names.get(str(row["asset_id"])), "value": row["v"]}
                for row in top
            ],
        }

    return _cached(scope, "access_requests", {**asdict(filters), "g": granularity}, compute)


# ---------------------------------------------------------------------------------------------
# CSV export
# ---------------------------------------------------------------------------------------------

EXPORT_METRICS = (
    "plays",
    "downloads",
    "installs",
    "api_calls",
    "views",
    "requests",
    "bytes",
    "listening_seconds",
    "updates",  # last, so the earlier columns keep their positions
)
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _csv_text(value: object) -> str:
    """Spreadsheet-safe text: a leading formula character is escaped so names never run as formulas."""
    text = "" if value is None else str(value)
    return f"'{text}" if text.startswith(_FORMULA_PREFIXES) else text


def export_csv(scope: ReportScope, filters: ReportFilters, granularity: str = "day") -> HttpResponse:
    """Additive metrics per period and asset; unique metrics are not additive and are left out."""
    validate_filters(filters, granularity=granularity)
    check_scope(scope, filters)
    rows = repo.export_rows(
        _base_q(scope, filters),
        Period(filters.start_date, filters.end_date),
        granularity,
        {metric: (ROLLUP_METRICS[metric].field, ROLLUP_METRICS[metric].q()) for metric in EXPORT_METRICS},
    )
    details = repo.asset_details(row["asset_id"] for row in rows)
    with_publisher = scope.name == "admin"
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = content_disposition_header(
        as_attachment=True, filename=f"usage-{filters.start_date}-{filters.end_date}.csv"
    )
    writer = csv.writer(response)
    header = ["period", "asset_id", "asset", "category"]
    if with_publisher:
        header += ["publisher_id", "publisher"]
    writer.writerow(header + list(EXPORT_METRICS))
    for row in rows:
        asset = details.get(row["asset_id"], {})
        line = [
            row["bucket"].isoformat(),
            row["asset_id"] or "",
            _csv_text(asset.get("name")),
            asset.get("category", ""),
        ]
        if with_publisher:
            line += [asset.get("publisher_id") or "", _csv_text(asset.get("publisher__name"))]
        writer.writerow(line + [row[f"m_{metric}"] for metric in EXPORT_METRICS])
    return response


# ---------------------------------------------------------------------------------------------
# Admin: unseen traffic (R2 reads the edge never saw)
# ---------------------------------------------------------------------------------------------


def reconciliation(
    scope: ReportScope, start_date: date, end_date: date, limit: int = 20, granularity: str = "day"
) -> dict[str, Any]:
    filters = ReportFilters(start_date=start_date, end_date=end_date)
    validate_filters(filters)
    check_granularity(filters, granularity)

    def compute() -> dict[str, Any]:
        period = Period(start_date, end_date)
        data = repo.reconciliation(scope.q(), period, limit, granularity)

        def numbers(row: dict[str, Any]) -> dict[str, int]:
            return {"reads": int(row["m_reads"]), "edge_requests": int(row["m_edge"]), "unseen": int(row["m_unseen"])}

        by_bucket = {row["bucket"].date(): numbers(row) for row in data["days"]}
        buckets = bucket_starts(start_date, end_date, granularity)
        zero = {"reads": 0, "edge_requests": 0, "unseen": 0}
        names = _labels("asset", [str(row["asset_id"]) for row in data["assets"] if row["asset_id"] is not None])
        return {
            "total": numbers(data["total"]),
            "assets": [
                {
                    "key": "" if row["asset_id"] is None else str(row["asset_id"]),
                    "label": names.get(str(row["asset_id"])),
                    **numbers(row),
                }
                for row in data["assets"]
            ],
            "granularity": granularity,
            "partial_buckets": partial_buckets(start_date, end_date, granularity, buckets),
            "days": [{"t": bucket.isoformat(), **by_bucket.get(bucket, zero)} for bucket in buckets],
            "data_updated_at": repo.data_updated_at(),
        }

    params = {"start": start_date, "end": end_date, "limit": limit, "g": granularity}
    return _cached(scope, "reconciliation", params, compute)


# ---------------------------------------------------------------------------------------------
# Public gallery counts
# ---------------------------------------------------------------------------------------------

PUBLIC_COUNTS_CACHE_SECONDS = 3600


def round_public(value: int) -> int:
    """Floor to two significant figures (1234 -> 1200), so public numbers do not tick per request."""
    if value < 100:
        return value
    step = 10 ** (len(str(value)) - 2)
    return value // step * step


def public_counts(asset_id: int) -> dict[str, Any]:
    """All-time plays, downloads (with CLI installs, each use once) and integrating apps of one asset, rounded."""

    def compute() -> dict[str, Any]:
        totals = repo.rollup_totals(
            Q(asset_id=asset_id),
            {"all": Period(EARLIEST_START_DATE, LATEST_END_DATE)},
            {
                "plays": ("sessions", ROLLUP_METRICS["plays"].q()),
                "downloads": ("sessions", DOWNLOADS_AND_INSTALLS),
            },
            APP_KINDS,
            TrafficChannel.APP_UNIDENTIFIED,
        )["all"]
        return {
            "plays": round_public(totals["plays"]),
            "downloads": round_public(totals["downloads"]),
            "apps": round_public(totals["apps"]),
            "disclaimers": disclaimers(),
            "data_updated_at": repo.data_updated_at(),
        }

    return cached("public_counts", [asset_id], compute, PUBLIC_COUNTS_CACHE_SECONDS)
