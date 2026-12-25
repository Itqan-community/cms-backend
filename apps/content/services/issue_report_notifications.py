from __future__ import annotations

import logging

from django.conf import settings
from django.utils.functional import lazy
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _

from apps.content.models import ContentIssueReport, ContentIssueReportComment
from apps.content.services.issue_context import format_issue_context
from apps.core.permissions import PermissionChoice
from apps.core.services.email import email_service
from apps.publishers.services.effective_permissions import members_holding

logger = logging.getLogger(__name__)


def _app_name(report: ContentIssueReport) -> str:
    """The app a report came through, for the email's wording; empty for a report made on Fanar."""
    if report.reporter_id is not None or report.source_app is None:
        return ""
    return report.source_app.name


def reporter_report_url(report: ContentIssueReport) -> str:
    """The reporter's own report page; empty for an app's end user, who has no Fanar account."""
    if report.reporter_id is None:
        return ""
    portal_base = getattr(settings, "FRONTEND_BASE_URL", "").rstrip("/")
    return f"{portal_base}/account/reports/{report.pk}"


class IssueReportNotificationService:
    def notify_status_changed(self, report_id: int, old_status: str, new_status: str) -> None:
        try:
            report = ContentIssueReport.objects.select_related("reporter", "source_app", "asset").get(pk=report_id)
        except ContentIssueReport.DoesNotExist:
            logger.warning(f"ContentIssueReport not found, skipping email [report_id={report_id}]")
            return

        reporter_email = report.reply_email
        if not reporter_email:
            logger.info(f"Report has no reply address, skipping [report_id={report_id}]")
            return

        old_label = ContentIssueReport.StatusChoice(old_status).label
        new_label = ContentIssueReport.StatusChoice(new_status).label
        asset_name = report.asset.name if report.asset else f"Issue #{report_id}"

        email_service.send_email(
            subject=format_lazy(
                _("Your issue status has been updated: {old_status} → {new_status}"),
                old_status=old_label,
                new_status=new_label,
            ),
            recipients=[reporter_email],
            template="emails/issue_status_update.html",
            context={
                "report_id": report_id,
                "asset_name": asset_name,
                # Lazy, so it renders in each recipient's language.
                "context_label": lazy(format_issue_context, str)(report.context) if report.context else "",
                "old_status": old_label,
                "new_status": new_label,
                "issue_url": reporter_report_url(report),
                "app_name": _app_name(report),
            },
        )
        logger.info(
            f"Issue status notification sent [report_id={report_id}, recipient={reporter_email}, {old_status!r} -> {new_status!r}]"
        )

    def notify_comment_added(self, comment_id: int) -> None:
        """Email a new comment to the reporter; the publisher never sees their address."""
        try:
            comment = ContentIssueReportComment.objects.select_related(
                "report__reporter", "report__source_app", "report__asset__publisher"
            ).get(pk=comment_id)
        except ContentIssueReportComment.DoesNotExist:
            logger.warning(f"ContentIssueReportComment not found, skipping email [comment_id={comment_id}]")
            return

        report = comment.report
        reporter_email = report.reply_email
        if not reporter_email:
            logger.info(f"Report has no reply address, skipping [report_id={report.pk}, comment_id={comment_id}]")
            return

        asset = report.asset
        asset_name = asset.name if asset else f"Issue #{report.pk}"
        portal_base = getattr(settings, "FRONTEND_BASE_URL", "").rstrip("/")

        email_service.send_email(
            subject=format_lazy(_("New reply on your issue report for {asset_name}"), asset_name=asset_name),
            recipients=[reporter_email],
            template="emails/issue_comment.html",
            context={
                "report_id": report.pk,
                "publisher_name": asset.publisher.name if asset else "",
                "asset_name": asset_name,
                "context_label": lazy(format_issue_context, str)(report.context) if report.context else "",
                "comment_body": comment.body,
                "asset_url": f"{portal_base}/gallery/asset/{asset.pk}" if asset else portal_base,
                "report_url": reporter_report_url(report),
                "app_name": _app_name(report),
            },
        )
        logger.info(f"Issue comment notification sent [report_id={report.pk}, comment_id={comment_id}]")

    def reporter_reply_recipients(self, comment_id: int) -> list[str]:
        """Who gets the reporter's reply: the publisher's members who can answer issue reports.

        Falls back to the publisher's contact address when no member can; the reporter's own
        address is never included. Each address is then sent on its own (``send_reporter_reply``)
        so one bad mailbox neither blocks nor duplicates the others.
        """
        comment = self._reporter_reply(comment_id)
        if comment is None:
            return []
        recipients = self._recipients_of(comment)
        if not recipients:
            logger.warning(
                f"No publisher recipient for the reporter's reply, skipping [report_id={comment.report_id}, "
                f"comment_id={comment_id}]"
            )
        return recipients

    def send_reporter_reply(self, comment_id: int, recipient: str) -> None:
        """Email the reporter's reply to one publisher recipient, if they still are one.

        Checked again at send time: membership, permission or an address may change while the
        task waits in the queue or between retries.
        """
        comment = self._reporter_reply(comment_id)
        if comment is None:
            return
        report = comment.report
        if recipient not in self._recipients_of(comment):
            logger.info(
                f"Recipient no longer gets this reply, skipping [report_id={report.pk}, comment_id={comment_id}]"
            )
            return
        asset = report.asset
        portal_base = getattr(settings, "FRONTEND_BASE_URL", "").rstrip("/")
        email_service.send_email(
            subject=format_lazy(_("The reporter replied to the issue report for {asset_name}"), asset_name=asset.name),
            recipients=[recipient],
            template="emails/issue_reporter_reply.html",
            context={
                "publisher_name": asset.publisher.name,
                "asset_name": asset.name,
                "context_label": lazy(format_issue_context, str)(report.context) if report.context else "",
                "comment_body": comment.body,
                "issue_url": f"{portal_base}/admin/issues/{report.pk}",
            },
        )
        logger.info(f"Issue reporter reply notification sent [report_id={report.pk}, comment_id={comment_id}]")

    def _recipients_of(self, comment: ContentIssueReportComment) -> list[str]:
        report = comment.report
        publisher = report.asset.publisher
        recipients = self._reply_recipients(publisher.pk, report.reporter_id)
        if recipients:
            return recipients
        # The fallback mailbox, unless it is the reporter's own address.
        contact = publisher.contact_email
        reporter_email = report.reporter.email if report.reporter_id else ""
        if not contact or contact.strip().lower() == (reporter_email or "").strip().lower():
            return []
        return [contact]

    @staticmethod
    def _reporter_reply(comment_id: int) -> ContentIssueReportComment | None:
        """The comment with its report's asset and publisher; ``None`` (logged) when gone or asset-less."""
        try:
            comment = ContentIssueReportComment.objects.select_related(
                "report__asset__publisher", "report__reporter"
            ).get(pk=comment_id)
        except ContentIssueReportComment.DoesNotExist:
            logger.warning(f"ContentIssueReportComment not found, skipping email [comment_id={comment_id}]")
            return None
        if comment.report.asset is None:
            logger.info(f"Report has no asset, skipping [report_id={comment.report_id}, comment_id={comment_id}]")
            return None
        return comment

    @staticmethod
    def _reply_recipients(publisher_id: int, reporter_id: int | None) -> list[str]:
        """Emails of the publisher's active members who hold ``portal_reply_issue_reports`` there, in one query.

        Counts the permission however they hold it (role, direct or global grant), as the reply
        endpoint does. Nothing implies the reply permission, so matching its codename is complete.
        """
        emails = (
            members_holding(publisher_id, PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS.value)
            .exclude(user_id=reporter_id)
            .exclude(user__email="")
            .order_by("user__email")
            .values_list("user__email", flat=True)
            .distinct()
        )
        return list(emails)
