"""The write tools (spec §5, S8, S9, S12, S13, §3 query budget)."""

import datetime
import json
import secrets
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection as db_connection
from django.test import Client, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker
from oauth2_provider.models import AccessToken, Application

from apps.content.models import (
    Asset,
    AssetAccessRequest,
    CategoryChoice,
    ContentIssueReport,
    ContentIssueReportComment,
    StatusChoice,
)
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.mcp import throttle
from apps.mcp.constants import MCP_CHALLENGE_SCOPE, MCP_SCOPE_READ, MCP_SCOPE_WRITE
from apps.mcp.dispatch import call_portal
from apps.mcp.models import McpTokenLink, McpToolCall
from apps.mcp.tests.oauth_helpers import make_connection
from apps.mcp.tools.base import ToolContext
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import admin_group, publisher_role
from apps.users.models import User

API_HOST = "api.example.test"
RESOURCE_URI = f"https://{API_HOST}/mcp"
READ_WRITE = f"{MCP_SCOPE_READ} {MCP_SCOPE_WRITE}"
PERMISSIONS = (
    PermissionChoice.PORTAL_ACCESS,
    PermissionChoice.PORTAL_VIEW_ACCESS_REQUESTS,
    PermissionChoice.PORTAL_ACCEPT_OR_REJECT_ACCESS_REQUESTS,
    PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS,
    PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS,
)
WRITE_TOOL_NAMES = {"update_issue_report", "decide_access_request"}


