"""Per-connection rate limits for the MCP endpoint (spec S12): fixed one-minute windows in the shared cache.

Each authenticated request increments exactly one counter: ``tools/call`` requests count toward
``MCP_RATE_PER_MIN``, every other request (initialize, ping, tools/list, notifications...) toward
``MCP_PROTOCOL_RATE_PER_MIN``. Write-tool calls also count toward ``MCP_WRITE_RATE_PER_MIN``. So a request
costs one cache round-trip (an atomic INCR on Redis), two for a write, plus an ADD on the first request of a
window.
"""

import time

from django.core.cache import cache

from apps.mcp.constants import MCP_PROTOCOL_RATE_PER_MIN, MCP_RATE_PER_MIN, MCP_WRITE_RATE_PER_MIN

WINDOW_SECONDS = 60
# Counters outlive their window a little, so a slow clock on one worker never resurrects a stale count.
_KEY_TIMEOUT = WINDOW_SECONDS + 10


def allow_call(connection_id: int, is_write: bool, is_tool_call: bool = True) -> int | None:
    """Count one request; return the seconds to wait (``Retry-After``) when over a limit, else None.

    ``is_tool_call=False`` is any request but ``tools/call``; ``is_write`` only applies to tool calls.
    """
    now = time.time()
    window = int(now // WINDOW_SECONDS)
    retry_after = max(1, WINDOW_SECONDS - int(now % WINDOW_SECONDS))
    if not is_tool_call:
        if _hit(f"mcp:rate:protocol:{connection_id}:{window}") > MCP_PROTOCOL_RATE_PER_MIN:
            return retry_after
        return None
    if _hit(f"mcp:rate:{connection_id}:{window}") > MCP_RATE_PER_MIN:
        return retry_after
    if is_write and _hit(f"mcp:rate:write:{connection_id}:{window}") > MCP_WRITE_RATE_PER_MIN:
        return retry_after
    return None


def _hit(key: str) -> int:
    try:
        return cache.incr(key)
    except ValueError:
        # First call of the window. add() is atomic, so of two racing first calls one creates, one increments.
        if cache.add(key, 1, timeout=_KEY_TIMEOUT):
            return 1
        return cache.incr(key)
