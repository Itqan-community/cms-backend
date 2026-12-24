"""``POST /mcp/``: the MCP Streamable HTTP endpoint, stateless and JSON-only (spec §1, §4).

Order of checks: enabled (404), Origin (403, S10), HTTP method (405), bearer token (401, S2), body size
(413), JSON-RPC envelope (400), ``MCP-Protocol-Version`` (400), scope for the call (403), rate limit (429,
S12), then the method itself. Every response is ``Cache-Control: no-store``. Never log the token or the raw arguments (S13).

Each ``tools/call`` that reaches a tool leaves one ``McpToolCall`` row: tool, outcome, status, duration and an
args digest, plus the connection, user, publisher it acted on, the ``publisher_id`` it asked for (also when
refused) and client it was made for (kept forever, so copied in). It is written after the call in its own statement (no atomic block around both), and failing to
write it is logged, never turned into an error for a call that worked.

``POST /mcp/uploads/timings/`` (``mcp_timing_upload``) takes timing files with a token from
``start_recitation_timings_upload`` instead of a bearer token: see ``apps/mcp/timing_files.py``.
"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
import functools
import hashlib
import json
import logging
from pathlib import Path
import time
from typing import Any

from django.conf import settings
from django.core.exceptions import RequestDataTooBig, TooManyFilesSent
from django.http import HttpRequest, HttpResponse, JsonResponse
from django.utils.translation import gettext_lazy as _
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_safe
from oauth2_provider.views import OAuthProtectedResourceMetadataView

from apps.mcp import protocol, tools
from apps.mcp.auth import McpAuthError, McpContext, authenticate_mcp_request, context_for_connection, require_scope
from apps.mcp.constants import (
    LEGACY_PROTOCOL_VERSIONS,
    MCP_MAX_BODY_BYTES,
    MCP_SCOPE_READ,
    MCP_SCOPE_WRITE,
    MCP_SENTRY_TAG,
    MCP_TIMING_MAX_SURAHS,
    MCP_TIMING_UPLOAD_AUDIT_NAME,
    MCP_TIMING_UPLOAD_HEADER,
    MCP_TIMING_UPLOAD_MAX_BYTES,
    SUPPORTED_PROTOCOL_VERSIONS,
)
from apps.mcp.dispatch import call_portal
from apps.mcp.models import McpToolCall
from apps.mcp.services.publishers import resolve_call_publisher
from apps.mcp.throttle import allow_call
from apps.mcp.timing_files import read_grant, timing_file_errors, timing_result
from apps.mcp.tools import ToolResult
from apps.mcp.tools.base import ToolContext, ToolError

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
        message = (
            "Request body too large (over 1 MiB). Send big data as files instead: for recitation timings, "
            "start_recitation_timings_upload."
        )
        return _json(protocol.error_response(None, protocol.INVALID_REQUEST, message), 413)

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

    with _mcp_server_span(ctx, message, protocol_version) as span:
        if protocol.is_tool_call(message):
            started = time.monotonic()
            reply, result = protocol.handle_tool_call(ctx, message)
            if result is not None:
                _record_tool_call(ctx, message["params"]["name"], result, started)
            _set_tool_result_data(span, reply, result)
        else:
            reply = protocol.handle_jsonrpc(ctx, message, protocol_version)
    _name_sentry_transaction(message)
    if reply is None:
        return _no_store(HttpResponse(status=202))
    return _json(reply, 200)


def _record_tool_call(ctx: McpContext, name: str, result: ToolResult, started: float) -> None:
    """One audit row per tool call (S13): never the arguments, only their digest."""
    _record_call(
        ctx,
        name,
        ok=not result.is_error,
        status=result.status,
        digest=result.args_sha256,
        started=started,
        publisher_id=result.publisher_id,
        requested_publisher_id=result.requested_publisher_id,
    )


def _record_call(
    ctx: McpContext,
    name: str,
    *,
    ok: bool,
    status: int,
    digest: str,
    started: float,
    publisher_id: int | None,
    requested_publisher_id: int | None,
) -> None:
    tool = name[: McpToolCall._meta.get_field("tool").max_length]
    try:
        connection = ctx.connection
        McpToolCall.objects.create(
            connection=connection,
            user_id=connection.user_id,
            publisher_id=publisher_id,
            requested_publisher_id=requested_publisher_id,
            # Loaded with the connection (authenticate_mcp_request, context_for_connection): reads no row.
            client_id=connection.application.client_id,
            tool=tool,
            ok=ok,
            status=status,
            duration_ms=int((time.monotonic() - started) * 1000),
            args_sha256=digest,
        )
    except Exception:
        logger.exception(
            f"Could not write the MCP tool-call audit row [tool={tool}, connection_id={ctx.connection.pk}]"
        )


def _sentry_operation(message: dict) -> tuple[str, str | None]:
    """The MCP method and, for ``tools/call``, the tool, as Sentry names them: bounded, so clients cannot mint
    transaction or span names. Unregistered tools are "unknown", unlisted methods "other"."""
    method = message.get("method")
    if method == "tools/call":
        params = message.get("params")
        name = params.get("name") if isinstance(params, dict) else None
        return method, name if isinstance(name, str) and name in tools.REGISTRY else "unknown"
    return (method if method in _NAMED_METHODS else "other"), None


def _name_sentry_transaction(message: dict) -> None:
    """Name the Sentry transaction after the MCP method (and tool), once the call is done.

    Sentry's Django integration renames the current transaction on every ``get_response``, so each in-process
    portal call would otherwise leave ``/mcp/`` named after the last portal endpoint it reached.
    """
    if sentry_sdk is None:
        return
    method, tool = _sentry_operation(message)
    transaction = f"mcp:{method}:{tool}" if tool is not None else f"mcp:{method}"
    sentry_sdk.get_current_scope().set_transaction_name(transaction, source="custom")


@contextmanager
def _mcp_server_span(ctx: McpContext, message: dict, protocol_version: str) -> Iterator[Any]:
    """An ``mcp.server`` span around the method, with the attributes Sentry's MCP monitoring reads; None
    without sentry-sdk.

    Never the tool arguments or the result content (S13): Sentry offers ``mcp.request.argument.*`` and
    ``mcp.tool.result.content``, and we set neither. The endpoint is stateless, so the session is the
    connection (one per sign-in and client), which groups a client's calls the way a session would.
    """
    if sentry_sdk is None:
        yield None
        return
    method, tool = _sentry_operation(message)
    with sentry_sdk.start_span(op="mcp.server", name=f"{method} {tool}" if tool is not None else method) as span:
        span.set_data("mcp.method.name", method)
        if tool is not None:
            span.set_data("mcp.tool.name", tool)
        if "id" in message:
            span.set_data("mcp.request.id", str(message["id"]))
        span.set_data("mcp.session.id", str(ctx.connection.pk))
        span.set_data("mcp.transport", "http")
        span.set_data("network.transport", "tcp")
        span.set_data("mcp.protocol.version", protocol_version)
        yield span


def _set_tool_result_data(span: Any, reply: dict, result: ToolResult | None) -> None:
    """Whether the tool call failed and how many content blocks it returned (never the blocks themselves).
    ``result`` is None when the params were malformed and no tool ran: an error too."""
    if span is None:
        return
    span.set_data("mcp.tool.result.is_error", result.is_error if result is not None else True)
    if result is not None:
        span.set_data("mcp.tool.result.content_count", len(result.content))
    elif "error" in reply:
        span.set_status("invalid_argument")


# ---- timing files (start_recitation_timings_upload) --------------------------------------------------------


@csrf_exempt
def mcp_timing_upload(request: HttpRequest) -> HttpResponse:
    """``POST /mcp/uploads/timings/``: timing JSON files in multipart field ``files``, the grant's token in
    ``MCP_TIMING_UPLOAD_HEADER``. Forwards them to ``POST /portal/timing/upload/`` as the connection's user on the
    publisher the start call named (the grant's), for the grant's recitation and quality, and answers with the
    tool's counts and that publisher, or the portal's error.

    Order of checks: enabled (404), Origin (403), method (405), token (401), connection (401), write scope (403),
    the grant's publisher (403, ``resolve_call_publisher`` as for a tool call), body size (413, from
    Content-Length before the body is read), rate limit (429, as a write tool call), files (400). One audit row
    per upload refused at the publisher check or reaching the portal: the publisher it acted on and the one the
    grant named, as a tool call's, and a digest of the files' names and bytes (empty when refused before reading).
    """
    if not settings.MCP_ENABLED:
        return _no_store(HttpResponse(status=404))
    if sentry_sdk is not None:
        sentry_sdk.set_tag(MCP_SENTRY_TAG, "true")
        sentry_sdk.get_current_scope().set_transaction_name("mcp:uploads/timings", source="custom")

    origin = request.headers.get("Origin")
    if origin is not None and origin not in settings.MCP_ALLOWED_ORIGINS:
        return _upload_error("origin_not_allowed", _("Origin not allowed."), 403)
    if request.method != "POST":
        response = _no_store(HttpResponse(status=405))
        response["Allow"] = "POST"
        return response

    grant = read_grant(request.headers.get(MCP_TIMING_UPLOAD_HEADER, ""))
    if grant is None:
        message = _("The upload token is missing, invalid or expired: call start_recitation_timings_upload again.")
        return _upload_error("invalid_upload_token", message, 401)
    try:
        ctx = context_for_connection(grant.connection_id)
    except McpAuthError:
        message = _("The connection this upload token was made for is no longer valid: connect to Fanar again.")
        return _upload_error("invalid_upload_token", message, 401)
    if MCP_SCOPE_WRITE not in ctx.scopes:
        message = _("This connection may not change anything in Fanar. Reconnect with write access.")
        return _upload_error("insufficient_scope", message, 403)
    started = time.monotonic()
    try:
        publisher = resolve_call_publisher(ctx.connection, grant.publisher_id)
    except ToolError as error:
        # As a refused tool call: no name (the user may not belong to the publisher), audited with what was asked.
        _record_call(
            ctx,
            MCP_TIMING_UPLOAD_AUDIT_NAME,
            ok=False,
            status=error.status,
            digest="",
            started=started,
            publisher_id=None,
            requested_publisher_id=grant.publisher_id,
        )
        return _upload_error("permission_denied", error.message, error.status)
    tool_ctx = ToolContext(user=ctx.user, connection=ctx.connection, publisher=publisher, scopes=ctx.scopes)

    if _content_length(request) > MCP_TIMING_UPLOAD_MAX_BYTES:
        message = _("The upload is over %(size)d MiB. Send the files in several requests.") % {
            "size": MCP_TIMING_UPLOAD_MAX_BYTES // (1024 * 1024)
        }
        return _upload_error("upload_too_large", message, 413)

    retry_after = allow_call(ctx.connection.pk, is_write=True)
    if retry_after is not None:
        response = _upload_error("rate_limited", _("Too many requests; retry later."), 429)
        response["Retry-After"] = str(retry_after)
        return response

    try:
        uploaded = request.FILES.getlist("files")
    except TooManyFilesSent:
        message = _("At most %(count)d files per request. Send the rest in another request.") % {
            "count": MCP_TIMING_MAX_SURAHS
        }
        return _upload_error("too_many_files", message, 400)
    except RequestDataTooBig:  # pragma: no cover - the Content-Length check above is far below Django's cap
        return _upload_error("upload_too_large", _("The upload is too large."), 413)
    if not uploaded:
        message = _('No timing files: send them in the multipart field "files".')
        return _upload_error("no_files", message, 400)

    files, digest = _read_uploaded(uploaded)
    body = {"asset_id": grant.recitation_id, "quality_id": grant.quality_id}
    portal = call_portal(tool_ctx, "POST", "/portal/timing/upload/", body=body, files={"files": files})
    ok = 200 <= portal.status < 300
    _record_call(
        ctx,
        MCP_TIMING_UPLOAD_AUDIT_NAME,
        ok=ok,
        status=portal.status,
        digest=digest,
        started=started,
        publisher_id=publisher.id,
        requested_publisher_id=grant.publisher_id,
    )
    if ok:
        # As a publisher tool's result: which publisher the upload acted on, first.
        return _json({"publisher": {"id": publisher.id, "name": publisher.name}, **timing_result(portal.data)}, 200)
    error_name = portal.data.get("error_name") if isinstance(portal.data, dict) else None
    extra = {"file_errors": file_errors} if (file_errors := timing_file_errors(portal.data)) else {}
    # As a publisher tool's error: the portal's message after the publisher's name.
    message = f"{publisher.name}: {portal.error_message}"
    return _upload_error(error_name or "upload_failed", message, portal.status, **extra)


def _read_uploaded(uploaded: list) -> tuple[list[tuple[str, bytes]], str]:
    """The files as ``(name, bytes)`` for ``call_portal``, and a SHA-256 over every name and byte (audit, S13)."""
    hasher = hashlib.sha256()
    files = []
    for file in uploaded:
        name = file.name or "file.json"
        content = file.read()
        hasher.update(len(name.encode()).to_bytes(8, "big") + name.encode())
        hasher.update(len(content).to_bytes(8, "big") + content)
        files.append((name, content))
    return files, hasher.hexdigest()


def _upload_error(error_name: str, message: Any, status: int, **extra: Any) -> HttpResponse:
    """The portal's error shape (``error_name``, ``message``), so a client reads one kind of error from this route."""
    return _json({"error_name": error_name, "message": str(message), **extra}, status)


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
