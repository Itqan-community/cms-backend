"""Shared helpers for tests that drive the real OAuth endpoints (never the network)."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlsplit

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
