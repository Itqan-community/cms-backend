from datetime import timedelta
from unittest.mock import patch

from django.core.cache import cache
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    ContentIssueReport,
    ContentIssueReportComment,
    LicenseChoice,
    Qiraah,
    Reciter,
    StatusChoice,
)
from apps.content.repositories.developer_issue_reports import DeveloperIssueReportRepository
from apps.content.tasks import send_issue_reporter_reply_email
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.publishers.tests.group_helpers import member_group
from apps.users.models import User

URL = "/cms-api/developers/issue-reports/"
Status = ContentIssueReport.StatusChoice


class DeveloperIssueReportsTestBase(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Test Publisher")
        self.user = baker.make(User, email="dev@example.com")
        self.other = baker.make(User, email="other@example.com")
        self.asset = self._asset()

    def _asset(self, **kwargs) -> Asset:
        return baker.make(
            Asset,
            publisher=self.publisher,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter),
            qiraah=baker.make(Qiraah),
            status=StatusChoice.READY,
            license=LicenseChoice.CC_BY_SA,
            language="ar",
            **kwargs,
        )

    def _report(self, user=None, asset=None, status=Status.PENDING, **kwargs) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=user or self.user,
            asset=asset or self.asset,
            description=kwargs.pop("description", "The ayah audio is cut short."),
            status=status,
            **kwargs,
        )

    def _comment(self, report, author, body="A note", at=None) -> ContentIssueReportComment:
        comment = ContentIssueReportComment.objects.create(report=report, author=author, body=body)
        if at is not None:
            ContentIssueReportComment.objects.filter(pk=comment.pk).update(created_at=at)
        return comment

    def _member(self, publisher=None) -> User:
        user = baker.make(User)
        PublisherMember.objects.create(
            user=user,
            publisher=publisher or self.publisher,
            group=member_group(),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        return user


class DeveloperIssueReportListTest(DeveloperIssueReportsTestBase):
    def test_list_developer_issue_reports_where_other_users_have_reports_should_return_only_own(self):
        # Arrange
        mine = self._report()
        foreign = self._report(user=self.other)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual([mine.id], [row["id"] for row in body["results"]])
        self.assertNotIn(foreign.id, [row["id"] for row in body["results"]])
        row = body["results"][0]
        self.assertEqual(
            {
                "id": self.asset.id,
                "name": self.asset.name,
                "category": "recitation",
                "publisher_name": "Test Publisher",
            },
            row["asset"],
        )
        self.assertEqual(0, row["comment_count"])
        self.assertFalse(row["awaiting_reply"])

    def test_list_developer_issue_reports_where_no_reports_should_return_empty_page(self):
        # Arrange
        self._report(user=self.other)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        self.assertEqual(200, response.status_code)
        self.assertEqual({"results": [], "count": 0}, response.json())

    def test_list_developer_issue_reports_where_description_is_long_should_cut_it_to_200_characters(self):
        # Arrange
        self._report(description="x" * 500)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(URL)

        # Assert
        self.assertEqual(200, len(response.json()["results"][0]["description"]))

    def test_list_developer_issue_reports_where_last_comment_is_publishers_should_be_awaiting_reply(self):
        # Arrange
        report = self._report()
        member = self._member()
        self._comment(report, self.user, at=timezone.now() - timedelta(hours=3))
        self._comment(report, member, at=timezone.now() - timedelta(hours=1))

        # Act
        self.authenticate_user(self.user)
        row = self.client.get(URL).json()["results"][0]

        # Assert
        self.assertTrue(row["awaiting_reply"])
        self.assertEqual(2, row["comment_count"])

    def test_list_developer_issue_reports_where_reporter_replied_last_should_not_be_awaiting_reply(self):
        # Arrange
        report = self._report()
        member = self._member()
        self._comment(report, member, at=timezone.now() - timedelta(hours=3))
        self._comment(report, self.user, at=timezone.now() - timedelta(hours=1))

        # Act
        self.authenticate_user(self.user)
        row = self.client.get(URL).json()["results"][0]

        # Assert
        self.assertFalse(row["awaiting_reply"])

    def test_list_developer_issue_reports_where_report_is_closed_should_not_be_awaiting_reply(self):
        # Arrange
        report = self._report(status=Status.RESOLVED)
        self._comment(report, self._member())

        # Act
        self.authenticate_user(self.user)
        row = self.client.get(URL).json()["results"][0]

        # Assert
        self.assertFalse(row["awaiting_reply"])

    def test_list_developer_issue_reports_where_comments_exist_should_order_by_last_activity(self):
        # Arrange
        now = timezone.now()
        quiet = self._report()
        busy = self._report()
        newest = self._report()
        ContentIssueReport.objects.filter(pk=quiet.pk).update(created_at=now - timedelta(days=5))
        ContentIssueReport.objects.filter(pk=busy.pk).update(created_at=now - timedelta(days=10))
        ContentIssueReport.objects.filter(pk=newest.pk).update(created_at=now - timedelta(days=2))
        self._comment(busy, self._member(), at=now - timedelta(minutes=5))

        # Act
        self.authenticate_user(self.user)
        rows = self.client.get(URL).json()["results"]

        # Assert
        self.assertEqual([busy.id, newest.id, quiet.id], [row["id"] for row in rows])
        self.assertGreater(rows[0]["last_activity_at"], rows[1]["last_activity_at"])

    def test_list_developer_issue_reports_where_status_filter_given_should_return_matching_only(self):
        # Arrange
        pending = self._report(status=Status.PENDING)
        self._report(status=Status.RESOLVED)

        # Act
        self.authenticate_user(self.user)
        body = self.client.get(URL, {"status": "pending"}).json()

        # Assert
        self.assertEqual([pending.id], [row["id"] for row in body["results"]])
        self.assertEqual(1, body["count"])

    def test_list_developer_issue_reports_where_context_given_should_return_context_label(self):
        # Arrange
        self._report(context={"surah": 2, "ayah": 255})

        # Act
        self.authenticate_user(self.user)
        row = self.client.get(URL).json()["results"][0]

        # Assert
        self.assertIn("255", row["context_label"])

    def test_list_developer_issue_reports_where_rows_grow_should_keep_query_count_constant(self):
        # Arrange
        member = self._member()

        def add_reports(count: int) -> None:
            for _ in range(count):
                report = self._report(asset=self._asset())
                self._comment(report, member)
                self._comment(report, self.user)

        add_reports(3)
        self.authenticate_user(self.user)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(200, self.client.get(URL).status_code)
        add_reports(7)

        # Act
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(URL)

        # Assert
        self.assertEqual(10, response.json()["count"])
        self.assertEqual(len(small), len(large))

    def test_list_developer_issue_reports_where_unauthenticated_should_return_401(self):
        # Act
        response = self.client.get(URL)

        # Assert
        self.assertEqual(401, response.status_code)


class DeveloperIssueReportDetailTest(DeveloperIssueReportsTestBase):
    def test_get_developer_issue_report_where_report_belongs_to_another_user_should_return_404(self):
        # Arrange
        foreign = self._report(user=self.other)

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"{URL}{foreign.id}/")

        # Assert
        self.assertEqual(404, response.status_code)
        self.assertEqual("report_not_found", response.json()["error_name"])

    def test_get_developer_issue_report_where_thread_has_authors_should_label_each_author(self):
        # Arrange
        report = self._report(description="d" * 300)
        member = self._member()
        staff = baker.make(User, is_staff=True)
        now = timezone.now()
        mine = self._comment(report, self.user, "from me", at=now - timedelta(hours=3))
        publisher_reply = self._comment(report, member, "from publisher", at=now - timedelta(hours=2))
        staff_reply = self._comment(report, staff, "from staff", at=now - timedelta(hours=1))

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"{URL}{report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(300, len(body["description"]))
        self.assertEqual([mine.id, publisher_reply.id, staff_reply.id], [c["id"] for c in body["comments"]])
        self.assertEqual(
            [(True, None), (False, "Test Publisher"), (False, "Fanar")],
            [(c["is_mine"], c["author_label"]) for c in body["comments"]],
        )
        self.assertTrue(body["awaiting_reply"])
        self.assertEqual(3, body["comment_count"])

    def test_get_developer_issue_report_where_author_left_or_pending_member_should_label_publisher(self):
        # Arrange
        report = self._report()
        former = self._member()
        PublisherMember.objects.filter(user=former).delete()  # removed from the publisher
        pending = self._member()
        PublisherMember.objects.filter(user=pending).update(status=PublisherMember.StatusChoice.PENDING)
        staff_member = baker.make(User, is_staff=True)
        PublisherMember.objects.create(
            user=staff_member,
            publisher=self.publisher,
            group=member_group(),
            status=PublisherMember.StatusChoice.PENDING,
        )
        now = timezone.now()
        for i, author in enumerate((former, pending, staff_member)):
            self._comment(report, author, at=now - timedelta(hours=3 - i))

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"{URL}{report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["Test Publisher"] * 3, [c["author_label"] for c in response.json()["comments"]])

    def test_get_developer_issue_report_where_arabic_and_staff_replied_should_label_staff_in_arabic(self):
        # Arrange
        report = self._report()
        self._comment(report, baker.make(User, is_staff=True))

        # Act
        self.authenticate_user(self.user, language="ar")
        response = self.client.get(f"{URL}{report.id}/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("فنار", response.json()["comments"][0]["author_label"])

    def test_get_developer_issue_report_where_comments_grow_should_keep_query_count_constant(self):
        # Arrange
        report = self._report()
        member = self._member()
        self._comment(report, member)
        self._comment(report, self.user)
        self.authenticate_user(self.user)
        with CaptureQueriesContext(connection) as small:
            self.assertEqual(200, self.client.get(f"{URL}{report.id}/").status_code)
        for _ in range(8):
            self._comment(report, self._member())
            self._comment(report, self.user)

        # Act
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(f"{URL}{report.id}/")

        # Assert
        self.assertEqual(18, len(response.json()["comments"]))
        self.assertEqual(len(small), len(large))


class DeveloperIssueReportReplyTest(DeveloperIssueReportsTestBase):
    def setUp(self):
        super().setUp()
        cache.clear()

    def _url(self, report) -> str:
        return f"{URL}{report.id}/comments/"

    def _post_reply(self, report, body):
        with (
            patch.object(send_issue_reporter_reply_email, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(report), {"body": body}, format="json")
        self.assertEqual(201, response.status_code, response.content)
        return delay

    def test_create_developer_issue_report_comment_where_replied_twice_within_10_minutes_should_email_once(self):
        # Arrange
        report = self._report(status=Status.UNDER_REVIEW)
        other_report = self._report(status=Status.PENDING)
        self.authenticate_user(self.user)

        # Act
        first = self._post_reply(report, "First detail")
        second = self._post_reply(report, "Second detail")
        other = self._post_reply(other_report, "About another asset")

        # Assert
        first_comment, second_comment = ContentIssueReportComment.objects.filter(report=report).order_by("id")
        self.assertEqual("Second detail", second_comment.body)
        first.assert_called_once_with(first_comment.pk)
        second.assert_not_called()
        other.assert_called_once()

    def test_create_developer_issue_report_comment_where_email_enqueue_failed_should_email_the_next_reply(self):
        # Arrange
        report = self._report(status=Status.UNDER_REVIEW)
        self.authenticate_user(self.user)
        with (
            patch.object(send_issue_reporter_reply_email, "delay", side_effect=ConnectionError("broker down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            first = self.client.post(self._url(report), {"body": "First detail"}, format="json")

        # Act
        delay = self._post_reply(report, "Second detail")

        # Assert
        self.assertEqual(201, first.status_code)
        delay.assert_called_once_with(ContentIssueReportComment.objects.filter(report=report).latest("id").pk)

    def test_create_developer_issue_report_comment_where_10_minutes_passed_should_email_again(self):
        # Arrange
        report = self._report(status=Status.UNDER_REVIEW)
        self.authenticate_user(self.user)
        self._post_reply(report, "First detail")
        cache.delete(f"developer-issue-reports:reply-email:{report.id}")  # what the 10-minute expiry does

        # Act
        delay = self._post_reply(report, "Second detail")

        # Assert
        delay.assert_called_once_with(ContentIssueReportComment.objects.filter(report=report).latest("id").pk)

    def test_create_developer_issue_report_comment_where_report_is_open_should_store_it_and_enqueue_email(self):
        # Arrange
        report = self._report(status=Status.UNDER_REVIEW)

        # Act
        self.authenticate_user(self.user)
        with (
            patch.object(send_issue_reporter_reply_email, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(report), {"body": "Here is more detail"}, format="json")

        # Assert
        self.assertEqual(201, response.status_code, response.content)
        body = response.json()
        self.assertEqual("Here is more detail", body["body"])
        self.assertTrue(body["is_mine"])
        self.assertIsNone(body["author_label"])
        comment = ContentIssueReportComment.objects.get(report=report)
        self.assertEqual(self.user.pk, comment.author_id)
        delay.assert_called_once_with(comment.pk)

    def test_create_developer_issue_report_comment_where_report_is_resolved_should_return_409(self):
        # Arrange
        report = self._report(status=Status.RESOLVED)

        # Act
        self.authenticate_user(self.user)
        with (
            patch.object(send_issue_reporter_reply_email, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(report), {"body": "Still broken"}, format="json")

        # Assert
        self.assertEqual(409, response.status_code)
        self.assertEqual("report_closed", response.json()["error_name"])
        self.assertFalse(ContentIssueReportComment.objects.filter(report=report).exists())
        delay.assert_not_called()

    def test_create_developer_issue_report_comment_where_closed_before_the_lock_should_return_409(self):
        # Arrange
        report = self._report(status=Status.PENDING)
        lock_status = DeveloperIssueReportRepository.lock_status

        def close_then_lock(repo, user, report_id):
            # A publisher closes the report after the first read, before the locked re-read.
            ContentIssueReport.objects.filter(pk=report_id).update(status=Status.RESOLVED)
            return lock_status(repo, user, report_id)

        # Act
        self.authenticate_user(self.user)
        with (
            patch.object(DeveloperIssueReportRepository, "lock_status", autospec=True, side_effect=close_then_lock),
            patch.object(send_issue_reporter_reply_email, "delay") as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(report), {"body": "Still broken"}, format="json")

        # Assert
        self.assertEqual(409, response.status_code)
        self.assertEqual("report_closed", response.json()["error_name"])
        self.assertFalse(ContentIssueReportComment.objects.filter(report=report).exists())
        delay.assert_not_called()

    def test_create_developer_issue_report_comment_where_report_is_dismissed_should_return_409(self):
        # Arrange
        report = self._report(status=Status.DISMISSED)

        # Act
        self.authenticate_user(self.user)
        response = self.client.post(self._url(report), {"body": "Still broken"}, format="json")

        # Assert
        self.assertEqual(409, response.status_code)
        self.assertEqual("report_closed", response.json()["error_name"])

    def test_create_developer_issue_report_comment_where_body_is_blank_should_return_400(self):
        # Arrange
        report = self._report()

        # Act
        self.authenticate_user(self.user)
        response = self.client.post(self._url(report), {"body": "   "}, format="json")

        # Assert
        self.assertEqual(400, response.status_code)
        self.assertEqual("comment_empty", response.json()["error_name"])

    def test_create_developer_issue_report_comment_where_body_is_too_long_should_return_400(self):
        # Arrange
        report = self._report()

        # Act
        self.authenticate_user(self.user)
        response = self.client.post(self._url(report), {"body": "x" * 2001}, format="json")

        # Assert
        self.assertEqual(400, response.status_code)
        self.assertEqual("comment_too_long", response.json()["error_name"])

    def test_create_developer_issue_report_comment_where_report_belongs_to_another_user_should_return_404(self):
        # Arrange
        foreign = self._report(user=self.other)

        # Act
        self.authenticate_user(self.user)
        response = self.client.post(self._url(foreign), {"body": "Hello"}, format="json")

        # Assert
        self.assertEqual(404, response.status_code)
        self.assertEqual("report_not_found", response.json()["error_name"])
        self.assertFalse(ContentIssueReportComment.objects.filter(report=foreign).exists())
