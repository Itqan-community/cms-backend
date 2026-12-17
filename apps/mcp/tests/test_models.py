import datetime
import secrets

from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, RefreshToken

from apps.core.tests.base import BaseTestCase
from apps.mcp.models import McpConnection, McpTokenLink
from apps.publishers.models import Publisher
from apps.users.models import User


class McpConnectionTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = User.objects.create_user(email="mcp-conn@example.com", password="pass123", name="Conn")
        self.other = User.objects.create_user(email="mcp-other@example.com", password="pass123", name="Other")
        self.publisher = Publisher.objects.create(name="Conn Publisher")
        self.app = self._app("App one")

    def _app(self, name: str) -> Application:
        return Application.objects.create(
            user=self.user,
            name=name,
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )

    def _connect(self, user: User, app: Application) -> McpConnection:
        return McpConnection.objects.create(user=user, application=app, publisher=self.publisher, scope="mcp:read")

    def _tokens(self, user: User, app: Application, connection: McpConnection | None = None) -> AccessToken:
        access = AccessToken.objects.create(
            user=user,
            application=app,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope="mcp:read",
        )
        RefreshToken.objects.create(user=user, application=app, token=secrets.token_urlsafe(32), access_token=access)
        if connection is not None:
            McpTokenLink.objects.create(access_token=access, connection=connection)
        return access

    def test_connection_where_same_user_and_client_should_allow_several_active(self) -> None:
        # Arrange
        self._connect(self.user, self.app)

        # Act
        self._connect(self.user, self.app)

        # Assert: one connection per sign-in, so two devices on one client each have their own.
        self.assertEqual(McpConnection.objects.filter(user=self.user, application=self.app, revoked_at=None).count(), 2)

    def test_revoked_connection_allows_a_new_active_one(self) -> None:
        first = self._connect(self.user, self.app)
        first.revoke()
        self._connect(self.user, self.app)
        self.assertEqual(McpConnection.objects.filter(user=self.user, application=self.app).count(), 2)

    def test_revoke_where_tokens_linked_should_end_only_this_connections_tokens(self) -> None:
        # Arrange: this connection's pair, plus a second connection of the same user and client (another
        # device), an unlinked pair, another user's and another client's.
        connection = self._connect(self.user, self.app)
        mine = self._tokens(self.user, self.app, connection)
        other_device = self._tokens(self.user, self.app, self._connect(self.user, self.app))
        self._tokens(self.user, self.app)
        self._tokens(self.other, self.app)
        self._tokens(self.user, self._app("App two"))

        # Act
        connection.revoke()

        # Assert
        self.assertFalse(AccessToken.objects.filter(pk=mine.pk).exists())
        self.assertFalse(McpTokenLink.objects.filter(connection=connection).exists())
        revoked = RefreshToken.objects.get(revoked__isnull=False)
        self.assertIsNone(revoked.access_token_id)
        self.assertEqual(4, AccessToken.objects.count())
        self.assertTrue(AccessToken.objects.filter(pk=other_device.pk).exists())
        self.assertEqual(4, RefreshToken.objects.filter(revoked__isnull=True).count())
        connection.refresh_from_db()
        self.assertIsNotNone(connection.revoked_at)
