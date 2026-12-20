"""JSON-RPC methods of the MCP endpoint (spec §4), served the 2025-11-25 way: stateless, with ``initialize``.

``server/discover`` is deliberately unknown (-32601). In the 2026-07-28 revision it is how a server says it
speaks that revision, and a client that gets a result stays on it for every later request, which then needs
per-request ``_meta`` validation, ``Mcp-Method``/``Mcp-Name`` header checks and ``resultType`` on every
result. Both Claude clients fall back to ``initialize`` at 2025-11-25 on -32601 (spike, spec §6).
For the same reason ``initialize`` negotiates only ``LEGACY_PROTOCOL_VERSIONS``: 2026-07-28 has no handshake,
so a request for it gets 2025-11-25. The 2026-07-28 header is still accepted so the discover probe gets -32601.
"""

import functools
import tomllib
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings

from apps.mcp.auth import McpContext
from apps.mcp.constants import LEGACY_PROTOCOL_VERSIONS, MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.tools import ToolResult, call_tool, get_tools

# Version for requests without an MCP-Protocol-Version header (initialize) and for an initialize asking for
# a version we don't support: the newest revision that has the initialize handshake.
DEFAULT_PROTOCOL_VERSION = LEGACY_PROTOCOL_VERSIONS[0]

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
UNSUPPORTED_PROTOCOL_VERSION = -32022
# Application-defined, so outside JSON-RPC's reserved -32768..-32000 range (as the MCP spec asks).
RATE_LIMITED = -31000

SERVER_NAME = "fanar"
SERVER_TITLE = "Fanar"
# Implementation.icons and .websiteUrl arrived in this revision; older ones only know name, title and version.
ICONS_PROTOCOL_VERSION = "2025-11-25"
# Served by apps.mcp.views.mcp_icon on the API host (the server's own origin, as the spec asks clients to check).
ICON_PATH = "/mcp/icon.png"
ICON_SIZE = "192x192"
ALL_SCOPES = frozenset({MCP_SCOPE_READ, MCP_SCOPE_WRITE})


def handle_jsonrpc(ctx: McpContext, message: dict, protocol_version: str) -> dict | None:
    """Answer one validated JSON-RPC message; None for a notification (or a client response), which gets 202."""
    if "method" not in message or "id" not in message:
        return None
    request_id = message["id"]
    method = message["method"]
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return error_response(request_id, INVALID_PARAMS, "params must be an object")

    if method == "initialize":
        return result_response(request_id, _initialize(params))
    if method == "ping":
        return result_response(request_id, {})
    if method == "tools/list":
        return result_response(request_id, {"tools": [_tool_definition(tool) for tool in get_tools(ctx.scopes)]})
    if method == "tools/call":
        return handle_tool_call(ctx, message)[0]
    return error_response(request_id, METHOD_NOT_FOUND, f"Method not found: {method}")


def invalid_message_reason(message: object) -> str | None:
    """Why ``message`` is not a single JSON-RPC 2.0 request, notification or response; None when it is one."""
    if not isinstance(message, dict):
        return "Expected a single JSON-RPC object; batches are not supported"
    if message.get("jsonrpc") != "2.0":
        return 'jsonrpc must be "2.0"'
    if "id" in message and not is_valid_id(message["id"]):
        return "id must be a string or an integer"
    if "method" in message:
        return None if isinstance(message["method"], str) else "method must be a string"
    if "id" in message and ("result" in message or "error" in message):
        return None  # A response from the client.
    return "Missing method"


def required_scope(message: dict) -> str:
    """The scope a message needs: ``mcp:write`` for a call to a write tool, else ``mcp:read``.

    Looked up across every tool (not only the ones the caller may see), so a write call by a read-only
    connection gets 403 ``insufficient_scope`` and the client can ask the user for more.
    """
    if not is_tool_call(message):
        return MCP_SCOPE_READ
    params = message.get("params")
    name = params.get("name") if isinstance(params, dict) else None
    for tool in get_tools(ALL_SCOPES):
        if tool.name == name:
            return tool.scope
    return MCP_SCOPE_READ


def is_tool_call(message: dict) -> bool:
    """A ``tools/call`` request (a notification with that method does nothing and is not one)."""
    return message.get("method") == "tools/call" and "id" in message


def result_response(request_id: Any, result: dict) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def error_response(request_id: Any, code: int, message: str, data: Any = None) -> dict:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def is_valid_id(value: object) -> bool:
    # bool is an int subclass, but true/false are not JSON-RPC ids; null is not allowed by MCP.
    return isinstance(value, str) or (isinstance(value, int) and not isinstance(value, bool))


SERVER_INSTRUCTIONS = (
    "Every tool except list_my_publishers acts on one publisher, named by publisher_id. Call list_my_publishers "
    "first. If the user has not said which publisher, ask them. Use the same publisher for the whole task, and say "
    "which publisher you acted on."
)


def _initialize(params: dict) -> dict:
    requested = params.get("protocolVersion")
    version = requested if requested in LEGACY_PROTOCOL_VERSIONS else DEFAULT_PROTOCOL_VERSION
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {}},
        "serverInfo": _server_info(version),
        "instructions": SERVER_INSTRUCTIONS,
    }


def _server_info(version: str) -> dict[str, Any]:
    """The server's ``Implementation``: with the Fanar icon (C16) for clients on 2025-11-25.

    The icon is an https URL on the API host rather than a ``data:`` URI: it is fetched once and cached, while
    claude.ai re-initializes several times per chat and would carry the image in every answer.
    """
    info: dict[str, Any] = {"name": SERVER_NAME, "title": SERVER_TITLE, "version": server_version()}
    if version == ICONS_PROTOCOL_VERSION:
        resource = urlsplit(settings.MCP_RESOURCE_URI)
        info["websiteUrl"] = settings.FRONTEND_BASE_URL
        info["icons"] = [
            {"src": f"{resource.scheme}://{resource.netloc}{ICON_PATH}", "mimeType": "image/png", "sizes": [ICON_SIZE]}
        ]
    return info


def handle_tool_call(ctx: McpContext, message: dict) -> tuple[dict, ToolResult | None]:
    """Answer a ``tools/call`` request; also return the tool's result (None when the params were malformed and
    no tool ran), which the endpoint records in the audit table."""
    request_id = message["id"]
    params = message.get("params")
    if params is None:
        params = {}
    if not isinstance(params, dict):
        return error_response(request_id, INVALID_PARAMS, "params must be an object"), None
    name = params.get("name")
    if not isinstance(name, str) or not name:
        return error_response(request_id, INVALID_PARAMS, "params.name must be a tool name"), None
    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return error_response(request_id, INVALID_PARAMS, "params.arguments must be an object"), None
    result = call_tool(ctx, name, arguments)
    return result_response(request_id, _tool_result(result)), result


def _tool_result(result: ToolResult) -> dict:
    body: dict[str, Any] = {"content": result.content, "isError": result.is_error}
    if result.structured is not None:
        body["structuredContent"] = result.structured
    return body


def _tool_definition(tool: Any) -> dict:
    definition: dict[str, Any] = {
        "name": tool.name,
        "description": tool.description,
        "inputSchema": tool.input_model.model_json_schema(),
    }
    if tool.annotations:
        definition["annotations"] = tool.annotations
    return definition


@functools.cache
def server_version() -> str:
    """The backend's release version, from pyproject.toml (shipped in the image; the app is not installed)."""
    try:
        with open(settings.BASE_DIR / "pyproject.toml", "rb") as file:
            return str(tomllib.load(file)["project"]["version"])
    except (OSError, KeyError, tomllib.TOMLDecodeError):
        return "0.0.0"
