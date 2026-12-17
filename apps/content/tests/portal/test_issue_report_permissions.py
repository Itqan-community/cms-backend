"""Who may read and answer issue reports in the portal.

Members need ``portal_view_issue_reports`` at the selected publisher (``X-Tenant``) to read its
reports and ``portal_reply_issue_reports`` to comment on them. A reporter always reads, comments on,
edits and deletes (while pending) their own report, whatever their role. Staff need neither.
"""

from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import Asset, CategoryChoice, ContentIssueReport, ContentIssueReportComment, StatusChoice
from apps.content.tasks import send_issue_comment_email
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.publishers.tests.group_helpers import publisher_role
from apps.publishers.tests.services.test_effective_permissions import join
from apps.users.models import User

P = PermissionChoice


class IssueReportPermissionTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Own Publisher")
        self.other_publisher = baker.make(Publisher, name="Other Publisher")
        self.asset = self._asset(self.publisher)
        self.consumer = User.objects.create_user(email="consumer@example.com", name="Consumer")
        self.viewer = self._member("viewer@example.com", P.PORTAL_VIEW_ISSUE_REPORTS)
        self.replier = self._member("replier@example.com", P.PORTAL_VIEW_ISSUE_REPORTS, P.PORTAL_REPLY_ISSUE_REPORTS)
        self.editor = self._member("editor@example.com", P.PORTAL_READ_MUSHAF)
        self.consumer_report = self._report(self.consumer)
        self.editor_report = self._report(self.editor)

    @staticmethod
    def _asset(publisher: Publisher) -> Asset:
        return Asset.objects.create(
            name=f"{publisher.name} mushaf",
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.MUSHAF,
        )

    def _member(self, email: str, *permissions: PermissionChoice) -> User:
        user = User.objects.create_user(email=email, name=email.split("@")[0])
        join(user, self.publisher, publisher_role(self.publisher, email, P.PORTAL_ACCESS, *permissions))
        return user

    def _report(self, reporter: User, asset: Asset | None = None) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=reporter, asset=asset or self.asset, description="Page 3 is missing a line.", status="pending"
        )

    def _select(self, user: User, publisher: Publisher | None = None) -> None:
        publisher = publisher or self.publisher
        self.authenticate_user(user, HTTP_X_TENANT=str(publisher.id))

    def _comment(self, report: ContentIssueReport, body: str = "We are on it."):
        with (
            patch.object(send_issue_comment_email, send_issue_comment_email.delay.__name__) as email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(f"/portal/issue-reports/{report.id}/comments/", {"body": body}, format="json")
        return response, email

    @staticmethod
    def _ids(response) -> set[int]:
        return {row["id"] for row in response.json()["results"]}

    # --- list ---

    def test_list_issue_reports_where_member_may_view_should_return_every_report_of_the_publisher(self):
        # Arrange
        self._select(self.viewer)

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({self.consumer_report.id, self.editor_report.id}, self._ids(response))

    def test_list_issue_reports_where_member_may_not_view_should_return_only_their_own_reports(self):
        # Arrange
        self._select(self.editor)

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual({self.editor_report.id}, self._ids(response))

    def test_list_issue_reports_where_view_is_held_at_another_publisher_should_return_only_own_reports(self):
        # Arrange — the editor may view reports at the other publisher, not at the selected one
        join(
            self.editor,
            self.other_publisher,
            publisher_role(self.other_publisher, "Viewer", P.PORTAL_VIEW_ISSUE_REPORTS),
        )
        self._select(self.editor)

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual({self.editor_report.id}, self._ids(response))

    def test_list_issue_reports_where_viewer_sends_no_tenant_should_return_only_own_reports(self):
        # Arrange — without X-Tenant no publisher role applies
        self.authenticate_user(self.viewer)

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(set(), self._ids(response))

    def test_list_issue_reports_where_staff_holds_no_permission_should_return_every_report(self):
        # Arrange
        staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        self.authenticate_user(staff)

        # Act
        response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual({self.consumer_report.id, self.editor_report.id}, self._ids(response))

    def test_list_issue_reports_where_page_grows_should_not_add_queries(self):
        # Arrange
        self._select(self.editor)
        self.client.get("/portal/issue-reports/")  # warm the per-process caches
        with CaptureQueriesContext(connection) as one_row:
            self.client.get("/portal/issue-reports/")
        for _ in range(5):
            self._report(self.editor)

        # Act
        with CaptureQueriesContext(connection) as six_rows:
            response = self.client.get("/portal/issue-reports/")

        # Assert
        self.assertEqual(6, response.json()["count"])
        self.assertEqual(len(one_row), len(six_rows))

    # --- retrieve ---

    def test_get_issue_report_where_member_may_not_view_others_report_should_return_404(self):
        # Arrange
        self._select(self.editor)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.consumer_report.id}/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_get_issue_report_where_reporter_may_not_view_should_return_their_own_report(self):
        # Arrange
        self._select(self.editor)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.editor_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(self.editor_report.id, response.json()["id"])

    def test_get_issue_report_where_member_may_view_should_return_others_report(self):
        # Arrange
        self._select(self.viewer)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.consumer_report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_get_issue_report_where_reporter_is_not_a_member_should_return_404_as_before(self):
        # Arrange — a consumer who reported from the gallery has no portal view of their reports
        self.authenticate_user(self.consumer)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.consumer_report.id}/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    # --- comments ---

    def test_list_issue_report_comments_where_member_may_not_view_others_report_should_return_404(self):
        # Arrange
        self._select(self.editor)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.consumer_report.id}/comments/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_list_issue_report_comments_where_reporter_may_not_view_should_return_their_thread(self):
        # Arrange
        comment = ContentIssueReportComment.objects.create(report=self.editor_report, author=self.replier, body="Hi")
        self._select(self.editor)

        # Act
        response = self.client.get(f"/portal/issue-reports/{self.editor_report.id}/comments/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([comment.id], [row["id"] for row in response.json()])

    def test_create_issue_report_comment_where_member_may_only_view_should_return_403(self):
        # Arrange
        self._select(self.viewer)

        # Act
        response, email = self._comment(self.consumer_report)

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.assertFalse(ContentIssueReportComment.objects.exists())
        email.assert_not_called()

    def test_create_issue_report_comment_where_member_may_not_view_others_report_should_return_404(self):
        # Arrange
        self._select(self.editor)

        # Act
        response, email = self._comment(self.consumer_report)

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])
        email.assert_not_called()

    def test_create_issue_report_comment_where_member_may_reply_should_store_it_and_email_reporter(self):
        # Arrange
        self._select(self.replier)

        # Act
        response, email = self._comment(self.consumer_report)

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        email.assert_called_once_with(response.json()["id"])

    def test_create_issue_report_comment_where_reporter_may_not_view_should_comment_on_own_report(self):
        # Arrange
        self._select(self.editor)

        # Act
        response, email = self._comment(self.editor_report, "Any news on this?")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        self.assertTrue(response.json()["author"]["is_reporter"])
        email.assert_not_called()

    def test_create_issue_report_comment_where_viewer_is_the_reporter_should_comment_without_reply_right(self):
        # Arrange
        own = self._report(self.viewer)
        self._select(self.viewer)

        # Act
        response, _email = self._comment(own)

        # Assert
        self.assertEqual(201, response.status_code, response.content)

    def test_create_issue_report_comment_where_staff_holds_no_permission_should_store_it(self):
        # Arrange
        staff = User.objects.create_user(email="staff@example.com", is_staff=True)
        self._select(staff)

        # Act
        response, _email = self._comment(self.consumer_report)

        # Assert
        self.assertEqual(201, response.status_code, response.content)

    # --- the reporter's own edits stay open ---

    def test_update_issue_report_where_reporter_may_not_view_should_edit_own_pending_report(self):
        # Arrange
        self._select(self.editor)

        # Act
        response = self.client.patch(
            f"/portal/issue-reports/{self.editor_report.id}/",
            {"description": "Page 3 misses two lines."},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.editor_report.refresh_from_db()
        self.assertEqual("Page 3 misses two lines.", self.editor_report.description)

    def test_delete_issue_report_where_reporter_may_not_view_should_delete_own_pending_report(self):
        # Arrange
        self._select(self.editor)

        # Act
        response = self.client.delete(f"/portal/issue-reports/{self.editor_report.id}/")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertFalse(ContentIssueReport.objects.filter(id=self.editor_report.id).exists())
