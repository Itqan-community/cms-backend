"""OAuth helpers for MCP tokens (spec S1, S2, S7).

``config.settings`` imports this module to wire ``token_expires_in`` into DOT, so nothing here may touch
models or settings at import time.
"""

from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from django.conf import settings
from oauthlib.common import Request

from apps.mcp.constants import MCP_ACCESS_TOKEN_SECONDS, MCP_SCOPE_PREFIX

if TYPE_CHECKING:
    from django.http import QueryDict

# Lifetime of every non-MCP access token (developer apps, OIDC).
DEFAULT_ACCESS_TOKEN_SECONDS = 86400

# Hosts that can never be a deployment's public API host.
LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def mcp_authorization_server(resource_uri: str) -> str:
    """The OAuth server for an MCP resource: the same API host, mounted at /o."""
    resource = urlsplit(resource_uri)
    return f"{resource.scheme}://{resource.netloc}/o"


def oauth_issuer_settings(configured_resource_uri: str | None) -> dict[str, Any]:
    """DOT settings that pin the issuer, for ``OAUTH2_PROVIDER`` (spec S6, ruling 4).

    With ``MCP_RESOURCE_URI`` configured, the issuer is ``<its API host>/o``. Pinned, the RFC 8414 ``issuer``,
    the RFC 9207 ``iss`` and the protected-resource ``authorization_servers`` agree whichever host a request
    arrives on (the staging web app proxies /portal/, where consent mints codes). Not configured, both stay
    unset and DOT derives them from the request host, as it always did: an unset MCP-only variable must never
    move every OAuth/OIDC client's issuer to a localhost default.
    """
    if not configured_resource_uri:
        return {"OIDC_ISS_ENDPOINT": "", "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": []}
    issuer = mcp_authorization_server(configured_resource_uri)
    return {"OIDC_ISS_ENDPOINT": issuer, "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": [issuer]}


def is_mcp_token(token: Any) -> bool:
    """True for a token issued for the MCP endpoint, which nothing but that endpoint may accept.

    The ``mcp:*`` scopes are stored on the token and only MCP consent grants them, so they classify it for its
    whole lifetime even if ``MCP_RESOURCE_URI`` later changes or is unset. The resource check also covers a token
    bound to the MCP endpoint without MCP scopes.
    """
    scopes = (getattr(token, "scope", None) or "").split()
    return any(scope.startswith(MCP_SCOPE_PREFIX) for scope in scopes) or is_mcp_resource(
        getattr(token, "resource", None)
    )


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
    """True when an authorize request asks for an MCP scope or for the MCP resource, or comes from a client
    that registers through its metadata document (spec S2, S3).

    Such a request must go through Fanar's consent step, never DOT's approval page. CIMD clients (an
    ``https://`` ``client_id``) are only for MCP: on DOT's page they could get developer-API tokens under a
    self-chosen name, so consent refuses their non-``mcp:`` scopes instead. ``resource`` values are split on
    whitespace because DOT's approval form posts several resources as one space-separated field.
    """
    # Imported here: config.settings imports this module, and DOT's cimd module imports its models.
    from oauth2_provider.cimd import is_cimd_client_id

    if any(is_cimd_client_id(client_id) for client_id in params.getlist("client_id")):
        return True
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
    the authorization grant or of the refresh token being exchanged. A blank ``resource=`` counts as not sent,
    as it does for DOT, so the token inherits the grant's resource and its lifetime follows that.
    """
    requested = [
        value
        for key, value in (getattr(request, "decoded_body", None) or [])
        if key == "resource" and isinstance(value, str) and value.strip()
    ]
    if not requested:
        single = getattr(request, "resource", None)
        if isinstance(single, str) and single.strip():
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
