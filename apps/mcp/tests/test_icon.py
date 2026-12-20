"""The Fanar icon for MCP clients (C16): ``serverInfo.icons`` (MCP 2025-11-25) and the API host's favicon."""

import datetime
import json
import secrets

from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone
from oauth2_provider.models import AccessToken, Application

from apps.core.tests.base import BaseTestCase
from apps.mcp.constants import MCP_SCOPE_READ
from apps.mcp.models import McpTokenLink
from apps.mcp.tests.oauth_helpers import make_connection
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User

RESOURCE_URI = "https://api.example.test/mcp"
ICON_URL = "https://api.example.test/mcp/icon.png"
PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
ICO_MAGIC = b"\x00\x00\x01\x00"


@override_settings(
    MCP_ENABLED=True,
    MCP_RESOURCE_URI=RESOURCE_URI,
    MCP_ALLOWED_ORIGINS=[],
    FRONTEND_BASE_URL="https://fanar.example.test",
    ALLOWED_HOSTS=["testserver", "api.example.test"],
)
class McpIconTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        user = User.objects.create_user(email="mcp-icon@example.com", password="pass123", name="Admin")
        application = Application.objects.create(
            user=None,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        publisher = Publisher.objects.create(name="Icon Publisher")
        PublisherMember.objects.create(
            user=user, publisher=publisher, group=member_group(), status=PublisherMember.StatusChoice.ACTIVE
        )
        connection = make_connection(user=user, application=application, publishers=[publisher], scope=MCP_SCOPE_READ)
        access_token = AccessToken.objects.create(
            user=user,
            application=application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=MCP_SCOPE_READ,
            resource=[RESOURCE_URI],
        )
        McpTokenLink.objects.create(access_token=access_token, connection=connection)
        self.token = access_token.token

    def _initialize(self, version: str) -> dict:
        message = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": version, "capabilities": {}},
        }
        response = self.client.generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={"authorization": f"Bearer {self.token}"},
        )
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["result"]["serverInfo"]

    def test_initialize_where_version_has_icons_should_send_fanar_icon_on_the_api_host(self) -> None:
        # Act
        server_info = self._initialize("2025-11-25")

        # Assert: an https URL on the server's own origin, as the spec asks clients to check.
        self.assertEqual("fanar", server_info["name"])
        self.assertEqual("Fanar", server_info["title"])
        self.assertEqual("https://fanar.example.test", server_info["websiteUrl"])
        self.assertEqual([{"src": ICON_URL, "mimeType": "image/png", "sizes": ["192x192"]}], server_info["icons"])

    def test_initialize_where_version_predates_icons_should_send_title_only(self) -> None:
        # Act: icons and websiteUrl arrived in 2025-11-25.
        server_info = self._initialize("2025-06-18")

        # Assert
        self.assertEqual("Fanar", server_info["title"])
        self.assertNotIn("icons", server_info)
        self.assertNotIn("websiteUrl", server_info)

    def test_icon_png_where_fetched_without_credentials_should_be_the_png(self) -> None:
        # Act
        response = self.client.get("/mcp/icon.png", headers={"host": "api.example.test"})

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertEqual("image/png", response["Content-Type"])
        self.assertTrue(response.content.startswith(PNG_MAGIC))
        self.assertIn("public", response["Cache-Control"])
        self.assertIn("max-age=86400", response["Cache-Control"])
        self.assertEqual("nosniff", response["X-Content-Type-Options"])

    @override_settings(MCP_ENABLED=False)
    def test_favicon_where_mcp_is_off_should_still_be_served(self) -> None:
        # Act: the favicon is the API host's, so favicon services find it whatever the MCP flag says.
        response = self.client.get("/favicon.ico", headers={"host": "api.example.test"})

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertEqual("image/x-icon", response["Content-Type"])
        self.assertTrue(response.content.startswith(ICO_MAGIC))
        self.assertIn("max-age=86400", response["Cache-Control"])

    def test_icon_where_method_is_not_get_should_be_405(self) -> None:
        # Act
        response = self.client.post("/mcp/icon.png")

        # Assert
        self.assertEqual(405, response.status_code)
