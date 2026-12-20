"""One MCP connection per sign-in (plan Task 12): every approval on the consent page creates its own connection,
bound to the tokens issued from that sign-in's code and their refreshes, so two devices on the same client keep
their own publisher and scopes and are revoked separately."""

import datetime
import json
import secrets
from unittest.mock import patch

from django.conf import settings
from django.db import DatabaseError
from django.test import RequestFactory, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Grant, RefreshToken
from oauth2_provider.settings import oauth2_settings

from apps.mcp.auth import McpAuthError, authenticate_mcp_request
from apps.mcp.constants import MCP_MAX_ACTIVE_CONNECTIONS, MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.models import McpConnection, McpTokenLink
from apps.mcp.oauth_validator import McpOAuth2Validator
from apps.mcp.tests.oauth_helpers import CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI, make_connection, url_query
from apps.mcp.tests.test_consent import _ConsentTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User


@override_settings(MCP_ENABLED=True)
class ConnectionPerSignInTests(_ConsentTestCase):
    def setUp(self) -> None:
        super().setUp()
        PublisherMember.objects.create(
            user=self.user,
            publisher=self.other_publisher,
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

    # --- helpers ---

    @staticmethod
    def _granted_ids(connection: McpConnection) -> list[int]:
        return sorted(connection.publishers.values_list("id", flat=True))

    def _approve(self, publisher: Publisher, scopes: list[str] | None = None) -> str:
        """Approve a Claude Code sign-in on the consent page; returns the authorization code."""
        scopes = scopes or [MCP_SCOPE_READ]
        self.authenticate_user(self.user)
        query = self._query(
            client_id=CLAUDE_CODE_CIMD_URL, redirect_uri=CLAUDE_CODE_REDIRECT_URI, scope=" ".join(scopes)
        )
        response = self._decide(query, publisher.id, scopes)
        self.assertEqual(200, response.status_code, response.content)
        self.client.credentials()
        return url_query(response.json()["redirect_to"])["code"][0]

    def _sign_in(self, publisher: Publisher, scopes: list[str] | None = None) -> dict:
        """A whole sign-in: consent, then the device exchanges the code. Returns the token response."""
        code = self._approve(publisher, scopes)
        response = self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI)
        self.assertEqual(200, response.status_code, response.content)
        return response.json()

    def _refresh(self, refresh_token: str):
        return self.client.post(
            "/o/token/",
            {"grant_type": "refresh_token", "refresh_token": refresh_token, "client_id": CLAUDE_CODE_CIMD_URL},
        )

    def _mcp(self, access_token: str, method: str = "tools/list"):
        message = {"jsonrpc": "2.0", "id": 1, "method": method}
        # A fresh client, as a device is: no portal session cookie left over from the consent page.
        return self.client_class().generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={"authorization": f"Bearer {access_token}", "mcp-protocol-version": "2025-11-25"},
        )

    def _connection_of(self, access_token: str) -> McpConnection:
        """The connection /mcp/ resolves for this token."""
        request = RequestFactory().post("/mcp/", headers={"authorization": f"Bearer {access_token}"})
        return authenticate_mcp_request(request).connection

    @staticmethod
    def _stored(access_token: str) -> AccessToken:
        return AccessToken.objects.get(token=access_token)

    # --- tests ---

    def test_two_signins_same_client_make_two_connections(self):
        # Arrange
        first = self._sign_in(self.publisher)

        # Act
        second = self._sign_in(self.other_publisher, [MCP_SCOPE_READ, MCP_SCOPE_WRITE])

        # Assert
        connections = McpConnection.objects.filter(user=self.user, revoked_at=None).order_by("id")
        self.assertEqual(2, connections.count())
        self.assertEqual(1, connections.values("application").distinct().count())
        self.assertEqual(200, self._mcp(first["access_token"]).status_code)
        self.assertEqual(200, self._mcp(second["access_token"]).status_code)
        first_connection = self._connection_of(first["access_token"])
        second_connection = self._connection_of(second["access_token"])
        self.assertEqual(connections[0], first_connection)
        self.assertEqual([self.publisher.id], self._granted_ids(first_connection))
        self.assertEqual(MCP_SCOPE_READ, first_connection.scope)
        self.assertEqual(connections[1], second_connection)
        self.assertEqual([self.other_publisher.id], self._granted_ids(second_connection))
        self.assertEqual(f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}", second_connection.scope)

    def test_decide_authorization_where_code_exchanged_should_link_token_and_release_grant(self):
        # Arrange
        code = self._approve(self.publisher)
        connection = McpConnection.objects.get(user=self.user)
        self.assertEqual(Grant.objects.get(code=code), connection.grant)

        # Act
        body = self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI).json()

        # Assert
        token = self._stored(body["access_token"])
        self.assertEqual(connection.pk, McpTokenLink.objects.get(access_token=token).connection_id)
        connection.refresh_from_db()
        self.assertIsNone(connection.grant)
        self.assertFalse(Grant.objects.exists())

    def test_revoking_one_connection_keeps_the_other(self):
        # Arrange
        first = self._sign_in(self.publisher)
        second = self._sign_in(self.other_publisher)
        first_connection = self._connection_of(first["access_token"])

        # Act
        first_connection.revoke()

        # Assert
        self.assertEqual(401, self._mcp(first["access_token"]).status_code)
        self.assertEqual(400, self._refresh(first["refresh_token"]).status_code)
        self.assertEqual(200, self._mcp(second["access_token"]).status_code)
        refreshed = self._refresh(second["refresh_token"])
        self.assertEqual(200, refreshed.status_code, refreshed.content)
        self.assertEqual(200, self._mcp(refreshed.json()["access_token"]).status_code)
        self.assertIsNone(McpConnection.objects.get(publishers=self.other_publisher).revoked_at)

    def test_refreshed_token_stays_on_its_connection(self):
        # Arrange
        first = self._sign_in(self.publisher)
        second = self._sign_in(self.other_publisher)
        first_connection = self._connection_of(first["access_token"])

        # Act: two rotations of the first device's refresh token.
        once = self._refresh(first["refresh_token"]).json()
        twice = self._refresh(once["refresh_token"]).json()

        # Assert
        self.assertEqual(401, self._mcp(first["access_token"]).status_code)  # rotated away
        self.assertEqual(401, self._mcp(once["access_token"]).status_code)
        self.assertEqual(200, self._mcp(twice["access_token"]).status_code)
        self.assertEqual(first_connection, self._connection_of(twice["access_token"]))
        self.assertEqual([self.publisher.id], self._granted_ids(self._connection_of(twice["access_token"])))
        self.assertEqual([self.other_publisher.id], self._granted_ids(self._connection_of(second["access_token"])))

    def test_token_without_link_rejected(self):
        # Arrange: the user has an active connection for the client, but this token was not issued through it
        # (e.g. a password or device grant): MCP resource and mcp:read, no link.
        self._sign_in(self.publisher)
        connection = McpConnection.objects.get(user=self.user)
        token = AccessToken.objects.create(
            user=self.user,
            application=connection.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=MCP_SCOPE_READ,
            resource=[settings.MCP_RESOURCE_URI],
        )

        # Act
        response = self._mcp(token.token)

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_authenticate_where_link_names_another_users_connection_should_reject(self):
        # Arrange: a link that disagrees with its token's user (never written by the token endpoint).
        self._sign_in(self.publisher)
        connection = McpConnection.objects.get(user=self.user)
        stranger = User.objects.create_user(email="mcp-stranger@example.com", password="pass123", name="Stranger")
        token = AccessToken.objects.create(
            user=stranger,
            application=connection.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=MCP_SCOPE_READ,
            resource=[settings.MCP_RESOURCE_URI],
        )
        McpTokenLink.objects.create(access_token=token, connection=connection)

        # Act
        response = self._mcp(token.token)

        # Assert
        self.assertEqual(401, response.status_code, response.content)

    def test_eleventh_connection_refused_409(self):
        # Arrange
        self._sign_in(self.publisher)
        application = McpConnection.objects.get(user=self.user).application
        for _ in range(MCP_MAX_ACTIVE_CONNECTIONS - 1):
            make_connection(user=self.user, application=application, publishers=[self.publisher], scope=MCP_SCOPE_READ)
        grants_before = Grant.objects.count()
        self.authenticate_user(self.user)
        query = self._query(client_id=CLAUDE_CODE_CIMD_URL, redirect_uri=CLAUDE_CODE_REDIRECT_URI)

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("connection_limit_reached", response.json()["error_name"])
        self.assertEqual(
            "You have 10 connected apps. Revoke one in your profile to connect another.", response.json()["message"]
        )
        self.assertEqual(
            MCP_MAX_ACTIVE_CONNECTIONS, McpConnection.objects.filter(user=self.user, revoked_at=None).count()
        )
        self.assertEqual(grants_before, Grant.objects.count())

    def test_decide_authorization_where_a_connection_was_revoked_should_allow_another_under_the_limit(self):
        # Arrange
        self._sign_in(self.publisher)
        application = McpConnection.objects.get(user=self.user).application
        for _ in range(MCP_MAX_ACTIVE_CONNECTIONS - 1):
            make_connection(user=self.user, application=application, publishers=[self.publisher], scope=MCP_SCOPE_READ)
        McpConnection.objects.filter(user=self.user).first().revoke()

        # Act
        code = self._approve(self.other_publisher)

        # Assert
        self.assertTrue(McpConnection.objects.filter(grant__code=code, revoked_at=None).exists())
        self.assertEqual(
            MCP_MAX_ACTIVE_CONNECTIONS, McpConnection.objects.filter(user=self.user, revoked_at=None).count()
        )

    def test_decide_authorization_where_limit_reached_should_answer_in_arabic(self):
        # Arrange
        self._sign_in(self.publisher)
        application = McpConnection.objects.get(user=self.user).application
        for _ in range(MCP_MAX_ACTIVE_CONNECTIONS - 1):
            make_connection(user=self.user, application=application, publishers=[self.publisher], scope=MCP_SCOPE_READ)
        self.authenticate_user(self.user, language="ar")
        query = self._query(client_id=CLAUDE_CODE_CIMD_URL, redirect_uri=CLAUDE_CODE_REDIRECT_URI)

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("connection_limit_reached", response.json()["error_name"])
        self.assertIn("10", response.json()["message"])
        self.assertNotIn("connected apps", response.json()["message"])

    # --- approvals whose code is never exchanged ---

    def _backdate(self, connection: McpConnection, seconds: int) -> None:
        McpConnection.objects.filter(pk=connection.pk).update(
            created_at=timezone.now() - datetime.timedelta(seconds=seconds)
        )

    def _fill_with_fresh_approvals(self, count: int) -> None:
        application = McpConnection.objects.filter(user=self.user).first().application
        for _ in range(count):
            make_connection(user=self.user, application=application, publishers=[self.publisher], scope=MCP_SCOPE_READ)

    def test_decide_authorization_where_approval_abandoned_should_not_count_and_revoke_it(self):
        # Arrange: one device signed in, 8 fresh approvals, and one approval whose code expired unexchanged.
        self._sign_in(self.publisher)
        self._approve(self.publisher)
        abandoned = McpConnection.objects.get(user=self.user, token_links__isnull=True)
        self._backdate(abandoned, oauth2_settings.AUTHORIZATION_CODE_EXPIRE_SECONDS + 1)
        self._fill_with_fresh_approvals(MCP_MAX_ACTIVE_CONNECTIONS - 2)
        self.assertEqual(
            MCP_MAX_ACTIVE_CONNECTIONS, McpConnection.objects.filter(user=self.user, revoked_at=None).count()
        )

        # Act
        code = self._approve(self.other_publisher)

        # Assert
        self.assertTrue(McpConnection.objects.filter(grant__code=code, revoked_at=None).exists())
        abandoned.refresh_from_db()
        self.assertIsNotNone(abandoned.revoked_at)
        self.assertIsNone(abandoned.grant_id)
        self.assertEqual(
            MCP_MAX_ACTIVE_CONNECTIONS, McpConnection.objects.filter(user=self.user, revoked_at=None).count()
        )

    def test_decide_authorization_where_approval_unexchanged_within_code_lifetime_should_count(self):
        # Arrange: one device signed in, 8 fresh approvals, and one real approval whose code is still valid.
        self._sign_in(self.publisher)
        pending_code = self._approve(self.publisher)
        pending = McpConnection.objects.get(grant__code=pending_code)
        self._backdate(pending, oauth2_settings.AUTHORIZATION_CODE_EXPIRE_SECONDS - 5)
        self._fill_with_fresh_approvals(MCP_MAX_ACTIVE_CONNECTIONS - 2)
        self.authenticate_user(self.user)
        query = self._query(client_id=CLAUDE_CODE_CIMD_URL, redirect_uri=CLAUDE_CODE_REDIRECT_URI)

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("connection_limit_reached", response.json()["error_name"])
        pending.refresh_from_db()
        self.assertIsNone(pending.revoked_at)
        self.assertTrue(Grant.objects.filter(code=pending_code).exists())

    def test_list_connections_where_approval_abandoned_should_hide_it(self):
        # Arrange: a signed-in device, a fresh unexchanged approval and an abandoned one.
        self._sign_in(self.publisher)
        linked = McpConnection.objects.get(user=self.user)
        fresh = McpConnection.objects.get(grant__code=self._approve(self.publisher))
        abandoned = McpConnection.objects.get(grant__code=self._approve(self.other_publisher))
        self._backdate(abandoned, oauth2_settings.AUTHORIZATION_CODE_EXPIRE_SECONDS + 1)
        self._backdate(linked, oauth2_settings.AUTHORIZATION_CODE_EXPIRE_SECONDS * 10)
        self.authenticate_user(self.user)

        # Act
        response = self.client.get("/portal/mcp/connections/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([fresh.id, linked.id], [row["id"] for row in response.json()])

    def test_revoke_is_idempotent(self):
        # Arrange
        first = self._sign_in(self.publisher)
        second = self._sign_in(self.other_publisher)
        connection = self._connection_of(first["access_token"])
        stale_copy = McpConnection.objects.get(pk=connection.pk)
        connection.revoke()
        revoked_at = McpConnection.objects.get(pk=connection.pk).revoked_at

        # Act
        with self.assertNumQueries(0):
            connection.revoke()
        stale_copy.revoke()

        # Assert
        self.assertEqual(revoked_at, McpConnection.objects.get(pk=connection.pk).revoked_at)
        self.assertEqual(revoked_at, stale_copy.revoked_at)
        self.assertEqual(200, self._mcp(second["access_token"]).status_code)
        self.assertEqual(1, AccessToken.objects.count())
        self.assertEqual(1, RefreshToken.objects.filter(revoked__isnull=True).count())

    def test_revoke_where_code_not_yet_exchanged_should_void_the_code(self):
        # Arrange
        code = self._approve(self.publisher)
        connection = McpConnection.objects.get(user=self.user)

        # Act
        connection.revoke()

        # Assert
        response = self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI)
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_grant", response.json()["error"])
        self.assertFalse(AccessToken.objects.exists())

    def test_auth_query_count_unchanged(self):
        # Arrange
        token = self._sign_in(self.publisher)["access_token"]
        connection = McpConnection.objects.get(user=self.user)
        McpConnection.objects.filter(pk=connection.pk).update(last_used_at=timezone.now())

        # Act / Assert: the token (with user and client), then its link with connection and publisher.
        with self.assertNumQueries(2):
            response = self._mcp(token)
        self.assertEqual(200, response.status_code, response.content)

        # Arrange
        McpConnection.objects.filter(pk=connection.pk).update(last_used_at=timezone.now() - datetime.timedelta(hours=1))

        # Act / Assert: plus the last_used_at UPDATE.
        with self.assertNumQueries(3):
            response = self._mcp(token)
        self.assertEqual(200, response.status_code, response.content)

    # --- the link is written in the token's own transaction ---

    def test_exchange_where_link_write_fails_should_issue_no_token_and_keep_the_code(self):
        # Arrange
        code = self._approve(self.publisher)

        # Act
        with (
            patch.object(McpTokenLink.objects, McpTokenLink.objects.create.__name__, side_effect=DatabaseError("down")),
            self.assertRaises(DatabaseError),
        ):
            self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI)

        # Assert: nothing half-written, and the device can retry the same code.
        self.assertFalse(AccessToken.objects.exists())
        self.assertFalse(RefreshToken.objects.exists())
        self.assertTrue(Grant.objects.filter(code=code).exists())
        retry = self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI)
        self.assertEqual(200, retry.status_code, retry.content)
        self.assertEqual(200, self._mcp(retry.json()["access_token"]).status_code)

    def test_refresh_where_link_write_fails_should_keep_the_old_tokens(self):
        # Arrange
        first = self._sign_in(self.publisher)

        # Act
        with (
            patch.object(McpTokenLink.objects, McpTokenLink.objects.create.__name__, side_effect=DatabaseError("down")),
            self.assertRaises(DatabaseError),
        ):
            self._refresh(first["refresh_token"])

        # Assert: the rotation rolled back with the link, so the old pair still works.
        self.assertEqual(200, self._mcp(first["access_token"]).status_code)
        refreshed = self._refresh(first["refresh_token"])
        self.assertEqual(200, refreshed.status_code, refreshed.content)
        self.assertEqual(200, self._mcp(refreshed.json()["access_token"]).status_code)

    def test_refresh_where_connection_revoked_should_be_refused(self):
        # Arrange
        first = self._sign_in(self.publisher)
        McpConnection.objects.get(user=self.user).revoke()

        # Act
        response = self._refresh(first["refresh_token"])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_grant", response.json()["error"])
        self.assertFalse(AccessToken.objects.exists())

    def test_refresh_where_connection_revoked_but_token_still_live_should_mint_nothing(self):
        # Arrange: the connection is revoked while its refresh token is still live (a refresh that raced the
        # revoke, or a token that escaped it).
        first = self._sign_in(self.publisher)
        connection = McpConnection.objects.get(user=self.user)
        McpConnection.objects.filter(pk=connection.pk).update(revoked_at=timezone.now())

        # Act
        response = self._refresh(first["refresh_token"])

        # Assert: refused, and the rotation rolled back: no new token, the old pair untouched.
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_grant", response.json()["error"])
        self.assertEqual(
            [self._stored(first["access_token"]).pk], list(AccessToken.objects.values_list("pk", flat=True))
        )
        self.assertEqual(1, RefreshToken.objects.count())
        self.assertIsNone(RefreshToken.objects.get().revoked)

    def test_refresh_where_connection_revoked_after_token_validated_should_mint_nothing(self):
        # Arrange: the revoke commits between DOT validating the refresh token and saving the new pair.
        first = self._sign_in(self.publisher)
        connection = McpConnection.objects.get(user=self.user)
        validate = McpOAuth2Validator.validate_refresh_token

        def validate_then_revoke(validator, *args, **kwargs):
            valid = validate(validator, *args, **kwargs)
            McpConnection.objects.get(pk=connection.pk).revoke()
            return valid

        # Act
        with patch.object(McpOAuth2Validator, validate.__name__, validate_then_revoke):
            response = self._refresh(first["refresh_token"])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_grant", response.json()["error"])
        self.assertFalse(AccessToken.objects.exists())
        self.assertFalse(RefreshToken.objects.filter(revoked__isnull=True).exists())

    def test_authenticate_where_connection_revoked_after_a_racing_refresh_should_reject(self):
        # Arrange: a token linked to a connection that is already revoked (a refresh that raced the revoke).
        first = self._sign_in(self.publisher)
        connection = McpConnection.objects.get(user=self.user)
        McpConnection.objects.filter(pk=connection.pk).update(revoked_at=timezone.now())

        # Act / Assert
        with self.assertRaises(McpAuthError):
            self._connection_of(first["access_token"])
        self.assertEqual(401, self._mcp(first["access_token"]).status_code)
