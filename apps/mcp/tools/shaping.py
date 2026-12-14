"""How tool results are shaped for the model (spec S9, §3 payload size).

Text written by people outside the publisher's control (issue reports and their comments, access-request
reasons, reporter and developer names, asset descriptions) never appears as a bare string: it is wrapped by
``shape_text`` in an ``untrusted_text`` field, cut at ``MCP_TEXT_MAX_CHARS``, so a client can tell data from
instructions and one long field cannot flood the context.
"""

from typing import Any

from apps.mcp.constants import MCP_TEXT_MAX_CHARS
from apps.mcp.dispatch import GENERIC_ERROR_MESSAGE, PortalResponse

# The locations ninja prefixes to a validation error ("query", "body"...): noise for the model.
_LOCATION_ROOTS = frozenset({"query", "body", "path", "header", "cookie", "form", "file"})


def shape_text(value: str | None) -> dict[str, Any]:
    """Wrap free text from outside: ``{"untrusted_text": <at most MCP_TEXT_MAX_CHARS>, "truncated": bool}``."""
    text = value or ""
    return {"untrusted_text": text[:MCP_TEXT_MAX_CHARS], "truncated": len(text) > MCP_TEXT_MAX_CHARS}


def channels(row: dict[str, Any]) -> list[str]:
    """The distribution channels an asset is on, from the portal's ``in_<channel>`` flags."""
    return [name for name in ("gallery", "public_api", "cli", "tenants") if row.get(f"in_{name}")]


def portal_error_text(response: PortalResponse) -> str:
    """A failed portal call in words: the backend's message, status and error name, plus any field errors.

    Any status outside 2xx is a failure here, redirects included (they carry no message of their own).
    """
    message = response.error_message or str(GENERIC_ERROR_MESSAGE)
    data = response.data if isinstance(response.data, dict) else {}
    error_name = data.get("error_name")
    detail = f"HTTP {response.status}, {error_name}" if isinstance(error_name, str) else f"HTTP {response.status}"
    text = f"{message} ({detail})"
    fields = _field_errors(data.get("extra"))
    if fields:
        text += ": " + "; ".join(fields)
    return text


def validation_error_text(errors: list[dict[str, Any]]) -> str:
    """Pydantic errors as ``field: message`` pairs; the rejected values are never echoed."""
    return "Invalid arguments: " + "; ".join(_field_errors(errors) or ["invalid input"])


def _field_errors(errors: Any) -> list[str]:
    """``loc: msg`` for each error of a pydantic / ninja validation list (the portal puts them in ``extra``)."""
    if not isinstance(errors, list):
        return []
    lines = []
    for error in errors:
        if not isinstance(error, dict) or not isinstance(error.get("msg"), str):
            continue
        loc = [str(part) for part in error.get("loc") or ()]
        if loc and loc[0] in _LOCATION_ROOTS:
            loc = loc[1:]
        lines.append(f"{'.'.join(loc)}: {error['msg']}" if loc else error["msg"])
    return lines
