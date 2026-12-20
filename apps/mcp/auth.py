"""Bearer-token authentication for the MCP endpoint (spec §1 step 7, S2, S7).

The global OAuth middleware and ``OAuth2Auth`` refuse MCP-bound tokens (S1), so ``/mcp/`` authenticates the
bearer itself and never reads ``request.user``. A token is accepted only when every one of these holds:

- DOT finds it (by its checksum) and it has not expired;
- it is bound to the MCP resource (a non-empty RFC 8707 ``resource``; an unrestricted token is not an MCP token);
- it carries ``mcp:read``;
- it belongs to an active user (client-credentials tokens have none);
- it is linked to an active ``McpConnection`` of that user and client (``McpTokenLink``), i.e. it was issued
  from a code Fanar's consent minted, or refreshed from such a token. An unlinked token is refused;
- its user still reaches at least one publisher the connection covers (staff reach any; others need an active
  membership; an ``all_publishers`` connection covers every publisher the user reaches). Some portal endpoints have
  no permission check and would answer a removed member with an empty page, which reads as "nothing there".

Cost: the token lookup (with user and application) and the link lookup (with the connection and the
reach check), plus an UPDATE of ``last_used_at`` at most once a minute per connection.
"""

from dataclasses import dataclass
import datetime
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import BooleanField, Case, Exists, OuterRef, Q, Value, When
from django.http import HttpRequest
from django.utils import timezone
from oauth2_provider.settings import oauth2_settings
from oauth2_provider.utils import parse_bearer_token

from apps.mcp.constants import MCP_CHALLENGE_SCOPE, MCP_SCOPE_READ
from apps.mcp.models import McpConnection, McpConnectionPublisher, McpTokenLink
from apps.mcp.oauth import is_mcp_resource
from apps.mcp.services.publishers import reachable_q
from apps.publishers.models import PublisherMember
from apps.users.models import User

LAST_USED_RESOLUTION = datetime.timedelta(seconds=60)


@dataclass(frozen=True)
class McpContext:
    """Who is calling: the token's user, their connection (publisher, granted scope) and the effective scopes."""

    user: User
    connection: McpConnection
    scopes: frozenset[str]


class McpAuthError(Exception):
    """Rejects the call with an RFC 6750 ``WWW-Authenticate`` challenge.

    ``error`` is None when no token was sent (RFC 6750 §3.1: then the challenge carries no error code).
    """

    def __init__(self, error: str | None, status: int = 401, scope: str = MCP_CHALLENGE_SCOPE) -> None:
        super().__init__(error or "missing_token")
        self.error = error
        self.status = status
        self.scope = scope

    def www_authenticate(self) -> str:
        params = [f'scope="{self.scope}"', f'resource_metadata="{resource_metadata_url()}"']
        if self.error:
            params.insert(0, f'error="{self.error}"')
        return "Bearer " + ", ".join(params)


def resource_metadata_url() -> str:
    """RFC 9728 metadata URL for ``MCP_RESOURCE_URI``: the well-known path inserted before the resource path."""
    resource = urlsplit(settings.MCP_RESOURCE_URI)
    return f"{resource.scheme}://{resource.netloc}/.well-known/oauth-protected-resource{resource.path.rstrip('/')}"


