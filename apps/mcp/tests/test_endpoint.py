"""The MCP endpoint: bearer auth, Origin, rate limit and JSON-RPC protocol (spec §1, S2, S10, S12, §4)."""

import datetime
import json
import secrets
from types import SimpleNamespace
from unittest.mock import patch

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from freezegun import freeze_time
from oauth2_provider.models import AccessToken, Application

from apps.core.tests.base import BaseTestCase
from apps.mcp import protocol, throttle, views
from apps.mcp.constants import (
    LEGACY_PROTOCOL_VERSIONS,
    MCP_CHALLENGE_SCOPE,
    MCP_MAX_BODY_BYTES,
    MCP_SCOPE_READ,
    MCP_SCOPE_WRITE,
    SUPPORTED_PROTOCOL_VERSIONS,
)
from apps.mcp.models import McpConnection, McpConnectionPublisher, McpTokenLink
from apps.mcp.tests.oauth_helpers import make_connection
from apps.mcp.tools import get_tools
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User

RESOURCE_URI = "https://api.example.test/mcp"
RESOURCE_METADATA_URL = "https://api.example.test/.well-known/oauth-protected-resource/mcp"
# "Use the default" marker for _token(), where None is a meaningful value.
_DEFAULT = object()


@override_settings(MCP_ENABLED=True, MCP_RESOURCE_URI=RESOURCE_URI, MCP_ALLOWED_ORIGINS=[])
class McpEndpointTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.user = User.objects.create_user(email="mcp-endpoint@example.com", password="pass123", name="Admin")
        self.publisher = Publisher.objects.create(name="Endpoint Publisher")
        self.membership = PublisherMember.objects.create(
            user=self.user, publisher=self.publisher, group=member_group(), status=PublisherMember.StatusChoice.ACTIVE
        )
        self.app = Application.objects.create(
            user=None,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        self.connection = make_connection(
            user=self.user, application=self.app, publishers=[self.publisher], scope=MCP_SCOPE_READ
        )

    # ---- helpers -------------------------------------------------------------------------------------------

    def _token(
        self,
        *,
        user: User | None | object = _DEFAULT,
        application: Application | None = None,
        scope: str = MCP_SCOPE_READ,
        resource: list[str] | None | object = _DEFAULT,
        expires_in: datetime.timedelta = datetime.timedelta(hours=1),
        connection: McpConnection | None | object = _DEFAULT,
    ) -> str:
        """A token as the token endpoint issues it: linked to ``self.connection`` unless ``connection`` says
        otherwise (None: unlinked, as any token issued outside Fanar's consent)."""
        token = AccessToken.objects.create(
            user=self.user if user is _DEFAULT else user,
            application=application or self.app,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + expires_in,
            scope=scope,
            resource=[RESOURCE_URI] if resource is _DEFAULT else resource,
        )
        link_to = self.connection if connection is _DEFAULT else connection
        if link_to is not None:
            McpTokenLink.objects.create(access_token=token, connection=link_to)
        return token.token

    def _post(
        self,
        body: object,
        token: str | None = None,
        *,
        raw: bytes | None = None,
        version: str | None = "2025-11-25",
        path: str = "/mcp/",
        **headers: str,
    ):
        if token is not None:
            headers["authorization"] = f"Bearer {token}"
        if version is not None:
            headers["mcp-protocol-version"] = version
        data = raw if raw is not None else json.dumps(body)
        return self.client.generic("POST", path, data, content_type="application/json", headers=headers)

    @staticmethod
    def _request(method: str, params: dict | None = None, request_id: int | str = 1) -> dict:
        message: dict = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            message["params"] = params
        return message

    def _assert_challenge(self, response, status: int = 401) -> None:
        self.assertEqual(status, response.status_code, response.content)
        self.assertIn(f'resource_metadata="{RESOURCE_METADATA_URL}"', response["WWW-Authenticate"])
        # Both scopes: claude.ai asks for exactly the challenge's scope, so a read-only hint would leave the
        # consent page no write access to offer. Write stays off unless the user opts in there.
        self.assertIn(f'scope="{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"', response["WWW-Authenticate"])
        self.assertEqual("no-store", response["Cache-Control"])

    # ---- auth ----------------------------------------------------------------------------------------------

    def test_no_token_401_with_resource_metadata_header(self) -> None:
        # Arrange
        message = self._request("initialize", {"protocolVersion": "2025-11-25"})

        # Act
        response = self._post(message)

        # Assert
        self._assert_challenge(response)
        self.assertTrue(response["WWW-Authenticate"].startswith("Bearer "))
        self.assertNotIn("error=", response["WWW-Authenticate"])

    def test_unknown_token_401_invalid_token(self) -> None:
        # Arrange
        message = self._request("tools/list")

        # Act
        response = self._post(message, "not-a-real-token")

        # Assert
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_revoked_connection_401(self) -> None:
        # Arrange: revoke() deletes the tokens, so keep one alive to prove the connection check on its own.
        token = self._token()
        McpConnection.objects.filter(pk=self.connection.pk).update(revoked_at=timezone.now())

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_revoke_deletes_token_and_next_call_401(self) -> None:
        # Arrange
        token = self._token()
        self.connection.revoke()

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_connection_for_another_client_401(self) -> None:
        # Arrange: the user's only connection is for self.app; the token belongs to another client (a link
        # across clients is never written by the token endpoint, and is refused all the same).
        other_app = Application.objects.create(
            user=None,
            name="Other client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://other.example/callback",
        )
        token = self._token(application=other_app)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_expired_token_401(self) -> None:
        # Arrange
        token = self._token(expires_in=datetime.timedelta(seconds=-1))

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_public_api_token_rejected_401(self) -> None:
        # Arrange: a developer token for the public API carries no resource and the "read" scope.
        token = self._token(scope="read", resource=None)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_empty_resource_token_with_mcp_scope_401(self) -> None:
        # Arrange: DOT's allows_audience() accepts an unrestricted token for any audience; /mcp/ must not.
        token = self._token(resource=[])

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_other_resource_token_with_mcp_scope_401(self) -> None:
        # Arrange
        token = self._token(resource=["https://api.example.test/recitations"])

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_mcp_resource_token_without_mcp_read_401(self) -> None:
        # Arrange: a developer code narrowed to the MCP resource but granted only "read".
        token = self._token(scope="read")

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_client_credentials_token_without_user_401(self) -> None:
        # Arrange: a client-credentials grant can mint mcp:read for the MCP resource with no user and no consent.
        machine_app = Application.objects.create(
            user=self.user,
            name="Machine",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )
        token = self._token(user=None, application=machine_app)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_token_without_consent_connection_401(self) -> None:
        # Arrange: a valid MCP token for a user who never went through consent (e.g. password/device grant).
        stranger = User.objects.create_user(email="mcp-stranger@example.com", password="pass123", name="Stranger")
        token = self._token(user=stranger, connection=None)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_inactive_user_401(self) -> None:
        # Arrange
        token = self._token()
        User.objects.filter(pk=self.user.pk).update(is_active=False)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_authenticate_where_user_left_the_publisher_should_return_401(self) -> None:
        # Arrange: a membership that is not active (pending); some portal endpoints would answer an empty page.
        token = self._token()
        statuses = [s for s in PublisherMember.StatusChoice.values if s != PublisherMember.StatusChoice.ACTIVE]

        for status in statuses:
            with self.subTest(status=status):
                PublisherMember.objects.filter(pk=self.membership.pk).update(status=status)

                # Act
                response = self._post(self._request("tools/list"), token)

                # Assert
                self._assert_challenge(response)
                self.assertTrue(response["WWW-Authenticate"].startswith('Bearer error="invalid_token"'))

    def test_authenticate_where_membership_deleted_should_return_401(self) -> None:
        # Arrange: an active membership in another publisher does not count.
        token = self._token()
        self.membership.delete()
        PublisherMember.objects.create(
            user=self.user,
            publisher=Publisher.objects.create(name="Elsewhere"),
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)

    def test_authenticate_where_staff_without_membership_should_accept(self) -> None:
        # Arrange: Itqan staff may connect any publisher.
        token = self._token()
        self.membership.delete()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_authenticate_where_no_granted_publisher_is_reachable_should_be_invalid_token(self) -> None:
        # Arrange
        other = Publisher.objects.create(name="Other")
        connection = make_connection(
            user=self.user, application=self.app, publishers=[self.publisher, other], scope=MCP_SCOPE_READ
        )
        token = self._token(connection=connection)
        PublisherMember.objects.create(
            user=self.user,
            publisher=Publisher.objects.create(name="Ungranted"),
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.membership.delete()

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def test_authenticate_where_one_of_two_publishers_reachable_should_accept(self) -> None:
        # Arrange
        other = Publisher.objects.create(name="Other")
        connection = make_connection(
            user=self.user, application=self.app, publishers=[self.publisher, other], scope=MCP_SCOPE_READ
        )
        token = self._token(connection=connection)

        # Act: only self.publisher is a membership of the user.
        response = self._post(self._request("tools/list"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_authenticate_where_all_and_member_of_a_new_publisher_only_should_accept(self) -> None:
        # Arrange: approved as "all" while a member of the first publisher; later left it and joined another.
        connection = make_connection(
            user=self.user, application=self.app, publishers=[], scope=MCP_SCOPE_READ, all_publishers=True
        )
        token = self._token(connection=connection)
        self.membership.delete()
        PublisherMember.objects.create(
            user=self.user,
            publisher=Publisher.objects.create(name="New"),
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_authenticate_where_all_and_no_membership_should_be_invalid_token(self) -> None:
        # Arrange
        connection = make_connection(
            user=self.user, application=self.app, publishers=[], scope=MCP_SCOPE_READ, all_publishers=True
        )
        token = self._token(connection=connection)
        self.membership.delete()

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def _assert_invalid_token(self, token: str) -> None:
        response = self._post(self._request("tools/list"), token)
        self._assert_challenge(response)
        self.assertIn('error="invalid_token"', response["WWW-Authenticate"])

    def _all_connection_token(self) -> str:
        connection = make_connection(
            user=self.user, application=self.app, publishers=[], scope=MCP_SCOPE_READ, all_publishers=True
        )
        return self._token(connection=connection)

    def test_authenticate_where_all_and_only_pending_membership_should_be_invalid_token(self) -> None:
        # Arrange
        token = self._all_connection_token()
        PublisherMember.objects.filter(pk=self.membership.pk).update(status=PublisherMember.StatusChoice.PENDING)

        # Act / Assert
        self._assert_invalid_token(token)

    def test_authenticate_where_all_and_staff_without_membership_should_accept(self) -> None:
        # Arrange
        token = self._all_connection_token()
        self.membership.delete()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_authenticate_where_all_and_staff_demoted_without_membership_should_be_invalid_token(self) -> None:
        # Arrange
        token = self._all_connection_token()
        self.membership.delete()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.assertEqual(200, self._post(self._request("tools/list"), token).status_code)
        User.objects.filter(pk=self.user.pk).update(is_staff=False)

        # Act / Assert
        self._assert_invalid_token(token)

    def test_authenticate_where_staff_and_only_granted_publisher_deleted_should_be_invalid_token(self) -> None:
        # Arrange: the legacy FK is nulled so deleting the publisher cannot cascade to the connection; only the
        # grant row goes, and auth must refuse on the reach check, not on a missing link.
        token = self._token()
        McpConnection.objects.filter(pk=self.connection.pk).update(publisher=None)
        self.membership.delete()
        User.objects.filter(pk=self.user.pk).update(is_staff=True)
        self.publisher.delete()
        self.assertTrue(McpConnection.objects.filter(pk=self.connection.pk).exists())
        self.assertTrue(McpTokenLink.objects.filter(connection=self.connection).exists())
        self.assertFalse(McpConnectionPublisher.objects.filter(connection=self.connection).exists())

        # Act / Assert
        self._assert_invalid_token(token)

    def test_authenticate_where_granted_publisher_membership_pending_should_be_invalid_token(self) -> None:
        # Arrange
        token = self._token()
        PublisherMember.objects.filter(pk=self.membership.pk).update(status=PublisherMember.StatusChoice.PENDING)

        # Act / Assert
        self._assert_invalid_token(token)

    def test_initialize_should_return_instructions(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("initialize", {"protocolVersion": "2025-11-25"}), token, version=None)

        # Assert
        self.assertEqual(
            "Every tool except list_my_publishers acts on one publisher, named by publisher_id. Call "
            "list_my_publishers first. If the user has not said which publisher, ask them. Use the same publisher "
            "for the whole task, and say which publisher you acted on.",
            response.json()["result"]["instructions"],
        )

    def test_lowercase_bearer_scheme_accepted(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self.client.generic(
            "POST",
            "/mcp/",
            json.dumps(self._request("ping")),
            content_type="application/json",
            headers={"authorization": f"bearer {token}"},
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_effective_scopes_are_token_and_connection_intersection(self) -> None:
        # Arrange: the token carries mcp:write, but the user granted read only at consent.
        token = self._token(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}")
        seen: list[frozenset[str]] = []

        def fake_get_tools(scopes: frozenset[str]) -> list:
            seen.append(scopes)
            return []

        # Act
        with patch.object(protocol, get_tools.__name__, side_effect=fake_get_tools):
            response = self._post(self._request("tools/list"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([frozenset({MCP_SCOPE_READ})], seen)

    # ---- origin and HTTP method ----------------------------------------------------------------------------

    def test_foreign_origin_403(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("tools/list"), token, origin="https://evil.example")

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual(-32600, response.json()["error"]["code"])
        self.assertNotIn("id", response.json())
        self.assertEqual("no-store", response["Cache-Control"])

    @override_settings(MCP_ALLOWED_ORIGINS=["https://claude.ai"])
    def test_allowlisted_origin_allowed(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("ping"), token, origin="https://claude.ai")

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_missing_origin_allowed(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("ping"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({"jsonrpc": "2.0", "id": 1, "result": {}}, response.json())

    def test_get_405(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self.client.get("/mcp/", headers={"authorization": f"Bearer {token}"})

        # Assert
        self.assertEqual(405, response.status_code)
        self.assertEqual("POST", response["Allow"])
        self.assertEqual("no-store", response["Cache-Control"])

    def test_delete_405(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self.client.delete("/mcp/", headers={"authorization": f"Bearer {token}"})

        # Assert
        self.assertEqual(405, response.status_code)

    def test_path_without_trailing_slash_served(self) -> None:
        # Arrange: Claude Code posts to <origin>/mcp, the resource identifier itself; APPEND_SLASH can't redirect a POST.
        token = self._token()

        # Act
        response = self._post(self._request("ping"), token, path="/mcp")

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    @override_settings(MCP_ENABLED=False)
    def test_disabled_flag_404(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("initialize", {"protocolVersion": "2025-11-25"}), token)

        # Assert
        self.assertEqual(404, response.status_code)
        self.assertEqual("no-store", response["Cache-Control"])

    # ---- JSON-RPC envelope ---------------------------------------------------------------------------------

    def test_batch_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post([self._request("ping"), self._request("ping", request_id=2)], token)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32600, response.json()["error"]["code"])
        self.assertIsNone(response.json()["id"])

    def test_non_object_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post("ping", token)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32600, response.json()["error"]["code"])

    def test_wrong_jsonrpc_version_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post({"jsonrpc": "1.0", "id": 1, "method": "ping"}, token)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32600, response.json()["error"]["code"])

    def test_null_id_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post({"jsonrpc": "2.0", "id": None, "method": "ping"}, token)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32600, response.json()["error"]["code"])

    def test_malformed_json_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(None, token, raw=b'{"jsonrpc": "2.0", "id": 1, "method": ')

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32700, response.json()["error"]["code"])
        self.assertEqual("no-store", response["Cache-Control"])

    def test_non_utf8_body_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(None, token, raw=b"\xff\xfe\x00")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32700, response.json()["error"]["code"])

    def test_deeply_nested_json_400_not_500(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(None, token, raw=b"[" * 100_000)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(-32700, response.json()["error"]["code"])

    def test_oversized_body_rejected(self) -> None:
        # Arrange: one byte over the cap; the body must be refused from Content-Length, never read or parsed.
        token = self._token()
        prefix = b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "'
        suffix = b'"}}'
        raw = prefix + b"x" * (MCP_MAX_BODY_BYTES + 1 - len(prefix) - len(suffix)) + suffix

        # Act
        with patch.object(views, "json") as views_json:
            response = self._post(None, token, raw=raw)

        # Assert
        self.assertEqual(413, response.status_code, response.content[:200])
        self.assertEqual(
            {
                "jsonrpc": "2.0",
                "id": None,
                "error": {
                    "code": -32600,
                    "message": "Request body too large (over 1 MiB). Send big data as files instead: for "
                    "recitation timings, start_recitation_timings_upload.",
                },
            },
            response.json(),
        )
        self.assertEqual("no-store", response["Cache-Control"])
        views_json.loads.assert_not_called()

    def test_body_at_cap_accepted(self) -> None:
        # Arrange
        token = self._token()
        prefix = b'{"jsonrpc": "2.0", "id": 1, "method": "ping", "params": {"pad": "'
        suffix = b'"}}'
        raw = prefix + b"x" * (MCP_MAX_BODY_BYTES - len(prefix) - len(suffix)) + suffix

        # Act
        response = self._post(None, token, raw=raw)

        # Assert
        self.assertEqual(MCP_MAX_BODY_BYTES, len(raw))
        self.assertEqual(200, response.status_code, response.content[:200])
        self.assertEqual({}, response.json()["result"])

    def test_unknown_method_32601(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("resources/list", request_id="abc"), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("abc", response.json()["id"])
        self.assertEqual(-32601, response.json()["error"]["code"])

    def test_non_object_params_32602(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post({"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": [1]}, token)

        # Assert
        self.assertEqual(-32602, response.json()["error"]["code"])

    def test_unsupported_protocol_version_400(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("ping"), token, version="1900-01-01")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        error = response.json()["error"]
        self.assertEqual(-32022, error["code"])
        self.assertEqual({"supported": ["2025-11-25", "2025-06-18"], "requested": "1900-01-01"}, error["data"])
        self.assertEqual(1, response.json()["id"])

    def test_missing_protocol_version_header_allowed(self) -> None:
        # Arrange: clients send initialize before they know the version, without the header.
        token = self._token()

        # Act
        response = self._post(self._request("initialize", {"protocolVersion": "2025-11-25"}), token, version=None)

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_notification_202_empty(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post({"jsonrpc": "2.0", "method": "notifications/initialized"}, token)

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual(b"", response.content)
        self.assertEqual("no-store", response["Cache-Control"])

    def test_client_response_message_202_empty(self) -> None:
        # Arrange: a JSON-RPC response from the client (2025-11-25 allows it) is acknowledged, never answered.
        token = self._token()

        # Act
        response = self._post({"jsonrpc": "2.0", "id": 7, "result": {}}, token)

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual(b"", response.content)

    # ---- methods -------------------------------------------------------------------------------------------

    def test_initialize_negotiates_each_supported_version(self) -> None:
        # 2026-07-28 has no initialize handshake and we don't speak it (server/discover is -32601), so a request
        # for it is answered with the newest handshake version.
        expected = {"2026-07-28": "2025-11-25", "2025-11-25": "2025-11-25", "2025-06-18": "2025-06-18"}
        self.assertEqual(set(SUPPORTED_PROTOCOL_VERSIONS), set(expected))
        self.assertEqual(("2025-11-25", "2025-06-18"), LEGACY_PROTOCOL_VERSIONS)
        token = self._token()
        for version in SUPPORTED_PROTOCOL_VERSIONS:
            with self.subTest(version=version):
                # Arrange
                message = self._request("initialize", {"protocolVersion": version, "capabilities": {}})

                # Act
                response = self._post(message, token, version=None)

                # Assert
                self.assertEqual(200, response.status_code, response.content)
                result = response.json()["result"]
                self.assertEqual(expected[version], result["protocolVersion"])
                self.assertEqual({"tools": {}}, result["capabilities"])
                self.assertEqual("fanar", result["serverInfo"]["name"])
                self.assertTrue(result["serverInfo"]["version"])
                self.assertNotIn("Mcp-Session-Id", response)
                self.assertEqual("no-store", response["Cache-Control"])

    def test_initialize_unknown_version_answers_newest_handshake_version(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("initialize", {"protocolVersion": "2024-11-05"}), token, version=None)

        # Assert
        self.assertEqual("2025-11-25", response.json()["result"]["protocolVersion"])

    def test_modern_version_header_accepted_on_requests(self) -> None:
        # Arrange: the 2026-07-28 header must not be refused with -32022 (a modern error that stops the fallback).
        token = self._token()

        # Act
        response = self._post(self._request("tools/list"), token, version="2026-07-28")

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_server_discover_falls_back(self) -> None:
        # Arrange: both Claude clients probe with server/discover at 2026-07-28 (spike, spec §6).
        token = self._token()

        # Act
        discover = self._post(self._request("server/discover"), token, version="2026-07-28")
        initialize = self._post(self._request("initialize", {"protocolVersion": "2025-11-25"}, 2), token, version=None)

        # Assert: -32601 with HTTP 200 (what the spike answered) makes them fall back to initialize at 2025-11-25.
        self.assertEqual(200, discover.status_code, discover.content)
        self.assertEqual(-32601, discover.json()["error"]["code"])
        self.assertEqual("2025-11-25", initialize.json()["result"]["protocolVersion"])

    def test_tools_list_lists_the_registry_tools_for_the_scope(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("tools/list"), token)

        # Assert
        listed = [tool["name"] for tool in response.json()["result"]["tools"]]
        self.assertEqual([tool.name for tool in get_tools(frozenset({MCP_SCOPE_READ}))], listed)
        self.assertIn("get_publisher_overview", listed)

    def test_tools_call_unknown_tool_is_error_result(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("tools/call", {"name": "nope", "arguments": {}}), token)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        result = response.json()["result"]
        self.assertTrue(result["isError"])
        self.assertIn("nope", result["content"][0]["text"])

    def test_tools_call_without_name_32602(self) -> None:
        # Arrange
        token = self._token()

        # Act
        response = self._post(self._request("tools/call", {"arguments": {}}), token)

        # Assert
        self.assertEqual(-32602, response.json()["error"]["code"])

    def test_write_tool_without_write_scope_403_insufficient_scope(self) -> None:
        # Arrange: a write tool in the registry; the connection grants read only.
        token = self._token(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}")
        write_tool = SimpleNamespace(name="update_issue_report", scope=MCP_SCOPE_WRITE)

        # Act
        with patch.object(protocol, get_tools.__name__, return_value=[write_tool]):
            response = self._post(self._request("tools/call", {"name": "update_issue_report"}), token)

        # Assert: the challenge names read and write. claude.ai asks for exactly the challenge's scope, and a
        # step-up for write alone would drop the read scope the connection already holds.
        self.assertEqual(403, response.status_code, response.content)
        self.assertTrue(
            response["WWW-Authenticate"].startswith(f'Bearer error="insufficient_scope", scope="{MCP_CHALLENGE_SCOPE}"')
        )
        self.assertIn(f'resource_metadata="{RESOURCE_METADATA_URL}"', response["WWW-Authenticate"])
        self.assertEqual("no-store", response["Cache-Control"])

    # ---- rate limit ----------------------------------------------------------------------------------------

    def _tool_call(self, request_id: int = 1, name: str = "nope") -> dict:
        return self._request("tools/call", {"name": name, "arguments": {}}, request_id)

    @staticmethod
    def _one_window() -> freeze_time:
        """Hold the clock still: the counters are per minute, so a sequence crossing a minute would reset them."""
        return freeze_time(timezone.now())

    def test_rate_limit_429_retry_after(self) -> None:
        # Arrange
        token = self._token()

        # Act
        with self._one_window(), patch.object(throttle, "MCP_RATE_PER_MIN", 2):
            responses = [self._post(self._tool_call(n), token) for n in range(3)]

        # Assert
        self.assertEqual([200, 200, 429], [r.status_code for r in responses])
        limited = responses[2]
        self.assertTrue(1 <= int(limited["Retry-After"]) <= 60)
        self.assertEqual(2, limited.json()["id"])
        self.assertEqual("no-store", limited["Cache-Control"])

    def test_protocol_calls_do_not_spend_tool_call_limit(self) -> None:
        # Arrange: claude.ai sends several protocol requests (discover, initialize, tools/list...) per tool call.
        token = self._token()
        protocol_messages = [
            self._request("server/discover", request_id=1),
            self._request("initialize", {"protocolVersion": "2025-11-25"}, 2),
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            self._request("tools/list", request_id=3),
            self._request("ping", request_id=4),
        ]

        # Act
        with self._one_window(), patch.object(throttle, "MCP_RATE_PER_MIN", 1):
            protocol_statuses = [self._post(message, token).status_code for message in protocol_messages]
            tool_call = self._post(self._tool_call(5), token)
            second_tool_call = self._post(self._tool_call(6), token)

        # Assert
        self.assertEqual([200, 200, 202, 200, 200], protocol_statuses)
        self.assertEqual([200, 429], [tool_call.status_code, second_tool_call.status_code])

    def test_protocol_rate_limit_429(self) -> None:
        # Arrange
        token = self._token()

        # Act
        with self._one_window(), patch.object(throttle, "MCP_PROTOCOL_RATE_PER_MIN", 2):
            responses = [self._post(self._request("tools/list", request_id=n), token) for n in range(3)]
            tool_call = self._post(self._tool_call(9), token)

        # Assert
        self.assertEqual([200, 200, 429], [r.status_code for r in responses])
        self.assertTrue(1 <= int(responses[2]["Retry-After"]) <= 60)
        self.assertEqual(200, tool_call.status_code, "tool calls have their own counter")

    def test_rate_limit_is_per_connection(self) -> None:
        # Arrange
        token = self._token()
        other = User.objects.create_user(email="mcp-other-conn@example.com", password="pass123", name="Other")
        PublisherMember.objects.create(
            user=other, publisher=self.publisher, group=member_group(), status=PublisherMember.StatusChoice.ACTIVE
        )
        other_connection = make_connection(
            user=other, application=self.app, publishers=[self.publisher], scope=MCP_SCOPE_READ
        )
        other_token = self._token(user=other, connection=other_connection)

        # Act
        with patch.object(throttle, "MCP_RATE_PER_MIN", 1):
            first = self._post(self._tool_call(), token)
            other_first = self._post(self._tool_call(), other_token)

        # Assert
        self.assertEqual([200, 200], [first.status_code, other_first.status_code])

    def test_write_rate_limit_counts_only_write_calls(self) -> None:
        # Arrange
        self.connection.scope = f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"
        self.connection.save(update_fields=["scope"])
        token = self._token(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}")
        write_tool = SimpleNamespace(name="update_issue_report", scope=MCP_SCOPE_WRITE)
        write_call = self._tool_call(name="update_issue_report")

        # Act
        with (
            self._one_window(),
            patch.object(protocol, get_tools.__name__, return_value=[write_tool]),
            patch.object(throttle, "MCP_WRITE_RATE_PER_MIN", 1),
        ):
            read = self._post(self._tool_call(), token)
            first_write = self._post(write_call, token)
            second_write = self._post(write_call, token)
            read_after = self._post(self._tool_call(), token)

        # Assert
        self.assertEqual(
            [200, 200, 429, 200],
            [r.status_code for r in (read, first_write, second_write, read_after)],
        )

    def test_write_calls_also_count_toward_tool_call_limit(self) -> None:
        # Arrange
        self.connection.scope = f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"
        self.connection.save(update_fields=["scope"])
        token = self._token(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}")
        write_tool = SimpleNamespace(name="update_issue_report", scope=MCP_SCOPE_WRITE)

        # Act
        with (
            self._one_window(),
            patch.object(protocol, get_tools.__name__, return_value=[write_tool]),
            patch.object(throttle, "MCP_RATE_PER_MIN", 1),
        ):
            write = self._post(self._tool_call(name="update_issue_report"), token)
            read = self._post(self._tool_call(), token)

        # Assert
        self.assertEqual([200, 429], [write.status_code, read.status_code])

    def test_rate_limit_not_spent_by_unauthenticated_calls(self) -> None:
        # Arrange
        token = self._token()

        # Act
        with patch.object(throttle, "MCP_RATE_PER_MIN", 1):
            self._post(self._tool_call(), "bogus")
            response = self._post(self._tool_call(), token)

        # Assert
        self.assertEqual(200, response.status_code)

    # ---- last_used_at and query budget ---------------------------------------------------------------------

    def test_last_used_at_set_on_first_call(self) -> None:
        # Arrange
        token = self._token()

        # Act
        self._post(self._request("ping"), token)

        # Assert
        self.connection.refresh_from_db()
        self.assertIsNotNone(self.connection.last_used_at)

    def test_last_used_at_bumped_at_most_once_a_minute(self) -> None:
        # Arrange
        token = self._token()
        recent = timezone.now() - datetime.timedelta(seconds=30)
        McpConnection.objects.filter(pk=self.connection.pk).update(last_used_at=recent)
        updated_at = McpConnection.objects.get(pk=self.connection.pk).updated_at

        # Act
        self._post(self._request("ping"), token)

        # Assert
        self.connection.refresh_from_db()
        self.assertEqual(recent, self.connection.last_used_at)
        self.assertEqual(updated_at, self.connection.updated_at)

    def test_last_used_at_bumped_after_a_minute_without_touching_updated_at(self) -> None:
        # Arrange
        token = self._token()
        stale = timezone.now() - datetime.timedelta(seconds=61)
        McpConnection.objects.filter(pk=self.connection.pk).update(last_used_at=stale)
        updated_at = McpConnection.objects.get(pk=self.connection.pk).updated_at

        # Act
        self._post(self._request("ping"), token)

        # Assert
        self.connection.refresh_from_db()
        self.assertGreater(self.connection.last_used_at, stale)
        self.assertEqual(updated_at, self.connection.updated_at)

    def test_auth_query_count(self) -> None:
        # Arrange: last_used_at already bumped within the minute, so only the token and connection lookups run.
        token = self._token()
        McpConnection.objects.filter(pk=self.connection.pk).update(last_used_at=timezone.now())

        # Act / Assert: token (with user and application) + its link (with connection and publisher).
        with self.assertNumQueries(2):
            response = self._post(self._request("tools/list"), token)
        self.assertEqual(200, response.status_code, response.content)

    def test_auth_query_count_when_last_used_at_is_bumped(self) -> None:
        # Arrange
        token = self._token()
        McpConnection.objects.filter(pk=self.connection.pk).update(
            last_used_at=timezone.now() - datetime.timedelta(minutes=5)
        )

        # Act / Assert: token + link + the conditional last_used_at UPDATE.
        with self.assertNumQueries(3):
            response = self._post(self._request("tools/list"), token)
        self.assertEqual(200, response.status_code, response.content)

    def test_resource_metadata_url_follows_settings(self) -> None:
        # Arrange
        with override_settings(MCP_RESOURCE_URI="https://staging.api.example.test/mcp"):
            # Act
            response = self._post(self._request("ping"))

        # Assert
        self.assertIn(
            'resource_metadata="https://staging.api.example.test/.well-known/oauth-protected-resource/mcp"',
            response["WWW-Authenticate"],
        )
