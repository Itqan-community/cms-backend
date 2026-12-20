"""The daily cleanup that revokes MCP connections unused for MCP_CONNECTION_IDLE_DAYS (plan Task 9)."""

import datetime
import secrets

from celery.schedules import crontab
from django.db import connection as db_connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application, RefreshToken

from apps.core.tests.base import BaseTestCase
from apps.mcp.constants import MCP_CONNECTION_IDLE_DAYS, MCP_SCOPE_READ
from apps.mcp.models import McpConnection, McpTokenLink
from apps.mcp.services.idle_connections import revoke_idle
from apps.mcp.tasks import revoke_idle_connections
from apps.mcp.tests.oauth_helpers import CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI, make_connection, url_query
from apps.mcp.tests.test_consent import _ConsentTestCase
from apps.publishers.models import Publisher
from apps.users.models import User
from config.celery import app as celery_app


def _days_ago(days: int) -> datetime.datetime:
    return timezone.now() - datetime.timedelta(days=days)


class RevokeIdleConnectionsTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.user = User.objects.create_user(email="mcp-idle@example.com", password="pass123", name="Idle")
        self.publisher = Publisher.objects.create(name="Idle Publisher")
        self.app = Application.objects.create(
            user=self.user,
            name="Idle client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )

    def _connection(
        self, *, created_days_ago: int, used_days_ago: int | None = None, with_tokens: bool = False
    ) -> McpConnection:
        connection = make_connection(
            user=self.user, application=self.app, publishers=[self.publisher], scope=MCP_SCOPE_READ
        )
        last_used_at = None if used_days_ago is None else _days_ago(used_days_ago)
        # created_at is auto_now_add: backdate it with an update.
        McpConnection.objects.filter(pk=connection.pk).update(
            created_at=_days_ago(created_days_ago), last_used_at=last_used_at
        )
        if with_tokens:
            access = AccessToken.objects.create(
                user=self.user,
                application=self.app,
                token=secrets.token_urlsafe(32),
                expires=timezone.now() + datetime.timedelta(hours=1),
                scope=MCP_SCOPE_READ,
            )
            RefreshToken.objects.create(
                user=self.user, application=self.app, token=secrets.token_urlsafe(32), access_token=access
            )
            McpTokenLink.objects.create(access_token=access, connection=connection)
        connection.refresh_from_db()
        return connection

    def test_idle_connections_revoked_after_90_days(self):
        # Arrange
        idle_used = self._connection(created_days_ago=200, used_days_ago=MCP_CONNECTION_IDLE_DAYS + 1)
        idle_never_used = self._connection(created_days_ago=MCP_CONNECTION_IDLE_DAYS + 1)
        recently_used = self._connection(created_days_ago=200, used_days_ago=MCP_CONNECTION_IDLE_DAYS - 1)
        recently_created = self._connection(created_days_ago=MCP_CONNECTION_IDLE_DAYS - 1)
        already_revoked = self._connection(created_days_ago=200, used_days_ago=150)
        McpConnection.objects.filter(pk=already_revoked.pk).update(revoked_at=_days_ago(30))

        # Act
        revoked = revoke_idle_connections()

        # Assert
        self.assertEqual(2, revoked)
        for connection in (idle_used, idle_never_used, recently_used, recently_created, already_revoked):
            connection.refresh_from_db()
        self.assertIsNotNone(idle_used.revoked_at)
        self.assertIsNotNone(idle_never_used.revoked_at)
        self.assertIsNone(recently_used.revoked_at)
        self.assertIsNone(recently_created.revoked_at)
        self.assertAlmostEqual(_days_ago(30), already_revoked.revoked_at, delta=datetime.timedelta(minutes=1))

    def test_revoke_idle_connections_where_idle_connection_has_tokens_should_end_them(self):
        # Arrange: an idle connection's tokens, and a live connection's.
        idle = self._connection(created_days_ago=200, used_days_ago=MCP_CONNECTION_IDLE_DAYS + 1, with_tokens=True)
        live = self._connection(created_days_ago=200, used_days_ago=1, with_tokens=True)

        # Act
        revoke_idle_connections()

        # Assert: through McpConnection.revoke(): access token deleted, refresh token revoked, live one untouched.
        self.assertFalse(McpTokenLink.objects.filter(connection=idle).exists())
        self.assertEqual(1, RefreshToken.objects.filter(revoked__isnull=False).count())
        self.assertTrue(McpTokenLink.objects.filter(connection=live).exists())
        self.assertEqual(1, RefreshToken.objects.filter(revoked__isnull=True, access_token__isnull=False).count())

    def test_revoke_idle_where_backlog_exceeds_a_batch_should_revoke_all_in_batches(self):
        # Arrange
        for _ in range(5):
            self._connection(created_days_ago=200, with_tokens=True)
        self._connection(created_days_ago=1)

        # Act
        with CaptureQueriesContext(db_connection) as queries:
            revoked = revoke_idle(batch_size=2)

        # Assert: three batches of at most two (2, 2, 1), each picked with one locking query.
        self.assertEqual(5, revoked)
        self.assertEqual(5, McpConnection.objects.filter(revoked_at__isnull=False).count())
        picks = [query for query in queries.captured_queries if "FOR UPDATE" in query["sql"]]
        self.assertEqual(3, len(picks))

    def test_revoke_idle_connections_where_none_idle_should_pick_once(self):
        # Arrange
        self._connection(created_days_ago=1, with_tokens=True)

        # Act / Assert: the batch's SAVEPOINT and RELEASE (a transaction outside tests) plus the pick.
        with self.assertNumQueries(3):
            revoked = revoke_idle_connections()
        self.assertEqual(0, revoked)

    def test_revoke_idle_connections_should_log_the_count(self):
        # Arrange
        self._connection(created_days_ago=200)

        # Act
        with self.assertLogs("apps.mcp.tasks", level="INFO") as logs:
            revoke_idle_connections()

        # Assert
        self.assertIn("Task completed [task=revoke_idle_connections, revoked=1]", logs.output[-1])

    def test_beat_schedule_runs_revoke_idle_connections_daily_at_0420(self):
        # Arrange / Act
        entry = celery_app.conf.beat_schedule["revoke-idle-mcp-connections"]

        # Assert
        self.assertEqual(revoke_idle_connections.name, entry["task"])
        self.assertEqual(crontab(minute=20, hour=4), entry["schedule"])


@override_settings(MCP_ENABLED=True)
class RevokeIdleConnectionsRefreshTests(_ConsentTestCase):
    def test_revoke_idle_connections_where_idle_should_refuse_its_refresh_token(self):
        # Arrange: a real sign-in (consent, then the code exchange), unused for longer than the idle limit.
        self.authenticate_user(self.user)
        query = self._query(client_id=CLAUDE_CODE_CIMD_URL, redirect_uri=CLAUDE_CODE_REDIRECT_URI)
        decided = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])
        self.client.credentials()
        code = url_query(decided.json()["redirect_to"])["code"][0]
        tokens = self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI).json()
        McpConnection.objects.filter(user=self.user).update(
            created_at=_days_ago(200), last_used_at=_days_ago(MCP_CONNECTION_IDLE_DAYS + 1)
        )

        # Act
        revoke_idle_connections()

        # Assert
        response = self.client.post(
            "/o/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": tokens["refresh_token"],
                "client_id": CLAUDE_CODE_CIMD_URL,
            },
        )
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_grant", response.json()["error"])
        self.assertFalse(AccessToken.objects.exists())
        self.assertFalse(RefreshToken.objects.filter(revoked__isnull=True).exists())
