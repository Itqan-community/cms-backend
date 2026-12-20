"""OAuth hardening for MCP clients: PKCE S256, `iss`, CIMD allowlist and 1 h MCP tokens (spec S3, S6, S7)."""

import base64
import secrets
from unittest.mock import patch
from urllib.parse import urlencode

from django.conf import settings
from django.core.cache import cache
from django.http import HttpResponse
from django.test import Client, RequestFactory, override_settings
from oauth2_provider.cimd import SafeMetadataFetcher
from oauth2_provider.models import AccessToken, Application
from oauth2_provider.settings import oauth2_settings

from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase
from apps.mcp.cimd import ClientIdAllowlistCIMDPermission, IssuedGrantsMetadataFetcher
from apps.mcp.constants import MCP_ACCESS_TOKEN_SECONDS, MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.models import McpConnection, McpTokenLink
from apps.mcp.oauth import is_mcp_resource, oauth_issuer_settings
from apps.mcp.oauth_validator import MCP_GRANT_CALLBACK
from apps.mcp.services.consent import decide_authorization, describe_authorization
from apps.mcp.tests.oauth_helpers import (
    CLAUDE_AI_CIMD_URL as _CLAUDE_AI_CIMD_URL,
    CLAUDE_AI_REDIRECT_URI as _CLAUDE_AI_REDIRECT_URI,
    claude_ai_document as _claude_ai_document,
    pkce_pair as _pkce_pair,
    url_query,
)
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User

_REDIRECT_URI = "https://client.example/callback"
_ONE_DAY_SECONDS = 86400


def _basic_auth(client_id: str, client_secret: str) -> dict[str, str]:
    encoded = base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
    return {"HTTP_AUTHORIZATION": f"Basic {encoded}"}


def _query(response: HttpResponse) -> dict[str, list[str]]:
    return url_query(response["Location"])


def _issuer() -> str:
    # DOT's issuer: pinned to MCP_RESOURCE_URI's API host when that is configured, else the request host.
    return oauth2_settings.OIDC_ISS_ENDPOINT or "http://testserver/o"


