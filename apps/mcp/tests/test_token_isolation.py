"""MCP-bound OAuth tokens must not authenticate anywhere but the MCP endpoint (spec S1)."""

import datetime
import secrets

from django.conf import settings
from django.test import RequestFactory, override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from apps.core.auth_backends import FanarOAuth2Backend
from apps.core.tests.base import BaseTestCase
from apps.users.models import User


@override_settings(ENABLE_OAUTH2=True, ENABLE_ANONYMOUS_TRAFFIC=False)
class McpTokenIsolationTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.staff = User.objects.create_user(
            email="mcp-staff@example.com", password="pass123", name="Staff", is_staff=True, is_superuser=True
        )
        self.app = Application.objects.create(
            user=self.staff,
            name="Isolation app",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://client.example/callback",
        )

    def _token(self, resource: list[str] | None) -> str:
        return AccessToken.objects.create(
            user=self.staff,
            application=self.app,
            token=secrets.token_hex(20),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope="read",
            resource=resource,
        ).token

    def _get(self, path: str, token: str):
        return self.client.get(path, headers={"authorization": f"Bearer {token}"})

    def test_mcp_token_not_accepted_on_public_api(self) -> None:
        token = self._token([settings.MCP_RESOURCE_URI])

        response = self._get("/recitations/", token)

        self.assertEqual(401, response.status_code, response.content)

    def test_mcp_scoped_token_refused_elsewhere_after_resource_uri_changes(self) -> None:
        # An MCP token stays MCP-only for its lifetime: classification must not depend on the current
        # MCP_RESOURCE_URI, which an operator may change or unset while old tokens are still valid.
        token = AccessToken.objects.create(
            user=self.staff,
            application=self.app,
            token=secrets.token_hex(20),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope="mcp:read mcp:write",
            # Bound to this host's root, so DOT itself accepts it on every path here.
            resource=["http://testserver/"],
        ).token

        # The MCP endpoint moved to another host: by resource alone the token no longer looks MCP-bound.
        with override_settings(MCP_RESOURCE_URI="https://new-api.example/mcp"):
            api = self._get("/recitations/", token)
            admin = self._get("/django-admin/", token)

        self.assertEqual(401, api.status_code, api.content)
        self.assertEqual(302, admin.status_code)
        self.assertIn("login", admin["Location"])

    def test_mcp_token_does_not_log_into_django_admin(self) -> None:
        token = self._token([settings.MCP_RESOURCE_URI])

        response = self._get("/django-admin/", token)

        self.assertEqual(302, response.status_code)
        self.assertIn("login", response["Location"])

    # DOT already refuses a resource-bound token whose resource does not cover the request URL. A token bound to
    # a host root covers every path, including the MCP endpoint, so DOT alone would let it through elsewhere.
    @override_settings(MCP_RESOURCE_URI="http://testserver/mcp")
    def test_host_root_mcp_token_not_accepted_on_public_api(self) -> None:
        token = self._token(["http://testserver/"])

        response = self._get("/recitations/", token)

        self.assertEqual(401, response.status_code, response.content)

    @override_settings(MCP_RESOURCE_URI="http://testserver/mcp")
    def test_host_root_mcp_token_does_not_log_into_django_admin(self) -> None:
        token = self._token(["http://testserver/"])

        response = self._get("/django-admin/", token)

        self.assertEqual(302, response.status_code)
        self.assertIn("login", response["Location"])

    @override_settings(MCP_RESOURCE_URI="http://testserver/mcp")
    def test_unrelated_resource_token_still_works_on_public_api(self) -> None:
        token = self._token(["http://testserver/recitations"])

        response = self._get("/recitations/", token)

        self.assertEqual(200, response.status_code, response.content)

    def test_developer_token_still_works_on_public_api(self) -> None:
        token = self._token(None)

        response = self._get("/recitations/", token)

        self.assertEqual(200, response.status_code, response.content)

    def test_developer_token_still_logs_into_django_backend(self) -> None:
        token = self._token(None)

        response = self._get("/django-admin/", token)

        self.assertEqual(200, response.status_code)

    def test_backend_skips_token_lookup_on_mcp_endpoint(self) -> None:
        # Arrange: /mcp/ authenticates its own bearer, so the global backend must not spend a query on it.
        token = self._token(None)
        factory = RequestFactory()

        for path in ("/mcp", "/mcp/"):
            with self.subTest(path=path):
                request = factory.post(path, headers={"authorization": f"Bearer {token}"})

                # Act
                with self.assertNumQueries(0):
                    user = FanarOAuth2Backend().authenticate(request=request)

                # Assert
                self.assertIsNone(user)

    def test_backend_still_authenticates_developer_token_elsewhere(self) -> None:
        # Arrange
        token = self._token(None)
        request = RequestFactory().get("/django-admin/", headers={"authorization": f"Bearer {token}"})

        # Act
        user = FanarOAuth2Backend().authenticate(request=request)

        # Assert
        self.assertEqual(self.staff, user)
