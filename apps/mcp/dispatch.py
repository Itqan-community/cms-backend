"""In-process calls to portal endpoints for MCP tools (spec §1 step 7, S8, S11, §3 dispatch cost).

Tools never re-implement portal logic. ``call_portal`` builds a fresh request and runs it through Django's full
middleware stack and URL routing, so the portal's own auth, ``PublisherMiddleware``, ``@permission_required``,
history attribution and error messages apply unchanged:

- The user travels only in the WSGI environ key ``INPROCESS_USER_ENVIRON_KEY``. HTTP headers reach environ only as
  ``HTTP_*``, so no client can set it; ``InProcessAuth`` (first in ``internal_auth``) reads nothing else.
- The publisher is always the call's resolved ``ToolContext.publisher``, sent as ``X-Tenant`` (its id, which
  ``get_portal_publisher`` accepts): the one ``call_tool`` checked against the connection's grant and the user's
  access. Tool arguments never set ``X-Tenant`` directly.
- Nothing from the outer ``/mcp/`` request is carried over: no cookies, session, ``Authorization`` or other
  headers. The inner request has only ``Host`` (the API host from ``MCP_RESOURCE_URI``, so ``ALLOWED_HOSTS`` and
  ``SECURE_SSL_REDIRECT`` pass), the proxy HTTPS header when the API is served over HTTPS behind one,
  ``X-Tenant``, ``Accept-Language`` (the active language) and, with a body, ``Content-Type``.
- Only paths under ``/portal/`` are allowed, checked after percent-decoding and dot-segment normalisation.

The handler's ``get_response`` is called directly rather than ``WSGIHandler.__call__``: that skips the
``request_started`` / ``request_finished`` signals, whose ``close_old_connections`` would otherwise close the
outer request's database connection mid-transaction.
"""

from __future__ import annotations

import contextlib
from dataclasses import dataclass
import functools
import json
import posixpath
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlsplit

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.handlers.wsgi import WSGIHandler
from django.core.serializers.json import DjangoJSONEncoder
from django.core.signals import setting_changed
from django.dispatch import receiver
from django.http import HttpResponseBase
from django.test import RequestFactory
from django.test.client import BOUNDARY, MULTIPART_CONTENT, encode_multipart
from django.utils import translation
from django.utils.translation import gettext_lazy as _
from simple_history.models import HistoricalRecords

from apps.mcp.constants import INPROCESS_USER_ENVIRON_KEY

if TYPE_CHECKING:
    # Only for the annotation: tools.base loads the tools package, whose tools import this module.
    from apps.mcp.tools.base import ToolContext

PORTAL_PREFIX = "/portal/"
ALLOWED_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
# Used when a failed response carries no message of its own (non-JSON, or JSON without "message").
GENERIC_ERROR_MESSAGE = _("An unexpected error occurred")

_MISSING = object()


@dataclass(frozen=True)
class PortalResponse:
    """A portal endpoint's answer: status, parsed JSON body (None if empty or not JSON), and on failure the
    backend's own ``message`` (generic only when it has none)."""

    status: int
    data: Any
    error_message: str | None


@functools.cache
def _handler() -> WSGIHandler:
    """The middleware chain, built once per process on first use (``WSGIHandler()`` loads ``MIDDLEWARE``)."""
    return WSGIHandler()


@receiver(setting_changed)
def _reset_handler(**kwargs: Any) -> None:
    """Middleware reads settings when built (e.g. ``SecurityMiddleware``), so rebuild after ``override_settings``."""
    _handler.cache_clear()


def _portal_path(path: str) -> str:
    """Return ``path`` decoded and normalised, or raise ``ValueError`` unless it is under ``/portal/``."""
    parts = urlsplit(path)
    if parts.scheme or parts.netloc or parts.query or parts.fragment or "?" in path or "#" in path:
        raise ValueError(f"call_portal takes a bare /portal/ path, got {path!r}")
    decoded = unquote(parts.path)
    # A "%" left after one decode is double encoding; an encoded "?" or "#" would smuggle a query; backslashes
    # and control characters have no place in a portal path.
    if any(char in decoded for char in "%?#\\") or any(ord(char) < 0x20 or ord(char) == 0x7F for char in decoded):
        raise ValueError(f"call_portal refuses path {path!r}")
    normalised = posixpath.normpath(decoded)
    if decoded.endswith("/") and not normalised.endswith("/"):
        normalised += "/"
    # normpath keeps a leading "//", so "//portal/..." fails here too.
    if not normalised.startswith(PORTAL_PREFIX):
        raise ValueError(f"call_portal only reaches {PORTAL_PREFIX} paths, got {path!r}")
    return normalised