def authenticate_mcp_request(request: HttpRequest) -> McpContext:
    raw_token = parse_bearer_token(request.headers.get("authorization", ""))
    if not raw_token:
        raise McpAuthError(None)

    # DOT's own lookup (by token checksum, with user and application), so raw tokens are never compared here.
    token = oauth2_settings.OAUTH2_VALIDATOR_CLASS()._load_access_token(raw_token)
    if (
        token is None
        or token.is_expired()
        or not token.resource
        or not is_mcp_resource(token.resource)
        or not token.allow_scopes([MCP_SCOPE_READ])
        or token.user_id is None
        or token.application_id is None
        or not token.user.is_active
    ):
        raise McpAuthError("invalid_token")

    # One query for the link, the connection and "does the user still reach a publisher it covers".
    covers_reachable = Exists(
        McpConnectionPublisher.objects.filter(connection_id=OuterRef("connection_id")).filter(
            reachable_q(token.user, "publisher_id")
        )
    )
    any_membership = (
        Value(True)
        if token.user.is_staff
        else Exists(PublisherMember.objects.filter(user_id=token.user_id, status=PublisherMember.StatusChoice.ACTIVE))
    )
    link = (
        McpTokenLink.objects.select_related("connection")
        .filter(access_token_id=token.pk, connection__revoked_at__isnull=True)
        .annotate(
            any_reachable=Case(
                When(connection__all_publishers=True, then=any_membership),
                default=covers_reachable,
                output_field=BooleanField(),
            )
        )
        .first()
    )
    if link is None or not link.any_reachable:
        raise McpAuthError("invalid_token")
    connection = link.connection
    # The token endpoint only links a token to its own user's connection for its own client; check anyway.
    if connection.user_id != token.user_id or connection.application_id != token.application_id:
        raise McpAuthError("invalid_token")
    # Already loaded with the token: spares a query for anything that reads them off the connection.
    connection.user = token.user
    connection.application = token.application

    # Effective scopes: what the token carries, capped by what the user granted at consent.
    scopes = frozenset(token.scope.split()) & frozenset(connection.scope.split())
    if MCP_SCOPE_READ not in scopes:
        raise McpAuthError("invalid_token")

    _touch(connection)
    return McpContext(user=token.user, connection=connection, scopes=scopes)


def context_for_connection(connection_id: int) -> McpContext:
    """The context of a call that carries no bearer token but a grant signed for ``connection_id`` (the timing
    file upload): the token-free half of ``authenticate_mcp_request``, checked now rather than when the grant was
    signed. The connection must be active, its user active and still Itqan staff or a member of its publisher.
    The scopes are those granted at consent. Raises ``McpAuthError("invalid_token")`` otherwise.

    Cost: one query (connection, user, application, publisher and the membership check), plus ``_touch``.
    """
    connection = (
        McpConnection.objects.select_related("user", "application", "publisher")
        .filter(pk=connection_id, revoked_at__isnull=True, user__is_active=True)
        .annotate(
            user_is_member=Exists(
                PublisherMember.objects.filter(
                    user_id=OuterRef("user_id"),
                    publisher_id=OuterRef("publisher_id"),
                    status=PublisherMember.StatusChoice.ACTIVE,
                )
            )
        )
        .first()
    )
    if connection is None or not (connection.user.is_staff or connection.user_is_member):
        raise McpAuthError("invalid_token")
    scopes = frozenset(connection.scope.split())
    if MCP_SCOPE_READ not in scopes:
        raise McpAuthError("invalid_token")
    _touch(connection)
    return McpContext(user=connection.user, connection=connection, scopes=scopes)


def require_scope(ctx: McpContext, scope: str) -> None:
    """403 ``insufficient_scope`` when the call needs a scope the connection lacks (e.g. ``mcp:write``).

    The challenge names both scopes, as the 401 does: clients ask for exactly the challenge's scope, and the
    step-up must keep the read scope the connection already holds (MCP 2025-11-25 step-up guidance).
    """
    if scope not in ctx.scopes:
        raise McpAuthError("insufficient_scope", status=403, scope=MCP_CHALLENGE_SCOPE)


def _touch(connection: McpConnection) -> None:
    """Record use at most once a minute, with a bare UPDATE: ``save()`` would also move ``updated_at``."""
    now = timezone.now()
    cutoff = now - LAST_USED_RESOLUTION
    if connection.last_used_at is not None and connection.last_used_at >= cutoff:
        return
    McpConnection.objects.filter(Q(last_used_at__isnull=True) | Q(last_used_at__lt=cutoff), pk=connection.pk).update(
        last_used_at=now
    )
    connection.last_used_at = now
