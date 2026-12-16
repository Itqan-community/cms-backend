"""MCP tool registry (spec §5): which tools a connection sees, and running one.

A tool call never fails at the JSON-RPC level: an unknown tool, invalid arguments, a portal error or a crash
all come back as a ``ToolResult`` with ``is_error`` set and a message the model can act on.
"""

from collections.abc import Iterable
import json
import logging
from typing import TYPE_CHECKING, Any

from django.core.serializers.json import DjangoJSONEncoder
from pydantic import ValidationError

from apps.mcp.tools.base import Tool, ToolError, ToolResult, args_sha256
from apps.mcp.tools.read import READ_TOOLS
from apps.mcp.tools.recitation_upload import UPLOAD_TOOLS
from apps.mcp.tools.shaping import validation_error_text
from apps.mcp.tools.write import WRITE_TOOLS

if TYPE_CHECKING:
    from apps.mcp.auth import McpContext

__all__ = ["REGISTRY", "Tool", "ToolError", "ToolResult", "args_sha256", "call_tool", "get_tools"]

logger = logging.getLogger(__name__)

# Every tool by name, in the order tools/list shows them.
REGISTRY: dict[str, Tool] = {tool.name: tool for tool in (*READ_TOOLS, *WRITE_TOOLS, *UPLOAD_TOOLS)}


def get_tools(scopes: Iterable[str]) -> list[Tool]:
    """The tools a connection with ``scopes`` may see and call."""
    granted = frozenset(scopes)
    return [tool for tool in REGISTRY.values() if tool.scope in granted]


def call_tool(ctx: "McpContext", name: str, args: dict[str, Any]) -> ToolResult:
    """Run tool ``name``; failures come back as an ``is_error`` result, never as a JSON-RPC error."""
    tool = REGISTRY.get(name)
    if tool is None or tool.scope not in ctx.scopes:
        return _error(f"Unknown tool: {name[:64]}", 404, args_sha256(args))
    try:
        validated = tool.input_model.model_validate(args)
    except ValidationError as error:
        return _error(validation_error_text(error.errors()), 422, args_sha256(args))
    digest = args_sha256(validated.model_dump(mode="json"))
    try:
        structured = tool.handler(ctx, validated)
    except ToolError as error:
        return _error(error.message, error.status, digest)
    except Exception:
        # Never the arguments in the log (S13); the traceback has what is needed.
        logger.exception(f"MCP tool failed [tool={name}, connection_id={ctx.connection.pk}]")
        return _error("The tool failed with an internal error.", 500, digest)
    text = json.dumps(structured, cls=DjangoJSONEncoder, ensure_ascii=False)
    return ToolResult(content=[_text(text)], structured=structured, status=200, args_sha256=digest)


def _error(message: str, status: int, digest: str) -> ToolResult:
    return ToolResult(content=[_text(message)], is_error=True, status=status, args_sha256=digest)


def _text(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}