@override_settings(
    MCP_ENABLED=True,
    MCP_RESOURCE_URI=RESOURCE_URI,
    MCP_ALLOWED_ORIGINS=[],
    ALLOWED_HOSTS=["testserver", API_HOST],
)
class WriteToolsTests(BaseTestCase):
    def setUp(self) -> None:
        super().setUp()
        cache.clear()
        self.publisher = Publisher.objects.create(name="Connection Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        self.user = User.objects.create_user(email="mcp-write@example.com", password="pass123", name="Admin")
        # A member of both publishers, so a tool that ignored the connection's publisher would reach the other's.
        for publisher in (self.publisher, self.other_publisher):
            PublisherMember.objects.create(
                user=self.user,
                publisher=publisher,
                group=admin_group(*PERMISSIONS, publisher=publisher),
                status=PublisherMember.StatusChoice.ACTIVE,
            )
        self.application = Application.objects.create(
            user=None,
            name="Claude",
            client_type=Application.CLIENT_PUBLIC,
            authorization_grant_type=Application.GRANT_AUTHORIZATION_CODE,
            redirect_uris="https://claude.ai/api/mcp/auth_callback",
        )
        # last_used_at fresh, so auth costs its two lookups and no UPDATE (§3 budget).
        self.connection = make_connection(
            user=self.user,
            application=self.application,
            publishers=[self.publisher],
            scope=READ_WRITE,
            last_used_at=timezone.now(),
        )
        self.token = self._token(READ_WRITE)

        self.mushaf = self._mushaf(self.publisher)
        self.other_mushaf = self._mushaf(self.other_publisher)
        self.reporter = User.objects.create_user(email="reporter@example.com", password="pass123", name="Reporter")
        self.report = self._report(self.mushaf)
        self.other_report = self._report(self.other_mushaf)

    # ---- helpers -------------------------------------------------------------------------------------------

    def _token(self, scope: str) -> str:
        """A token as the token endpoint issues it: linked to the connection."""
        access_token = AccessToken.objects.create(
            user=self.user,
            application=self.application,
            token=secrets.token_urlsafe(32),
            expires=timezone.now() + datetime.timedelta(hours=1),
            scope=scope,
            resource=[RESOURCE_URI],
        )
        McpTokenLink.objects.create(access_token=access_token, connection=self.connection)
        return access_token.token

    def _mushaf(self, publisher: Publisher) -> Asset:
        return baker.make(Asset, category=CategoryChoice.MUSHAF, publisher=publisher, status=StatusChoice.READY)

    def _report(self, asset: Asset, reporter: User | None = None) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=reporter or self.reporter, asset=asset, description="Page 3 is blurry.", status="pending"
        )

    def _access_request(self, asset: Asset) -> AssetAccessRequest:
        developer = User.objects.create_user(email=f"dev-{secrets.token_hex(4)}@example.com", name="Dev")
        return baker.make(
            AssetAccessRequest,
            developer_user=developer,
            asset=asset,
            status=AssetAccessRequest.StatusChoice.PENDING,
            intended_use="commercial",
            developer_access_reason="For my app.",
        )

    def _make_staff(self) -> None:
        User.objects.filter(pk=self.user.pk).update(is_staff=True)

    def _post(self, message: dict, token: str | None = None, client: Client | None = None):
        return (client or self.client).generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={"authorization": f"Bearer {token or self.token}", "mcp-protocol-version": "2025-11-25"},
        )

    def _call_message(self, name: str, arguments: dict) -> dict:
        # Every tool names its publisher; a test may name another one in arguments.
        arguments = {"publisher_id": self.publisher.id, **arguments}
        return {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": arguments}}

    def _call(self, name: str, arguments: dict) -> dict:
        response = self._post(self._call_message(name, arguments))
        self.assertEqual(200, response.status_code, response.content)
        return response.json()["result"]

    def _ctx(self) -> ToolContext:
        return ToolContext(
            user=User.objects.get(pk=self.user.pk),
            connection=self.connection,
            publisher=self.publisher,
            scopes=frozenset({MCP_SCOPE_READ, MCP_SCOPE_WRITE}),
        )

    # ---- scope and listing ---------------------------------------------------------------------------------

    def test_write_tool_needs_write_scope(self) -> None:
        # Arrange: the user granted read only at consent.
        self.connection.scope = MCP_SCOPE_READ
        self.connection.save(update_fields=["scope"])
        token = self._token(MCP_SCOPE_READ)
        message = self._call_message("update_issue_report", {"report_id": self.report.id, "status": "resolved"})

        # Act
        response = self._post(message, token)

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertTrue(
            response["WWW-Authenticate"].startswith(f'Bearer error="insufficient_scope", scope="{MCP_CHALLENGE_SCOPE}"')
        )
        self.report.refresh_from_db()
        self.assertEqual("pending", self.report.status)
        self.assertFalse(McpToolCall.objects.exists())

    def test_tools_list_where_connection_can_write_should_list_write_tools_with_annotations(self) -> None:
        # Arrange
        message = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}

        # Act
        response = self._post(message)

        # Assert
        # About 20 tools with the recitation upload ones (C17), each with publisher_id (C21).
        self.assertLess(len(response.content), 26 * 1024)
        listed = {tool["name"]: tool for tool in response.json()["result"]["tools"]}
        self.assertLessEqual(WRITE_TOOL_NAMES, set(listed))
        self.assertEqual(
            {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False, "openWorldHint": False},
            listed["update_issue_report"]["annotations"],
        )
        self.assertEqual(
            {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True, "openWorldHint": False},
            listed["decide_access_request"]["annotations"],
        )
        # A decision is final (user decision 2026-12-14), so the client must ask first.
        self.assertIn(
            "This decision is final and cannot be undone in Fanar. Accepting gives the developer access and emails "
            "them. Confirm with the user before calling.",
            listed["decide_access_request"]["description"],
        )
        # So a model whose user may not triage replies instead of retrying a status change the portal refuses.
        self.assertIn(
            "Itqan staff, and publisher members who may edit the report's asset, can change its status; others with "
            "the reply permission can only reply.",
            listed["update_issue_report"]["description"],
        )

    def test_write_tool_where_args_name_a_publisher_outside_the_grant_should_be_refused(self) -> None:
        # Arrange: the user belongs to the other publisher too, but the connection was not granted it.
        self._make_staff()

        # Act
        result = self._call(
            "update_issue_report",
            {"report_id": self.other_report.id, "status": "resolved", "publisher_id": self.other_publisher.id},
        )

        # Assert
        self.assertTrue(result["isError"])
        self.assertEqual(
            f"This connection does not include publisher {self.other_publisher.id}. Call list_my_publishers to see "
            "the publishers it covers.",
            result["content"][0]["text"],
        )
        self.other_report.refresh_from_db()
        self.assertEqual("pending", self.other_report.status)

    # ---- update_issue_report -------------------------------------------------------------------------------

    def test_update_issue_report_changes_status_and_records_history(self) -> None:
        # Arrange: staff may change any report's status.
        self._make_staff()

        # Act
        result = self._call("update_issue_report", {"report_id": self.report.id, "status": "resolved"})

        # Assert
        self.assertFalse(result["isError"], result)
        self.report.refresh_from_db()
        self.assertEqual("resolved", self.report.status)
        latest = self.report.history.order_by("-history_date").first()
        self.assertEqual("resolved", latest.status)
        self.assertEqual(self.user.pk, latest.history_user_id)
        report = result["structuredContent"]["report"]
        self.assertEqual(self.report.id, report["id"])
        self.assertEqual("resolved", report["status"])
        self.assertEqual({"untrusted_text": "Page 3 is blurry.", "truncated": False}, report["description"])
        self.assertNotIn("email", report["reporter"])
        self.assertIsNone(result["structuredContent"]["reply"])
        audit = McpToolCall.objects.get()
        self.assertEqual(("update_issue_report", True, 200), (audit.tool, audit.ok, audit.status))

    def test_update_issue_report_where_member_may_edit_the_asset_should_change_status(self) -> None:
        # Arrange: not staff, but allowed to edit the connection publisher's mushafs, so the portal lets them triage.
        PublisherMember.objects.filter(user=self.user, publisher=self.publisher).update(
            group=admin_group(*PERMISSIONS, PermissionChoice.PORTAL_UPDATE_MUSHAF, publisher=self.publisher)
        )

        # Act
        result = self._call("update_issue_report", {"report_id": self.report.id, "status": "under_review"})

        # Assert
        self.assertFalse(result["isError"], result)
        self.assertEqual("under_review", result["structuredContent"]["report"]["status"])
        self.report.refresh_from_db()
        self.assertEqual("under_review", self.report.status)
        self.assertEqual(self.user.pk, self.report.history.order_by("-history_date").first().history_user_id)

    def test_update_issue_report_reply_adds_comment_as_user(self) -> None:
        # Act: a publisher member (not staff) answers the reporter.
        result = self._call("update_issue_report", {"report_id": self.report.id, "reply": "Fixed in 1.1, thanks."})

        # Assert
        self.assertFalse(result["isError"], result)
        comment = ContentIssueReportComment.objects.get(report=self.report)
        self.assertEqual(self.user.pk, comment.author_id)
        self.assertEqual("Fixed in 1.1, thanks.", comment.body)
        reply = result["structuredContent"]["reply"]
        self.assertEqual(comment.id, reply["id"])
        self.assertEqual({"untrusted_text": "Fixed in 1.1, thanks.", "truncated": False}, reply["body"])
        self.assertIsNone(result["structuredContent"]["report"])

    def test_update_issue_report_where_user_is_not_staff_should_return_portal_error(self) -> None:
        # Arrange
        history_before = self.report.history.count()

        # Act
        result = self._call("update_issue_report", {"report_id": self.report.id, "status": "resolved"})

        # Assert: the portal's own message, and nothing changed.
        self.assertTrue(result["isError"])
        self.assertNotIn("structuredContent", result)
        self.assertIn("You can only update your own issue reports.", result["content"][0]["text"])
        self.assertIn("403", result["content"][0]["text"])
        self.report.refresh_from_db()
        self.assertEqual("pending", self.report.status)
        self.assertEqual(history_before, self.report.history.count())
        self.assertFalse(ContentIssueReportComment.objects.exists())

    def test_update_issue_report_where_portal_ignores_status_should_be_error_and_not_reply(self) -> None:
        # Arrange: a reporter may edit their own pending report, but the portal silently keeps its status.
        own = self._report(self.mushaf, reporter=self.user)

        # Act
        result = self._call("update_issue_report", {"report_id": own.id, "status": "resolved", "reply": "Done."})

        # Assert
        self.assertTrue(result["isError"])
        self.assertEqual(
            f"{self.publisher.name}: The status was not changed: only Itqan staff and publisher members who may edit "
            "the asset can change an issue report's status.",
            result["content"][0]["text"],
        )
        own.refresh_from_db()
        self.assertEqual("pending", own.status)
        self.assertFalse(ContentIssueReportComment.objects.filter(report=own).exists())

    def test_update_issue_report_where_portal_ignores_status_in_arabic_should_say_so_in_arabic(self) -> None:
        # Arrange
        own = self._report(self.mushaf, reporter=self.user)
        message = self._call_message("update_issue_report", {"report_id": own.id, "status": "resolved"})

        # Act
        response = self.client.generic(
            "POST",
            "/mcp/",
            json.dumps(message),
            content_type="application/json",
            headers={
                "authorization": f"Bearer {self.token}",
                "mcp-protocol-version": "2025-11-25",
                "accept-language": "ar",
            },
        )

        # Assert
        result = response.json()["result"]
        self.assertTrue(result["isError"])
        self.assertEqual(
            f"{self.publisher.name}: "
            "لم تتغيّر الحالة: لا يغيّر حالة بلاغ المشكلة إلا فريق إتقان وأعضاء الناشر الذين يحق لهم تعديل الأصل.",
            result["content"][0]["text"],
        )

    def test_update_issue_report_where_reply_fails_after_status_should_say_status_changed(self) -> None:
        # Arrange: a reply of only markup is empty once the portal strips the tags.
        self._make_staff()

        # Act
        result = self._call(
            "update_issue_report", {"report_id": self.report.id, "status": "resolved", "reply": "<b></b>"}
        )

        # Assert
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("The status was changed to resolved, but the reply failed", text)
        self.assertIn("comment_empty", text)
        self.report.refresh_from_db()
        self.assertEqual("resolved", self.report.status)
        self.assertEqual(400, McpToolCall.objects.get().status)

    def test_update_issue_report_where_member_may_triage_but_not_reply_should_change_nothing(self) -> None:
        # Arrange: may view the reports and edit the mushaf (so change its status), but not reply. Asked for both,
        # the tool must refuse before the status is saved, not leave a status change behind a failed reply.
        PublisherMember.objects.filter(user=self.user, publisher=self.publisher).update(
            group=publisher_role(
                self.publisher,
                "Triager",
                PermissionChoice.PORTAL_ACCESS,
                PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS,
                PermissionChoice.PORTAL_UPDATE_MUSHAF,
            )
        )

        # Act
        result = self._call(
            "update_issue_report", {"report_id": self.report.id, "status": "resolved", "reply": "Fixed, thanks."}
        )

        # Assert
        self.assertTrue(result["isError"])
        self.report.refresh_from_db()
        self.assertEqual("pending", self.report.status)
        self.assertFalse(ContentIssueReportComment.objects.filter(report=self.report).exists())

    def test_update_issue_report_where_report_is_another_publishers_should_be_error(self) -> None:
        # Arrange: staff may change any status, but the connection pins one publisher.
        self._make_staff()

        # Act
        result = self._call(
            "update_issue_report", {"report_id": self.other_report.id, "status": "resolved", "reply": "Hi."}
        )

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("404", result["content"][0]["text"])
        self.other_report.refresh_from_db()
        self.assertEqual("pending", self.other_report.status)
        self.assertFalse(ContentIssueReportComment.objects.exists())

    def test_update_issue_report_where_no_change_given_should_be_error(self) -> None:
        # Act
        result = self._call("update_issue_report", {"report_id": self.report.id})

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("status", result["content"][0]["text"])

    # ---- decide_access_request -----------------------------------------------------------------------------

    def test_decide_access_request_reject_with_reason(self) -> None:
        # Arrange
        request = self._access_request(self.mushaf)

        # Act
        result = self._call(
            "decide_access_request", {"request_id": request.id, "decision": "reject", "reason": "Not for resale."}
        )

        # Assert
        self.assertFalse(result["isError"], result)
        request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.REJECTED, request.status)
        self.assertEqual("Not for resale.", request.rejection_reason)
        self.assertEqual(self.user.pk, request.rejected_by_id)
        self.assertEqual(self.user.pk, request.history.order_by("-history_date").first().history_user_id)
        structured = result["structuredContent"]
        self.assertEqual("rejected", structured["status"])
        self.assertEqual({"untrusted_text": "Not for resale.", "truncated": False}, structured["rejection_reason"])
        self.assertEqual({"untrusted_text": "For my app.", "truncated": False}, structured["developer_access_reason"])
        self.assertNotIn("email", structured["developer"])
        self.assertNotIn("rejected_by", structured)

    def test_decide_access_request_accept(self) -> None:
        # Arrange
        request = self._access_request(self.mushaf)

        # Act
        result = self._call("decide_access_request", {"request_id": request.id, "decision": "accept"})

        # Assert
        self.assertFalse(result["isError"], result)
        request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.APPROVED, request.status)
        self.assertEqual(self.user.pk, request.approved_by_id)
        self.assertEqual("approved", result["structuredContent"]["status"])
        self.assertIsNotNone(result["structuredContent"]["approved_at"])

    def test_decide_access_request_other_publishers_request_is_not_found(self) -> None:
        # Arrange: the user is a member of both publishers and may decide requests at both.
        request = self._access_request(self.other_mushaf)

        # Act
        accept = self._call("decide_access_request", {"request_id": request.id, "decision": "accept"})
        reject = self._call("decide_access_request", {"request_id": request.id, "decision": "reject", "reason": "x"})
        missing = self._call("decide_access_request", {"request_id": request.id + 1000, "decision": "accept"})

        # Assert: the same answer as for an id that does not exist.
        for result in (accept, reject):
            self.assertTrue(result["isError"])
            self.assertEqual(missing["content"], result["content"])
        self.assertIn("404", missing["content"][0]["text"])
        request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, request.status)

    def test_decide_access_request_reject_without_reason_is_error(self) -> None:
        # Arrange
        request = self._access_request(self.mushaf)

        # Act
        result = self._call("decide_access_request", {"request_id": request.id, "decision": "reject", "reason": " "})

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("reason", result["content"][0]["text"])
        request.refresh_from_db()
        self.assertEqual(AssetAccessRequest.StatusChoice.PENDING, request.status)

    def test_decide_access_request_where_already_decided_should_return_portal_conflict(self) -> None:
        # Arrange
        request = self._access_request(self.mushaf)
        AssetAccessRequest.objects.filter(pk=request.pk).update(status=AssetAccessRequest.StatusChoice.REJECTED)

        # Act
        result = self._call("decide_access_request", {"request_id": request.id, "decision": "accept"})

        # Assert
        self.assertTrue(result["isError"])
        self.assertIn("409", result["content"][0]["text"])
        self.assertIn("invalid_status", result["content"][0]["text"])

    # ---- rate limit (S12) ----------------------------------------------------------------------------------

    def test_write_rate_limit_separate_from_reads(self) -> None:
        # Arrange
        reply = self._call_message("update_issue_report", {"report_id": self.report.id, "reply": "Looking."})
        read = self._call_message("list_issue_reports", {})

        # Act
        with patch.object(throttle, "MCP_WRITE_RATE_PER_MIN", 1):
            first_write = self._post(reply)
            second_write = self._post(reply)
            read_after = self._post(read)

        # Assert
        self.assertEqual([200, 429, 200], [r.status_code for r in (first_write, second_write, read_after)])
        self.assertTrue(1 <= int(second_write["Retry-After"]) <= 60)
        self.assertEqual(1, ContentIssueReportComment.objects.count())
        self.assertFalse(read_after.json()["result"]["isError"])

    # ---- performance (§3) ----------------------------------------------------------------------------------

    def test_each_write_tool_query_budget(self) -> None:
        # Arrange: each case runs twice on twin objects, once straight through the portal, once as the tool.
        self._make_staff()
        twin_reports = (self.report, self._report(self.mushaf))
        twin_requests = (self._access_request(self.mushaf), self._access_request(self.mushaf))

        def report_calls(report: ContentIssueReport) -> list[tuple[str, str, dict]]:
            return [
                ("PATCH", f"/portal/issue-reports/{report.id}/", {"status": "resolved"}),
                ("POST", f"/portal/issue-reports/{report.id}/comments/", {"body": "Fixed."}),
            ]

        cases = [
            (
                "update_issue_report",
                lambda report: {"report_id": report.id, "status": "resolved", "reply": "Fixed."},
                twin_reports,
                report_calls,
                0,
            ),
            (
                "decide_access_request",
                lambda request: {"request_id": request.id, "decision": "reject", "reason": "No."},
                twin_requests,
                lambda request: [
                    ("POST", f"/portal/access-requests/{request.id}/reject/", {"rejection_reason": "No."})
                ],
                # Ruling 1: the publisher check on the request before the portal call.
                1,
            ),
        ]
        self.assertEqual(WRITE_TOOL_NAMES, {case[0] for case in cases})

        for name, arguments, (portal_target, tool_target), portal_calls, extra in cases:
            with self.subTest(tool=name):
                cache.clear()
                ctx = self._ctx()
                with CaptureQueriesContext(db_connection) as portal_queries:
                    for method, path, body in portal_calls(portal_target):
                        portal = call_portal(ctx, method, path, body=body)
                        self.assertLess(portal.status, 300, portal.data)
                cache.clear()

                # Act / Assert: MCP auth (token, connection), resolving the call's publisher and the audit insert on
                # top of the portal's own queries.
                with CaptureQueriesContext(db_connection) as tool_queries:
                    result = self._call(name, arguments(tool_target))
                self.assertFalse(result["isError"], result)
                self.assertEqual(len(portal_queries) + 4 + extra, len(tool_queries))
