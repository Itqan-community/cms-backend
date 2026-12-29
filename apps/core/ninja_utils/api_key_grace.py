"""Applications that may still call the public API without an API key, until the grace period ends.

These are the applications that were calling without a key when keys became mandatory and that can be
recognised by a header (Cloudflare user-agent report, 2026-11-28 to 2026-12-28). Do not add new ones:
a new application gets an API key.

The headers are self-reported, so another client can copy them. That is accepted because the exception
is temporary; `API_KEY_GRACE_LAST_DAY` is when it stops, with no deploy needed.
"""

from __future__ import annotations

from datetime import UTC, datetime
import re

from django.conf import settings
from django.http import HttpRequest

# Version numbers are left open where the name is the application's own, so an update released during
# the grace period keeps working.
_GRACE_USER_AGENTS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # OkHttp's default user agent, shared by other Android apps: only the version Ameen ships.
    ("ameen-android", re.compile(r"okhttp/4\.12\.0")),
    ("mobin", re.compile(r"iqra-build(?:/.*)?")),
    ("open-tarteel-tv", re.compile(r"OpenTarteelTV/.*")),
    ("alkhayr-hub", re.compile(r"AlKhayrHub-MushafAudit/.*")),
    ("ayat-watch", re.compile(r"ayat-watch/.*")),
    ("taybah", re.compile(r"mp3quran-ingest/.*")),
)
# `X-Client-Name` values, for applications whose user agent is a generic library one.
_GRACE_CLIENT_NAMES = frozenset({"ameen-android", "open-tarteel-tv", "open-tarteel", "dhikr"})


def grace_period_active() -> bool:
    """The last day counts in full, in UTC."""
    return datetime.now(UTC).date() <= settings.API_KEY_GRACE_LAST_DAY


def grace_application(request: HttpRequest) -> str | None:
    """The known application sending this keyless request, or None if it must use an API key."""
    if not grace_period_active():
        return None
    client_name = (request.headers.get("X-Client-Name") or "").strip().lower()
    if client_name in _GRACE_CLIENT_NAMES:
        return client_name
    user_agent = (request.headers.get("User-Agent") or "").strip()
    return next((name for name, pattern in _GRACE_USER_AGENTS if pattern.fullmatch(user_agent)), None)
