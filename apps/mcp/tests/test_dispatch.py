"""The in-process portal dispatcher (spec §1 step 7, S8, S11, §3 dispatch cost)."""

import contextlib
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection as db_connection
from django.http import HttpResponse
from django.test import RequestFactory, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import translation
from oauth2_provider.models import Application
from simple_history.models import HistoricalRecords

from apps.content.models import Asset, CategoryChoice, ContentIssueReport, StatusChoice
from apps.content.services.issue_report import IssueReportService
from apps.core.middlewares.public_list_cache import PublicListCacheMiddleware
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.mcp import dispatch
from apps.mcp.constants import INPROCESS_USER_ENVIRON_KEY, MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.dispatch import PortalResponse, call_portal
from apps.mcp.tests.oauth_helpers import make_connection
from apps.mcp.tools.base import ToolContext
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import admin_group
from apps.usage_tracking.middlewares.app_tagging import APP_HEADER, AppTaggingMiddleware
from apps.users.models import APIKey, User

API_HOST = "api.example.test"


class CallPortalTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.publisher = Publisher.objects.create(name="Connection Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        self.user = User.objects.create_user(email="mcp-dispatch@example.com", password="pass123", name="Admin")
        self.membership = PublisherMember.objects.create(
            user=self.user,
            publisher=self.publisher,
            group=admin_group(PermissionChoice.PORTAL_VIEW_ACCESS_REQUESTS, publisher=self.publisher),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        # A member of both publishers: without X-Tenant the portal would show both publishers' rows.
        PublisherMember.objects.create(
            user=self.user,
            publisher=self.other_publisher,
            group=admin_group(PermissionChoice.PORTAL_VIEW_ACCESS_REQUESTS, publisher=self.other_publisher),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.application = Application.objects.create(
            user=None,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        self.connection = make_connection(
            user=self.user,
            application=self.application,
            publishers=[self.publisher],
            scope=f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}",
        )
        self.own_report = self._report(self.publisher, "Report on the connection's publisher.")
        self.other_report = self._report(self.other_publisher, "Report on the other publisher.")

    # ---- helpers -------------------------------------------------------------------------------------------

    def _report(self, publisher: Publisher, description: str) -> ContentIssueReport:
        asset = Asset.objects.create(
            name=f"{publisher.name} mushaf",
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.MUSHAF,
            file_size="1 MB",
            format="pdf",
        )
        return ContentIssueReport.objects.create(
            reporter=self.user, asset=asset, description=description, status="pending"
        )

    def _ctx(self, user: User | None = None) -> ToolContext:
        # A fresh user object per context, as /mcp/ loads one per request.
        return ToolContext(
            user=user or User.objects.get(pk=self.user.pk),
            connection=self.connection,
            publisher=self.publisher,
            scopes=frozenset({MCP_SCOPE_READ, MCP_SCOPE_WRITE}),
        )

    def _capture_inner_request(self) -> tuple[list, object]:
        """Patch the shared handler's get_response to record the request the dispatcher builds."""
        handler = dispatch._handler()
        captured: list = []
        real_get_response = handler.get_response

        def spy(request):
            captured.append(request)
            return real_get_response(request)

        return captured, patch.object(handler, handler.get_response.__name__, side_effect=spy)

    # ---- publisher (S8) ------------------------------------------------------------------------------------

    def test_call_portal_where_args_name_another_publisher_should_forward_the_calls_publisher(self):
        # Arrange
        ctx = self._ctx()
        captured, spy = self._capture_inner_request()

        # Act
        with spy:
            result = call_portal(
                ctx,
                "GET",
                "/portal/issue-reports/",
                params={"X-Tenant": self.other_publisher.id, "publisher": self.other_publisher.id},
            )

        # Assert
        self.assertEqual(200, result.status, result.data)
        self.assertEqual([self.own_report.id], [row["id"] for row in result.data["results"]])
        self.assertEqual(str(self.publisher.id), captured[0].META["HTTP_X_TENANT"])
        self.assertIsNone(result.error_message)

    # ---- identity (S11) ------------------------------------------------------------------------------------

    def test_http_header_cannot_forge_inprocess_user(self):
        # Arrange
        self.authenticate_user(None)

        # Act
        response = self.client.get(
            "/portal/issue-reports/",
            headers={"Fanar.Mcp.User": str(self.user.pk), "X-Tenant": str(self.publisher.id)},
        )

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_error", response.json()["error_name"])

    def test_portal_request_where_environ_key_is_not_a_user_should_return_401(self):
        # Arrange: only the dispatcher can put this key in environ; even then a user id is not a user.
        self.authenticate_user(None)

        # Act
        response = self.client.get("/portal/issue-reports/", **{INPROCESS_USER_ENVIRON_KEY: str(self.user.pk)})

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_error", response.json()["error_name"])

    def test_call_portal_where_user_is_inactive_should_return_401(self):
        # Arrange
        self.user.is_active = False
        self.user.save(update_fields=["is_active"])

        # Act
        result = call_portal(self._ctx(), "GET", "/portal/issue-reports/")

        # Assert
        self.assertEqual(401, result.status, result.data)
        self.assertEqual("authentication_error", result.data["error_name"])

    def test_call_portal_where_outer_request_has_credentials_should_send_none_of_them(self):
        # Arrange: an outer request in flight carrying another user's session, cookies and a bearer token.
        intruder = User.objects.create_user(email="intruder@example.com", password="pass123", is_staff=True)
        self.client.force_login(intruder)
        outer = RequestFactory().get(
            "/mcp/",
            headers={
                "Authorization": "Bearer outer-token",
                "X-Session-Token": self.client.session.session_key,
                "Cookie": f"sessionid={self.client.session.session_key}",
                "X-Tenant": str(self.other_publisher.id),
                "Origin": "https://evil.example",
            },
        )
        HistoricalRecords.context.request = outer
        ctx = self._ctx()
        captured, spy = self._capture_inner_request()

        # Act
        try:
            with spy:
                result = call_portal(ctx, "GET", "/portal/issue-reports/")
        finally:
            del HistoricalRecords.context.request

        # Assert
        self.assertEqual(200, result.status, result.data)
        inner = captured[0]
        http_keys = {key for key in inner.META if key.startswith("HTTP_")}
        self.assertEqual({"HTTP_X_TENANT", "HTTP_HOST", "HTTP_ACCEPT_LANGUAGE"}, http_keys - {"HTTP_COOKIE"})
        self.assertEqual("", inner.META.get("HTTP_COOKIE", ""))
        self.assertEqual(str(self.publisher.id), inner.META["HTTP_X_TENANT"])
        self.assertEqual(self.user.pk, inner.user.pk)
        self.assertEqual([self.own_report.id], [row["id"] for row in result.data["results"]])

    def test_history_records_acting_user(self):
        # Arrange
        ctx = self._ctx()

        # Act
        result = call_portal(
            ctx, "PATCH", f"/portal/issue-reports/{self.own_report.id}/", body={"description": "Edited over MCP."}
        )

        # Assert: a PATCH through the full middleware stack (CSRF included) succeeds and is attributed.
        self.assertEqual(200, result.status, result.data)
        self.assertEqual("Edited over MCP.", result.data["description"])
        latest = self.own_report.history.order_by("-history_date").first()
        self.assertEqual("Edited over MCP.", latest.description)
        self.assertEqual(self.user.pk, latest.history_user_id)

    def test_call_portal_should_restore_outer_history_request_and_language(self):
        # Arrange
        outer = RequestFactory().post("/mcp/")
        HistoricalRecords.context.request = outer
        ctx = self._ctx()

        # Act
        try:
            with translation.override("ar"):
                call_portal(ctx, "GET", "/portal/issue-reports/")
                language_after = translation.get_language()
            request_after = getattr(HistoricalRecords.context, "request", None)
        finally:
            with contextlib.suppress(AttributeError):
                del HistoricalRecords.context.request

        # Assert
        self.assertIs(outer, request_after)
        self.assertEqual("ar", language_after)

    def test_user_removed_from_publisher_gets_403(self):
        # Arrange
        allowed = call_portal(self._ctx(), "GET", "/portal/access-requests/")
        self.membership.delete()

        # Act
        result = call_portal(self._ctx(), "GET", "/portal/access-requests/")

        # Assert
        self.assertEqual(200, allowed.status, allowed.data)
        self.assertEqual(403, result.status, result.data)
        self.assertEqual("permission_denied", result.data["error_name"])
        self.assertTrue(result.error_message)

    # ---- errors --------------------------------------------------------------------------------------------

    def test_portal_error_message_passed_through(self):
        # Arrange
        ctx = self._ctx()

        # Act
        result = call_portal(ctx, "GET", "/portal/issue-reports/999999/")

        # Assert
        self.assertEqual(404, result.status)
        self.assertEqual("report_not_found", result.data["error_name"])
        self.assertEqual("Issue report not found.", result.error_message)

    def test_call_portal_where_response_is_not_json_should_return_generic_message(self):
        # Arrange
        ctx = self._ctx()

        # Act
        result = call_portal(ctx, "GET", "/portal/no-such-endpoint/")

        # Assert
        self.assertEqual(404, result.status)
        self.assertIsNone(result.data)
        self.assertEqual(str(dispatch.GENERIC_ERROR_MESSAGE), result.error_message)

    def test_call_portal_where_endpoint_fails_should_return_500_without_raising(self):
        # Arrange
        ctx = self._ctx()

        # Act
        with patch.object(
            IssueReportService, IssueReportService.get_issue_reports.__name__, side_effect=RuntimeError("boom")
        ):
            result = call_portal(ctx, "GET", "/portal/issue-reports/")

        # Assert
        self.assertEqual(500, result.status)
        self.assertEqual("internal_error", result.data["error_name"])
        self.assertEqual("Something went wrong - Internal Server Error", result.error_message)

    def test_call_portal_where_endpoint_fails_with_html_500_should_return_generic_message(self):
        # Arrange: for superusers the portal re-raises, so Django renders its HTML 500 page.
        superuser = User.objects.create_superuser(email="root@example.com", password="pass123")

        # Act
        with (
            patch.object(
                IssueReportService, IssueReportService.get_issue_reports.__name__, side_effect=RuntimeError("boom")
            ),
            self.assertLogs("django.request", level="ERROR"),
        ):
            result = call_portal(self._ctx(user=superuser), "GET", "/portal/issue-reports/")

        # Assert
        self.assertEqual(500, result.status)
        self.assertIsNone(result.data)
        self.assertEqual(str(dispatch.GENERIC_ERROR_MESSAGE), result.error_message)

    def test_call_portal_where_delete_returns_204_should_return_no_data(self):
        # Arrange
        ctx = self._ctx()

        # Act
        result = call_portal(ctx, "DELETE", f"/portal/issue-reports/{self.own_report.id}/")

        # Assert
        self.assertEqual(PortalResponse(status=204, data=None, error_message=None), result)

    def test_call_portal_where_files_are_given_should_send_multipart_form(self):
        # Arrange: the portal's upload endpoints take files (e.g. timing JSON) and form fields.
        ctx = self._ctx()
        captured, spy = self._capture_inner_request()

        # Act
        with spy:
            call_portal(
                ctx,
                "POST",
                "/portal/timing/upload/",
                body={"asset_id": 5, "quality_id": None},
                files={"files": [("surah-001.json", b'{"a": 1}'), ("surah-002.json", b'{"b": 2}')]},
            )

        # Assert
        inner = captured[0]
        self.assertTrue(inner.META["CONTENT_TYPE"].startswith("multipart/form-data"))
        self.assertEqual({"asset_id": ["5"]}, dict(inner.POST.lists()))
        uploaded = inner.FILES.getlist("files")
        self.assertEqual(["surah-001.json", "surah-002.json"], [file.name for file in uploaded])
        self.assertEqual("application/json", uploaded[0].content_type)
        self.assertEqual(str(self.publisher.id), inner.META["HTTP_X_TENANT"])

    # ---- paths ---------------------------------------------------------------------------------------------

    def test_non_portal_path_rejected(self):
        # Arrange
        ctx = self._ctx()
        escapes = [
            "/django-admin/",
            "/mcp/",
            "/portal",
            "portal/issue-reports/",
            "/portal/../django-admin/",
            "/portal/%2e%2e/django-admin/",
            "/portal/%2E%2E/%2E%2E/cms-api/",
            "/portal/%252e%252e/django-admin/",
            "//portal/issue-reports/",
            "/portal/..%2fdjango-admin/",
            "https://evil.example/portal/issue-reports/",
            "/portal/issue-reports/?X-Tenant=1",
            "/portal/issue-reports/%3FX-Tenant=1",
            "/portal/issue-reports/\\..\\..\\django-admin/",
        ]

        # Act / Assert
        for path in escapes:
            with self.subTest(path=path), self.assertRaises(ValueError):
                call_portal(ctx, "GET", path)

    def test_call_portal_where_path_has_dot_segments_inside_portal_should_normalise(self):
        # Arrange
        ctx = self._ctx()

        # Act
        result = call_portal(ctx, "GET", f"/portal/assets/../issue-reports/./{self.own_report.id}/")

        # Assert
        self.assertEqual(200, result.status, result.data)
        self.assertEqual(self.own_report.id, result.data["id"])

    def test_call_portal_where_method_is_unknown_should_raise(self):
        # Arrange
        ctx = self._ctx()

        # Act / Assert
        with self.assertRaises(ValueError):
            call_portal(ctx, "TRACE", "/portal/issue-reports/")

    # ---- deployment settings -------------------------------------------------------------------------------

    @override_settings(
        ALLOWED_HOSTS=[API_HOST],
        MCP_RESOURCE_URI=f"https://{API_HOST}/mcp",
        SECURE_SSL_REDIRECT=True,
        SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"),
    )
    def test_call_portal_where_production_host_and_ssl_settings_should_reach_endpoint(self):
        # Arrange
        ctx = self._ctx()

        # Act
        result = call_portal(ctx, "GET", "/portal/issue-reports/")

        # Assert: no DisallowedHost (400) and no HTTPS redirect (301).
        self.assertEqual(200, result.status, result.data)

    # ---- performance (§3) ----------------------------------------------------------------------------------

    def test_call_portal_should_add_no_queries_over_the_portal_endpoint(self):
        # Arrange: both calls start with a cold cache, so both look up the X-Tenant publisher.
        self.authenticate_user(self.user, HTTP_X_TENANT=str(self.publisher.id))
        cache.clear()
        with CaptureQueriesContext(db_connection) as portal_queries:
            portal_response = self.client.get("/portal/issue-reports/")
        ctx = self._ctx()
        cache.clear()

        # Act
        with CaptureQueriesContext(db_connection) as dispatch_queries:
            result = call_portal(ctx, "GET", "/portal/issue-reports/")

        # Assert: the X-Tenant publisher, the user's memberships, their permissions there (global, then the role),
        # the count and the page; nothing for auth or the middleware. The portal call adds 3 for session-token auth
        # (session exists, session, user).
        self.assertEqual(200, portal_response.status_code)
        self.assertEqual(portal_response.json(), result.data)
        self.assertEqual(6, len(dispatch_queries), [query["sql"] for query in dispatch_queries])
        self.assertLessEqual(len(dispatch_queries), len(portal_queries))


class InProcessUsageTrackingTests(BaseTestCase):
    """In-process calls are not public traffic: the usage middlewares leave them alone (spec §3)."""

    def test_usage_tracking_ignores_inprocess_calls(self):
        # Arrange: an API-key-authenticated public list response, which both middlewares would normally change.
        user = User.objects.create_user(email="usage@example.com", password="pass123")
        api_key, _ = APIKey.objects.create_key(name="app", user=user)
        request = RequestFactory().get("/recitations/", **{INPROCESS_USER_ENVIRON_KEY: user})
        request.user = user

        def view(inner_request):
            inner_request.auth = api_key
            return HttpResponse(b"{}", content_type="application/json")

        # Act
        response = PublicListCacheMiddleware(AppTaggingMiddleware(view))(request)

        # Assert
        self.assertFalse(response.has_header(APP_HEADER))
        self.assertFalse(response.has_header("ETag"))
        self.assertFalse(response.has_header("Cache-Control"))

    def test_usage_tracking_where_request_is_not_inprocess_should_still_tag(self):
        # Arrange: the same request without the in-process key keeps today's behaviour.
        user = User.objects.create_user(email="usage-public@example.com", password="pass123")
        api_key, _ = APIKey.objects.create_key(name="app", user=user)
        request = RequestFactory().get("/recitations/")
        request.user = user

        def view(inner_request):
            inner_request.auth = api_key
            return HttpResponse(b"{}", content_type="application/json")

        # Act
        response = PublicListCacheMiddleware(AppTaggingMiddleware(view))(request)

        # Assert
        self.assertTrue(response.has_header(APP_HEADER))
        self.assertTrue(response.has_header("ETag"))
