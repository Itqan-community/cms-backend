"""MCP tool registry. Empty until the read and write tools land; the endpoint already serves it."""

from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from apps.mcp.auth import McpContext


@dataclass(frozen=True)
class ToolResult:
    """What a tool call returns: MCP ``content`` blocks, optional ``structuredContent`` and ``isError``."""

    content: list[dict[str, Any]] = field(default_factory=list)
    structured: dict[str, Any] | None = None
    is_error: bool = False


def get_tools(scopes: Iterable[str]) -> list:
    """The tools a connection with ``scopes`` may see and call."""
    return []


def call_tool(ctx: "McpContext", name: str, args: dict[str, Any]) -> ToolResult:
    """Run tool ``name``; failures come back as an ``is_error`` result, never as a JSON-RPC error."""
    return ToolResult(content=[{"type": "text", "text": f"Unknown tool: {name}"}], is_error=True)
