from django.conf import settings
from django.db import models, transaction
from django.utils import timezone
from oauth2_provider.models import AccessToken, RefreshToken

from apps.core.models import BaseModel


class McpConnection(BaseModel):
    """A user's grant letting one OAuth client (claude.ai, Claude Code) act on one publisher over MCP."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcp_connections")
    application = models.ForeignKey(
        "oauth2_provider.Application", on_delete=models.CASCADE, related_name="mcp_connections"
    )
    publisher = models.ForeignKey("publishers.Publisher", on_delete=models.CASCADE, related_name="mcp_connections")
    scope = models.CharField(max_length=255, help_text="Space-separated scopes the user granted")
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["user", "application"],
                condition=models.Q(revoked_at__isnull=True),
                name="mcp_one_active_connection_per_user_client",
            )
        ]
        indexes = [models.Index(fields=["user", "revoked_at"], name="mcp_conn_user_revoked_idx")]

    def __str__(self) -> str:
        return f"McpConnection(user={self.user_id}, application={self.application_id}, publisher={self.publisher_id})"

    def revoke(self) -> None:
        """Mark the connection revoked and drop this user's tokens for the client; the row is kept for history."""
        with transaction.atomic():
            RefreshToken.objects.filter(user_id=self.user_id, application_id=self.application_id).delete()
            AccessToken.objects.filter(user_id=self.user_id, application_id=self.application_id).delete()
            self.revoked_at = timezone.now()
            self.save(update_fields=["revoked_at", "updated_at"])


class McpToolCall(models.Model):
    """Audit row for one MCP tool call. Holds a hash of the arguments, never the arguments. Purged after 90 days."""

    connection = models.ForeignKey(McpConnection, on_delete=models.CASCADE, related_name="tool_calls")
    tool = models.CharField(max_length=64)
    ok = models.BooleanField()
    status = models.SmallIntegerField()
    duration_ms = models.IntegerField()
    args_sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self) -> str:
        return f"McpToolCall(tool={self.tool}, ok={self.ok})"
