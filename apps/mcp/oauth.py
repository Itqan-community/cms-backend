"""OAuth helpers for MCP tokens (spec S1, S2, S7).

``config.settings`` imports this module to wire ``token_expires_in`` into DOT, so nothing here may touch
models or settings at import time.
"""

from django.conf import settings
from oauthlib.common import Request

from apps.mcp.constants import MCP_ACCESS_TOKEN_SECONDS

# Lifetime of every non-MCP access token (developer apps, OIDC).
DEFAULT_ACCESS_TOKEN_SECONDS = 86400


def is_mcp_resource(resource: list[str] | str | None) -> bool:
    """True when the RFC 8707 resource indicator(s) name the MCP endpoint (a trailing slash is ignored)."""
    if not resource:
        return False
    values = [resource] if isinstance(resource, str) else resource
    target = settings.MCP_RESOURCE_URI.rstrip("/")
    return any(isinstance(value, str) and value.rstrip("/") == target for value in values)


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
