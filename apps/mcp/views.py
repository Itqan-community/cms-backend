"""``POST /mcp/``: the MCP Streamable HTTP endpoint, stateless and JSON-only (spec §1, §4).

Order of checks: enabled (404), Origin (403, S10), HTTP method (405), bearer token (401, S2), body size
(413), JSON-RPC envelope (400), ``MCP-Protocol-Version`` (400), scope for the call (403), rate limit (429,
S12), then the method itself. Every response is ``Cache-Control: no-store``. Never log the token or the raw arguments (S13).

Each ``tools/call`` that reaches a tool leaves one ``McpToolCall`` row: tool, outcome, status, duration and an
args digest, plus the connection, user, publisher and client it was made for (kept forever, so copied in). It is written after the call in its own statement (no atomic block around both), and failing to
write it is logged, never turned into an error for a call that worked.
"""

from collections.abc import Callable
import functools
import json
import logging
from pathlib import Path
import time
from typing import Any

from django.conf import settings
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe
from oauth2_provider.views import OAuthProtectedResourceMetadataView

from apps.mcp import protocol, tools
from apps.mcp.auth import McpAuthError, McpContext, authenticate_mcp_request, require_scope
from apps.mcp.constants import (
    LEGACY_PROTOCOL_VERSIONS,
    MCP_MAX_BODY_BYTES,
    MCP_SCOPE_READ,
    MCP_SCOPE_WRITE,
    MCP_SENTRY_TAG,
    SUPPORTED_PROTOCOL_VERSIONS,
)
from apps.mcp.models import McpToolCall
from apps.mcp.throttle import allow_call
from apps.mcp.tools import ToolResult

try:
    import sentry_sdk
except ImportError:  # pragma: no cover - sentry-sdk ships only in the prod extra
    sentry_sdk = None

logger = logging.getLogger(__name__)

PROTOCOL_VERSION_HEADER = "MCP-Protocol-Version"
# Methods named as themselves in Sentry; anything else is "mcp:other", so clients cannot mint transaction names.
_NAMED_METHODS = frozenset({"initialize", "ping", "tools/list", "tools/call", "notifications/initialized"})


@csrf_exempt
def mcp_endpoint(request: HttpRequest) -> HttpResponse:
    if not settings.MCP_ENABLED:
        return _no_store(HttpResponse(status=404))
    if sentry_sdk is not None:
        # On the request's isolation scope, so the in-process portal calls' events carry it too (S13).
        sentry_sdk.set_tag(MCP_SENTRY_TAG, "true")

    # Neither Claude client sends Origin; one that is present must be allowlisted (DNS rebinding, browsers).
    origin = request.headers.get("Origin")
    if origin is not None and origin not in settings.MCP_ALLOWED_ORIGINS:
        # The spec allows a JSON-RPC error with no id here; the body is not read yet.
        body = {"jsonrpc": "2.0", "error": {"code": protocol.INVALID_REQUEST, "message": "Origin not allowed"}}
        return _json(body, 403)

    if request.method != "POST":
        response = _no_store(HttpResponse(status=405))
        response["Allow"] = "POST"
        return response

    try:
        ctx = authenticate_mcp_request(request)
    except McpAuthError as error:
        return _challenge(error)

    # Django reads at most Content-Length bytes (none without it, e.g. a chunked body), so this bounds the read.
    if _content_length(request) > MCP_MAX_BODY_BYTES:
        return _json(protocol.error_response(None, protocol.INVALID_REQUEST, "Request body too large"), 413)

    # JSONDecodeError and UnicodeDecodeError are ValueErrors; deeply nested arrays raise RecursionError.
    try:
        message = json.loads(request.body)
    except (ValueError, RecursionError):
        return _json(protocol.error_response(None, protocol.PARSE_ERROR, "Parse error"), 400)
    reason = protocol.invalid_message_reason(message)
    if reason is not None:
        request_id = (
            message.get("id") if isinstance(message, dict) and protocol.is_valid_id(message.get("id")) else None
        )
        return _json(protocol.error_response(request_id, protocol.INVALID_REQUEST, reason), 400)
    request_id = message.get("id")

    protocol_version = request.headers.get(PROTOCOL_VERSION_HEADER) or protocol.DEFAULT_PROTOCOL_VERSION
    if protocol_version not in SUPPORTED_PROTOCOL_VERSIONS:
        # Only the versions we actually serve; listing 2026-07-28 would invite a modern retry.
        data = {"supported": list(LEGACY_PROTOCOL_VERSIONS), "requested": protocol_version}
        body = protocol.error_response(
            request_id, protocol.UNSUPPORTED_PROTOCOL_VERSION, "Unsupported protocol version", data
        )
        return _json(body, 400)

    scope = protocol.required_scope(message)
    try:
        require_scope(ctx, scope)
    except McpAuthError as error:
        return _challenge(error)

    retry_after = allow_call(
        ctx.connection.pk, is_write=scope == MCP_SCOPE_WRITE, is_tool_call=protocol.is_tool_call(message)
    )
    if retry_after is not None:
        limited = protocol.error_response(request_id, protocol.RATE_LIMITED, "Rate limit exceeded; retry later")
        response = _json(limited, 429)
        response["Retry-After"] = str(retry_after)
        return response

    if protocol.is_tool_call(message):
        started = time.monotonic()
        reply, result = protocol.handle_tool_call(ctx, message)
        if result is not None:
            _record_tool_call(ctx, message["params"]["name"], result, started)
    else:
        reply = protocol.handle_jsonrpc(ctx, message, protocol_version)
    _name_sentry_transaction(message)
    if reply is None:
        return _no_store(HttpResponse(status=202))
    return _json(reply, 200)


