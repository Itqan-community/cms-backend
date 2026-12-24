"""Public app slugs used to attribute traffic to the API key that produced it."""

from collections.abc import Iterable
from datetime import UTC, date, datetime, time
import re
import secrets

from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import OuterRef, Subquery
from django.utils.text import slugify
from django.utils.translation import gettext as _

from apps.core.ninja_utils.errors import ItqanError
from apps.usage_tracking.models import TrafficDaily, TrafficHourly, UsageApp

_SLUG_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{1,38})[a-z0-9]$")
_BASE_MAX = 34  # leaves room for "-xxxx"
# Public-API requests with a warm response cache make no DB queries; keep the slug lookup cached too.
_SLUG_CACHE_TTL = 24 * 3600
_CREATE_ATTEMPTS = 5


def _slug_cache_key(api_key_id: str) -> str:
    return f"usage_app_slug:{api_key_id}"


def unique_slug(name: str) -> str:
    base = slugify(name).replace("_", "-")[:_BASE_MAX].strip("-") or "app"
    if len(base) < 3:
        base = f"app-{base}" if base != "app" else base
    candidate = base
    while UsageApp.objects.filter(slug=candidate).exists():
        candidate = f"{base}-{secrets.token_hex(2)}"
    return candidate


def app_for_key(api_key) -> UsageApp:
    for _attempt in range(_CREATE_ATTEMPTS):
        app = UsageApp.objects.filter(api_key=api_key).first()
        if app is not None:
            return app
        try:
            # A concurrent request can take the slug (or create this key's app) between the check
            # and the insert; the savepoint keeps the caller's transaction usable for the retry.
            with transaction.atomic():
                return UsageApp.objects.create(
                    api_key=api_key, user_id=api_key.user_id, name=api_key.name, slug=unique_slug(api_key.name)
                )
        except IntegrityError:
            continue
    raise RuntimeError(f"could not create a usage app for API key {api_key.pk}")


def slug_for_key(api_key) -> str:
    key = _slug_cache_key(api_key.id)
    slug = cache.get(key)
    if slug is None:
        slug = app_for_key(api_key).slug
        cache.set(key, slug, _SLUG_CACHE_TTL)
    return slug


def set_app_slug(api_key, slug: str) -> UsageApp:
    slug = slug.strip().lower()
    if not _SLUG_RE.match(slug):
        raise ItqanError(
            "invalid_app_slug",
            _("App slug must be 3-40 lowercase letters, digits or hyphens, and start and end with a letter or digit."),
            status_code=400,
        )
    app = app_for_key(api_key)
    if UsageApp.objects.filter(slug=slug).exclude(id=app.id).exists():
        raise ItqanError("app_slug_taken", _("This app slug is already taken."), status_code=400)
    app.slug = slug
    try:
        with transaction.atomic():
            app.save(update_fields=["slug", "updated_at"])
    except IntegrityError as exc:  # lost a race for the same slug
        raise ItqanError("app_slug_taken", _("This app slug is already taken."), status_code=400) from exc
    # After commit: deleting inside the transaction lets a concurrent read re-cache the old slug.
    transaction.on_commit(lambda: cache.delete(_slug_cache_key(api_key.id)))
    return app


def slug_ids(slugs: Iterable[str]) -> dict[str, int]:
    return dict(UsageApp.objects.filter(slug__in=set(slugs)).values_list("slug", "id"))


def last_traffic_annotations(app_id_ref: str) -> dict[str, Subquery]:
    """Newest hourly and daily rollup row of the app whose id is `app_id_ref` (an outer field name).

    Each is an ordered LIMIT 1, one backward probe on the (app_id, hour|day) index, so the cost does
    not grow with the rollup size.
    """
    return {
        "last_hourly": Subquery(
            TrafficHourly.objects.filter(app_id=OuterRef(app_id_ref)).order_by("-hour").values("hour")[:1]
        ),
        "last_daily": Subquery(
            TrafficDaily.objects.filter(app_id=OuterRef(app_id_ref)).order_by("-day").values("day")[:1]
        ),
    }


def combine_last_used(last_hourly: datetime | None, last_daily: date | None) -> datetime | None:
    """The later of the newest hourly row and the newest daily row (taken as midnight UTC)."""
    midnight = datetime.combine(last_daily, time.min, tzinfo=UTC) if last_daily else None
    return max((value for value in (last_hourly, midnight) if value), default=None)


def last_used_by_app(app_ids: list[int]) -> dict[int, datetime]:
    """Latest traffic per app in one query; apps without traffic are absent."""
    if not app_ids:
        return {}
    apps = UsageApp.objects.filter(id__in=app_ids).annotate(**last_traffic_annotations("id"))
    result = {app.id: combine_last_used(app.last_hourly, app.last_daily) for app in apps}
    return {app_id: value for app_id, value in result.items() if value is not None}
