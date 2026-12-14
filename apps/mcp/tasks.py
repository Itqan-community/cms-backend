import logging

from celery import shared_task

logger = logging.getLogger(__name__)


@shared_task
def revoke_idle_connections() -> int:
    """Daily: revoke MCP connections unused for MCP_CONNECTION_IDLE_DAYS, and their tokens with them."""
    logger.info("Task started [task=revoke_idle_connections]")
    from apps.mcp.services.idle_connections import revoke_idle

    revoked = revoke_idle()
    logger.info(f"Task completed [task=revoke_idle_connections, revoked={revoked}]")
    return revoked
