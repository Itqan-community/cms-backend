"""Consent and connected apps for MCP clients, called by the Fanar web app's /oauth/authorize page.

No portal permission is needed beyond being signed in: the publisher choice is limited to the user's own
active memberships (staff: any publisher), and every MCP tool call is checked again by the portal's own
permissions.

Every endpoint answers 404 ``mcp_not_enabled`` while ``MCP_ENABLED`` is off, like ``/mcp/`` itself.
"""

from typing import Literal

from django.conf import settings
from django.db.models import Prefetch
from django.utils.translation import gettext_lazy as _

from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.mcp.models import McpConnection
from apps.mcp.schemas import (
    AuthorizationDecisionIn,
    AuthorizationDecisionOut,
    AuthorizationSummaryOut,
    McpConnectionOut,
)
from apps.mcp.services.consent import decide_authorization, describe_authorization, revoke_connection
from apps.publishers.models import Publisher

router = ItqanRouter(tags=[NinjaTag.MCP])

_OAuthRequestError = (
    NinjaErrorResponse[Literal["invalid_client"]]
    | NinjaErrorResponse[Literal["invalid_request"], dict]
    | NinjaErrorResponse[Literal["invalid_scope"], dict]
    | NinjaErrorResponse[Literal["invalid_target"], dict]
    | NinjaErrorResponse[Literal["unauthorized_client"], dict]
    | NinjaErrorResponse[Literal["unsupported_response_type"], dict]
)
_McpNotEnabled = NinjaErrorResponse[Literal["mcp_not_enabled"]]


def _ensure_mcp_enabled() -> None:
    """404 while MCP is off: the web app then hides connected apps and the consent page says it is unavailable."""
    if not settings.MCP_ENABLED:
        raise ItqanError("mcp_not_enabled", _("Connecting apps to Fanar is not available."), status_code=404)


@router.get(
    "mcp/authorize/",
    response={200: AuthorizationSummaryOut, 400: _OAuthRequestError, 404: _McpNotEnabled},
)
def describe_mcp_authorization(request: Request):
    """Validate the MCP authorization request in this endpoint's query string (the client's `/o/authorize/`
    query, unchanged) and return what the consent page shows.

    `invalid_client` means the client could not be verified (unknown, not allowlisted, an app no active staff user
    owns, its metadata document could not be fetched within 5 s, or the redirect URI is not one it registered):
    show the message only.
    Other errors carry `extra.redirect_to`, which returns the user to the client with the OAuth error.
    """
    _ensure_mcp_enabled()
    return describe_authorization(request.user, request.META.get("QUERY_STRING", ""), http_request=request)


@router.post(
    "mcp/authorize/",
    response={
        200: AuthorizationDecisionOut,
        400: _OAuthRequestError
        | NinjaErrorResponse[Literal["scope_not_requested"]]
        | NinjaErrorResponse[Literal["read_scope_required"]]
        | NinjaErrorResponse[Literal["no_publishers"]]
        | NinjaErrorResponse[Literal["validation_error"]]
        | NinjaErrorResponse[Literal["too_many_publishers"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["publisher_not_found"]] | _McpNotEnabled,
        409: NinjaErrorResponse[Literal["connection_limit_reached"]],
    },
)
def decide_mcp_authorization(request: Request, data: AuthorizationDecisionIn):
    """Allow or deny the request. On allow, creates a new connection for this sign-in: the client gets the chosen
    `publisher_ids` (duplicates ignored), or every publisher the user can reach, now and later, when
    `all_publishers` is true (it wins over `publisher_ids`), with the granted scopes. `no_publishers`: none chosen
    (or "all" with no publisher to reach); `too_many_publishers`: over the per-connection cap
    (`MCP_MAX_PUBLISHERS_PER_CONNECTION`); `permission_denied`: one id is not the user's;
    `publisher_not_found`: staff named an id that does not exist. Nothing is created on any of these.
    On deny the publisher fields are ignored. The user's other connections, including earlier ones to the same client
    (e.g. another device), are kept. `connection_limit_reached` once the user has `MCP_MAX_ACTIVE_CONNECTIONS` active
    connections. Either way the response says where to send the browser."""
    _ensure_mcp_enabled()
    redirect_to = decide_authorization(
        request.user,
        data.query,
        data.publisher_ids,
        data.all_publishers,
        data.scopes,
        data.allow,
        http_request=request,
    )
    return {"redirect_to": redirect_to}


@router.get("mcp/connections/", response={200: list[McpConnectionOut], 404: _McpNotEnabled})
def list_mcp_connections(request: Request):
    """The signed-in user's active MCP connections, newest first. An approval whose code expired before the app
    exchanged it is left out: it never gets a token (the next approval revokes it)."""
    _ensure_mcp_enabled()
    return list(
        McpConnection.objects.in_use()
        .filter(user=request.user)
        .select_related("application")
        .prefetch_related(Prefetch("publishers", queryset=Publisher.objects.order_by("name")))
        .order_by("-created_at")
    )


@router.delete(
    "mcp/connections/{connection_id}/",
    response={204: None, 404: NinjaErrorResponse[Literal["connection_not_found"]] | _McpNotEnabled},
)
def revoke_mcp_connection(request: Request, connection_id: int):
    """Disconnect one of the user's own connections. Its access and refresh tokens stop working at once; the
    user's other connections, to the same client or not, keep working."""
    _ensure_mcp_enabled()
    revoke_connection(request.user, connection_id)
    return 204, None
