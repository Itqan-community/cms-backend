"""Timing files sent straight to Fanar, not written into tool arguments.

``upload_recitation_timings`` takes timing objects inline, so the model must write every byte, and ``/mcp/``
refuses a body over 1 MiB: a whole recitation's word timings (about 10 MB) cannot go that way. Instead
``start_recitation_timings_upload`` returns a grant: a token signed with ``SECRET_KEY`` that names the connection,
the publisher the start call named, the recitation and the quality, and expires after ``MCP_UPLOAD_URL_SECONDS``.
The client POSTs the files to ``MCP_TIMING_UPLOAD_PATH`` with the token in ``MCP_TIMING_UPLOAD_HEADER``; the view
checks the connection and that publisher again and forwards the files to the portal's timing upload as the
connection's user on that publisher, so the portal reads and checks them exactly as an upload from the web app.
Like the audio flow's signed R2 part URLs, the token is a bearer secret: anyone holding it can upload timings to
that one recitation and quality until it expires, and revoking the connection or losing the publisher ends it at
once.
"""

from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.core import signing

from apps.mcp.constants import MCP_TIMING_UPLOAD_PATH, MCP_UPLOAD_URL_SECONDS

_SALT = "fanar.mcp.timing-files"

# What a timing upload reports back, from the portal's answer: the same keys for the tool and the file upload.
TIMING_RESULT_KEYS = (
    "asset_id",
    "quality_id",
    "created_total",
    "updated_total",
    "skipped_total",
    "words_total",
    "sentences_total",
    "words_skipped",
    "sentences_skipped",
    "missing_tracks",
    "warnings",
)


@dataclass(frozen=True)
class TimingUploadGrant:
    connection_id: int
    publisher_id: int
    recitation_id: int
    quality_id: int | None


def sign_grant(grant: TimingUploadGrant) -> str:
    return signing.dumps([grant.connection_id, grant.publisher_id, grant.recitation_id, grant.quality_id], salt=_SALT)


def read_grant(token: str) -> TimingUploadGrant | None:
    """The grant ``token`` carries, or None if it is missing, forged, altered or older than its lifetime."""
    if not token:
        return None
    try:
        value = signing.loads(token, salt=_SALT, max_age=MCP_UPLOAD_URL_SECONDS)
    except signing.BadSignature:  # SignatureExpired is one too
        return None
    # Only sign_grant makes a token that verifies, but never trust a shape blindly. A token signed before grants
    # named their publisher has three items and is refused (it would expire within the hour anyway).
    if not (isinstance(value, list) and len(value) == 4 and all(_is_id(item) for item in value[:3])):
        return None
    if value[3] is not None and not _is_id(value[3]):
        return None
    return TimingUploadGrant(connection_id=value[0], publisher_id=value[1], recitation_id=value[2], quality_id=value[3])


def upload_url() -> str:
    """The upload endpoint on the API host (``MCP_RESOURCE_URI``'s), which is what the client already reaches."""
    resource = urlsplit(settings.MCP_RESOURCE_URI)
    return f"{resource.scheme}://{resource.netloc}{MCP_TIMING_UPLOAD_PATH}"


def timing_result(data: dict[str, Any]) -> dict[str, Any]:
    return {key: data[key] for key in TIMING_RESULT_KEYS}


def timing_file_errors(data: Any) -> list[str]:
    """The portal's per-file errors (in ``extra.file_errors`` of an ``upload_failed`` answer), at most 20."""
    extra = data.get("extra") if isinstance(data, dict) else None
    file_errors = extra.get("file_errors") if isinstance(extra, dict) else None
    if not isinstance(file_errors, list):
        return []
    return [str(error)[:300] for error in file_errors[:20]]


def _is_id(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1
