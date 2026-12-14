"""The OAuth issuer follows MCP_RESOURCE_URI only when it is configured; MCP refuses to run without it."""

from django.conf import settings
from django.test import override_settings

from apps.core.tests.base import BaseTestCase
from apps.mcp.checks import check_mcp_resource_uri
from apps.mcp.oauth import oauth_issuer_settings


class OAuthIssuerSettingsTests(BaseTestCase):
    def test_oauth_issuer_settings_where_uri_unset_should_leave_issuer_to_dot(self):
        # Arrange
        cases = [None, ""]

        # Act
        results = [oauth_issuer_settings(case) for case in cases]

        # Assert: empty values make DOT derive both from the request host.
        for result in results:
            self.assertEqual({"OIDC_ISS_ENDPOINT": "", "OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS": []}, result)

    def test_oauth_issuer_settings_where_uri_set_should_pin_issuer_to_api_host(self):
        # Arrange
        resource_uri = "https://api.cms.itqan.dev/mcp"

        # Act
        result = oauth_issuer_settings(resource_uri)

        # Assert
        self.assertEqual("https://api.cms.itqan.dev/o", result["OIDC_ISS_ENDPOINT"])
        self.assertEqual(["https://api.cms.itqan.dev/o"], result["OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS"])

    def test_settings_where_loaded_should_pin_issuer_only_when_resource_uri_configured(self):
        # Arrange
        configured = settings.MCP_RESOURCE_URI if settings.MCP_RESOURCE_URI_CONFIGURED else None

        # Act
        provider = settings.OAUTH2_PROVIDER

        # Assert
        expected = oauth_issuer_settings(configured)
        self.assertEqual(expected["OIDC_ISS_ENDPOINT"], provider["OIDC_ISS_ENDPOINT"])
        self.assertEqual(
            expected["OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS"],
            provider["OAUTH2_PROTECTED_RESOURCE_AUTHORIZATION_SERVERS"],
        )


class McpResourceUriCheckTests(BaseTestCase):
    @override_settings(MCP_ENABLED=False, MCP_RESOURCE_URI_CONFIGURED=False, DEBUG=False)
    def test_check_where_mcp_disabled_should_pass(self):
        # Arrange / Act
        errors = check_mcp_resource_uri()

        # Assert
        self.assertEqual([], errors)

    @override_settings(MCP_ENABLED=True, MCP_RESOURCE_URI_CONFIGURED=False, DEBUG=True)
    def test_check_where_enabled_and_uri_unset_should_error(self):
        # Arrange / Act
        errors = check_mcp_resource_uri()

        # Assert
        self.assertEqual(["mcp.E001"], [error.id for error in errors])

    @override_settings(MCP_ENABLED=True, MCP_RESOURCE_URI_CONFIGURED=True, DEBUG=False)
    def test_check_where_enabled_with_loopback_uri_outside_debug_should_error(self):
        # Arrange
        uris = ["http://localhost:8000/mcp", "http://127.0.0.1:8000/mcp", "http://[::1]:8000/mcp"]

        # Act
        results = {}
        for uri in uris:
            with self.settings(MCP_RESOURCE_URI=uri):
                results[uri] = [error.id for error in check_mcp_resource_uri()]

        # Assert
        self.assertEqual(dict.fromkeys(uris, ["mcp.E003"]), results)

    @override_settings(
        MCP_ENABLED=True, MCP_RESOURCE_URI_CONFIGURED=True, MCP_RESOURCE_URI="http://localhost:8000/mcp", DEBUG=True
    )
    def test_check_where_enabled_with_loopback_uri_in_debug_should_pass(self):
        # Arrange / Act
        errors = check_mcp_resource_uri()

        # Assert
        self.assertEqual([], errors)

    @override_settings(
        MCP_ENABLED=True, MCP_RESOURCE_URI_CONFIGURED=True, MCP_RESOURCE_URI="api.cms.itqan.dev/mcp", DEBUG=False
    )
    def test_check_where_uri_not_absolute_should_error(self):
        # Arrange / Act
        errors = check_mcp_resource_uri()

        # Assert
        self.assertEqual(["mcp.E002"], [error.id for error in errors])

    @override_settings(
        MCP_ENABLED=True,
        MCP_RESOURCE_URI_CONFIGURED=True,
        MCP_RESOURCE_URI="https://api.cms.itqan.dev/mcp",
        DEBUG=False,
    )
    def test_check_where_enabled_with_public_uri_should_pass(self):
        # Arrange / Act
        errors = check_mcp_resource_uri()

        # Assert
        self.assertEqual([], errors)

    def test_check_where_registered_should_run_with_django_checks(self):
        # Arrange
        from django.core import checks

        # Act
        registered = checks.registry.registry.get_checks()

        # Assert
        self.assertIn(check_mcp_resource_uri, registered)
