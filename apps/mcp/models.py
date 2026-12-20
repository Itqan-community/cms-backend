import datetime

from django.conf import settings
from django.db import models, transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from oauth2_provider.models import AccessToken, Grant, RefreshToken
from oauth2_provider.settings import oauth2_settings

from apps.core.models import BaseModel


def abandoned_approval_cutoff() -> datetime.datetime:
    """An approval created before this whose code was never exchanged never will be: its code has expired."""
    return timezone.now() - datetime.timedelta(seconds=oauth2_settings.AUTHORIZATION_CODE_EXPIRE_SECONDS)


class McpConnectionQuerySet(models.QuerySet):
    def with_has_tokens(self) -> "McpConnectionQuerySet":
        """Annotate ``has_tokens``: whether any access token is linked to the connection right now."""
        return self.annotate(has_tokens=Exists(McpTokenLink.objects.filter(connection=OuterRef("pk"))))

    def in_use(self) -> "McpConnectionQuerySet":
        """Active connections, less abandoned approvals (no token, and created longer ago than a code lives)."""
        return (
            self.with_has_tokens()
            .filter(revoked_at=None)
            .filter(Q(has_tokens=True) | Q(created_at__gte=abandoned_approval_cutoff()))
        )


class McpConnection(BaseModel):
    """One sign-in of an OAuth client (claude.ai, Claude Code) letting it act on one publisher over MCP.

    Every approval on the consent page creates its own connection, so two devices using the same client each
    have one (own publisher, own scopes, revoked separately). The tokens issued from that approval's code, and
    their refreshes, are tied to it through ``McpTokenLink``.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="mcp_connections")
    application = models.ForeignKey(
        "oauth2_provider.Application", on_delete=models.CASCADE, related_name="mcp_connections"
    )
    # Kept (nullable) until the code stops reading it; ``publishers`` / ``all_publishers`` are the grant.
    publisher = models.ForeignKey(
        "publishers.Publisher", on_delete=models.CASCADE, null=True, blank=True, related_name="mcp_connections"
    )
    publishers = models.ManyToManyField(
        "publishers.Publisher",
        through="McpConnectionPublisher",
        related_name="mcp_granted_connections",
    )
    # Covers every publisher the user belongs to, including ones joined later. No ``publishers`` rows are stored.
    all_publishers = models.BooleanField(default=False)
    scope = models.CharField(max_length=255, help_text="Space-separated scopes the user granted")
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    # The authorization code consent issued for this connection, until the client exchanges it (DOT then deletes
    # the code). The token endpoint finds the connection through it.
    grant = models.OneToOneField(
        settings.OAUTH2_PROVIDER_GRANT_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="mcp_connection",
    )

    objects = McpConnectionQuerySet.as_manager()

    class Meta:
        # Serves "the user's active connections": the consent cap and the connections list.
        indexes = [models.Index(fields=["user", "revoked_at"], name="mcp_conn_user_revoked_idx")]

    def __str__(self) -> str:
        return f"McpConnection(user={self.user_id}, application={self.application_id}, publisher={self.publisher_id})"

    def revoke(self) -> None:
        """Mark the connection revoked and end this connection's tokens; the row is kept for history.

        Only this connection's tokens: its linked access tokens are deleted and their refresh tokens revoked (so
        a refresh is refused, and DOT's reuse protection treats any replay as theft), and its unused code is
        deleted. The user's other connections to the same client keep working. A no-op when already revoked.
        """
        if self.revoked_at is not None:
            return
        now = timezone.now()
        with transaction.atomic():
            revoked = McpConnection.objects.filter(pk=self.pk, revoked_at__isnull=True).update(
                revoked_at=now, updated_at=now
            )
            if not revoked:
                # Revoked meanwhile through another copy of the row.
                self.refresh_from_db(fields=["revoked_at", "updated_at"])
                return
            token_ids = McpTokenLink.objects.filter(connection_id=self.pk).values("access_token_id")
            # Same order as DOT's RefreshToken.revoke(): refresh tokens first, then their access tokens.
            RefreshToken.objects.filter(access_token_id__in=token_ids, revoked__isnull=True).update(
                revoked=now, updated=now
            )
            AccessToken.objects.filter(pk__in=token_ids).delete()
            if self.grant_id is not None:
                Grant.objects.filter(pk=self.grant_id).delete()
        self.revoked_at = now
        self.updated_at = now
        self.grant_id = None


class McpConnectionPublisher(models.Model):
    """One publisher a connection was granted."""

    connection = models.ForeignKey(McpConnection, on_delete=models.CASCADE, related_name="publisher_links")
    publisher = models.ForeignKey("publishers.Publisher", on_delete=models.CASCADE, related_name="mcp_connection_links")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["connection", "publisher"], name="mcp_conn_publisher_unique"),
        ]

    def __str__(self) -> str:
        return f"McpConnectionPublisher(connection={self.connection_id}, publisher={self.publisher_id})"


class McpTokenLink(models.Model):
    """The connection an MCP access token was issued for. Written by the token endpoint in the same transaction
    as the token (``apps.mcp.oauth_validator``): on the code exchange, from the connection that consent bound to
    the code; on each refresh, from the refreshed token's connection. ``/mcp/`` refuses a token without one."""

    access_token = models.OneToOneField(
        settings.OAUTH2_PROVIDER_ACCESS_TOKEN_MODEL,
        on_delete=models.CASCADE,
        primary_key=True,
        related_name="mcp_link",
    )
    connection = models.ForeignKey(McpConnection, on_delete=models.CASCADE, related_name="token_links")

    def __str__(self) -> str:
        return f"McpTokenLink(access_token={self.access_token_id}, connection={self.connection_id})"


class McpToolCall(models.Model):
    """Audit row for one MCP tool call. Holds a hash of the arguments, never the arguments.

    Kept forever, so it outlives what it points at: the connection, user and publisher are copied in when the row
    is written and are set to null when those are deleted, and the client is kept as its ``client_id`` string.
    """

    connection = models.ForeignKey(
        McpConnection, on_delete=models.SET_NULL, null=True, blank=True, related_name="tool_calls"
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="mcp_tool_calls"
    )
    publisher = models.ForeignKey(
        "publishers.Publisher", on_delete=models.SET_NULL, null=True, blank=True, related_name="mcp_tool_calls"
    )
    # The publisher id the caller asked for, kept as a number so it survives the publisher's deletion.
    requested_publisher_id = models.PositiveIntegerField(null=True, blank=True)
    # The OAuth client's client_id (a CIMD URL for Claude clients), as text so it survives the client's deletion.
    client_id = models.CharField(max_length=255, blank=True, default="")
    tool = models.CharField(max_length=64)
    ok = models.BooleanField()
    status = models.SmallIntegerField()
    duration_ms = models.IntegerField()
    args_sha256 = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    def __str__(self) -> str:
        return f"McpToolCall(tool={self.tool}, ok={self.ok})"
