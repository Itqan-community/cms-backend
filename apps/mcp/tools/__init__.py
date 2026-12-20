"""MCP tool registry (spec §5): which tools a connection sees, and running one.

A tool call never fails at the JSON-RPC level: an unknown tool, invalid arguments, a publisher outside the
connection's grant, a portal error or a crash all come back as a ``ToolResult`` with ``is_error`` set and a message
the model can act on.

One connection can cover several publishers (C21 spec §4.4), so every tool except ``list_my_publishers`` names the
publisher it acts on in ``publisher_id``. ``call_tool`` resolves and checks it on every call, after the arguments
are valid and before the handler runs; the handler then works only on that publisher.
"""

from collections.abc import Iterable
import json
import logging
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ImproperlyConfigured
from django.core.serializers.json import DjangoJSONEncoder
from pydantic import ValidationError

# The module, not the function: services.publishers imports tools.base, so this package may still be loading.
from apps.mcp.services import publishers as publisher_service
from apps.mcp.tools.base import PublisherInput, Tool, ToolContext, ToolError, ToolResult, args_sha256
from apps.mcp.tools.read import READ_TOOLS
from apps.mcp.tools.recitation_upload import UPLOAD_TOOLS
from apps.mcp.tools.shaping import validation_error_text
from apps.mcp.tools.write import WRITE_TOOLS

if TYPE_CHECKING:
    from apps.mcp.auth import McpContext

__all__ = [
    "REGISTRY",
    "build_registry",
    "Tool",
    "ToolContext",
    "ToolError",
    "ToolResult",
    "args_sha256",
    "call_tool",
    "get_tools",
]

logger = logging.getLogger(__name__)

LIST_PUBLISHERS_TOOL = "list_my_publishers"
MISSING_PUBLISHER_HINT = f" Call {LIST_PUBLISHERS_TOOL} to get one."


def build_registry(all_tools: Iterable[Tool]) -> dict[str, Tool]:
    """Every tool by name, in the order tools/list shows them. Fails at import when a tool breaks the publisher
    contract: only ``list_my_publishers`` goes without a publisher, and every other tool's input has ``publisher_id``.
    """
    registry = {tool.name: tool for tool in all_tools}
    for tool in registry.values():
        if tool.needs_publisher != (tool.name != LIST_PUBLISHERS_TOOL):
            raise ImproperlyConfigured(f"{tool.name}: needs_publisher is wrong")
        if tool.needs_publisher and not issubclass(tool.input_model, PublisherInput):
            raise ImproperlyConfigured(f"{tool.name}: input model must derive from PublisherInput")
    return registry


REGISTRY: dict[str, Tool] = build_registry((*READ_TOOLS, *WRITE_TOOLS, *UPLOAD_TOOLS))


def get_tools(scopes: Iterable[str]) -> list[Tool]:
    """The tools a connection with ``scopes`` may see and call."""
    granted = frozenset(scopes)
    return [tool for tool in REGISTRY.values() if tool.scope in granted]


def call_tool(ctx: "McpContext", name: str, args: dict[str, Any]) -> ToolResult:
    """Run tool ``name``; failures come back as an ``is_error`` result, never as a JSON-RPC error.

    A publisher tool's successful result always carries ``"publisher": {"id", "name"}`` (set here, so no tool can
    leave it out or name another), and an error its handler raises starts with the publisher's name.
    """
    requested = _requested_publisher_id(args)
    tool = REGISTRY.get(name)
    if tool is None or tool.scope not in ctx.scopes:
        return _error(f"Unknown tool: {name[:64]}", 404, args_sha256(args), requested=requested)
    try:
        validated = tool.input_model.model_validate(args)
    except ValidationError as error:
        errors = error.errors()
        text = validation_error_text(errors)
        if tool.needs_publisher and any(e["type"] == "missing" and e["loc"] == ("publisher_id",) for e in errors):
            text += MISSING_PUBLISHER_HINT
        return _error(text, 422, args_sha256(args), requested=requested)
    digest = args_sha256(validated.model_dump(mode="json"))
    publisher = None
    handler_ctx: Any = ctx
    if tool.needs_publisher:
        try:
            publisher = publisher_service.resolve_call_publisher(ctx.connection, validated.publisher_id)
        except ToolError as error:
            # No name here: the user may not belong to the publisher (spec §5 M5).
            return _error(error.message, error.status, digest, requested=requested)
        handler_ctx = ToolContext(user=ctx.user, connection=ctx.connection, publisher=publisher, scopes=ctx.scopes)
    publisher_id = publisher.id if publisher is not None else None
    prefix = f"{publisher.name}: " if publisher is not None else ""
    try:
        structured = tool.handler(handler_ctx, validated)
    except ToolError as error:
        return _error(prefix + error.message, error.status, digest, publisher_id, requested)
    except Exception:
        # Never the arguments in the log (S13); the traceback has what is needed.
        logger.exception(f"MCP tool failed [tool={name}, connection_id={ctx.connection.pk}]")
        return _error(prefix + "The tool failed with an internal error.", 500, digest, publisher_id, requested)
    if publisher is not None:
        structured = {
            "publisher": {"id": publisher.id, "name": publisher.name},
            **{key: value for key, value in structured.items() if key != "publisher"},
        }
    text = json.dumps(structured, cls=DjangoJSONEncoder, ensure_ascii=False)
    return ToolResult(
        content=[_text(text)],
        structured=structured,
        status=200,
        args_sha256=digest,
        publisher_id=publisher_id,
        requested_publisher_id=requested,
    )


# The audit column is a PositiveIntegerField: larger ids cannot be stored (and no publisher has one).
_MAX_STORED_ID = 2**31 - 1


def _requested_publisher_id(args: dict[str, Any]) -> int | None:
    """The raw ``publisher_id`` argument for the audit row, when it is an integer the column can hold."""
    value = args.get("publisher_id")
    return value if type(value) is int and 1 <= value <= _MAX_STORED_ID else None


def _error(
    message: str, status: int, digest: str, publisher_id: int | None = None, requested: int | None = None
) -> ToolResult:
    return ToolResult(
        content=[_text(message)],
        is_error=True,
        status=status,
        args_sha256=digest,
        publisher_id=publisher_id,
        requested_publisher_id=requested,
    )


def _text(text: str) -> dict[str, str]:
    return {"type": "text", "text": text}
