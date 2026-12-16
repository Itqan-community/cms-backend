"""The building blocks of MCP tools: their definition, their result and their argument models."""

from collections.abc import Callable
from dataclasses import dataclass, field
import hashlib
import json
from typing import TYPE_CHECKING, Any

from pydantic import BaseModel, ConfigDict, Field, field_validator

from apps.mcp.constants import MCP_PAGE_SIZE_DEFAULT, MCP_PAGE_SIZE_MAX

if TYPE_CHECKING:
    from apps.mcp.auth import McpContext

# Annotations of every read tool: no side effects, and only Fanar's own data (spec S9).
READ_ANNOTATIONS: dict[str, bool] = {"readOnlyHint": True, "openWorldHint": False}


@dataclass(frozen=True)
class ToolResult:
    """What a tool call returns: MCP ``content`` blocks, optional ``structuredContent`` and ``isError``.

    ``status`` and ``args_sha256`` are for the audit row only and never reach the client: the portal's HTTP
    status (or 404 for an unknown tool, 422 for invalid arguments, 500 for a crash) and the arguments' digest.
    """

    content: list[dict[str, Any]] = field(default_factory=list)
    structured: dict[str, Any] | None = None
    is_error: bool = False
    status: int = 200
    args_sha256: str = ""


@dataclass(frozen=True)
class Tool:
    """One MCP tool. ``handler`` gets the validated arguments and returns the structured result, or raises
    ``ToolError``. ``scope`` is the OAuth scope a connection needs to see and call it."""

    name: str
    description: str
    input_model: type[BaseModel]
    scope: str
    annotations: dict[str, Any]
    handler: "Callable[[McpContext, Any], dict[str, Any]]"


class ToolError(Exception):
    """A failure the model should read (``isError: true``), e.g. the portal's own error message."""

    def __init__(self, message: str, status: int) -> None:
        super().__init__(message)
        self.message = message
        self.status = status


def args_sha256(args: Any) -> str:
    """SHA-256 of the canonical JSON (sorted keys, no spaces) of ``args``: what the audit row keeps (S13).

    ``surrogatepass``: JSON can carry a lone surrogate (``"\\ud800"``), which strict UTF-8 refuses; any valid
    text encodes exactly as with strict UTF-8, so its digest is unchanged.
    """
    canonical = json.dumps(args, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).hexdigest()


def _compact_schema(schema: dict[str, Any]) -> None:
    """Keep ``tools/list`` small (§3): drop the titles pydantic derives from property names, and write an
    optional ``X | None = None`` argument as plain ``X`` (leaving it out means the same as null)."""
    schema.pop("title", None)
    for name, prop in schema.get("properties", {}).items():
        prop.pop("title", None)
        variants = prop.get("anyOf")
        if prop.get("default", ...) is None and isinstance(variants, list) and {"type": "null"} in variants:
            others = [variant for variant in variants if variant != {"type": "null"}]
            if len(others) == 1:
                rest = {key: value for key, value in prop.items() if key not in ("anyOf", "default")}
                schema["properties"][name] = {**others[0], **rest}


class ToolInput(BaseModel):
    """Base of every tool's arguments. Unknown arguments are an error, not silently dropped."""

    model_config = ConfigDict(extra="forbid", json_schema_extra=_compact_schema)


class PageInput(ToolInput):
    """Pagination every list tool forwards to the portal (spec S12: at most ``MCP_PAGE_SIZE_MAX`` rows)."""

    page: int = Field(1, ge=1)
    page_size: int = Field(
        MCP_PAGE_SIZE_DEFAULT,
        ge=1,
        le=MCP_PAGE_SIZE_MAX,
        description=f"Rows per page; larger values are capped at {MCP_PAGE_SIZE_MAX}.",
    )

    @field_validator("page_size", mode="before")
    @classmethod
    def _cap_page_size(cls, value: Any) -> Any:
        if isinstance(value, int) and not isinstance(value, bool) and value > MCP_PAGE_SIZE_MAX:
            return MCP_PAGE_SIZE_MAX
        return value
