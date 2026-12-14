"""DOT's request validator with the MCP connection bookkeeping (plan Task 12, one connection per sign-in).

Set as ``OAUTH2_PROVIDER["OAUTH2_VALIDATOR_CLASS"]``. It adds two things to DOT's own behaviour:

- **Consent → code.** Fanar's consent step passes a callback under :data:`MCP_GRANT_CALLBACK`; when DOT saves
  the authorization code it hands the new ``Grant`` to it, and consent creates the ``McpConnection`` bound to
  that code. Nothing else (DOT's own authorize view, any other client) passes one.
- **Token → connection.** Every MCP access token gets an ``McpTokenLink``, written in ``_create_access_token``,
  which DOT runs inside ``save_bearer_token``'s transaction: a failed link rolls the token (and, on a refresh,
  the rotation) back with it, so a token is never left unlinked by a crash, and the code or refresh token can be
  retried. The connection comes from the code (code exchange) or from the refreshed access token's link
  (refresh). A token whose connection can't be found is issued unlinked, and ``/mcp/`` refuses it.

Tokens that are not for the MCP resource are left alone and cost no extra queries.
"""

from typing import Any

from oauth2_provider.models import AccessToken
from oauth2_provider.oauth2_validators import OAuth2Validator
from oauthlib.common import Request

from apps.mcp.models import McpConnection, McpTokenLink
from apps.mcp.oauth import is_mcp_resource

# Credentials key (so also an oauthlib request attribute) holding consent's ``Callable[[Grant], None]``.
MCP_GRANT_CALLBACK = "mcp_on_grant"
# oauthlib request attribute: the connection a refresh's new access token belongs to (None: unknown).
_REFRESH_CONNECTION_ID = "mcp_refresh_connection_id"


class McpOAuth2Validator(OAuth2Validator):
    def save_authorization_code(self, client_id: str, code: dict, request: Request, *args: Any, **kwargs: Any) -> None:
        grant = self._create_authorization_code(request, code)
        # Only an attribute set on the request itself (consent's credentials): getattr() would also find a query
        # parameter of that name, which oauthlib serves from the request's ``_params``.
        on_grant = vars(request).get(MCP_GRANT_CALLBACK)
        if callable(on_grant):
            on_grant(grant)

    def _save_bearer_token(self, token: dict, request: Request, *args: Any, **kwargs: Any) -> None:
        if request.grant_type == "refresh_token":
            # Read before DOT rotates: rotation deletes the old access token, and its link with it.
            setattr(request, _REFRESH_CONNECTION_ID, _refreshed_token_connection_id(request))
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
            return getattr(request, _REFRESH_CONNECTION_ID, None)
        return None


def _refreshed_token_connection_id(request: Request) -> int | None:
    refresh_token = getattr(request, "refresh_token_instance", None)
    if refresh_token is None or refresh_token.access_token_id is None or not is_mcp_resource(refresh_token.resource):
        # No live access token to follow (a retry within DOT's grace period returns the earlier token, which
        # is already linked), or not an MCP token.
        return None
    return (
        McpTokenLink.objects.filter(
            access_token_id=refresh_token.access_token_id,
            connection__user=request.user,
            connection__application=request.client,
        )
        .values_list("connection_id", flat=True)
        .first()
    )
