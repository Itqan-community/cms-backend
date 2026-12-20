"""Consent flow for MCP clients through the Fanar web app (spec §1 steps 4-5, S2, S3, S4, S8)."""

import datetime
import secrets
from unittest.mock import patch
from urllib.parse import urlencode, urlsplit

from django.conf import settings
from django.core.cache import cache
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from oauth2_provider.cimd import SafeMetadataFetcher
from oauth2_provider.models import AccessToken, Application, Grant, RefreshToken

from apps.core.tests.base import BaseTestCase
from apps.mcp.constants import MCP_ACCESS_TOKEN_SECONDS, MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.models import McpConnection, McpConnectionPublisher, McpTokenLink
from apps.mcp.services import consent
from apps.mcp.tests.oauth_helpers import (
    CLAUDE_AI_CIMD_URL,
    CLAUDE_AI_REDIRECT_URI,
    CLAUDE_CODE_CIMD_URL,
    CLAUDE_CODE_REDIRECT_URI,
    claude_ai_document,
    claude_code_document,
    issuer_mode,
    make_connection,
    pkce_pair,
    url_query,
)
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User

LIST_CONNECTIONS_BASE_QUERIES = 4
_AUTHORIZE_URL = "/portal/mcp/authorize/"
_CONNECTIONS_URL = "/portal/mcp/connections/"
_PREREGISTERED_REDIRECT_URI = "https://client.example/callback"
# A deployment's configured MCP_RESOURCE_URI (pins the issuer to its API host).
_CONFIGURED_RESOURCE_URI = "https://api.fanar.example/mcp"


def _fetch_documents(client_id: str) -> tuple[dict, int]:
    documents = {CLAUDE_AI_CIMD_URL: claude_ai_document(), CLAUDE_CODE_CIMD_URL: claude_code_document()}
    return documents[client_id], 3600


@override_settings(MCP_ENABLED=True)
class _ConsentTestCase(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        # DOT keeps a CIMD failure backoff in the cache; never let one test's failure leak into the next.
        cache.clear()
        self.user = User.objects.create_user(email="mcp-consent@example.com", password="pass123", name="Consent")
        self.publisher = Publisher.objects.create(name="Consent Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        PublisherMember.objects.create(
            user=self.user,
            publisher=self.publisher,
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.verifier, self.challenge = pkce_pair()
        fetch = patch.object(SafeMetadataFetcher, SafeMetadataFetcher.fetch.__name__, side_effect=_fetch_documents)
        self.fetch = fetch.start()
        self.addCleanup(fetch.stop)

    # --- helpers ---

    def _params(self, **overrides: str | None) -> dict[str, str]:
        params = {
            "response_type": "code",
            "client_id": CLAUDE_AI_CIMD_URL,
            "redirect_uri": CLAUDE_AI_REDIRECT_URI,
            "scope": MCP_SCOPE_READ,
            "state": "state-123",
            "code_challenge": self.challenge,
            "code_challenge_method": "S256",
            "resource": settings.MCP_RESOURCE_URI,
            **overrides,
        }
        return {key: value for key, value in params.items() if value is not None}

    def _query(self, **overrides: str | None) -> str:
        return urlencode(self._params(**overrides))

    def _summary(self, query: str):
        return self.client.get(f"{_AUTHORIZE_URL}?{query}")

    def _decide(self, query: str, publisher_id: int, scopes: list[str], allow: bool = True):
        return self._decide_for(query, [publisher_id], scopes, allow)

    def _decide_for(
        self, query: str, publisher_ids: list[int], scopes: list[str], allow: bool = True, all_publishers: bool = False
    ):
        body = {
            "query": query,
            "publisher_ids": publisher_ids,
            "all_publishers": all_publishers,
            "scopes": scopes,
            "allow": allow,
        }
        return self.client.post(_AUTHORIZE_URL, data=body, format="json")

    def _exchange(self, code: str, client_id: str, redirect_uri: str):
        return self.client.post(
            "/o/token/",
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": redirect_uri,
                "client_id": client_id,
                "code_verifier": self.verifier,
                "resource": settings.MCP_RESOURCE_URI,
            },
        )

    def _issuer(self) -> str:
        return self.client.get("/.well-known/oauth-authorization-server/o").json()["issuer"]


def _staff_user(email: str = "consent-staff@example.com") -> User:
    return User.objects.create_user(email=email, name="Itqan staff", is_staff=True)


def _registered_app(owner: User | None, name: str, client_id: str) -> Application:
    """A public authorization-code app registered by hand (not through a metadata document)."""
    return Application.objects.create(
        user=owner,
        name=name,
        client_id=client_id,
        client_type=Application.CLIENT_PUBLIC,
        authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
        redirect_uris=_PREREGISTERED_REDIRECT_URI,
    )


class McpAwareAuthorizationViewTests(_ConsentTestCase):
    def test_non_mcp_authorize_falls_through_to_dot(self):
        # Arrange
        Application.objects.create(
            name="Developer app",
            client_id="consent-dev-client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=_PREREGISTERED_REDIRECT_URI,
        )
        params = self._params(
            client_id="consent-dev-client", redirect_uri=_PREREGISTERED_REDIRECT_URI, scope="read", resource=None
        )

        # Act
        anonymous = self.client.get("/o/authorize/", params)
        self.client.force_login(self.user)
        signed_in = self.client.get("/o/authorize/", params)

        # Assert: DOT's own login redirect and approval page, exactly as before.
        self.assertEqual(302, anonymous.status_code)
        self.assertNotIn(settings.MCP_CONSENT_URL, anonymous["Location"])
        self.assertIn("/accounts/login/", anonymous["Location"])
        self.assertEqual(200, signed_in.status_code, signed_in.content)
        self.assertTemplateUsed(signed_in, "oauth2_provider/authorize.html")

    def test_mcp_authorize_redirects_to_consent_url_with_query(self):
        # Arrange: Claude Code's request, sent before the user has signed in anywhere.
        query = self._query(
            client_id=CLAUDE_CODE_CIMD_URL,
            redirect_uri=CLAUDE_CODE_REDIRECT_URI,
            scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}",
        )

        # Act
        response = self.client.get(f"/o/authorize/?{query}")

        # Assert
        self.assertEqual(302, response.status_code)
        self.assertEqual(f"{settings.MCP_CONSENT_URL}?{query}", response["Location"])
        self.fetch.assert_not_called()  # nothing is fetched or created before consent
        self.assertFalse(Application.objects.filter(client_id=CLAUDE_CODE_CIMD_URL).exists())

    def test_authorize_where_mcp_scope_or_resource_should_redirect_to_consent(self):
        # Arrange: either an mcp: scope or the MCP resource makes it an MCP request.
        host_root = settings.MCP_RESOURCE_URI.rsplit("/mcp", 1)[0]
        queries = [
            self._query(resource=None),  # mcp scope, no resource
            self._query(scope="read"),  # MCP resource, non-MCP scope
            self._query(scope="read", resource=host_root),  # DOT would accept this token on /mcp
            self._query(scope=None),  # MCP resource, default scope
        ]
        self.client.force_login(self.user)

        # Act
        responses = [self.client.get(f"/o/authorize/?{query}") for query in queries]

        # Assert
        for query, response in zip(queries, responses, strict=True):
            self.assertEqual(302, response.status_code, query)
            self.assertEqual(f"{settings.MCP_CONSENT_URL}?{query}", response["Location"])

    def test_authorize_where_client_id_is_url_should_redirect_to_consent(self):
        # Arrange: a CIMD client asking for developer scopes, with no resource. DOT's own page would show the
        # client's self-chosen name and could mint a 24 h developer token.
        queries = [
            self._query(scope="read write", resource=None),
            self._query(scope=None, resource=None),
            self._query(client_id="HTTPS://claude.ai/oauth/mcp-oauth-client-metadata", scope="read", resource=None),
        ]
        self.client.force_login(self.user)

        # Act
        responses = [self.client.get(f"/o/authorize/?{query}") for query in queries]

        # Assert
        for query, response in zip(queries, responses, strict=True):
            self.assertEqual(302, response.status_code, query)
            self.assertEqual(f"{settings.MCP_CONSENT_URL}?{query}", response["Location"])
        self.fetch.assert_not_called()
        self.assertFalse(Grant.objects.exists())

    def test_describe_authorization_where_client_id_is_url_and_scope_not_mcp_should_return_invalid_scope(self):
        # Arrange: the consent step refuses what the redirect sent it.
        self.authenticate_user(self.user)

        # Act
        response = self._summary(self._query(scope="read write"))

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_scope", response.json()["error_name"])

    def test_authorize_where_mcp_post_should_redirect_without_granting(self):
        # Arrange: a hand-made approval POST to DOT's page, with skip_authorization on.
        Application.objects.create(
            name="Pre-registered MCP client",
            client_id="consent-prereg-client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=_PREREGISTERED_REDIRECT_URI,
            skip_authorization=True,
        )
        self.client.force_login(self.user)
        base = self._params(client_id="consent-prereg-client", redirect_uri=_PREREGISTERED_REDIRECT_URI)
        posts = [
            {**base, "allow": True},
            {**base, "scope": "read", "allow": True},  # MCP resource with a non-MCP scope
            {**base, "resource": "", "allow": True},  # MCP scope without a resource
        ]

        # Act
        responses = [self.client.post("/o/authorize/", data) for data in posts]
        skipped = self.client.get("/o/authorize/", base)

        # Assert
        for response in [*responses, skipped]:
            self.assertEqual(302, response.status_code, response.content)
            self.assertTrue(response["Location"].startswith(f"{settings.MCP_CONSENT_URL}?"), response["Location"])
            self.assertNotIn("csrfmiddlewaretoken", response["Location"])
            self.assertNotIn("allow=", response["Location"])
        self.assertFalse(Grant.objects.exists())
        self.assertFalse(AccessToken.objects.exists())


