from oauth2_provider.models import Application, get_grant_model

from apps.mcp.models import McpConnection
from apps.publishers.models import Publisher
from apps.users.models import User


class McpConnectionRepository:
    def __init__(self) -> None:
        self.model = McpConnection

    def lock_active(self, *, user: User, application: Application) -> McpConnection | None:
        """The user's active connection to this client, locked for the rest of the transaction."""
        return (
            self.model.objects.select_for_update().filter(user=user, application=application, revoked_at=None).first()
        )

    def get_active_for_user(self, *, user: User, connection_id: int) -> McpConnection | None:
        return self.model.objects.filter(pk=connection_id, user=user, revoked_at=None).first()

    def create(self, *, user: User, application: Application, publisher: Publisher, scope: str) -> McpConnection:
        return self.model.objects.create(user=user, application=application, publisher=publisher, scope=scope)

    def delete_pending_codes(self, *, user: User, application: Application) -> None:
        """Drop the user's unused authorization codes for this client, so an earlier consent can't mint a token."""
        get_grant_model().objects.filter(user=user, application=application).delete()
