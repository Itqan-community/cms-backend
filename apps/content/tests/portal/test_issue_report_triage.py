from unittest.mock import patch

from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetTemplateChoice,
    CategoryChoice,
    ContentIssueReport,
    Qiraah,
    Reciter,
    StatusChoice,
)
from apps.content.tasks import send_issue_status_update_email
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.publishers.tests.services.test_effective_permissions import join, role
from apps.users.models import User


class IssueReportTriageTests(BaseTestCase):
    """``PATCH /portal/issue-reports/{id}/`` status: staff, or a member who may edit the asset at its publisher."""

    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Own Publisher")
        self.other_publisher = baker.make(Publisher, name="Other Publisher")
        self.reporter = User.objects.create_user(email="triage-reporter@example.com", name="Reporter")
        self.recitation = self._asset(self.publisher, CategoryChoice.RECITATION)
        self.report = self._report(self.recitation)

    def _asset(self, publisher: Publisher, category: str) -> Asset:
        extra = (
            {"reciter": baker.make(Reciter, name="R"), "qiraah": baker.make(Qiraah, name="Q")}
            if category == CategoryChoice.RECITATION
            else {"template": AssetTemplateChoice.AYAH}
        )
        return Asset.objects.create(
            name=f"{category} asset", publisher=publisher, status=StatusChoice.READY, category=category, **extra
        )

    def _report(self, asset: Asset) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=self.reporter, asset=asset, description="The ayah starts too late.", status="pending"
        )

    def _member(self, email: str, publisher: Publisher, *permissions: PermissionChoice, can_view: bool = True) -> User:
        """A member of ``publisher`` with ``permissions``; triaging needs to see the reports, so they may view them."""
        user = User.objects.create_user(email=email, name="Member")
        view = (PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS,) if can_view else ()
        join(user, publisher, role(publisher, PermissionChoice.PORTAL_ACCESS, *view, *permissions))
        return user

    def _patch(self, report: ContentIssueReport, body: dict, tenant: Publisher):
        with (
            patch.object(send_issue_status_update_email, send_issue_status_update_email.delay.__name__) as email,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/portal/issue-reports/{report.id}/", body, format="json", headers={"x-tenant": str(tenant.id)}
            )
        return response, email

    def test_update_issue_report_where_member_may_update_the_recitation_should_change_status(self):
        # Arrange
        editor = self._member("triage-editor@example.com", self.publisher, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.authenticate_user(editor)

        # Act
        response, email = self._patch(self.report, {"status": "resolved"}, self.publisher)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("resolved", response.json()["status"])
        self.report.refresh_from_db()
        self.assertEqual("resolved", self.report.status)
        email.assert_called_once_with(self.report.id, "pending", "resolved")

    def test_update_issue_report_where_member_may_update_text_assets_should_change_status(self):
        # Arrange
        report = self._report(self._asset(self.publisher, CategoryChoice.TEXT))
        editor = self._member("triage-text@example.com", self.publisher, PermissionChoice.PORTAL_UPDATE_TEXT_ASSET)
        self.authenticate_user(editor)

        # Act
        response, _ = self._patch(report, {"status": "under_review"}, self.publisher)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("under_review", response.json()["status"])

    def test_update_issue_report_where_editor_cannot_view_issue_reports_should_404_and_show_nothing(self):
        # Arrange: may edit the recitation but not view its reports. Neither a status change nor an empty PATCH
        # may change the report or return its contents (GET answers 404 for this user too).
        editor = self._member(
            "triage-blind@example.com", self.publisher, PermissionChoice.PORTAL_UPDATE_RECITATION, can_view=False
        )
        self.authenticate_user(editor)

        for body in ({"status": "resolved"}, {}):
            with self.subTest(body=body):
                # Act
                response, email = self._patch(self.report, body, self.publisher)

                # Assert
                self.assertEqual(404, response.status_code, response.content)
                self.assertNotIn(self.report.description, response.content.decode())
                email.assert_not_called()
        self.report.refresh_from_db()
        self.assertEqual("pending", self.report.status)

    def test_update_issue_report_where_member_lacks_edit_permission_should_403(self):
        # Arrange
        reader = self._member("triage-reader@example.com", self.publisher, PermissionChoice.PORTAL_READ_RECITATION)
        self.authenticate_user(reader)

        # Act
        response, email = self._patch(self.report, {"status": "resolved"}, self.publisher)

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.report.refresh_from_db()
        self.assertEqual("pending", self.report.status)
        email.assert_not_called()

    def test_update_issue_report_where_edit_permission_is_at_another_publisher_should_403(self):
        # Arrange (an editor at the other publisher; at the report's own they may only view the reports)
        user = self._member(
            "triage-elsewhere@example.com", self.other_publisher, PermissionChoice.PORTAL_UPDATE_RECITATION
        )
        join(
            user,
            self.publisher,
            role(self.publisher, PermissionChoice.PORTAL_ACCESS, PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS),
        )
        self.authenticate_user(user)

        # Act
        response, _ = self._patch(self.report, {"status": "dismissed"}, self.publisher)

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.report.refresh_from_db()
        self.assertEqual("pending", self.report.status)

    def test_update_issue_report_where_report_is_on_another_publishers_asset_should_404(self):
        # Arrange
        editor = self._member(
            "triage-outsider@example.com", self.other_publisher, PermissionChoice.PORTAL_UPDATE_RECITATION
        )
        self.authenticate_user(editor)

        # Act
        response, _ = self._patch(self.report, {"status": "resolved"}, self.other_publisher)

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_update_issue_report_where_editor_changes_description_of_others_report_should_403(self):
        # Arrange (triage covers the status only; the text stays the reporter's)
        editor = self._member("triage-text-edit@example.com", self.publisher, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.authenticate_user(editor)

        # Act
        response, _ = self._patch(self.report, {"description": "Rewritten by the publisher."}, self.publisher)

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_update_issue_report_where_staff_changes_status_should_still_work(self):
        # Arrange
        staff = User.objects.create_user(email="triage-staff@example.com", name="Staff", is_staff=True)
        self.authenticate_user(staff)

        # Act
        response, _ = self._patch(self.report, {"status": "resolved"}, self.publisher)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("resolved", response.json()["status"])

    def test_update_issue_report_where_status_email_cannot_be_queued_should_still_save_and_return_200(self):
        # Arrange
        editor = self._member("triage-broker@example.com", self.publisher, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.authenticate_user(editor)

        # Act
        with (
            patch.object(
                send_issue_status_update_email,
                send_issue_status_update_email.delay.__name__,
                side_effect=RuntimeError("broker down"),
            ) as email,
            self.assertLogs("django.test", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.patch(
                f"/portal/issue-reports/{self.report.id}/",
                {"status": "resolved"},
                format="json",
                headers={"x-tenant": str(self.publisher.id)},
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("resolved", response.json()["status"])
        self.report.refresh_from_db()
        self.assertEqual("resolved", self.report.status)
        email.assert_called_once_with(self.report.id, "pending", "resolved")
