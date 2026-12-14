"""Auth backends that keep MCP-bound OAuth tokens out of everything but the MCP endpoint (spec S1)."""

from django.core.exceptions import SuspiciousOperation
from oauth2_provider.backends import OAuth2Backend
from oauth2_provider.oauth2_backends import get_oauthlib_core

from apps.mcp.constants import MCP_ENDPOINT_PATH
from apps.mcp.oauth import is_mcp_resource


class FanarOAuth2Backend(OAuth2Backend):
    """DOT's bearer-token backend, minus tokens bound to the MCP resource.

    ``OAuth2TokenMiddleware`` runs on every request, so without this an MCP token could set
    ``request.user`` on Django admin or the portal. The MCP endpoint authenticates its own tokens.
    """

    def authenticate(self, request=None, **credentials):
        if request is None:
            return None
        if request.path_info.rstrip("/") == MCP_ENDPOINT_PATH:
            # The MCP endpoint authenticates its bearer itself; looking the token up here would cost a query.
            return None
        try:
            valid, oauth_request = get_oauthlib_core().verify_request(request, scopes=[])
        except ValueError as error:
            if str(error) == "Invalid hex encoding in query string.":
                raise SuspiciousOperation(error) from error
            raise
        if not valid or is_mcp_resource(oauth_request.access_token.resource):
            return None
        return oauth_request.user
