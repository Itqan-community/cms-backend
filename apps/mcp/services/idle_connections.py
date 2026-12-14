"""Revoking MCP connections nobody has used for ``MCP_CONNECTION_IDLE_DAYS`` (the daily cleanup task)."""

import datetime

from django.db import transaction
from django.utils import timezone

from apps.mcp.constants import MCP_CONNECTION_IDLE_DAYS
from apps.mcp.repositories.connection import McpConnectionRepository

# Connections revoked per transaction, so a backlog never holds one long transaction and its locks.
IDLE_REVOKE_BATCH_SIZE = 100


def revoke_idle(batch_size: int = IDLE_REVOKE_BATCH_SIZE) -> int:
    """Revoke every active connection last used (never used: created) more than ``MCP_CONNECTION_IDLE_DAYS``
    ago, through ``McpConnection.revoke()`` so its access and refresh tokens end with it. Returns how many.

    Works in batches of ``batch_size``, each in its own transaction: an interrupted run keeps what it committed.
    """
    cutoff = timezone.now() - datetime.timedelta(days=MCP_CONNECTION_IDLE_DAYS)
    repository = McpConnectionRepository()
    revoked = 0
    while True:
        with transaction.atomic():
            batch = repository.lock_idle_batch(cutoff=cutoff, limit=batch_size)
            for connection in batch:
                connection.revoke()
        revoked += len(batch)
        if len(batch) < batch_size:
            return revoked
