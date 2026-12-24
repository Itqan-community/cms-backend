from unittest.mock import patch

from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.db import connection
from django.test import override_settings
from django.test.utils import CaptureQueriesContext

from apps.content.models import (
    Asset,
    CategoryChoice,
    ContentIssueReport,
    ContentIssueReportComment,
    Qiraah,
    Reciter,
    StatusChoice,
)
from apps.content.services.issue_report_notifications import IssueReportNotificationService, reporter_report_url
from apps.content.tasks import send_issue_comment_email
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.usage_tracking.models import UsageApp
from apps.users.models import User


def _issue_reader_role(name: str) -> Group:
    """A role that may read and answer the publisher's issue reports."""
    group = Group.objects.create(name=name)
    group.permissions.set(
        Permission.objects.filter(
            codename__in=[PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS, PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS]
        )
    )
    return group


class IssueReportCommentPortalApiTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = Publisher.objects.create(name="Own Publisher")
        self.other_publisher = Publisher.objects.create(name="Other Publisher")
        self.member = User.objects.create_user(email="member@example.com", password="password123", name="Member")
        PublisherMember.objects.create(
            user=self.member,
            publisher=self.publisher,
            group=_issue_reader_role("Own Publisher role"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.reporter = User.objects.create_user(email="reporter@example.com", password="password123", name="Reporter")
        reciter = Reciter.objects.create(name="Test Reciter")
        qiraah = Qiraah.objects.create(name="Test Qiraah")
        self.report = self._report(self._asset(self.publisher, reciter, qiraah))
        self.other_report = self._report(self._asset(self.other_publisher, reciter, qiraah))

    def _asset(self, publisher: Publisher, reciter: Reciter, qiraah: Qiraah) -> Asset:
        return Asset.objects.create(
            name=f"{publisher.name} asset",
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            file_size="10 MB",
            format="mp3",
            reciter=reciter,
            qiraah=qiraah,
        )

    def _report(self, asset: Asset) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=self.reporter, asset=asset, description="The ayah audio is cut short.", status="pending"
        )

    def _url(self, report: ContentIssueReport) -> str:
        return f"/portal/issue-reports/{report.id}/comments/"

    def test_create_issue_report_comment_where_member_posts_on_own_publisher_report_should_store_it(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.post(self._url(self.report), {"body": "  Thanks, <b>fixing</b> it.  "}, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        data = response.json()
        self.assertEqual("Thanks, fixing it.", data["body"])
        self.assertEqual({"id": self.member.id, "name": "Member", "is_reporter": False}, data["author"])
        comment = ContentIssueReportComment.objects.get(id=data["id"])
        self.assertEqual(
            (self.report.id, self.member.id, "Thanks, fixing it."), (comment.report_id, comment.author_id, comment.body)
        )
        self.assertIsNotNone(comment.created_at)

    def test_create_issue_report_comment_where_body_is_only_markup_should_return_400(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.post(self._url(self.report), {"body": " <p> </p> "}, format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("comment_empty", response.json()["error_name"])
        self.assertFalse(ContentIssueReportComment.objects.exists())

    def test_create_issue_report_comment_where_body_exceeds_2000_characters_should_return_400(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.post(self._url(self.report), {"body": "x" * 2001}, format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("comment_too_long", response.json()["error_name"])

    def test_create_issue_report_comment_where_report_is_on_other_publisher_should_return_404(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.post(self._url(self.other_report), {"body": "Not ours."}, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])
        self.assertFalse(ContentIssueReportComment.objects.exists())

    def test_create_issue_report_comment_where_user_is_not_a_member_should_return_404(self):
        # Arrange — the reporter is not a publisher member, so the portal shows them no report
        self.authenticate_user(self.reporter)

        # Act
        response = self.client.post(self._url(self.report), {"body": "Any news?"}, format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_list_issue_report_comments_where_thread_has_comments_should_return_them_oldest_first(self):
        # Arrange
        first = ContentIssueReportComment.objects.create(report=self.report, author=self.member, body="First")
        second = ContentIssueReportComment.objects.create(report=self.report, author=self.reporter, body="Second")
        ContentIssueReportComment.objects.create(report=self.other_report, author=self.reporter, body="Elsewhere")
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(self._url(self.report))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        data = response.json()
        self.assertEqual([first.id, second.id], [row["id"] for row in data])
        self.assertEqual([False, True], [row["author"]["is_reporter"] for row in data])
        self.assertNotIn("email", data[1]["author"])

    def test_list_issue_report_comments_where_author_account_is_deleted_should_keep_comment_without_author(self):
        # Arrange
        leaver = User.objects.create_user(email="leaver@example.com", password="password123")
        comment = ContentIssueReportComment.objects.create(report=self.report, author=leaver, body="Old reply")
        leaver.delete()
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(self._url(self.report))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            [{"id": comment.id, "author": None, "body": "Old reply"}],
            [{k: row[k] for k in ("id", "author", "body")} for row in response.json()],
        )

    def test_list_issue_report_comments_where_report_is_on_other_publisher_should_return_404(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        response = self.client.get(self._url(self.other_report))

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_list_issue_report_comments_where_thread_grows_should_not_add_queries(self):
        # Arrange
        ContentIssueReportComment.objects.create(report=self.report, author=self.member, body="One")
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))
        self.client.get(self._url(self.report))  # warms the X-Tenant publisher cache
        with CaptureQueriesContext(connection) as one_comment:
            self.client.get(self._url(self.report))
        for i in range(5):
            ContentIssueReportComment.objects.create(report=self.report, author=self.reporter, body=f"More {i}")

        # Act
        with CaptureQueriesContext(connection) as six_comments:
            response = self.client.get(self._url(self.report))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(6, len(response.json()))
        self.assertEqual(len(one_comment.captured_queries), len(six_comments.captured_queries))

    def test_create_issue_report_comment_where_member_posts_should_email_the_reporter_after_commit(self):
        # Arrange
        self.authenticate_user(self.member, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        with (
            patch.object(send_issue_comment_email, send_issue_comment_email.delay.__name__) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(self.report), {"body": "We fixed the audio."}, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        delay.assert_called_once_with(response.json()["id"])

    def test_create_issue_report_comment_where_reporter_comments_on_own_report_should_not_email(self):
        # Arrange — the reporter is also a member of the publisher
        PublisherMember.objects.create(
            user=self.reporter,
            publisher=self.publisher,
            group=Group.objects.create(name="Reporter role"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(self.reporter, HTTP_X_TENANT=str(self.publisher.id))

        # Act
        with (
            patch.object(send_issue_comment_email, send_issue_comment_email.delay.__name__) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(self.report), {"body": "Adding a detail."}, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        self.assertTrue(response.json()["author"]["is_reporter"])
        delay.assert_not_called()

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_notify_comment_added_where_comment_exists_should_email_reporter_without_author_address(self):
        # Arrange
        self.reporter.preferred_language = "en"
        self.reporter.save(update_fields=["preferred_language"])
        comment = ContentIssueReportComment.objects.create(
            report=self.report, author=self.member, body="Fixed in the next version."
        )

        # Act
        IssueReportNotificationService().notify_comment_added(comment.id)

        # Assert
        self.assertEqual(1, len(mail.outbox))
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        self.assertEqual(["reporter@example.com"], message.to)
        self.assertEqual("New reply on your issue report for Own Publisher asset", message.subject)
        self.assertIn("Fixed in the next version.", html)
        self.assertIn("Own Publisher", html)
        self.assertIn(f"https://fanar.example/gallery/asset/{self.report.asset_id}", html)
        self.assertIn(f"https://fanar.example/account/reports/{self.report.pk}", html)
        self.assertNotIn("member@example.com", html)

    def test_notify_comment_added_where_comment_is_missing_should_send_nothing(self):
        # Arrange
        missing_id = 999999

        # Act
        IssueReportNotificationService().notify_comment_added(missing_id)

        # Assert
        self.assertEqual(0, len(mail.outbox))

    def _app_report(self, contact_email: str = "") -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            source_app=UsageApp.objects.create(name="Quran Player", slug="quran-player"),
            contact_email=contact_email,
            asset=self.report.asset,
            description="The ayah audio is cut short.",
            status="pending",
        )

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_notify_comment_added_where_report_came_from_an_app_should_email_its_contact_address(self):
        # Arrange
        report = self._app_report(contact_email="listener@example.com")
        comment = ContentIssueReportComment.objects.create(report=report, author=self.member, body="Fixed, thanks.")

        # Act
        IssueReportNotificationService().notify_comment_added(comment.id)

        # Assert
        self.assertEqual(1, len(mail.outbox))
        message = mail.outbox[0]
        html = message.alternatives[0][0]
        self.assertEqual(["listener@example.com"], message.to)
        self.assertIn("Fixed, thanks.", html)
        self.assertIn("Quran Player", html)
        # The app's user has no Fanar account, so the email sends them nowhere on Fanar.
        self.assertNotIn("https://fanar.example", html)

    def test_notify_comment_added_where_app_report_has_no_contact_address_should_send_nothing(self):
        # Arrange
        report = self._app_report()
        comment = ContentIssueReportComment.objects.create(report=report, author=self.member, body="Fixed, thanks.")

        # Act
        IssueReportNotificationService().notify_comment_added(comment.id)

        # Assert
        self.assertEqual(0, len(mail.outbox))

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_notify_status_changed_where_report_came_from_an_app_should_email_its_contact_address_without_a_link(
        self,
    ):
        # Arrange
        report = self._app_report(contact_email="listener@example.com")

        # Act
        IssueReportNotificationService().notify_status_changed(report.id, "pending", "resolved")

        # Assert
        self.assertEqual(1, len(mail.outbox))
        html = mail.outbox[0].alternatives[0][0]
        self.assertEqual(["listener@example.com"], mail.outbox[0].to)
        self.assertIn("Quran Player", html)
        self.assertNotIn("https://fanar.example/issues/", html)

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_notify_status_changed_where_reporter_has_an_account_should_link_to_their_report_page(self):
        # Arrange
        self.reporter.preferred_language = "en"
        self.reporter.save(update_fields=["preferred_language"])

        # Act
        IssueReportNotificationService().notify_status_changed(self.report.id, "pending", "resolved")

        # Assert
        html = mail.outbox[0].alternatives[0][0]
        self.assertIn(f"https://fanar.example/account/reports/{self.report.pk}", html)
        self.assertIn("View your report", html)
        self.assertNotIn("https://fanar.example/issues/", html)

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_notify_status_changed_where_reporter_reads_arabic_should_label_the_link_like_the_comment_email(self):
        # Arrange
        self.reporter.preferred_language = "ar"
        self.reporter.save(update_fields=["preferred_language"])
        comment = ContentIssueReportComment.objects.create(report=self.report, author=self.member, body="Fixed.")

        # Act
        IssueReportNotificationService().notify_status_changed(self.report.id, "pending", "resolved")
        IssueReportNotificationService().notify_comment_added(comment.id)

        # Assert
        status_html, comment_html = (message.alternatives[0][0] for message in mail.outbox)
        self.assertIn("عرض بلاغك", status_html)
        self.assertIn("عرض بلاغك", comment_html)

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_notify_comment_added_where_reporter_is_an_app_end_user_should_not_link_to_a_report_page(self):
        # Arrange
        report = self._app_report(contact_email="listener@example.com")
        comment = ContentIssueReportComment.objects.create(report=report, author=self.member, body="Fixed, thanks.")

        # Act
        IssueReportNotificationService().notify_comment_added(comment.id)

        # Assert
        html = mail.outbox[0].alternatives[0][0]
        self.assertNotIn("/account/reports/", html)
        self.assertNotIn("View your report", html)

    @override_settings(FRONTEND_BASE_URL="https://fanar.example")
    def test_reporter_report_url_where_reporter_is_an_app_end_user_should_be_empty(self):
        # Arrange
        app_report = self._app_report(contact_email="listener@example.com")

        # Act
        account_url = reporter_report_url(self.report)
        app_url = reporter_report_url(app_report)

        # Assert
        self.assertEqual(f"https://fanar.example/account/reports/{self.report.pk}", account_url)
        self.assertEqual("", app_url)