@override_settings(MCP_ENABLED=True)
class McpOAuthSettingsTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        # DOT keeps a CIMD failure backoff in the cache; never let one test's failure leak into the next.
        cache.clear()
        self.user = User.objects.create_user(email="mcp-oauth@example.com", password="pass123", name="MCP User")
        # Owned by staff: MCP consent only accepts CIMD clients and apps Itqan staff registered.
        staff = User.objects.create_user(email="mcp-oauth-staff@example.com", password="pass123", is_staff=True)
        self.public_app = Application.objects.create(
            user=staff,
            name="Public PKCE client",
            client_id="mcp-test-public-client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=_REDIRECT_URI,
            skip_authorization=True,
        )
        self.publisher = Publisher.objects.create(name="OAuth Publisher")
        PublisherMember.objects.create(
            user=self.user, publisher=self.publisher, group=member_group(), status=PublisherMember.StatusChoice.ACTIVE
        )

    # --- helpers ---

    def _authorize(self, **params: str) -> HttpResponse:
        # A developer (non-MCP) request: DOT's own authorize view handles it.
        query = {
            "client_id": self.public_app.client_id,
            "response_type": "code",
            "redirect_uri": _REDIRECT_URI,
            "scope": "read",
            "state": "xyz",
            **params,
        }
        return self.client.get("/o/authorize/", query)

    def _authorization_code(self, challenge: str, **params: str) -> str:
        response = self._authorize(code_challenge=challenge, code_challenge_method="S256", **params)
        self.assertEqual(302, response.status_code, response.content)
        return _query(response)["code"][0]

    def _mcp_authorization_code(self, challenge: str) -> str:
        # MCP codes only come from Fanar's consent step (apps.mcp.services.consent).
        query = urlencode(
            {
                "client_id": self.public_app.client_id,
                "response_type": "code",
                "redirect_uri": _REDIRECT_URI,
                "scope": MCP_SCOPE_READ,
                "state": "xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": settings.MCP_RESOURCE_URI,
            }
        )
        redirect_to = decide_authorization(
            self.user,
            query,
            [self.publisher.id],
            False,
            [MCP_SCOPE_READ],
            allow=True,
            http_request=RequestFactory().get("/"),
        )
        return url_query(redirect_to)["code"][0]

    def _exchange_code(self, code: str, verifier: str, **params: str) -> HttpResponse:
        data = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": _REDIRECT_URI,
            "client_id": self.public_app.client_id,
            "code_verifier": verifier,
            **params,
        }
        return self.client.post("/o/token/", data)

    # --- token lifetime (S7) ---

    def test_mcp_token_expires_in_one_hour(self):
        # Arrange
        verifier, challenge = _pkce_pair()
        code = self._mcp_authorization_code(challenge)

        # Act
        response = self._exchange_code(code, verifier, resource=settings.MCP_RESOURCE_URI)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, response.json()["expires_in"])
        token = AccessToken.objects.get(application=self.public_app)
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)
        remaining = (token.expires - token.created).total_seconds()
        self.assertAlmostEqual(MCP_ACCESS_TOKEN_SECONDS, remaining, delta=5)

    def test_host_root_resource_token_expires_in_one_hour(self):
        # Arrange: DOT matches audiences by URL prefix, so a host-root resource is accepted for /mcp too.
        # The consent step only issues MCP_RESOURCE_URI codes, but DOT lets a token request narrow an
        # unrestricted developer code to any resource.
        host_root = settings.MCP_RESOURCE_URI.rsplit("/mcp", 1)[0]
        self.client.force_login(self.user)
        verifier, challenge = _pkce_pair()
        code = self._authorization_code(challenge)

        # Act
        response = self._exchange_code(code, verifier, resource=host_root)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, response.json()["expires_in"])
        token = AccessToken.objects.get(application=self.public_app)
        self.assertEqual([host_root], token.resource)
        self.assertTrue(token.allows_audience(settings.MCP_RESOURCE_URI))

    def test_mcp_token_without_resource_on_token_request_also_one_hour(self):
        # Arrange: resource only on the authorize request; DOT copies it from the grant onto the token.
        verifier, challenge = _pkce_pair()
        code = self._mcp_authorization_code(challenge)

        # Act
        response = self._exchange_code(code, verifier)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, response.json()["expires_in"])
        token = AccessToken.objects.get(application=self.public_app)
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)

    def test_mcp_token_where_resource_sent_blank_should_expire_in_one_hour(self):
        # Arrange: DOT treats a blank resource as absent and copies the grant's MCP resource onto the token.
        verifier, challenge = _pkce_pair()
        code = self._mcp_authorization_code(challenge)

        # Act
        response = self._exchange_code(code, verifier, resource="")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, response.json()["expires_in"])
        token = AccessToken.objects.get(application=self.public_app)
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)
        self.assertAlmostEqual(MCP_ACCESS_TOKEN_SECONDS, (token.expires - token.created).total_seconds(), delta=5)

    def test_refreshed_mcp_token_where_resource_sent_blank_should_expire_in_one_hour(self):
        # Arrange
        verifier, challenge = _pkce_pair()
        code = self._mcp_authorization_code(challenge)
        first = self._exchange_code(code, verifier).json()

        # Act
        response = self.client.post(
            "/o/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": first["refresh_token"],
                "client_id": self.public_app.client_id,
                "resource": " ",
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, response.json()["expires_in"])
        token = AccessToken.objects.get(token=response.json()["access_token"])
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)
        self.assertAlmostEqual(MCP_ACCESS_TOKEN_SECONDS, (token.expires - token.created).total_seconds(), delta=5)

    def test_refreshed_mcp_token_also_one_hour(self):
        # Arrange
        verifier, challenge = _pkce_pair()
        code = self._mcp_authorization_code(challenge)
        first = self._exchange_code(code, verifier, resource=settings.MCP_RESOURCE_URI).json()
        self.client.logout()

        # Act: refresh without repeating `resource`
        response = self.client.post(
            "/o/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": first["refresh_token"],
                "client_id": self.public_app.client_id,
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, body["expires_in"])
        self.assertNotEqual(first["refresh_token"], body["refresh_token"])  # rotated
        token = AccessToken.objects.get(application=self.public_app)
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)

    def test_reused_refresh_token_rejected(self):
        # Arrange
        verifier, challenge = _pkce_pair()
        code = self._mcp_authorization_code(challenge)
        first = self._exchange_code(code, verifier).json()
        refresh = {
            "grant_type": "refresh_token",
            "refresh_token": first["refresh_token"],
            "client_id": self.public_app.client_id,
        }
        self.assertEqual(200, self.client.post("/o/token/", refresh).status_code)

        # Act: replay the already-rotated refresh token
        response = self.client.post("/o/token/", refresh)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_grant", response.json()["error"])
        self.assertFalse(AccessToken.objects.filter(application=self.public_app).exists())  # family revoked

    def test_refresh_where_developer_token_names_a_connection_should_not_link_it(self):
        # Arrange: an MCP connection, and an unrestricted developer token for the same client.
        _, mcp_challenge = _pkce_pair()
        self._mcp_authorization_code(mcp_challenge)
        connection = McpConnection.objects.get()
        self.client.force_login(self.user)
        verifier, challenge = _pkce_pair()
        developer = self._exchange_code(self._authorization_code(challenge), verifier).json()
        self.client.logout()

        # Act: the refresh narrows to the MCP resource and names the connection as a body parameter.
        response = self.client.post(
            "/o/token/",
            {
                "grant_type": "refresh_token",
                "refresh_token": developer["refresh_token"],
                "client_id": self.public_app.client_id,
                "resource": settings.MCP_RESOURCE_URI,
                "mcp_refresh_connection_id": str(connection.pk),
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        token = AccessToken.objects.get(token=response.json()["access_token"])
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)
        self.assertFalse(McpTokenLink.objects.exists())

    def test_non_mcp_authorization_code_token_keeps_24h(self):
        # Arrange
        self.client.force_login(self.user)
        verifier, challenge = _pkce_pair()
        code = self._authorization_code(challenge, scope="read")

        # Act
        response = self._exchange_code(code, verifier)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(_ONE_DAY_SECONDS, response.json()["expires_in"])
        self.assertFalse(McpTokenLink.objects.exists())  # developer tokens never join an MCP connection

    def test_authorize_where_query_names_the_grant_callback_should_issue_code(self):
        # Arrange: oauthlib serves unknown request attributes from the query, so this must not reach the validator.
        client = Client(raise_request_exception=False)
        client.force_login(self.user)
        _, challenge = _pkce_pair()
        query = {
            "client_id": self.public_app.client_id,
            "response_type": "code",
            "redirect_uri": _REDIRECT_URI,
            "scope": "read",
            "state": "xyz",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            MCP_GRANT_CALLBACK: "x",
        }

        # Act
        response = client.get("/o/authorize/", query)

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        self.assertIn("code", _query(response))
        self.assertFalse(McpConnection.objects.exists())

    def test_other_tokens_keep_24h(self):
        # Arrange
        app = Application.objects.create(
            user=self.user,
            name="Developer app",
            client_id="mcp-test-developer-app",
            client_secret="developer-secret",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )

        # Act
        response = self.client.post(
            "/o/token/",
            {"grant_type": "client_credentials"},
            **_basic_auth(app.client_id, "developer-secret"),
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(_ONE_DAY_SECONDS, response.json()["expires_in"])

    def test_existing_client_credentials_flow_unchanged(self):
        # Arrange
        app = Application.objects.create(
            user=self.user,
            name="Developer app",
            client_id="mcp-test-developer-app",
            client_secret="developer-secret",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )

        # Act
        response = self.client.post(
            "/o/token/",
            {"grant_type": "client_credentials"},
            **_basic_auth(app.client_id, "developer-secret"),
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("Bearer", body["token_type"])
        self.assertNotIn("refresh_token", body)
        # Default scope is "read": a developer token never picks up the MCP scopes.
        self.assertEqual("read", body["scope"])
        token = AccessToken.objects.get(application=app)
        self.assertIsNone(token.user)
        self.assertEqual([], token.resource)
        self.assertFalse(is_mcp_resource(token.resource))

    # --- implicit and password grants are off ---

    def test_implicit_grant_refused(self):
        # Arrange: an application registered for the implicit grant, so only the setting can refuse it.
        self.client.force_login(self.user)
        app = Application.objects.create(
            name="Implicit client",
            client_id="mcp-test-implicit-client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_IMPLICIT,
            redirect_uris=_REDIRECT_URI,
            skip_authorization=True,
        )

        # Act
        response = self._authorize(client_id=app.client_id, response_type="token")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        self.assertNotIn("access_token", response["Location"])
        self.assertEqual(["unauthorized_client"], _query(response)["error"])
        self.assertFalse(AccessToken.objects.filter(application=app).exists())

    def test_password_grant_refused(self):
        # Arrange: an application registered for the password grant, so only the setting can refuse it.
        # Credentials are generated per run (no literal a secret scanner would flag).
        user_password = secrets.token_urlsafe(16)
        self.user.set_password(user_password)
        self.user.save(update_fields=["password"])
        client_secret = secrets.token_urlsafe(16)
        app = Application.objects.create(
            user=self.user,
            name="Password client",
            client_id="mcp-test-password-client",
            client_secret=client_secret,
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_PASSWORD,
        )

        # Act
        response = self.client.post(
            "/o/token/",
            {"grant_type": "password", "username": self.user.email, "password": user_password},
            **_basic_auth(app.client_id, client_secret),
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("unauthorized_client", response.json()["error"])
        self.assertFalse(AccessToken.objects.filter(application=app).exists())

    def test_authorization_code_and_client_credentials_still_work(self):
        # Arrange
        self.client.force_login(self.user)
        verifier, challenge = _pkce_pair()
        app = Application.objects.create(
            user=self.user,
            name="Developer app",
            client_id="mcp-test-still-works-app",
            client_secret="still-works-secret",
            client_type=Application.CLIENT_CONFIDENTIAL,
            authorization_grant_type=Application.GRANT_CLIENT_CREDENTIALS,
        )

        # Act
        code = self._authorization_code(challenge)
        code_response = self._exchange_code(code, verifier)
        credentials_response = self.client.post(
            "/o/token/", {"grant_type": "client_credentials"}, **_basic_auth(app.client_id, "still-works-secret")
        )

        # Assert
        self.assertEqual(200, code_response.status_code, code_response.content)
        self.assertIn("access_token", code_response.json())
        self.assertEqual(200, credentials_response.status_code, credentials_response.content)
        self.assertIn("access_token", credentials_response.json())

    # --- PKCE and iss (S6) ---

    def test_pkce_plain_rejected(self):
        # Arrange
        self.client.force_login(self.user)
        verifier, _ = _pkce_pair()

        # Act
        response = self._authorize(code_challenge=verifier, code_challenge_method="plain")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        self.assertTrue(response["Location"].startswith(_REDIRECT_URI))
        query = _query(response)
        self.assertEqual(["invalid_request"], query["error"])
        self.assertNotIn("code", query)

    def test_pkce_missing_rejected(self):
        # Arrange
        self.client.force_login(self.user)

        # Act
        response = self._authorize()

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        query = _query(response)
        self.assertEqual(["invalid_request"], query["error"])
        self.assertNotIn("code", query)

    def test_localhost_redirect_on_any_port_accepted(self):
        # Arrange: Claude Code registers http://localhost/callback and listens on a random port (RFC 8252).
        Application.objects.filter(pk=self.public_app.pk).update(redirect_uris="http://localhost/callback")
        self.client.force_login(self.user)
        _, challenge = _pkce_pair()
        redirect_uri = "http://localhost:61904/callback"

        # Act
        accepted = self._authorize(redirect_uri=redirect_uri, code_challenge=challenge, code_challenge_method="S256")
        other_host = self._authorize(
            redirect_uri="http://localhost.evil.example:61904/callback",
            code_challenge=challenge,
            code_challenge_method="S256",
        )

        # Assert
        self.assertEqual(302, accepted.status_code, accepted.content)
        self.assertTrue(accepted["Location"].startswith(f"{redirect_uri}?"), accepted["Location"])
        self.assertIn("code", _query(accepted))
        self.assertEqual(400, other_host.status_code, other_host.content)

    def test_authorize_response_has_iss(self):
        # Arrange
        self.client.force_login(self.user)
        _, challenge = _pkce_pair()

        # Act
        response = self._authorize(code_challenge=challenge, code_challenge_method="S256")

        # Assert
        self.assertEqual(302, response.status_code, response.content)
        query = _query(response)
        self.assertIn("code", query)
        self.assertEqual([_issuer()], query["iss"])

    # --- client registration (S3) ---

    def test_dcr_disabled_and_cimd_allowlisted(self):
        # Arrange / Act
        dcr_enabled = oauth2_settings.DCR_ENABLED
        allowed_hosts = oauth2_settings.CIMD_ALLOWED_HOSTS

        # Assert
        self.assertFalse(dcr_enabled)
        self.assertTrue(oauth2_settings.CIMD_ENABLED)
        self.assertEqual(["claude.ai"], allowed_hosts)
        self.assertEqual(
            [_CLAUDE_AI_CIMD_URL, "https://claude.ai/oauth/claude-code-client-metadata"],
            settings.CIMD_ALLOWED_CLIENT_IDS,
        )
        self.assertIn(ClientIdAllowlistCIMDPermission, oauth2_settings.CIMD_REGISTRATION_PERMISSION_CLASSES)
        self.assertIn(MCP_SCOPE_READ, oauth2_settings.SCOPES)
        self.assertIn(MCP_SCOPE_WRITE, oauth2_settings.SCOPES)
        configured = settings.MCP_RESOURCE_URI if settings.MCP_RESOURCE_URI_CONFIGURED else None
        issuer = oauth_issuer_settings(configured)
        self.assertEqual(issuer["OIDC_ISS_ENDPOINT"], oauth2_settings.OIDC_ISS_ENDPOINT)
        self.assertEqual(
            issuer["OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS"],
            oauth2_settings.OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS,
        )
        self.assertEqual(settings.MCP_RESOURCE_URI, oauth2_settings.OAUTH2_PROTECTED_RESOURCE_IDENTIFIER)

    def _cimd_query(self, client_id: str, redirect_uri: str) -> str:
        # A client_id URL is always an MCP request: DOT validates it for Fanar's consent step.
        _, challenge = _pkce_pair()
        return urlencode(
            {
                "client_id": client_id,
                "response_type": "code",
                "redirect_uri": redirect_uri,
                "scope": MCP_SCOPE_READ,
                "state": "xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": settings.MCP_RESOURCE_URI,
            }
        )

    def test_cimd_host_not_allowlisted_rejected(self):
        # Arrange
        client_id = "https://evil.example/client.json"
        query = self._cimd_query(client_id, "https://evil.example/callback")

        # Act
        with (
            patch.object(SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__) as fetch,
            self.assertRaises(ItqanError) as raised,
        ):
            describe_authorization(self.user, query)

        # Assert: DOT treats the client as unknown, so the consent step shows only a message.
        self.assertEqual("invalid_client", raised.exception.error_name)
        fetch.assert_not_called()
        self.assertFalse(Application.objects.filter(client_id=client_id).exists())

    def test_claude_ai_cimd_document_accepted(self):
        # Arrange
        self.client.force_login(self.user)
        _, challenge = _pkce_pair()
        query = urlencode(
            {
                "client_id": _CLAUDE_AI_CIMD_URL,
                "response_type": "code",
                "redirect_uri": _CLAUDE_AI_REDIRECT_URI,
                "scope": MCP_SCOPE_READ,
                "state": "xyz",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
                "resource": settings.MCP_RESOURCE_URI,
            }
        )

        # Act: DOT's view hands the request to the consent page, which approves it.
        with patch.object(
            SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__, return_value=(_claude_ai_document(), 3600)
        ):
            authorize = self.client.get(f"/o/authorize/?{query}")
            redirect_to = decide_authorization(
                self.user,
                query,
                [self.publisher.id],
                False,
                [MCP_SCOPE_READ],
                allow=True,
                http_request=RequestFactory().get("/"),
            )

        # Assert
        self.assertEqual(302, authorize.status_code, authorize.content)
        self.assertEqual(f"{settings.MCP_CONSENT_URL}?{query}", authorize["Location"])
        app = Application.objects.get(client_id=_CLAUDE_AI_CIMD_URL)
        self.assertEqual(Application.GRANT_AUTHORIZATION_CODE, app.authorization_grant_type)
        self.assertEqual(Application.CLIENT_PUBLIC, app.client_type)
        self.assertEqual(_CLAUDE_AI_REDIRECT_URI, app.redirect_uris)
        self.assertTrue(redirect_to.startswith(_CLAUDE_AI_REDIRECT_URI))
        params = url_query(redirect_to)
        self.assertIn("code", params)
        self.assertEqual([_issuer()], params["iss"])

    def test_cimd_document_without_authorization_code_rejected(self):
        # Arrange: an allowlisted client_id, so DOT fetches the document and rejects it for its grant types.
        client_id = "https://claude.ai/oauth/implicit-client-metadata"
        document = _claude_ai_document(
            client_id=client_id, grant_types=["implicit", "urn:ietf:params:oauth:grant-type:jwt-bearer"]
        )
        query = self._cimd_query(client_id, _CLAUDE_AI_REDIRECT_URI)

        # Act
        with (
            self.settings(CIMD_ALLOWED_CLIENT_IDS=[client_id]),
            patch.object(
                SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__, return_value=(document, 3600)
            ) as fetch,
            self.assertRaises(ItqanError) as raised,
        ):
            describe_authorization(self.user, query)

        # Assert
        self.assertEqual("invalid_client", raised.exception.error_name)
        fetch.assert_called_once()
        self.assertFalse(Application.objects.filter(client_id=client_id).exists())


class ClientIdAllowlistCIMDPermissionTests(BaseTestCase):
    @override_settings(CIMD_ALLOWED_CLIENT_IDS=[_CLAUDE_AI_CIMD_URL])
    def test_has_permission_where_client_id_listed_exactly_should_allow(self):
        # Arrange
        permission = ClientIdAllowlistCIMDPermission()

        # Act
        allowed = permission.has_permission(None, _CLAUDE_AI_CIMD_URL)

        # Assert
        self.assertTrue(allowed)

    @override_settings(CIMD_ALLOWED_CLIENT_IDS=[_CLAUDE_AI_CIMD_URL])
    def test_has_permission_where_client_id_not_listed_should_refuse(self):
        # Arrange: same host, other paths, or the listed URL with a suffix.
        permission = ClientIdAllowlistCIMDPermission()
        client_ids = [
            "https://claude.ai/oauth/other-client-metadata",
            f"{_CLAUDE_AI_CIMD_URL}/",
            f"{_CLAUDE_AI_CIMD_URL}?x=1",
            "https://claude.ai/public/artifacts/client.json",
        ]

        # Act
        results = [permission.has_permission(None, client_id) for client_id in client_ids]

        # Assert
        self.assertEqual([False] * len(client_ids), results)


class IssuedGrantsMetadataFetcherTests(BaseTestCase):
    def test_fetch_where_authorization_code_listed_should_keep_only_issued_grants(self):
        # Arrange
        document = _claude_ai_document()

        # Act
        with patch.object(SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__, return_value=(document, 600)):
            metadata, max_age = IssuedGrantsMetadataFetcher().fetch(_CLAUDE_AI_CIMD_URL)

        # Assert
        self.assertEqual(["authorization_code", "refresh_token"], metadata["grant_types"])
        self.assertEqual(600, max_age)
        self.assertEqual(_CLAUDE_AI_REDIRECT_URI, metadata["redirect_uris"][0])
        # The fetched document itself is not mutated.
        self.assertIn("urn:ietf:params:oauth:grant-type:jwt-bearer", document["grant_types"])

    def test_fetch_where_authorization_code_missing_should_return_document_unchanged(self):
        # Arrange
        document = _claude_ai_document(grant_types=["implicit", "urn:ietf:params:oauth:grant-type:jwt-bearer"])

        # Act
        with patch.object(SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__, return_value=(document, 600)):
            metadata, _ = IssuedGrantsMetadataFetcher().fetch(_CLAUDE_AI_CIMD_URL)

        # Assert
        self.assertEqual(["implicit", "urn:ietf:params:oauth:grant-type:jwt-bearer"], metadata["grant_types"])

    def test_fetch_where_grant_types_absent_should_return_document_unchanged(self):
        # Arrange
        document = _claude_ai_document()
        del document["grant_types"]

        # Act
        with patch.object(SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__, return_value=(document, 600)):
            metadata, _ = IssuedGrantsMetadataFetcher().fetch(_CLAUDE_AI_CIMD_URL)

        # Assert
        self.assertNotIn("grant_types", metadata)


class IsMcpResourceTests(BaseTestCase):
    def test_is_mcp_resource_where_list_contains_mcp_uri_should_return_true(self):
        # Arrange
        resource = ["https://other.example/api", settings.MCP_RESOURCE_URI]

        # Act
        result = is_mcp_resource(resource)

        # Assert
        self.assertTrue(result)

    def test_is_mcp_resource_where_string_with_trailing_slash_should_return_true(self):
        # Arrange
        resource = settings.MCP_RESOURCE_URI + "/"

        # Act
        result = is_mcp_resource(resource)

        # Assert
        self.assertTrue(result)

    def test_is_mcp_resource_where_empty_or_other_should_return_false(self):
        # Arrange
        cases = [None, "", [], ["https://other.example/mcp"], [settings.MCP_RESOURCE_URI + "-other"]]

        # Act
        results = [is_mcp_resource(case) for case in cases]

        # Assert
        self.assertEqual([False] * len(cases), results)

    @override_settings(MCP_RESOURCE_URI="https://api.cms.itqan.dev/mcp")
    def test_is_mcp_resource_where_dot_accepts_token_for_mcp_should_return_true(self):
        # Arrange: every form DOT's allows_audience() accepts for the MCP URI (URL prefix, normalized).
        cases = [
            "https://api.cms.itqan.dev",  # host root
            "https://api.cms.itqan.dev/",
            "https://api.cms.itqan.dev:443/mcp",  # explicit default port
            "https://API.cms.itqan.dev/mcp",  # uppercase host
            "HTTPS://api.cms.itqan.dev/mcp",  # uppercase scheme
            "https://api.cms.itqan.dev/x/../mcp",  # dot segments
        ]

        # Act
        results = {case: is_mcp_resource([case]) for case in cases}

        # Assert
        self.assertEqual(dict.fromkeys(cases, True), results)
        for case in cases:
            token = AccessToken(resource=[case])
            self.assertTrue(token.allows_audience(settings.MCP_RESOURCE_URI), case)

    @override_settings(MCP_RESOURCE_URI="https://api.cms.itqan.dev/mcp")
    def test_is_mcp_resource_where_dot_rejects_token_for_mcp_should_return_false(self):
        # Arrange
        cases = [
            None,
            "",
            [],
            ["https://api.cms.itqan.dev/mcp-other"],
            ["https://api.cms.itqan.dev/mcp/tools"],
            ["https://api.cms.itqan.dev/other"],
            ["http://api.cms.itqan.dev/mcp"],  # other scheme
            ["https://api.cms.itqan.dev:8443/mcp"],  # other port
            ["https://other.example/mcp"],
            ["https://evil.example/mcp"],
        ]

        # Act
        results = [is_mcp_resource(case) for case in cases]

        # Assert
        self.assertEqual([False] * len(cases), results)
