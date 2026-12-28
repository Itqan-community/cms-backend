"""Turns Cloudflare Logpush `http_requests` lines into parsed asset requests.

Kept: asset files under /media/uploads/assets/, public developer-API routes and the tenant-API
routes publishers' own sites call (both taken from each API's OpenAPI schema, so new routes are
covered automatically). Dropped: everything else on the hosts (portal, CMS API, OAuth, static
files, docs, scanners).

The ayah text route serves several text assets in one call, named in `?assets=`; those slugs are
kept so the import can count the call once for each asset (see `logpush_import.build_events`).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
import functools
import json
import re
from urllib.parse import parse_qs, unquote

from apps.content.services.ayah_text import parse_asset_slugs
from apps.core.ninja_utils.errors import ItqanError
from apps.usage_tracking.models import AssetDownloadFileKind, TrafficKind
from apps.usage_tracking.services.download_paths import SURAH_RANGE, db_integer, normalize_country, parse_download_path
from apps.usage_tracking.services.traffic_classify import status_class_for

_FILE_KINDS = {
    AssetDownloadFileKind.SURAH: TrafficKind.AUDIO_SURAH,
    AssetDownloadFileKind.AYAH: TrafficKind.AUDIO_AYAH,
    AssetDownloadFileKind.VERSION: TrafficKind.VERSION_FILE,
}
# OAuth endpoints share the developer API but are not data access.
_EXCLUDED_API_PATHS = frozenset({"/token/", "/revoke/"})
# Epoch values above this are unixnano (Logpush default); below are seconds.
_NANOSECOND_THRESHOLD = 10**11
# A no-slash URL answered with one of these was not served there: the client follows it to the slash
# URL, which is logged and counted itself. 304 is not one of them (the caller's copy was served).
_REDIRECT_STATUSES = frozenset({301, 302, 307, 308})
# Every tenant-API path starts with this.
TENANT_PREFIX = "/tenant/"
# The developer-API route that serves several text assets per call (`apps.content.api.public.ayah_text`).
AYAH_TEXT_ENDPOINT = "/ayahs/{ayah_key}/"


@dataclass(frozen=True, slots=True)
class ParsedRequest:
    ray_id: str
    occurred_at: datetime
    kind: str
    asset_id: int | None
    surah: int | None
    asset_version_id: int | None
    asset_slug: str
    endpoint: str
    path: str
    country: str
    status_class: str
    bytes: int
    cache_status: str
    ip: str
    user_agent: str
    app_slug_raw: str
    client_name: str
    client_version: str
    external_user_id: str
    install_id_raw: str
    # Ayah text calls: the text assets requested (and, on success, served), in request order.
    asset_slugs: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class _Route:
    template: str
    pattern: re.Pattern[str]


@functools.cache
def _api_routes() -> tuple[_Route, ...]:
    """Public developer-API and tenant-API routes; literal routes before parameterised ones."""
    from config.developers_api import developers_api  # lazy: loading every public router is not free
    from config.tenant_api import tenant_api

    routes = []
    for template in (*developers_api.get_openapi_schema()["paths"], *tenant_api.get_openapi_schema()["paths"]):
        if template in _EXCLUDED_API_PATHS:
            continue
        regex = re.sub(r"\\\{(\w+)\\\}", r"(?P<\1>[^/]+)", re.escape(template))
        routes.append(_Route(template, re.compile(f"^{regex}$")))
    return tuple(sorted(routes, key=lambda route: (route.pattern.groups, -len(route.template))))


_Located = tuple[str, int | None, int | None, int | None, str, str]


def _locate(path: str, params: dict[str, list[str]], status: int) -> _Located | None:
    if file := parse_download_path(path):
        kind = TrafficKind.GALLERY_DOWNLOAD if "download" in params else _FILE_KINDS[file.file_kind]
        return kind, file.asset_id, file.surah, file.asset_version_id, "", ""
    located = _locate_api_route(path)
    # Some no-slash URLs are served as they are (Caddy rewrites them), but logged as requested.
    if located is None and not path.endswith("/") and status not in _REDIRECT_STATUSES:
        located = _locate_api_route(f"{path}/")
    return located


def _locate_api_route(path: str) -> _Located | None:
    for route in _api_routes():
        if match := route.pattern.match(path):
            values = match.groupdict()
            # Recitation routes name the surah; ayah text names an ayah key ("2:255") whose surah it is.
            ayah_key = unquote(values.get("ayah_key", ""))  # clients may send "2%3A255"
            surah = db_integer(values.get("surah_number", "") or ayah_key.partition(":")[0])
            return (
                TrafficKind.API_CALL,
                db_integer(values.get("asset_id", "")),
                surah if surah in SURAH_RANGE else None,
                db_integer(values.get("asset_version_id", "")),
                values.get("slug", "")[:100],
                route.template,
            )
    return None


def _timestamp(value: object) -> datetime:
    if isinstance(value, str) and not value.isdigit():
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(UTC)
    number = int(value)  # type: ignore[call-overload]
    return datetime.fromtimestamp(number / 1e9 if number > _NANOSECOND_THRESHOLD else number, tz=UTC)


def _text(value: object, limit: int) -> str:
    # Postgres text cannot hold NUL; one such byte would fail the whole file on every run.
    return str(value or "").replace("\x00", "")[:limit]


def _first(params: dict[str, list[str]], name: str) -> str:
    return (params.get(name) or [""])[0]


def _response_app(response_headers: dict[str, str]) -> str:
    """The app slug Django set on the response: `x-fanar-app`, else its old name `x-itqan-app`
    (rows logged before the rename, or a Logpush job that only captures the old field)."""
    return response_headers.get("x-fanar-app") or response_headers.get("x-itqan-app") or ""


def _ayah_text_slugs(params: dict[str, list[str]]) -> tuple[str, ...]:
    """The slugs the endpoint itself reads from `?assets=`; none when it would reject them."""
    try:
        slugs = parse_asset_slugs(params.get("assets"))
    except ItqanError:
        return ()
    # `parse_qs` decodes `%00` after `_text` scrubbed the URI; Postgres rejects a NUL in `slug__in`.
    if any("\x00" in slug for slug in slugs):
        return ()
    return tuple(slug[:100] for slug in slugs)


def parse_line(line: bytes | str) -> ParsedRequest | None:
    """The request a Logpush line describes, or None when it is malformed or not counted."""
    try:
        record = json.loads(line)
        if not isinstance(record, dict) or not record.get("RayID"):
            return None
        # CORS preflights (OPTIONS) and HEAD probes are not usage; POST only counts on API routes.
        method = record.get("ClientRequestMethod") or "GET"
        if method not in ("GET", "POST"):
            return None
        uri = _text(record.get("ClientRequestURI") or record.get("ClientRequestPath"), 4096)
        path, _, query = uri.partition("?")
        params = parse_qs(query, keep_blank_values=True)
        status = int(record.get("EdgeResponseStatus") or 0)
        located = _locate(path, params, status)
        if located is None:
            return None
        kind, asset_id, surah, version_id, slug, endpoint = located
        if method == "POST" and kind != TrafficKind.API_CALL:
            return None
        headers = record.get("RequestHeaders") or {}
        return ParsedRequest(
            ray_id=_text(record["RayID"], 64),
            occurred_at=_timestamp(record["EdgeStartTimestamp"]),
            kind=kind,
            asset_id=asset_id,
            surah=surah,
            asset_version_id=version_id,
            asset_slug=slug,
            endpoint=endpoint,
            path=path[:512],
            country=normalize_country(record.get("ClientCountry")),
            status_class=status_class_for(status),
            bytes=int(record.get("EdgeResponseBytes") or 0),
            cache_status=_text(record.get("CacheCacheStatus"), 16),
            ip=_text(record.get("ClientIP"), 64),
            user_agent=_text(record.get("ClientRequestUserAgent"), 1024),
            # Files carry the app in `?c=`; API calls only in the X-Fanar-App response header (Django
            # sets it from the API key, while `c` on an API call is whatever the caller typed).
            app_slug_raw=_text(
                (
                    _response_app(record.get("ResponseHeaders") or {})
                    if kind == TrafficKind.API_CALL
                    else _first(params, "c")
                ),
                64,
            ),
            client_name=_text(headers.get("x-client-name"), 64),
            client_version=_text(headers.get("x-client-version"), 32),
            external_user_id=_text(headers.get("x-external-user-id"), 64),
            # quran-pm sends X-Quran-Pm-Install-Id; itqan-cli releases before the rename X-Itqan-Install-Id.
            install_id_raw=_text(headers.get("x-quran-pm-install-id") or headers.get("x-itqan-install-id"), 64),
            asset_slugs=_ayah_text_slugs(params) if endpoint == AYAH_TEXT_ENDPOINT else (),
        )
    except (KeyError, ValueError, TypeError, AttributeError, OverflowError):
        return None


def parse_lines(lines: Iterable[bytes | str]) -> tuple[list[ParsedRequest], int]:
    parsed: list[ParsedRequest] = []
    skipped = 0
    for line in lines:
        request = parse_line(line)
        if request is None:
            skipped += 1
        else:
            parsed.append(request)
    return parsed, skipped
