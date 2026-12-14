from oauth2_provider.models import Application, Grant

from apps.mcp.models import McpConnection
from apps.publishers.models import Publisher
from apps.users.models import User


class McpConnectionRepository:
    def __init__(self) -> None:
        self.model = McpConnection

    def lock_user(self, *, user: User) -> None:
        """Lock the user's row for the rest of the transaction."""
        list(User.objects.select_for_update().filter(pk=user.pk).values_list("pk", flat=True))

    def count_active(self, *, user: User) -> int:
        return self.model.objects.filter(user=user, revoked_at=None).count()

    def get_active_for_user(self, *, user: User, connection_id: int) -> McpConnection | None:
        return self.model.objects.filter(pk=connection_id, user=user, revoked_at=None).first()

    def create(
        self, *, user: User, application: Application, publisher: Publisher, scope: str, grant: Grant
    ) -> McpConnection:
        return self.model.objects.create(
            user=user, application=application, publisher=publisher, scope=scope, grant=grant
        )