def _environ_extras() -> dict[str, Any]:
    """Host, scheme and proxy HTTPS header of the API host, so the request passes ALLOWED_HOSTS and SSL redirect."""
    resource = urlsplit(settings.MCP_RESOURCE_URI)
    secure = resource.scheme == "https"
    extras: dict[str, Any] = {
        "secure": secure,
        "SERVER_NAME": resource.hostname or "localhost",
        "SERVER_PORT": str(resource.port or (443 if secure else 80)),
        "HTTP_HOST": resource.netloc or "localhost",
    }
    proxy_header = settings.SECURE_PROXY_SSL_HEADER
    if secure and proxy_header:
        header, value = proxy_header
        extras[header] = value
    return extras


def _parse(response: HttpResponseBase) -> PortalResponse:
    data: Any = None
    if not response.streaming and response.get("Content-Type", "").startswith("application/json"):
        try:
            data = json.loads(response.content) if response.content else None
        except ValueError:
            data = None
    error_message = None
    if response.status_code >= 400:
        message = data.get("message") if isinstance(data, dict) else None
        error_message = message if isinstance(message, str) and message.strip() else str(GENERIC_ERROR_MESSAGE)
    return PortalResponse(status=response.status_code, data=data, error_message=error_message)


def call_portal(
    ctx: ToolContext,
    method: str,
    path: str,
    params: dict | None = None,
    body: dict | None = None,
    files: dict[str, list[tuple[str, bytes]]] | None = None,
) -> PortalResponse:
    """Call the portal endpoint at ``path`` as ``ctx.user`` on ``ctx.publisher``, in-process.

    ``body`` is sent as JSON; with ``files`` (field name to ``(file name, JSON bytes)`` pairs) the request is a
    multipart form instead, with ``body``'s non-null values as its fields, as the portal's upload endpoints take.

    Raises ``ValueError`` for a method outside GET/POST/PUT/PATCH/DELETE or a path outside ``/portal/``. Every
    response, including non-JSON and 5xx ones, comes back as a ``PortalResponse``.
    """
    method = method.upper()
    if method not in ALLOWED_METHODS:
        raise ValueError(f"call_portal does not send {method!r} requests")
    portal_path = _portal_path(path)

    payload: dict[str, Any] = {}
    if files is not None:
        form: dict[str, Any] = {key: value for key, value in (body or {}).items() if value is not None}
        for field_name, field_files in files.items():
            form[field_name] = [
                SimpleUploadedFile(name, content, content_type="application/json") for name, content in field_files
            ]
        payload = {"data": encode_multipart(BOUNDARY, form), "content_type": MULTIPART_CONTENT}
    elif body is not None:
        payload = {"data": json.dumps(body, cls=DjangoJSONEncoder), "content_type": "application/json"}
    # A fresh factory each call, so no cookie jar is ever shared; quote() undoes the factory's own unquote.
    request = RequestFactory().generic(
        method,
        quote(portal_path),
        query_params=params or None,
        HTTP_X_TENANT=str(ctx.publisher.id),
        HTTP_ACCEPT_LANGUAGE=translation.get_language() or settings.LANGUAGE_CODE,
        **payload,
        **_environ_extras(),
        **{INPROCESS_USER_ENVIRON_KEY: ctx.user},
    )

    # The inner request's middleware would otherwise leave its language active and drop the outer request
    # from simple_history's thread-local (HistoryRequestMiddleware deletes it on the way out).
    outer_history_request = getattr(HistoricalRecords.context, "request", _MISSING)
    try:
        with translation.override(translation.get_language()):
            response = _handler().get_response(request)
    finally:
        if outer_history_request is _MISSING:
            with contextlib.suppress(AttributeError):
                del HistoricalRecords.context.request
        else:
            HistoricalRecords.context.request = outer_history_request
        request.close()
    return _parse(response)
