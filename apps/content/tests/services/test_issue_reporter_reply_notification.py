from smtplib import SMTPRecipientsRefused
from unittest.mock import patch

from celery.exceptions import Retry
from django.contrib.auth.models import Group, Permission
from django.core import mail
from django.test import override_settings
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
from apps.content.services.issue_report_notifications import IssueReportNotificationService
from apps.content.tasks import send_issue_reporter_reply_email, send_issue_reporter_reply_email_to
from apps.core.permissions import PermissionChoice
from apps.core.services.email import email_service
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User

_SEND_EMAIL = "apps.content.services.issue_report_notifications.email_service.send_email"


def _role(publisher: Publisher, name: str, *permissions: PermissionChoice) -> Group:
    group = Group.objects.create(name=f"{publisher.pk}:{name}")
    group.permissions.set(Permission.objects.filter(codename__in=[p.value for p in permissions]))
    return group


@override_settings(FRONTEND_BASE_URL="https://fanar.example")
class NotifyReporterRepliedTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Test Publisher", contact_email="")
        self.reporter = baker.make(User, email="reporter@example.com")
        asset = baker.make(
            Asset,
            name="Quran Asset",
            publisher=self.publisher,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter),
            qiraah=baker.make(Qiraah),
            status=StatusChoice.READY,
            license=LicenseChoice.CC0,
        )
        self.report = ContentIssueReport.objects.create(
            reporter=self.reporter, asset=asset, description="The ayah audio is cut short."
        )
        self.comment = ContentIssueReportComment.objects.create(
            report=self.report, author=self.reporter, body="More detail here"
        )
        self.replier = _role(
            self.publisher,
            "replier",
            PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS,
            PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS,
        )
        self.viewer = _role(self.publisher, "viewer", PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS)

    def _member(self, group: Group, publisher=None, status=PublisherMember.StatusChoice.ACTIVE, **user_kwargs) -> User:
        user = baker.make(User, **user_kwargs)
        PublisherMember.objects.create(user=user, publisher=publisher or self.publisher, group=group, status=status)
        return user

    def _recipients(self) -> list[str]:
        return IssueReportNotificationService().reporter_reply_recipients(self.comment.pk)

    def test_reporter_reply_recipients_where_members_differ_should_list_only_those_who_can_reply(self):
        # Arrange
        replier = self._member(self.replier, email="replier@example.com")
        self._member(self.viewer, email="viewer@example.com")
        self._member(self.replier, status=PublisherMember.StatusChoice.PENDING, email="pending@example.com")
        self._member(self.replier, is_active=False, email="inactive@example.com")
        other_publisher = baker.make(Publisher)
        self._member(self.replier, publisher=other_publisher, email="elsewhere@example.com")

        # Act
        recipients = self._recipients()

        # Assert
        self.assertEqual([replier.email], recipients)

    def test_send_reporter_reply_where_called_should_email_only_that_recipient(self):
        # Arrange
        self._member(self.replier, email="replier@example.com")
        self._member(self.replier, email="other@example.com")

        # Act
        with patch(_SEND_EMAIL) as send:
            IssueReportNotificationService().send_reporter_reply(self.comment.pk, "replier@example.com")

        # Assert
        send.assert_called_once()
        kwargs = send.call_args.kwargs
        self.assertEqual(["replier@example.com"], kwargs["recipients"])
        self.assertEqual("emails/issue_reporter_reply.html", kwargs["template"])
        self.assertEqual("The reporter replied to the issue report for Quran Asset", str(kwargs["subject"]))
        context = kwargs["context"]
        self.assertEqual(f"https://fanar.example/admin/issues/{self.report.pk}", context["issue_url"])
        self.assertEqual("Test Publisher", context["publisher_name"])
        self.assertEqual("Quran Asset", context["asset_name"])
        self.assertEqual("More detail here", context["comment_body"])

    def test_reporter_reply_recipients_where_member_holds_reply_directly_should_list_them(self):
        # Arrange
        direct = self._member(self.viewer, email="direct@example.com")
        direct.user_permissions.add(Permission.objects.get(codename=PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS.value))
        global_group = Group.objects.create(name="global-replier")
        global_group.permissions.add(Permission.objects.get(codename=PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS.value))
        via_global = self._member(self.viewer, email="global@example.com")
        via_global.groups.add(global_group)
        self._member(self.viewer, email="viewer@example.com")

        # Act
        recipients = self._recipients()

        # Assert
        self.assertEqual([direct.email, via_global.email], recipients)

    def test_reporter_reply_recipients_where_reporter_is_a_member_should_not_list_them(self):
        # Arrange
        PublisherMember.objects.create(
            user=self.reporter,
            publisher=self.publisher,
            group=self.replier,
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        other = self._member(self.replier, email="replier@example.com")

        # Act
        recipients = self._recipients()

        # Assert
        self.assertEqual([other.email], recipients)

    def test_reporter_reply_recipients_where_nobody_can_reply_should_fall_back_to_contact_email(self):
        # Arrange
        Publisher.objects.filter(pk=self.publisher.pk).update(contact_email="team@publisher.example")
        self._member(self.viewer)

        # Act
        recipients = self._recipients()

        # Assert
        self.assertEqual(["team@publisher.example"], recipients)

    def test_reporter_reply_recipients_where_contact_email_is_the_reporters_should_be_empty(self):
        # Arrange
        Publisher.objects.filter(pk=self.publisher.pk).update(contact_email="Reporter@Example.com")

        # Act
        recipients = self._recipients()

        # Assert
        self.assertEqual([], recipients)

    def test_send_reporter_reply_where_recipient_lost_the_permission_since_should_send_nothing(self):
        # Arrange: queued while they could reply, then moved to a view-only role
        member = self._member(self.replier, email="replier@example.com")
        PublisherMember.objects.filter(user=member).update(group=self.viewer)

        # Act
        with patch(_SEND_EMAIL) as send:
            IssueReportNotificationService().send_reporter_reply(self.comment.pk, "replier@example.com")

        # Assert
        send.assert_not_called()

    def test_reporter_reply_recipients_where_no_recipient_exists_should_be_empty(self):
        # Act
        recipients = self._recipients()

        # Assert
        self.assertEqual([], recipients)

    def test_reporter_reply_recipients_where_comment_is_missing_should_be_empty(self):
        # Act
        recipients = IssueReportNotificationService().reporter_reply_recipients(0)

        # Assert
        self.assertEqual([], recipients)

    def test_send_reporter_reply_where_comment_is_missing_should_send_nothing(self):
        # Act
        with patch(_SEND_EMAIL) as send:
            IssueReportNotificationService().send_reporter_reply(0, "replier@example.com")

        # Assert
        send.assert_not_called()

    def test_send_reporter_reply_where_sent_should_not_expose_the_reporters_address(self):
        # Arrange
        self._member(self.replier, email="replier@example.com")

        # Act
        with patch(_SEND_EMAIL) as send:
            IssueReportNotificationService().send_reporter_reply(self.comment.pk, "replier@example.com")

        # Assert
        self.assertNotIn(self.reporter.email, repr(send.call_args.kwargs["context"]))

    def test_send_reporter_reply_where_email_is_rendered_should_show_reply_and_issue_link(self):
        # Arrange
        self.comment.body = "Line one\nLine <two>"
        self.comment.save()
        self._member(self.replier, email="replier@example.com")

        # Act
        IssueReportNotificationService().send_reporter_reply(self.comment.pk, "replier@example.com")

        # Assert
        self.assertEqual(1, len(mail.outbox))
        message = mail.outbox[0]
        self.assertEqual(["replier@example.com"], message.to)
        html = message.alternatives[0][0]
        self.assertIn("Line &lt;two&gt;", html)
        self.assertIn(f"https://fanar.example/admin/issues/{self.report.pk}", html)
        self.assertIn("Quran Asset", html)

    def test_send_issue_reporter_reply_email_where_one_recipient_fails_should_still_email_the_others_once(self):
        # Arrange
        for address in ("a@example.com", "b@example.com", "c@example.com"):
            self._member(self.replier, email=address)

        def send_email(**kwargs):
            if kwargs["recipients"] == ["b@example.com"]:
                raise SMTPRecipientsRefused({"b@example.com": (550, b"mailbox unavailable")})

        retried = []

        def run_on_worker(comment_id, recipient):
            # Each queued task runs on its own: B's failure stays in B's task, which asks to retry.
            try:
                send_issue_reporter_reply_email_to.apply(args=(comment_id, recipient))
            except Retry:
                retried.append(recipient)

        # Act
        with (
            patch.object(email_service, "send_email", side_effect=send_email) as send,
            patch.object(send_issue_reporter_reply_email_to, "delay", side_effect=run_on_worker),
        ):
            send_issue_reporter_reply_email(self.comment.pk)

        # Assert
        sent_to = [call.kwargs["recipients"] for call in send.call_args_list]
        self.assertEqual([["a@example.com"], ["b@example.com"], ["c@example.com"]], sent_to)
        self.assertEqual(["b@example.com"], retried)
