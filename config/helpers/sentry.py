import re
from typing import Any
from urllib.parse import urlsplit

from decouple import config

from apps.mcp.constants import MCP_ENDPOINT_PATH, MCP_SENTRY_TAG, MCP_TIMING_UPLOAD_HEADER, MCP_TIMING_UPLOAD_PATH

# Reciter endpoints are high-volume public reads that add nothing to performance
# monitoring, so their transactions are dropped before they consume the tracing
# quota. Matches every API surface: /reciters/, /cms-api/reciters/,
# /tenant/reciters/, /portal/reciters/<id>/ ... Errors are unaffected.
TRACING_IGNORED_PATHS = re.compile(r"(?:^|/)reciters/")


def _sampled_request_path(sampling_context: dict[str, Any]) -> str:
    """Best-effort URL path of the transaction being sampled.

    Returns an empty string for non-HTTP transactions (Celery tasks, cron monitors).
    """
    wsgi_environ = sampling_context.get("wsgi_environ")
    if wsgi_environ:
        return wsgi_environ.get("PATH_INFO", "")

    asgi_scope = sampling_context.get("asgi_scope")
    if asgi_scope:
        return asgi_scope.get("path", "")

    # Fallback: at sampling time the Django integration has not resolved the route
    # yet, but other integrations may already name the transaction after the path.
    name = (sampling_context.get("transaction_context") or {}).get("name") or ""
    return name if name.startswith("/") else ""


def traces_sampler(sampling_context: dict[str, Any]) -> float:
    """Sample rate per transaction. Ignored paths are never traced or profiled."""
    if TRACING_IGNORED_PATHS.search(_sampled_request_path(sampling_context)):
        return 0.0
    return config("SENTRY_TRACES_SAMPLE_RATE", cast=float, default=1)


def _is_tornado_client_error(exc: BaseException | None) -> bool:
    """A 4xx response raised in Tornado, the web server Flower runs on. Flower logs
    every rejected request (scanners, failed basic auth, unknown paths) as an error."""
    cls = type(exc)
    return cls.__module__ == "tornado.web" and cls.__name__ == "HTTPError" and getattr(exc, "status_code", 500) < 500


def _is_mcp_event(event: dict[str, Any], request: dict[str, Any]) -> bool:
    """From ``/mcp/`` or its timing upload, or tagged by them (their in-process portal calls carry the portal's
    URL)."""
    path = urlsplit(request.get("url") or "").path
    if path.rstrip("/") in (MCP_ENDPOINT_PATH, MCP_TIMING_UPLOAD_PATH.rstrip("/")):
        return True
    tags = event.get("tags") or {}
    pairs = tags.items() if isinstance(tags, dict) else tags
    return any(pair[0] == MCP_SENTRY_TAG for pair in pairs if len(pair) == 2)


def before_send(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    """Drop error events that are not ours to fix, and the tool arguments MCP events carry."""
    exc_info = hint.get("exc_info")
    if exc_info and _is_tornado_client_error(exc_info[1]):
        return None
    _drop_mcp_arguments(event)
    return event


def before_send_transaction(event: dict[str, Any], hint: dict[str, Any]) -> dict[str, Any] | None:
    """Drop MCP tool arguments from performance events too; ``before_send`` never sees these."""
    _drop_mcp_arguments(event)
    return event


def _drop_mcp_arguments(event: dict[str, Any]) -> None:
    """MCP tool arguments (replies, rejection reasons) never reach Sentry (spec S13): an MCP event loses its
    request body and the local variables of every stack frame, which hold the raw and validated arguments."""
    request = event.get("request")
    if not isinstance(request, dict):
        request = {}
    if not _is_mcp_event(event, request):
        return
    request.pop("data", None)
    # The timing upload's token is a bearer secret, and send_default_pii keeps headers.
    headers = request.get("headers")
    if isinstance(headers, dict):
        for name in [name for name in headers if str(name).lower() == MCP_TIMING_UPLOAD_HEADER.lower()]:
            headers.pop(name)
    for key in ("exception", "threads"):
        for frame in _frames(event.get(key)):
            frame.pop("vars", None)


def _frames(interface: Any) -> list[dict[str, Any]]:
    """The stack frames of an event's ``exception`` or ``threads`` interface."""
    values = interface.get("values") if isinstance(interface, dict) else interface
    frames: list[dict[str, Any]] = []
    for value in values if isinstance(values, list) else []:
        stacktrace = value.get("stacktrace") if isinstance(value, dict) else None
        found = stacktrace.get("frames") if isinstance(stacktrace, dict) else None
        frames.extend(frame for frame in found or [] if isinstance(frame, dict))
    return frames


def enable_sentry() -> None:
    from sentry_sdk import init
    from sentry_sdk.integrations.celery import CeleryIntegration
    from sentry_sdk.integrations.django import DjangoIntegration
    from sentry_sdk.integrations.redis import RedisIntegration

    init(
        server_name=config("DEFAULT_SERVER_NAME", default=""),
        dsn=config("SENTRY_DSN"),
        integrations=[
            DjangoIntegration(transaction_style="url", middleware_spans=True),
            CeleryIntegration(propagate_traces=True, monitor_beat_tasks=True),
            RedisIntegration(),
        ],
        enable_logs=True,
        # Sampling configuration
        sample_rate=config("SENTRY_ERRORS_SAMPLE_RATE", cast=float, default=1),
        # traces_sampler takes precedence over traces_sample_rate; it reads the same
        # setting and returns 0 for the paths we do not want traced.
        traces_sampler=traces_sampler,
        # Additional settings
        debug=config("SENTRY_DEBUG_BOOL", cast=bool, default=False),
        send_default_pii=config("SENTRY_PII_BOOL", cast=bool, default=True),
        environment=config("ENV_NAME", default="production"),
        # Performance monitoring
        enable_tracing=True,
        profiles_sample_rate=config("SENTRY_PROFILES_SAMPLE_RATE", cast=float, default=1),
        # Additional configuration
        max_breadcrumbs=config("SENTRY_MAX_BREADCRUMBS", cast=int, default=50),
        attach_stacktrace=True,
        before_send=before_send,
        before_send_transaction=before_send_transaction,
    )
