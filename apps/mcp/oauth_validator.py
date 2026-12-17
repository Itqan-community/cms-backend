"""DOT's request validator with the MCP connection bookkeeping (plan Task 12, one connection per sign-in).

Set as ``OAUTH2_PROVIDER["OAUTH2_VALIDATOR_CLASS"]``. It adds three things to DOT's own behaviour:

- **Consent → code.** Fanar's consent step passes a callback under :data:`MCP_GRANT_CALLBACK`; when DOT saves
  the authorization code it hands the new ``Grant`` to it, and consent creates the ``McpConnection`` bound to
  that code. Nothing else (DOT's own authorize view, any other client) passes one.
- **Token → connection.** Every MCP access token gets an ``McpTokenLink``, written in ``_create_access_token``,
  which DOT runs inside ``save_bearer_token``'s transaction: a failed link rolls the token (and, on a refresh,
  the rotation) back with it, so a token is never left unlinked by a crash, and the code or refresh token can be
  retried. The connection comes from the code (code exchange) or from the refreshed access token's link
  (refresh). A code exchange whose connection can't be found is issued unlinked, and ``/mcp/`` refuses it.
- **Revoked → no refresh.** An MCP refresh needs its connection to be live: the refresh locks the connection row
  in the token's transaction, so it either sees a revoke that got there first and fails with ``invalid_grant``
  (minting nothing), or holds the revoke back until its new token is linked, and the revoke then ends that token.

Tokens that are not for the MCP resource are left alone and cost no extra queries.
"""

from typing import Any

from oauth2_provider.models import AccessToken, RefreshToken
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.common import Request
from oauthlib.oauth2.rfc6749.errors import InvalidGrantError

from apps.mcp.models import McpConnection, McpTokenLink
from apps.mcp.oauth import is_mcp_resource

# Credentials key (so also an oauthlib request attribute) holding consent's ``Callable[[Grant], None]``.
MCP_GRANT_CALLBACK = "mcp_on_grant"
# oauthlib request attribute: the connection a refresh's new access token belongs to (None: unknown).
_REFRESH_CONNECTION_ID = "mcp_refresh_connection_id"


class _RevokedConnectionError(InvalidGrantError):
    """``invalid_grant`` for a refresh whose connection is gone. Raised from the token save, past the point where
    oauthlib adds its JSON response headers, so it carries them itself."""

    description = "The MCP connection was revoked."

    @property
    def headers(self) -> dict[str, str]:
        return {"Content-Type": "application/json", "Cache-Control": "no-store", "Pragma": "no-cache"}


class McpOAuth2Validator(OAuth2Validator):
    def save_authorization_code(self, client_id: str, code: dict, request: Request, *args: Any, **kwargs: Any) -> None:
        grant = self._create_authorization_code(request, code)
        # Only an attribute set on the request itself (consent's credentials): getattr() would also find a query
        # parameter of that name, which oauthlib serves from the request's ``_params``.
        on_grant = vars(request).get(MCP_GRANT_CALLBACK)
        if callable(on_grant):
            on_grant(grant)

    def _save_bearer_token(self, token: dict, request: Request, *args: Any, **kwargs: Any) -> None:
        refresh_token = getattr(request, "refresh_token_instance", None)
        if (
            request.grant_type == "refresh_token"
            and refresh_token is not None
            and is_mcp_resource(refresh_token.resource)
        ):
            # Read before DOT rotates: rotation deletes the old access token, and its link with it.
            connection_id = _lock_refreshed_token_connection(request, refresh_token)
            if connection_id is None:
                # Revoked, or never linked: raising rolls back this transaction, so nothing is minted or rotated.
                raise _RevokedConnectionError(request=request)
            setattr(request, _REFRESH_CONNECTION_ID, connection_id)
        return super()._save_bearer_token(token, request, *args, **kwargs)

    def _create_access_token(
        self, expires: Any, request: Request, token: dict, source_refresh_token: Any = None
    ) -> AccessToken:
        access_token = super()._create_access_token(expires, request, token, source_refresh_token)
        if is_mcp_resource(access_token.resource):
            connection_id = self._connection_id_for(request)
            if connection_id is not None:
                McpTokenLink.objects.create(access_token=access_token, connection_id=connection_id)
        return access_token

    @staticmethod
    def _connection_id_for(request: Request) -> int | None:
        if request.grant_type == "authorization_code":
            # oauthlib saves the token before it invalidates the code, so the grant (and its connection) is
            # still there. Filtering on the user and client too keeps a link from ever naming someone else's.
            return (
                McpConnection.objects.filter(
                    grant__code=request.code,
                    grant__application=request.client,
                    user=request.user,
                    application=request.client,
                )
                .values_list("pk", flat=True)
                .first()
            )
        if request.grant_type == "refresh_token":
            # Only what _save_bearer_token set on the request itself: getattr() would also find a body or query
            # parameter of that name (a developer refresh that narrows to the MCP resource never sets it).
            return vars(request).get(_REFRESH_CONNECTION_ID)
        return None


def _lock_refreshed_token_connection(request: Request, refresh_token: RefreshToken) -> int | None:
    """The live connection the refreshed access token is linked to, locked until the token transaction ends.

    The lock orders the refresh with ``McpConnection.revoke()``, which updates the same row first: a refresh that
    waited on a revoke re-reads the row and finds it revoked; a revoke that waited on a refresh then finds the
    refresh's new token linked and ends it.
    """
    if refresh_token.access_token_id is None:
        # DOT's refresh grace period is off, so a refresh token that gets here still has its access token. Without
        # one there is no link to follow.
        return None
    return (
        McpConnection.objects.select_for_update(of=("self",))
        .filter(
            token_links__access_token_id=refresh_token.access_token_id,
            user=request.user,
            application=request.client,
            revoked_at__isnull=True,
        )
        .values_list("pk", flat=True)
        .first()
    )
