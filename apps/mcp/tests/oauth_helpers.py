"""Shared helpers for tests that drive the real OAuth endpoints (never the network)."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

from django.conf import settings
from django.test import override_settings
from oauth2_provider.models import Application

from apps.mcp.models import McpConnection, McpConnectionPublisher
from apps.mcp.oauth import oauth_issuer_settings
from apps.publishers.models import Publisher
from apps.users.models import User

CLAUDE_AI_CIMD_URL = "https://claude.ai/oauth/mcp-oauth-client-metadata"
CLAUDE_AI_REDIRECT_URI = "https://claude.ai/api/mcp/auth_callback"
CLAUDE_CODE_CIMD_URL = "https://claude.ai/oauth/claude-code-client-metadata"
# Claude Code registers portless loopback URIs and calls back on a random port (RFC 8252).
CLAUDE_CODE_REDIRECT_URI = "http://localhost:61904/callback"


def pkce_pair() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def url_query(url: str) -> dict[str, list[str]]:
    return parse_qs(urlsplit(url).query)


def claude_ai_document(client_id: str = CLAUDE_AI_CIMD_URL, **overrides: object) -> dict:
    # claude.ai's real CIMD document as fetched in the spike (spec §6).
    return {
        "client_id": client_id,
        "client_name": "Claude",
        "redirect_uris": [CLAUDE_AI_REDIRECT_URI],
        "grant_types": [
            "authorization_code",
            "refresh_token",
            "urn:ietf:params:oauth:grant-type:jwt-bearer",
        ],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
        **overrides,
    }


def claude_code_document() -> dict:
    # Claude Code's CIMD document as fetched in the spike (spec §6).
    return {
        "client_id": CLAUDE_CODE_CIMD_URL,
        "client_name": "Claude Code",
        "redirect_uris": ["http://localhost/callback", "http://127.0.0.1/callback"],
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": "none",
    }


def issuer_mode(resource_uri: str | None) -> override_settings:
    """Settings as loaded with MCP_RESOURCE_URI set to ``resource_uri`` (issuer pinned to its API host), or
    unset when None (DOT derives the issuer from the request host)."""
    return override_settings(
        MCP_RESOURCE_URI=resource_uri or "http://localhost:8000/mcp",
        MCP_RESOURCE_URI_CONFIGURED=bool(resource_uri),
        OAUTH2_PROVIDER={
            **settings.OAUTH2_PROVIDER,
            "OAUTH2_PROTECTED_RESOURCE_IDENTIFIER": resource_uri or "http://localhost:8000/mcp",
            **oauth_issuer_settings(resource_uri),
        },
    )


def make_connection(
    *,
    user: User,
    application: Application,
    publishers: list[Publisher],
    scope: str = "mcp:read",
    all_publishers: bool = False,
    **fields: object,
) -> McpConnection:
    """A connection covering ``publishers`` (none stored when ``all_publishers``). ``fields`` sets other columns,
    e.g. ``last_used_at``. Tests build connections through this, never ``McpConnection.objects.create``."""
    connection = McpConnection.objects.create(
        user=user,
        application=application,
        scope=scope,
        all_publishers=all_publishers,
        publisher=publishers[0] if publishers and not all_publishers else None,
        **fields,
    )
    if not all_publishers:
        McpConnectionPublisher.objects.bulk_create(
            McpConnectionPublisher(connection=connection, publisher=publisher) for publisher in publishers
        )
    return connection
