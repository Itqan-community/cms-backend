"""OAuth helpers for MCP tokens (spec S1, S2, S7).

``config.settings`` imports this module to wire ``token_expires_in`` into DOT, so nothing here may touch
models or settings at import time.
"""

from typing import TYPE_CHECKING

from django.conf import settings
from oauthlib.common import Request

from apps.mcp.constants import MCP_ACCESS_TOKEN_SECONDS, MCP_SCOPE_PREFIX

if TYPE_CHECKING:
    from django.http import QueryDict

# Lifetime of every non-MCP access token (developer apps, OIDC).
DEFAULT_ACCESS_TOKEN_SECONDS = 86400


def is_mcp_resource(resource: list[str] | str | None) -> bool:
    """True when a token with these RFC 8707 resource indicator(s) would be accepted for the MCP endpoint.

    Uses DOT's own audience matcher (the one ``AccessToken.allows_audience`` uses: URL prefix, with
    scheme/host case, default ports and dot segments normalized), so e.g. a host-root resource counts as
    MCP here exactly when DOT would accept it on ``/mcp``. An empty resource means an unrestricted token,
    which is not an MCP token.
    """
    if not resource:
        return False
    values = [resource] if isinstance(resource, str) else list(resource)
    # Imported here: config.settings imports this module, and DOT's settings read Django settings.
    from oauth2_provider.settings import oauth2_settings

    validator = oauth2_settings.RESOURCE_SERVER_TOKEN_RESOURCE_VALIDATOR
    # allows_audience() accepts any restricted token when no validator is configured; fail closed the same way.
    return validator is None or bool(validator(settings.MCP_RESOURCE_URI, values))


def is_mcp_authorization_request(params: "QueryDict") -> bool:
    """True when an authorize request asks for an MCP scope or for the MCP resource (spec S2).

    Such a request must go through Fanar's consent step, never DOT's approval page. ``resource`` values are
    split on whitespace because DOT's approval form posts several resources as one space-separated field.
    """
    scopes = " ".join(params.getlist("scope")).split()
    if any(scope.startswith(MCP_SCOPE_PREFIX) for scope in scopes):
        return True
    resources = " ".join(params.getlist("resource")).split()
    return is_mcp_resource(resources)


def token_expires_in(request: Request) -> int:
    """oauthlib ``expires_in`` callable: 1 h for MCP tokens, 24 h for everything else."""
    if is_mcp_resource(_token_resource(request)):
        return MCP_ACCESS_TOKEN_SECONDS
    return DEFAULT_ACCESS_TOKEN_SECONDS


def _token_resource(request: Request) -> list[str]:
    """The resource the token being issued will carry.

    oauthlib calls ``expires_in`` before DOT's ``save_bearer_token`` resolves ``request.resource``, so
    this mirrors DOT's precedence: the ``resource`` parameter(s) when sent, otherwise the resource of
    the authorization grant or of the refresh token being exchanged.
    """
    requested = [value for key, value in (getattr(request, "decoded_body", None) or []) if key == "resource"]
    if not requested:
        single = getattr(request, "resource", None)
        if isinstance(single, str) and single:
            requested = [single]
    if requested:
        return requested

    grant_type = getattr(request, "grant_type", None)
    if grant_type == "authorization_code":
        from oauth2_provider.models import get_grant_model

        resource = (
            get_grant_model()
            .objects.filter(code=request.code, application=request.client)
            .values_list("resource", flat=True)
            .first()
        )
        return resource or []
    if grant_type == "refresh_token":
        refresh_token = getattr(request, "refresh_token_instance", None)
        return list(refresh_token.resource or []) if refresh_token is not None else []
    return []
