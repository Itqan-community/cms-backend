import datetime

from django.db.models.functions import Coalesce
from oauth2_provider.models import Application, Grant

from apps.mcp.models import McpConnection, McpConnectionPublisher
from apps.publishers.models import Publisher
from apps.users.models import User


class McpConnectionRepository:
    def __init__(self) -> None:
        self.model = McpConnection

    def lock_user(self, *, user: User) -> None:
        """Lock the user's row for the rest of the transaction."""
        list(User.objects.select_for_update().filter(pk=user.pk).values_list("pk", flat=True))

    def list_active_with_has_tokens(self, *, user: User) -> list[McpConnection]:
        """The user's active connections, each annotated with ``has_tokens``, in one query."""
        return list(self.model.objects.with_has_tokens().filter(user=user, revoked_at=None))

    def get_active_for_user(self, *, user: User, connection_id: int) -> McpConnection | None:
        return self.model.objects.filter(pk=connection_id, user=user, revoked_at=None).first()

    def create(
        self,
        *,
        user: User,
        application: Application,
        publishers: list[Publisher],
        all_publishers: bool,
        scope: str,
        grant: Grant,
    ) -> McpConnection:
        """``publishers`` is empty when ``all_publishers``: that grant stores no rows."""
        connection = self.model.objects.create(
            user=user,
            application=application,
            publisher=publishers[0] if publishers else None,
            all_publishers=all_publishers,
            scope=scope,
            grant=grant,
        )
        McpConnectionPublisher.objects.bulk_create(
            McpConnectionPublisher(connection=connection, publisher=publisher) for publisher in publishers
        )
        return connection

    def lock_idle_batch(self, *, cutoff: datetime.datetime, limit: int) -> list[McpConnection]:
        """Up to ``limit`` active connections last used before ``cutoff`` (never used: created before it), in one
        query, locked for the rest of the transaction. A connection used meanwhile is re-read under the lock and
        left out."""
        return list(
            self.model.objects.select_for_update()
            .alias(last_active_at=Coalesce("last_used_at", "created_at"))
            .filter(revoked_at=None, last_active_at__lt=cutoff)
            .order_by("pk")[:limit]
        )