def _record_tool_call(ctx: McpContext, name: str, result: ToolResult, started: float) -> None:
    """One audit row per tool call (S13): never the arguments, only their digest."""
    tool = name[: McpToolCall._meta.get_field("tool").max_length]
    try:
        connection = ctx.connection
        McpToolCall.objects.create(
            connection=connection,
            user_id=connection.user_id,
            publisher_id=connection.publisher_id,
            # Loaded with the token by authenticate_mcp_request, so this reads no row.
            client_id=connection.application.client_id,
            tool=tool,
            ok=not result.is_error,
            status=result.status,
            duration_ms=int((time.monotonic() - started) * 1000),
            args_sha256=result.args_sha256,
        )
    except Exception:
        logger.exception(
            f"Could not write the MCP tool-call audit row [tool={tool}, connection_id={ctx.connection.pk}]"
        )


def _name_sentry_transaction(message: dict) -> None:
    """Name the Sentry transaction after the MCP method (and tool), once the call is done.

    Sentry's Django integration renames the current transaction on every ``get_response``, so each in-process
    portal call would otherwise leave ``/mcp/`` named after the last portal endpoint it reached.
    """
    if sentry_sdk is None:
        return
    method = message.get("method")
    if method == "tools/call":
        params = message.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        # Only registered names, so the transaction list stays bounded whatever clients send.
        transaction = f"mcp:tools/call:{name if isinstance(name, str) and name in tools.REGISTRY else 'unknown'}"
    else:
        transaction = f"mcp:{method}" if method in _NAMED_METHODS else "mcp:other"
    sentry_sdk.get_current_scope().set_transaction_name(transaction, source="custom")


def not_found(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
    """404 for a route that must not answer at all (it shadows one an included URLconf would serve)."""
    return _no_store(HttpResponse(status=404))


def mcp_enabled_only(view: Callable[..., HttpResponse]) -> Callable[..., HttpResponse]:
    """404 for an MCP-only route while ``MCP_ENABLED`` is off, as ``/mcp/`` itself answers."""

    @functools.wraps(view)
    def wrapped(request: HttpRequest, *args: Any, **kwargs: Any) -> HttpResponse:
        if not settings.MCP_ENABLED:
            return _no_store(HttpResponse(status=404))
        return view(request, *args, **kwargs)

    return wrapped


def _content_length(request: HttpRequest) -> int:
    """Content-Length as Django reads it: a missing or invalid header means an empty body."""
    try:
        return int(request.headers.get("content-length") or 0)
    except ValueError:
        return 0


def _challenge(error: McpAuthError) -> HttpResponse:
    response = _json({"error": error.error or "unauthorized"}, error.status)
    response["WWW-Authenticate"] = error.www_authenticate()
    return response


def _json(body: dict[str, Any], status: int) -> HttpResponse:
    return _no_store(JsonResponse(body, status=status))


def _no_store(response: HttpResponse) -> HttpResponse:
    response["Cache-Control"] = "no-store"
    return response


class McpProtectedResourceMetadataView(OAuthProtectedResourceMetadataView):
    """RFC 9728 metadata for ``/mcp``, listing only the MCP scopes.

    DOT lists every scope the authorization server knows, including the developer API's ``read`` and
    ``write``. Claude Code requests everything listed here, and the consent page refuses non-MCP scopes.
    """

    def get_scopes_supported(self) -> list[str]:
        return [MCP_SCOPE_READ, MCP_SCOPE_WRITE]


# ---- the Fanar icon (C16) ---------------------------------------------------------------------------------

# Made from the web app's logo (cms-frontend public/assets/images/logo.svg) on a white rounded square:
# fanar-icon.svg is the source, the PNG and the ICO are rendered from it.
ICONS_DIR = Path(__file__).resolve().parent / "icons"
ICON_CACHE_SECONDS = 86400


@functools.cache
def _icon_bytes(name: str) -> bytes:
    return (ICONS_DIR / name).read_bytes()


def _icon_response(name: str, content_type: str) -> HttpResponse:
    response = HttpResponse(_icon_bytes(name), content_type=content_type)
    response["Cache-Control"] = f"public, max-age={ICON_CACHE_SECONDS}"
    response["X-Content-Type-Options"] = "nosniff"
    return response


@require_safe
def mcp_icon(request: HttpRequest) -> HttpResponse:
    """The icon ``initialize`` names in ``serverInfo.icons``. Public and served even while MCP is off."""
    return _icon_response("fanar-icon-192.png", "image/png")


@require_safe
def favicon(request: HttpRequest) -> HttpResponse:
    """The API host's favicon, for clients that show a connector's icon through a favicon service."""
    return _icon_response("favicon.ico", "image/x-icon")
