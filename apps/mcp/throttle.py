"""Per-connection rate limits for the MCP endpoint (spec S12): fixed one-minute windows in the shared cache.

Every authenticated call counts toward ``MCP_RATE_PER_MIN``; write-tool calls also count toward
``MCP_WRITE_RATE_PER_MIN``. A read costs one cache round-trip (an atomic INCR on Redis) except the first
call of a window, which also creates the counter.
"""

import time

from django.core.cache import cache

from apps.mcp.constants import MCP_RATE_PER_MIN, MCP_WRITE_RATE_PER_MIN

WINDOW_SECONDS = 60
# Counters outlive their window a little, so a slow clock on one worker never resurrects a stale count.
_KEY_TIMEOUT = WINDOW_SECONDS + 10


def allow_call(connection_id: int, is_write: bool) -> int | None:
    """Count one call; return the seconds to wait (``Retry-After``) when over a limit, else None."""
    now = time.time()
    window = int(now // WINDOW_SECONDS)
    retry_after = max(1, WINDOW_SECONDS - int(now % WINDOW_SECONDS))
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