class AuthorizationSummaryTests(_ConsentTestCase):
    def test_summary_shows_cimd_host_not_only_name(self):
        # Arrange: the client names itself "Fanar official"; the verified host is what counts (S4).
        self.fetch.side_effect = None
        self.fetch.return_value = (claude_ai_document(client_name="Fanar official"), 3600)
        self.authenticate_user(self.user)

        # Act
        response = self._summary(self._query())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("claude.ai", body["client_host"])
        self.assertEqual("Fanar official", body["client_name"])
        self.assertFalse(body["preregistered"])
        self.assertEqual([MCP_SCOPE_READ], body["scopes"])
        self.assertEqual([{"id": self.publisher.id, "name": "Consent Publisher"}], body["publishers"])
        self.assertEqual("claude.ai", body["redirect_host"])
        self.fetch.assert_called_once_with(CLAUDE_AI_CIMD_URL)
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_describe_authorization_where_client_preregistered_should_show_registered_name(self):
        # Arrange
        _registered_app(owner=_staff_user(), name="Acme Assistant", client_id="consent-prereg-client")
        self.authenticate_user(self.user)

        # Act
        response = self._summary(
            self._query(client_id="consent-prereg-client", redirect_uri=_PREREGISTERED_REDIRECT_URI)
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertIsNone(body["client_host"])
        self.assertEqual("Acme Assistant", body["client_name"])
        self.assertTrue(body["preregistered"])
        self.assertEqual("client.example", body["redirect_host"])

    def test_authorize_where_app_not_registered_by_active_staff_should_return_invalid_client(self):
        # Arrange: apps anyone can register (DOT's /o/applications/, the developer API) or that no active staff
        # member owns. They never pass as pre-registered MCP clients, whatever name they give themselves.
        inactive_staff = _staff_user("consent-inactive-staff@example.com")
        inactive_staff.is_active = False
        inactive_staff.save(update_fields=["is_active"])
        owners = {
            "self-registered": self.user,
            "ownerless": None,
            "inactive-staff": inactive_staff,
        }
        for label, owner in owners.items():
            _registered_app(owner=owner, name="Claude", client_id=f"consent-{label}-client")
        self.authenticate_user(self.user)

        for label in owners:
            with self.subTest(label):
                query = self._query(
                    client_id=f"consent-{label}-client",
                    redirect_uri=_PREREGISTERED_REDIRECT_URI,
                    scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}",
                )

                # Act
                summary = self._summary(query)
                decision = self._decide(query, self.publisher.id, [MCP_SCOPE_READ, MCP_SCOPE_WRITE])

                # Assert
                for response in (summary, decision):
                    self.assertEqual(400, response.status_code, response.content)
                    body = response.json()
                    self.assertEqual("invalid_client", body["error_name"])
                    self.assertNotIn("redirect_to", body.get("extra") or {})
        self.assertFalse(Grant.objects.exists())
        self.assertFalse(McpConnection.objects.exists())

    def test_authorize_where_stored_cimd_client_no_longer_allowlisted_should_return_invalid_client(self):
        # Arrange: Claude registered earlier; an operator then drops its client_id from the allowlist. DOT serves
        # the stored client without consulting the allowlist while its metadata is fresh.
        self.fetch.side_effect = None
        self.fetch.return_value = (claude_ai_document(), 3600)
        self.authenticate_user(self.user)
        self.assertEqual(200, self._summary(self._query()).status_code)

        with override_settings(CIMD_ALLOWED_CLIENT_IDS=[]):
            # Act
            summary = self._summary(self._query())
            decision = self._decide(self._query(), self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        for response in (summary, decision):
            self.assertEqual(400, response.status_code, response.content)
            self.assertEqual("invalid_client", response.json()["error_name"])
        self.assertFalse(Grant.objects.exists())
        self.assertFalse(McpConnection.objects.exists())

    def test_decide_authorization_where_client_registered_by_staff_should_connect(self):
        # Arrange
        app = _registered_app(owner=_staff_user(), name="Acme Assistant", client_id="consent-prereg-client")
        self.authenticate_user(self.user)
        query = self._query(client_id=app.client_id, redirect_uri=_PREREGISTERED_REDIRECT_URI)

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertTrue(response.json()["redirect_to"].startswith(f"{_PREREGISTERED_REDIRECT_URI}?"))
        self.assertEqual(app, McpConnection.objects.get(user=self.user).application)

    def test_describe_authorization_where_write_requested_should_return_requested_scopes(self):
        # Arrange
        self.authenticate_user(self.user)
        query = self._query(
            client_id=CLAUDE_CODE_CIMD_URL,
            redirect_uri=CLAUDE_CODE_REDIRECT_URI,
            scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}",
        )

        # Act
        response = self._summary(query)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual([MCP_SCOPE_READ, MCP_SCOPE_WRITE], body["scopes"])
        self.assertEqual("claude.ai", body["client_host"])
        self.assertEqual("localhost", body["redirect_host"])

    def test_describe_authorization_where_no_scope_should_default_to_mcp_read(self):
        # Arrange: DOT's DEFAULT_SCOPES is "read", which must never land on an MCP token.
        self.authenticate_user(self.user)

        # Act
        response = self._summary(self._query(scope=None))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([MCP_SCOPE_READ], response.json()["scopes"])

    def test_describe_authorization_where_staff_should_list_every_publisher(self):
        # Arrange
        staff = User.objects.create_user(email="mcp-staff@example.com", password="pass123", name="Staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        self.authenticate_user(staff)

        # Act
        response = self._summary(self._query())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        ids = [publisher["id"] for publisher in response.json()["publishers"]]
        self.assertEqual(sorted([self.publisher.id, self.other_publisher.id]), sorted(ids))

    def test_describe_authorization_where_resource_missing_or_other_should_return_invalid_target(self):
        # Arrange
        self.authenticate_user(self.user)
        host_root = settings.MCP_RESOURCE_URI.rsplit("/mcp", 1)[0]
        queries = [
            self._query(resource=None),
            self._query(resource=f"{settings.MCP_RESOURCE_URI}/"),
            self._query(resource=host_root),
            self._query(resource="https://other.example/mcp"),
            f"{self._query()}&{urlencode({'resource': 'https://other.example/api'})}",  # two resources
        ]

        # Act
        responses = [self._summary(query) for query in queries]

        # Assert
        for query, response in zip(queries, responses, strict=True):
            self.assertEqual(400, response.status_code, query)
            body = response.json()
            self.assertEqual("invalid_target", body["error_name"], query)
            redirect_to = body["extra"]["redirect_to"]
            self.assertTrue(redirect_to.startswith(CLAUDE_AI_REDIRECT_URI), redirect_to)
            self.assertEqual(["invalid_target"], url_query(redirect_to)["error"])
            self.assertEqual(["state-123"], url_query(redirect_to)["state"])
            self.assertEqual([self._issuer()], url_query(redirect_to)["iss"])

    def test_describe_authorization_where_non_mcp_scope_should_return_invalid_scope(self):
        # Arrange
        self.authenticate_user(self.user)
        queries = [
            self._query(scope="read"),
            self._query(scope=f"read {MCP_SCOPE_READ}"),
            self._query(scope=f"openid {MCP_SCOPE_READ}"),
            self._query(scope="mcp:admin"),  # unknown scope, rejected by DOT
        ]

        # Act
        responses = [self._summary(query) for query in queries]

        # Assert
        for query, response in zip(queries, responses, strict=True):
            self.assertEqual(400, response.status_code, query)
            body = response.json()
            self.assertEqual("invalid_scope", body["error_name"], query)
            self.assertEqual(["invalid_scope"], url_query(body["extra"]["redirect_to"])["error"])

    def test_describe_authorization_where_response_type_not_code_should_be_rejected(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._summary(self._query(response_type="token"))

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertIn(response.json()["error_name"], {"unsupported_response_type", "unauthorized_client"})

    def test_describe_authorization_where_pkce_missing_should_return_invalid_request(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._summary(self._query(code_challenge=None, code_challenge_method=None))

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        body = response.json()
        self.assertEqual("invalid_request", body["error_name"])
        self.assertEqual(["invalid_request"], url_query(body["extra"]["redirect_to"])["error"])

    def test_describe_authorization_where_redirect_uri_not_registered_should_not_offer_redirect(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._summary(self._query(redirect_uri="https://evil.example/callback"))

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        body = response.json()
        self.assertEqual("invalid_client", body["error_name"])
        self.assertIsNone(body["extra"])

    def test_describe_authorization_where_client_host_not_allowlisted_should_return_invalid_client(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._summary(
            self._query(client_id="https://evil.example/client.json", redirect_uri="https://evil.example/cb")
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_client", response.json()["error_name"])
        self.fetch.assert_not_called()

    def test_describe_authorization_where_client_id_not_allowlisted_on_allowed_host_should_return_invalid_client(self):
        # Arrange: any document served on claude.ai would otherwise register as a client shown as "claude.ai".
        self.authenticate_user(self.user)
        client_id = "https://claude.ai/public/artifacts/client.json"

        # Act
        response = self._summary(self._query(client_id=client_id))

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_client", response.json()["error_name"])
        self.fetch.assert_not_called()
        self.assertFalse(Application.objects.filter(client_id=client_id).exists())

    def test_cimd_fetch_timeout_returns_error_no_connection(self):
        # Arrange: the fetcher gives up (DOT bounds it at CIMD_FETCH_TIMEOUT_SECONDS = 5).
        self.fetch.side_effect = TimeoutError("timed out")
        self.authenticate_user(self.user)
        query = self._query()

        # Act
        summary = self._summary(query)
        decision = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(400, summary.status_code, summary.content)
        self.assertEqual("invalid_client", summary.json()["error_name"])
        self.assertEqual(400, decision.status_code, decision.content)
        self.assertEqual("invalid_client", decision.json()["error_name"])
        self.assertFalse(Application.objects.filter(client_id=CLAUDE_AI_CIMD_URL).exists())
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_describe_authorization_where_signed_out_should_return_401(self):
        # Arrange / Act
        response = self._summary(self._query())

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.fetch.assert_not_called()

    def test_describe_authorization_where_client_known_should_cost_fixed_queries(self):
        # Arrange: the first call registers the CIMD client; later calls only read it.
        self.authenticate_user(self.user)
        for index in range(5):
            extra = Publisher.objects.create(name=f"Extra {index}")
            PublisherMember.objects.create(
                user=self.user, publisher=extra, group=member_group(), status=PublisherMember.StatusChoice.ACTIVE
            )
        self.assertEqual(200, self._summary(self._query()).status_code)

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self._summary(self._query())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(6, len(response.json()["publishers"]))
        # 3 for the session sign-in, then the client, the user's memberships and the publishers: the same
        # with 1 publisher or 100.
        self.assertEqual(6, len(queries), "\n".join(q["sql"] for q in queries.captured_queries))


class AuthorizationDecisionTests(_ConsentTestCase):
    def test_decide_creates_connection_and_code_with_resource_and_iss(self):
        # Arrange
        self.authenticate_user(self.user)
        query = self._query()

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        redirect_to = response.json()["redirect_to"]
        self.assertTrue(redirect_to.startswith(f"{CLAUDE_AI_REDIRECT_URI}?"), redirect_to)
        params = url_query(redirect_to)
        self.assertEqual(["state-123"], params["state"])
        self.assertEqual([self._issuer()], params["iss"])
        grant = Grant.objects.get(code=params["code"][0])
        self.assertEqual([settings.MCP_RESOURCE_URI], grant.resource)
        self.assertEqual(MCP_SCOPE_READ, grant.scope)
        self.assertEqual(self.user, grant.user)
        connection_row = McpConnection.objects.get(user=self.user)
        self.assertEqual([self.publisher], list(connection_row.publishers.all()))
        self.assertEqual(grant.application, connection_row.application)
        self.assertEqual(MCP_SCOPE_READ, connection_row.scope)
        self.assertEqual(grant, connection_row.grant)
        self.assertIsNone(connection_row.revoked_at)

        # Act: the client exchanges the code.
        self.client.credentials()
        token_response = self._exchange(params["code"][0], CLAUDE_AI_CIMD_URL, CLAUDE_AI_REDIRECT_URI)

        # Assert
        self.assertEqual(200, token_response.status_code, token_response.content)
        self.assertEqual(MCP_SCOPE_READ, token_response.json()["scope"])
        self.assertEqual(MCP_ACCESS_TOKEN_SECONDS, token_response.json()["expires_in"])
        token = AccessToken.objects.get(application=grant.application)
        self.assertEqual([settings.MCP_RESOURCE_URI], token.resource)
        self.assertEqual(self.user, token.user)
        self.assertEqual(connection_row.pk, McpTokenLink.objects.get(access_token=token).connection_id)

    def test_decide_authorization_where_no_scope_requested_should_issue_mcp_read_only(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._decide(self._query(scope=None), self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        grant = Grant.objects.get()
        self.assertEqual(MCP_SCOPE_READ, grant.scope)
        self.assertEqual([settings.MCP_RESOURCE_URI], grant.resource)

    def test_decide_read_only_when_write_requested(self):
        # Arrange: Claude Code always asks for everything in scopes_supported.
        self.authenticate_user(self.user)
        query = self._query(
            client_id=CLAUDE_CODE_CIMD_URL,
            redirect_uri=CLAUDE_CODE_REDIRECT_URI,
            scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}",
        )

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])
        self.client.credentials()
        code = url_query(response.json()["redirect_to"])["code"][0]
        token_response = self._exchange(code, CLAUDE_CODE_CIMD_URL, CLAUDE_CODE_REDIRECT_URI)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertTrue(response.json()["redirect_to"].startswith(f"{CLAUDE_CODE_REDIRECT_URI}?"))
        self.assertEqual(200, token_response.status_code, token_response.content)
        self.assertEqual(MCP_SCOPE_READ, token_response.json()["scope"])
        self.assertEqual(MCP_SCOPE_READ, AccessToken.objects.get().scope)
        self.assertEqual(MCP_SCOPE_READ, McpConnection.objects.get().scope)

    def test_decide_authorization_where_write_granted_should_issue_both_scopes(self):
        # Arrange
        self.authenticate_user(self.user)
        query = self._query(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}")

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_WRITE, MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}", Grant.objects.get().scope)
        self.assertEqual(f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}", McpConnection.objects.get().scope)

    def test_decide_authorization_where_step_up_requests_write_only_should_grant_read_and_write(self):
        # Arrange: a client stepping up after 403 insufficient_scope may ask for mcp:write alone.
        self.authenticate_user(self.user)
        query = self._query(scope=MCP_SCOPE_WRITE)

        # Act
        summary = self._summary(query)
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ, MCP_SCOPE_WRITE])

        # Assert: read is always part of a connection, so the request counts as read and write.
        self.assertEqual(200, summary.status_code, summary.content)
        self.assertEqual([MCP_SCOPE_READ, MCP_SCOPE_WRITE], summary.json()["scopes"])
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}", Grant.objects.get().scope)
        self.assertEqual(f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}", McpConnection.objects.get().scope)

    def test_decide_authorization_where_step_up_requests_write_only_should_allow_read_only(self):
        # Arrange: the user may still leave write off on the consent page.
        self.authenticate_user(self.user)
        query = self._query(scope=MCP_SCOPE_WRITE)

        # Act
        response = self._decide(query, self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(MCP_SCOPE_READ, McpConnection.objects.get().scope)

    def test_decide_rejects_foreign_publisher(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._decide(self._query(), self.other_publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_decide_authorization_where_membership_pending_should_return_403(self):
        # Arrange
        PublisherMember.objects.filter(user=self.user).update(status=PublisherMember.StatusChoice.PENDING)
        self.authenticate_user(self.user)

        # Act
        response = self._decide(self._query(), self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.assertFalse(Grant.objects.exists())

    def test_decide_authorization_where_staff_picks_any_publisher_should_connect(self):
        # Arrange
        staff = User.objects.create_user(email="mcp-staff@example.com", password="pass123", name="Staff")
        staff.is_staff = True
        staff.save(update_fields=["is_staff"])
        self.authenticate_user(staff)

        # Act
        response = self._decide(self._query(), self.other_publisher.id, [MCP_SCOPE_READ])
        missing = self._decide(self._query(), 999_999, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([self.other_publisher], list(McpConnection.objects.get(user=staff).publishers.all()))
        self.assertEqual(404, missing.status_code, missing.content)
        self.assertEqual("publisher_not_found", missing.json()["error_name"])

    def test_decide_rejects_scope_escalation(self):
        # Arrange: only read was requested.
        self.authenticate_user(self.user)
        query = self._query()

        # Act
        write = self._decide(query, self.publisher.id, [MCP_SCOPE_READ, MCP_SCOPE_WRITE])
        other = self._decide(query, self.publisher.id, [MCP_SCOPE_READ, "read"])

        # Assert
        for response in (write, other):
            self.assertEqual(400, response.status_code, response.content)
            self.assertEqual("scope_not_requested", response.json()["error_name"])
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_decide_authorization_where_read_not_granted_should_return_400(self):
        # Arrange: /mcp/ needs mcp:read, so a write-only or empty grant would be a dead connection.
        self.authenticate_user(self.user)
        query = self._query(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}")

        # Act
        responses = [self._decide(query, self.publisher.id, scopes) for scopes in ([MCP_SCOPE_WRITE], [])]

        # Assert
        for response in responses:
            self.assertEqual(400, response.status_code, response.content)
            self.assertEqual("read_scope_required", response.json()["error_name"])
        self.assertFalse(Grant.objects.exists())

    def test_decide_authorization_where_request_invalid_should_not_create_anything(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._decide(self._query(resource=None), self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_target", response.json()["error_name"])
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_deny_returns_access_denied_redirect(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        response = self._decide(self._query(), self.publisher.id, [MCP_SCOPE_READ], allow=False)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        redirect_to = response.json()["redirect_to"]
        self.assertTrue(redirect_to.startswith(f"{CLAUDE_AI_REDIRECT_URI}?"), redirect_to)
        params = url_query(redirect_to)
        self.assertEqual(["access_denied"], params["error"])
        self.assertEqual(["state-123"], params["state"])
        self.assertEqual([self._issuer()], params["iss"])
        self.assertNotIn("code", params)
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_decide_authorization_where_connection_exists_should_keep_it_and_add_another(self):
        # Arrange: an earlier connection (another device on the same client) with live tokens and an unused code.
        self.authenticate_user(self.user)
        first = self._decide(self._query(), self.publisher.id, [MCP_SCOPE_READ])
        self.assertEqual(200, first.status_code, first.content)
        first_code = url_query(first.json()["redirect_to"])["code"][0]
        old = McpConnection.objects.get(user=self.user)
        access = AccessToken.objects.create(
            user=self.user,
            application=old.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=MCP_SCOPE_READ,
            resource=[settings.MCP_RESOURCE_URI],
        )
        McpTokenLink.objects.create(access_token=access, connection=old)
        RefreshToken.objects.create(
            user=self.user, application=old.application, token=secrets.token_urlsafe(32), access_token=access
        )
        second_publisher = Publisher.objects.create(name="Second Publisher")
        PublisherMember.objects.create(
            user=self.user, publisher=second_publisher, group=member_group(), status=PublisherMember.StatusChoice.ACTIVE
        )

        # Act
        response = self._decide(
            self._query(scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"),
            second_publisher.id,
            [
                MCP_SCOPE_READ,
                MCP_SCOPE_WRITE,
            ],
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        old.refresh_from_db()
        self.assertIsNone(old.revoked_at)
        self.assertEqual([self.publisher], list(old.publishers.all()))
        self.assertTrue(AccessToken.objects.filter(pk=access.pk).exists())
        self.assertTrue(RefreshToken.objects.filter(user=self.user, revoked__isnull=True).exists())
        code = url_query(response.json()["redirect_to"])["code"][0]
        new = McpConnection.objects.get(grant__code=code)
        self.assertNotEqual(old, new)
        self.assertIsNone(new.revoked_at)
        self.assertEqual([second_publisher], list(new.publishers.all()))
        self.assertEqual(f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}", new.scope)
        # Each code stays bound to its own connection: the earlier one can still be exchanged, for the earlier one.
        self.assertEqual(old, McpConnection.objects.get(grant__code=first_code))

    def test_decide_authorization_where_client_known_should_cost_fixed_queries(self):
        # Arrange
        self.authenticate_user(self.user)
        self.assertEqual(200, self._summary(self._query()).status_code)

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self._decide(self._query(), self.publisher.id, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        # 3 for the session sign-in, the client, the user's member ids, the reachable publishers, then in one savepoint:
        # lock the user, count their active connections, insert the code, the connection bound to it and its
        # publisher row.
        self.assertEqual(13, len(queries), "\n".join(q["sql"] for q in queries.captured_queries))


class McpMultiPublisherConsentTests(_ConsentTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.third_publisher = Publisher.objects.create(name="Third Publisher")
        PublisherMember.objects.create(
            user=self.user,
            publisher=self.other_publisher,
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(self.user)

    def _assert_nothing_written(self) -> None:
        self.assertFalse(McpConnection.objects.exists())
        self.assertFalse(Grant.objects.exists())

    def test_decide_where_two_publisher_ids_should_create_connection_with_both(self):
        # Arrange
        ids = [self.other_publisher.id, self.publisher.id]

        # Act
        response = self._decide_for(self._query(), ids, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        connection_row = McpConnection.objects.get()
        self.assertFalse(connection_row.all_publishers)
        self.assertEqual(
            {self.publisher.id, self.other_publisher.id}, set(connection_row.publishers.values_list("id", flat=True))
        )

    def test_decide_where_all_publishers_should_store_flag_and_no_rows(self):
        # Arrange / Act
        response = self._decide_for(self._query(), [], [MCP_SCOPE_READ], all_publishers=True)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        connection_row = McpConnection.objects.get()
        self.assertTrue(connection_row.all_publishers)
        self.assertEqual(0, connection_row.publishers.count())

    def test_decide_where_all_publishers_and_ids_should_ignore_ids(self):
        # Arrange: all wins, even over an id the user cannot reach.
        ids = [self.publisher.id, self.third_publisher.id]

        # Act
        response = self._decide_for(self._query(), ids, [MCP_SCOPE_READ], all_publishers=True)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        connection_row = McpConnection.objects.get()
        self.assertTrue(connection_row.all_publishers)
        self.assertEqual(0, connection_row.publishers.count())

    def test_decide_where_one_id_not_accessible_should_be_permission_denied_and_create_nothing(self):
        # Arrange
        ids = [self.publisher.id, self.third_publisher.id]

        # Act
        response = self._decide_for(self._query(), ids, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self._assert_nothing_written()

    def test_decide_where_unknown_id_should_be_publisher_not_found(self):
        # Arrange
        self.authenticate_user(_staff_user())

        # Act
        response = self._decide_for(self._query(), [self.publisher.id, 999_999], [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("publisher_not_found", response.json()["error_name"])
        self._assert_nothing_written()

    def test_decide_where_non_staff_sends_unknown_id_should_be_permission_denied(self):
        # Arrange: a non-staff user must not learn which ids exist, so unknown reads like "not yours".

        # Act
        response = self._decide_for(self._query(), [self.publisher.id, 999_999], [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self._assert_nothing_written()

    def test_decide_where_no_ids_and_not_all_should_be_no_publishers(self):
        # Arrange / Act
        response = self._decide_for(self._query(), [], [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("no_publishers", response.json()["error_name"])
        self.assertEqual("Pick at least one publisher.", response.json()["message"])
        self._assert_nothing_written()

    def test_decide_where_all_and_user_has_no_publishers_should_be_no_publishers(self):
        # Arrange
        PublisherMember.objects.filter(user=self.user).delete()

        # Act
        response = self._decide_for(self._query(), [], [MCP_SCOPE_READ], all_publishers=True)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("no_publishers", response.json()["error_name"])
        self._assert_nothing_written()

    def test_decide_where_more_than_cap_ids_should_be_too_many_publishers(self):
        # Arrange
        ids = [self.publisher.id, self.other_publisher.id, self.third_publisher.id]

        # Act
        with patch.object(consent, "MCP_MAX_PUBLISHERS_PER_CONNECTION", 2):
            response = self._decide_for(self._query(), ids, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("too_many_publishers", response.json()["error_name"])
        self._assert_nothing_written()

    def test_decide_where_publisher_id_is_a_string_should_be_refused(self):
        # Arrange
        ids = [str(self.publisher.id)]

        # Act
        response = self._decide_for(self._query(), ids, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])
        self._assert_nothing_written()

    def test_decide_where_duplicate_ids_should_store_each_once(self):
        # Arrange
        ids = [self.publisher.id, self.publisher.id, self.other_publisher.id, self.publisher.id]

        # Act
        response = self._decide_for(self._query(), ids, [MCP_SCOPE_READ])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(2, McpConnectionPublisher.objects.filter(connection=McpConnection.objects.get()).count())

    def test_decide_where_denied_without_publishers_should_redirect_access_denied(self):
        # Arrange / Act
        response = self._decide_for(self._query(), [], [], allow=False)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("access_denied", url_query(response.json()["redirect_to"])["error"][0])
        self._assert_nothing_written()

    def test_describe_should_report_is_staff(self):
        # Arrange
        member_body = self._summary(self._query()).json()
        self.authenticate_user(_staff_user())

        # Act
        staff_body = self._summary(self._query()).json()

        # Assert
        self.assertFalse(member_body["is_staff"])
        self.assertTrue(staff_body["is_staff"])


class McpConnectionEndpointTests(_ConsentTestCase):
    def _connection(self, user: User, revoked: bool = False) -> McpConnection:
        app, _ = Application.objects.get_or_create(
            client_id=CLAUDE_AI_CIMD_URL,
            defaults={
                "name": "Claude",
                "client_type": Application.CLIENT_PUBLIC,
                "authorization_grant_type": Application.GRANT_AUTHORIZATION_CODE,
                "redirect_uris": CLAUDE_AI_REDIRECT_URI,
                "registration_source": Application.RegistrationSource.CIMD,
            },
        )
        return make_connection(
            user=user,
            application=app,
            publishers=[self.publisher],
            scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}",
            revoked_at=timezone.now() if revoked else None,
        )

    def test_list_connections_where_user_has_some_should_return_only_own_active(self):
        # Arrange
        own = self._connection(self.user)
        self._connection(self.user, revoked=True)
        other = User.objects.create_user(email="mcp-other@example.com", password="pass123", name="Other")
        self._connection(other)
        self.authenticate_user(self.user)

        # Act
        response = self.client.get(_CONNECTIONS_URL)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body))
        self.assertEqual(own.id, body[0]["id"])
        self.assertEqual("claude.ai", body[0]["client_host"])
        self.assertEqual("Claude", body[0]["client_name"])
        self.assertEqual([{"id": self.publisher.id, "name": "Consent Publisher"}], body[0]["publishers"])
        self.assertFalse(body[0]["all_publishers"])
        self.assertEqual([MCP_SCOPE_READ, MCP_SCOPE_WRITE], body[0]["scopes"])
        self.assertIsNone(body[0]["last_used_at"])
        self.assertIn("created_at", body[0])

    def test_list_connections_should_return_publishers_by_name(self):
        # Arrange
        app = Application.objects.create(
            client_id=CLAUDE_AI_CIMD_URL,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=CLAUDE_AI_REDIRECT_URI,
            registration_source=Application.RegistrationSource.CIMD,
        )
        zed = Publisher.objects.create(name="Zed Publisher")
        make_connection(user=self.user, application=app, publishers=[zed, self.publisher, self.other_publisher])
        make_connection(user=self.user, application=app, publishers=[], all_publishers=True)
        self.authenticate_user(self.user)
        self.client.get(_CONNECTIONS_URL)

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(_CONNECTIONS_URL)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        all_row, listed = response.json()
        self.assertTrue(all_row["all_publishers"])
        self.assertEqual([], all_row["publishers"])
        self.assertFalse(listed["all_publishers"])
        self.assertEqual(
            ["Consent Publisher", "Other Publisher", "Zed Publisher"], [p["name"] for p in listed["publishers"]]
        )
        self.assertEqual(
            LIST_CONNECTIONS_BASE_QUERIES + 1, len(queries), "\n".join(q["sql"] for q in queries.captured_queries)
        )

    def test_revoke_connection_endpoint_only_own(self):
        # Arrange
        other = User.objects.create_user(email="mcp-other@example.com", password="pass123", name="Other")
        theirs = self._connection(other)
        mine = self._connection(self.user)
        token = AccessToken.objects.create(
            user=self.user,
            application=mine.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=MCP_SCOPE_READ,
        )
        McpTokenLink.objects.create(access_token=token, connection=mine)
        self.authenticate_user(self.user)

        # Act
        foreign = self.client.delete(f"{_CONNECTIONS_URL}{theirs.id}/")
        own = self.client.delete(f"{_CONNECTIONS_URL}{mine.id}/")
        again = self.client.delete(f"{_CONNECTIONS_URL}{mine.id}/")

        # Assert
        self.assertEqual(404, foreign.status_code, foreign.content)
        self.assertEqual("connection_not_found", foreign.json()["error_name"])
        theirs.refresh_from_db()
        self.assertIsNone(theirs.revoked_at)
        self.assertEqual(204, own.status_code, own.content)
        mine.refresh_from_db()
        self.assertIsNotNone(mine.revoked_at)
        self.assertFalse(AccessToken.objects.filter(pk=token.pk).exists())
        self.assertEqual(404, again.status_code, again.content)
        self.assertEqual("connection_not_found", again.json()["error_name"])


class OAuthMetadataTests(_ConsentTestCase):
    def test_protected_resource_metadata_lists_resource_and_as(self):
        # Arrange
        url = "/.well-known/oauth-protected-resource/mcp"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(settings.MCP_RESOURCE_URI, body["resource"])
        self.assertEqual([self._issuer()], body["authorization_servers"])
        # Only the MCP scopes: Claude Code requests every scope listed here, and the consent page
        # refuses the developer API's read/write.
        self.assertEqual([MCP_SCOPE_READ, MCP_SCOPE_WRITE], body["scopes_supported"])

    def test_protected_resource_metadata_where_not_the_mcp_path_form_should_return_404(self):
        # Arrange: RFC 9728 §3.3: a document's resource must match the URL it was found at, so only the /mcp
        # path form may describe <api>/mcp. DOT's copy under /o/ would list every scope.
        urls = [
            "/.well-known/oauth-protected-resource",
            "/o/.well-known/oauth-protected-resource",
            "/o/.well-known/oauth-protected-resource/mcp",
        ]

        # Act
        responses = [self.client.get(url) for url in urls]

        # Assert
        for url, response in zip(urls, responses, strict=True):
            self.assertEqual(404, response.status_code, url)

    @issuer_mode(_CONFIGURED_RESOURCE_URI)
    def test_mcp_challenge_where_client_follows_resource_metadata_should_find_the_mcp_resource(self):
        # Arrange: how claude.ai and Claude Code discover the server, starting from an unauthenticated call.
        host = {"host": "api.fanar.example"}

        # Act
        with self.settings(ALLOWED_HOSTS=["*"]):
            challenge = self.client.post("/mcp/", data={}, format="json", headers=host)
            resource_metadata = challenge["WWW-Authenticate"].split('resource_metadata="')[1].split('"')[0]
            response = self.client.get(urlsplit(resource_metadata).path, headers=host)

        # Assert
        self.assertEqual(401, challenge.status_code, challenge.content)
        self.assertEqual("https://api.fanar.example/.well-known/oauth-protected-resource/mcp", resource_metadata)
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(_CONFIGURED_RESOURCE_URI, response.json()["resource"])

    @issuer_mode(_CONFIGURED_RESOURCE_URI)
    def test_as_metadata_at_rfc8414_path_insertion(self):
        # Arrange
        resource = urlsplit(settings.MCP_RESOURCE_URI)
        api_base = f"{resource.scheme}://{resource.netloc}"

        # Act
        response = self.client.get("/.well-known/oauth-authorization-server/o")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(f"{api_base}/o", body["issuer"])
        self.assertEqual(["S256"], body["code_challenge_methods_supported"])
        self.assertEqual(f"{api_base}/o/authorize/", body["authorization_endpoint"])
        self.assertEqual(f"{api_base}/o/token/", body["token_endpoint"])
        self.assertTrue(body["client_id_metadata_document_supported"])
        self.assertTrue(body["authorization_response_iss_parameter_supported"])
        # CIMD clients are public (no secret): claude.ai falls back to DCR unless "none" is listed.
        self.assertIn("none", body["token_endpoint_auth_methods_supported"])

    def test_as_metadata_where_any_mount_should_list_none_only_where_true(self):
        # Arrange: public (CIMD) clients send no secret to the token and revocation endpoints; introspection
        # always needs client credentials or a token with the introspection scope.
        urls = [
            "/.well-known/oauth-authorization-server/o",
            "/o/.well-known/oauth-authorization-server",
            "/o/.well-known/oauth-authorization-server/o",
        ]

        # Act
        responses = [self.client.get(url) for url in urls]
        discovery = self.client.get("/o/.well-known/openid-configuration")

        # Assert
        for url, response in zip(urls, responses, strict=True):
            self.assertEqual(200, response.status_code, url)
            body = response.json()
            self.assertIn("none", body["token_endpoint_auth_methods_supported"], url)
            self.assertIn("none", body["revocation_endpoint_auth_methods_supported"], url)
            self.assertNotIn("none", body["introspection_endpoint_auth_methods_supported"], url)
            self.assertIn("client_secret_basic", body["introspection_endpoint_auth_methods_supported"], url)
            self.assertEqual("*", response["Access-Control-Allow-Origin"], url)
        self.assertEqual(200, discovery.status_code, discovery.content)
        self.assertIn("none", discovery.json()["token_endpoint_auth_methods_supported"])

    @issuer_mode(_CONFIGURED_RESOURCE_URI)
    def test_issuer_where_request_host_differs_should_match_protected_resource_authorization_server(self):
        # Arrange: the portal may be reached through the web app's proxy, so the host of the request
        # that mints the code is not the API host. With MCP_RESOURCE_URI set the issuer must not depend on it.
        hosts = ["testserver", "staging.cms.itqan.dev"]
        self.authenticate_user(self.user)

        # Act
        results = []
        for host in hosts:
            with self.settings(ALLOWED_HOSTS=["*"]):
                resource_metadata = self.client.get("/.well-known/oauth-protected-resource/mcp", headers={"host": host})
                as_metadata = self.client.get("/.well-known/oauth-authorization-server/o", headers={"host": host})
                decision = self._decide_on_host(host)
            results.append((resource_metadata.json(), as_metadata.json(), decision))

        # Assert
        for host, (resource_metadata, as_metadata, decision) in zip(hosts, results, strict=True):
            authorization_server = resource_metadata["authorization_servers"][0]
            self.assertEqual(authorization_server, as_metadata["issuer"], host)
            self.assertEqual([authorization_server], url_query(decision)["iss"], host)
            self.assertEqual("https://api.fanar.example/o", authorization_server, host)

    @issuer_mode(None)
    def test_issuer_where_resource_uri_unset_should_follow_request_host(self):
        # Arrange: a deployment that never set MCP_RESOURCE_URI keeps DOT's request-derived issuer, so
        # developer/OIDC clients never see a localhost issuer from the MCP default.
        hosts = ["testserver", "api.cms.itqan.dev"]
        self.authenticate_user(self.user)

        # Act
        results = []
        for host in hosts:
            with self.settings(ALLOWED_HOSTS=["*"]):
                resource_metadata = self.client.get("/.well-known/oauth-protected-resource/mcp", headers={"host": host})
                as_metadata = self.client.get("/.well-known/oauth-authorization-server/o", headers={"host": host})
                discovery = self.client.get("/o/.well-known/openid-configuration", headers={"host": host})
                decision = self._decide_on_host(host)
            results.append((resource_metadata.json(), as_metadata.json(), discovery.json(), decision))

        # Assert
        for host, (resource_metadata, as_metadata, discovery, decision) in zip(hosts, results, strict=True):
            issuer = f"http://{host}/o"
            self.assertEqual(issuer, as_metadata["issuer"], host)
            self.assertEqual(issuer, discovery["issuer"], host)
            self.assertEqual([issuer], resource_metadata["authorization_servers"], host)
            self.assertEqual([issuer], url_query(decision)["iss"], host)

    def _decide_on_host(self, host: str) -> str:
        body = {"query": self._query(), "publisher_ids": [self.publisher.id], "scopes": [MCP_SCOPE_READ], "allow": True}
        response = self.client.post(_AUTHORIZE_URL, data=body, format="json", headers={"host": host})
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["redirect_to"]


@override_settings(MCP_ENABLED=False)
class McpDisabledTests(_ConsentTestCase):
    """With MCP_ENABLED off (the default) no part of the MCP surface answers: it is not launched (I1)."""

    def test_consent_endpoints_where_mcp_disabled_should_return_404(self):
        # Arrange
        connection = make_connection(
            user=self.user,
            application=Application.objects.create(
                name="Disabled client",
                client_type=Application.CLIENT_PUBLIC,
                authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
                redirect_uris=_PREREGISTERED_REDIRECT_URI,
            ),
            publishers=[self.publisher],
            scope=MCP_SCOPE_READ,
        )
        self.authenticate_user(self.user)

        # Act
        responses = [
            self._summary(self._query()),
            self._decide(self._query(), self.publisher.id, [MCP_SCOPE_READ]),
            self.client.get(_CONNECTIONS_URL),
            self.client.delete(f"{_CONNECTIONS_URL}{connection.id}/"),
        ]

        # Assert
        for response in responses:
            self.assertEqual(404, response.status_code, response.content)
            self.assertEqual("mcp_not_enabled", response.json()["error_name"])
        self.fetch.assert_not_called()
        self.assertFalse(Grant.objects.exists())
        connection.refresh_from_db()
        self.assertIsNone(connection.revoked_at)

    def test_authorize_where_mcp_disabled_and_request_is_mcp_should_return_404(self):
        # Arrange
        self.client.force_login(self.user)

        # Act
        response = self.client.get(f"/o/authorize/?{self._query()}")

        # Assert
        self.assertEqual(404, response.status_code)
        self.fetch.assert_not_called()
        self.assertFalse(Application.objects.filter(client_id=CLAUDE_AI_CIMD_URL).exists())

    def test_authorize_where_mcp_disabled_and_request_not_mcp_should_reach_dot(self):
        # Arrange
        Application.objects.create(
            name="Developer app",
            client_id="disabled-dev-client",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris=_PREREGISTERED_REDIRECT_URI,
        )
        params = self._params(
            client_id="disabled-dev-client", redirect_uri=_PREREGISTERED_REDIRECT_URI, scope="read", resource=None
        )
        self.client.force_login(self.user)

        # Act
        response = self.client.get("/o/authorize/", params)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertTemplateUsed(response, "oauth2_provider/authorize.html")

    def test_mcp_metadata_where_mcp_disabled_should_return_404(self):
        # Arrange
        urls = ["/.well-known/oauth-protected-resource/mcp", "/.well-known/oauth-authorization-server/o"]

        # Act
        responses = [self.client.get(url) for url in urls]

        # Assert
        for url, response in zip(urls, responses, strict=True):
            self.assertEqual(404, response.status_code, url)

    def test_dot_metadata_where_mcp_disabled_should_still_be_served(self):
        # Arrange: DOT's own discovery documents predate MCP and serve the developer OAuth flow.
        urls = ["/o/.well-known/oauth-authorization-server", "/o/.well-known/openid-configuration"]

        # Act
        responses = [self.client.get(url) for url in urls]

        # Assert
        for url, response in zip(urls, responses, strict=True):
            self.assertEqual(200, response.status_code, url)
