import datetime
import secrets

from django.db import IntegrityError, transaction
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, RefreshToken

from apps.core.tests.base import BaseTestCase
from apps.mcp.models import McpConnection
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

    def _tokens(self, user: User, app: Application) -> None:
        access = AccessToken.objects.create(
            user=user,
            application=app,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope="mcp:read",
        )
        RefreshToken.objects.create(user=user, application=app, token=secrets.token_urlsafe(32), access_token=access)

    def test_one_active_connection_per_user_and_client(self) -> None:
        self._connect(self.user, self.app)
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._connect(self.user, self.app)

    def test_revoked_connection_allows_a_new_active_one(self) -> None:
        first = self._connect(self.user, self.app)
        first.revoke()
        self._connect(self.user, self.app)
        self.assertEqual(McpConnection.objects.filter(user=self.user, application=self.app).count(), 2)

    def test_revoke_deletes_tokens(self) -> None:
        connection = self._connect(self.user, self.app)
        self._tokens(self.user, self.app)
        self._tokens(self.other, self.app)
        self._tokens(self.user, self._app("App two"))

        connection.revoke()

        self.assertEqual(AccessToken.objects.filter(user=self.user, application=self.app).count(), 0)
        self.assertEqual(RefreshToken.objects.filter(user=self.user, application=self.app).count(), 0)
        self.assertEqual(AccessToken.objects.count(), 2)
        self.assertEqual(RefreshToken.objects.count(), 2)
        connection.refresh_from_db()
        self.assertIsNotNone(connection.revoked_at)
