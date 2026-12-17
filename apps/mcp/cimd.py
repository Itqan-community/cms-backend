"""CIMD client allowlist and metadata fetcher (spec S3, §6).

Only the exact ``client_id`` URLs in ``CIMD_ALLOWED_CLIENT_IDS`` may register. DOT's host allowlist alone would
accept any document served anywhere on an allowed host, and the consent page would show it as that host.

DOT stores one grant type per ``Application`` and rejects a Client ID Metadata Document that lists more
than one non-refresh grant. claude.ai's document also lists ``jwt-bearer``, which Fanar never issues, so
DOT would reject it. This fetcher narrows such a document to the grants we issue and leaves every other
DOT check (SSRF guard, size and time limits, ``client_id`` match, redirect URIs, auth method) in place.
"""

from typing import Any

from django.conf import settings
from oauth2_provider.cimd import SafeMetadataFetcher

ISSUED_GRANT_TYPES = ("authorization_code", "refresh_token")


class ClientIdAllowlistCIMDPermission:
    """CIMD registration permission (DOT's ``CIMD_REGISTRATION_PERMISSION_CLASSES``): exact ``client_id`` URLs."""

    def has_permission(self, request: Any, client_id: str) -> bool:
        return client_id in settings.CIMD_ALLOWED_CLIENT_IDS


class IssuedGrantsMetadataFetcher(SafeMetadataFetcher):
    def fetch(self, client_id: str) -> tuple[dict, int]:
        metadata, max_age = super().fetch(client_id)
        grant_types = metadata.get("grant_types")
        # Only narrow documents that ask for authorization_code; anything else reaches DOT unchanged,
        # so a client without authorization_code is still rejected.
        if isinstance(grant_types, list) and "authorization_code" in grant_types:
            metadata = {**metadata, "grant_types": [g for g in grant_types if g in ISSUED_GRANT_TYPES]}
        return metadata, max_age
