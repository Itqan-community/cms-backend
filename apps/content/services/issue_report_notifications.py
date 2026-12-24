from __future__ import annotations

import logging

from django.conf import settings
from django.contrib.auth.models import Permission
from django.contrib.contenttypes.models import ContentType
from django.utils.functional import lazy
from django.utils.text import format_lazy
from django.utils.translation import gettext_lazy as _
from plain_permissions.models import Permission as CustomPermission

from apps.content.models import ContentIssueReport, ContentIssueReportComment
from apps.content.services.issue_context import format_issue_context
from apps.core.permissions import PermissionChoice
from apps.core.services.email import email_service
from apps.publishers.models import PublisherMember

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

    def notify_reporter_replied(self, comment_id: int) -> None:
        """Email the reporter's reply to the publisher's members who can answer issue reports.

        Falls back to the publisher's contact address when no member can; the reporter's own
        address is never sent.
        """
        try:
            comment = ContentIssueReportComment.objects.select_related("report__asset__publisher").get(pk=comment_id)
        except ContentIssueReportComment.DoesNotExist:
            logger.warning(f"ContentIssueReportComment not found, skipping email [comment_id={comment_id}]")
            return

        report = comment.report
        asset = report.asset
        if asset is None:
            logger.info(f"Report has no asset, skipping [report_id={report.pk}, comment_id={comment_id}]")
            return
        publisher = asset.publisher
        recipients = self._reply_recipients(publisher.pk, report.reporter_id) or (
            [publisher.contact_email] if publisher.contact_email else []
        )
        if not recipients:
            logger.warning(
                f"No publisher recipient for the reporter's reply, skipping [report_id={report.pk}, comment_id={comment_id}]"
            )
            return

        portal_base = getattr(settings, "FRONTEND_BASE_URL", "").rstrip("/")
        email_service.send_email(
            subject=format_lazy(_("The reporter replied to the issue report for {asset_name}"), asset_name=asset.name),
            recipients=recipients,
            template="emails/issue_reporter_reply.html",
            context={
                "publisher_name": publisher.name,
                "asset_name": asset.name,
                "context_label": lazy(format_issue_context, str)(report.context) if report.context else "",
                "comment_body": comment.body,
                "issue_url": f"{portal_base}/admin/issues/{report.pk}",
            },
        )
        logger.info(
            f"Issue reporter reply notification sent [report_id={report.pk}, comment_id={comment_id}, "
            f"recipients={len(recipients)}]"
        )

    @staticmethod
    def _reply_recipients(publisher_id: int, reporter_id: int | None) -> list[str]:
        """Emails of the publisher's active members whose role grants ``portal_reply_issue_reports``, in one query.

        Roles store their permissions already expanded with what they imply, and nothing implies
        the reply permission, so matching the codename is complete.
        """
        role_ids = Permission.objects.filter(
            content_type=ContentType.objects.get_for_model(CustomPermission),
            codename=PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS,
        ).values("group")
        emails = (
            PublisherMember.objects.filter(
                publisher_id=publisher_id,
                status=PublisherMember.StatusChoice.ACTIVE,
                user__is_active=True,
                group__in=role_ids,
            )
            .exclude(user_id=reporter_id)
            .exclude(user__email="")
            .order_by("user__email")
            .values_list("user__email", flat=True)
            .distinct()
        )
        return list(emails)
