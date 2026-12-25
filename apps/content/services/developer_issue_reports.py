from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.core.cache import cache
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from apps.content.models import ContentIssueReport, ContentIssueReportComment
from apps.content.repositories.developer_issue_reports import DeveloperIssueReportRepository
from apps.content.repositories.issue_report import IssueReportRepository
from apps.content.services.issue_report import IssueReportService
from apps.core.ninja_utils.errors import ItqanError

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.users.models import User

logger = logging.getLogger(__name__)

OPEN_STATUSES = (ContentIssueReport.StatusChoice.PENDING, ContentIssueReport.StatusChoice.UNDER_REVIEW)
STAFF_LABEL = _("Fanar")
# A reporter's replies email the publisher at most once per report in this window; later replies
# in it are only shown in the portal, so one reporter cannot flood a publisher's inbox.
REPLY_EMAIL_WINDOW_SECONDS = 10 * 60


def reply_email_cache_key(report_id: int) -> str:
    return f"developer-issue-reports:reply-email:{report_id}"


def is_awaiting_reply(report: ContentIssueReport) -> bool:
    """Open, with a comment on the thread that the reporter did not write (needs the list annotations)."""
    return (
        report.status in OPEN_STATUSES
        and getattr(report, "comment_count", 0) > 0
        and getattr(report, "last_comment_author_id", None) != report.reporter_id
    )


class DeveloperIssueReportService:
    def __init__(self, repo: DeveloperIssueReportRepository | None = None) -> None:
        self.repo = repo or DeveloperIssueReportRepository()

    def list(self, user: User, status: str | None = None) -> QuerySet[ContentIssueReport]:
        return self.repo.list_for_user(user, status)

    def get_thread(self, user: User, report_id: int) -> ContentIssueReport:
        """The report with ``thread``: its comments, each marked ``is_mine`` and given an ``author_label``."""
        report = self._get(user, report_id)
        comments = self.repo.comments_of(report)
        report.thread = self.label_comments(report, comments, user)  # type: ignore[attr-defined]
        return report

    def label_comments(
        self, report: ContentIssueReport, comments: list[ContentIssueReportComment], user: User
    ) -> list[ContentIssueReportComment]:
        """Set ``is_mine`` and ``author_label`` on each comment: ``None`` for the user, ``"Fanar"`` for
        staff who are not members of the publisher (in any status), the publisher's name for everyone
        else: its members, pending or not, and non-staff people who have since left it. Removal
        deletes the membership, so staff who have left show ``"Fanar"``."""
        author_ids = [c.author_id for c in comments if c.author_id not in (None, user.pk)]
        members = (
            self.repo.member_user_ids(report.asset.publisher_id, author_ids) if report.asset and author_ids else set()
        )
        for comment in comments:
            comment.is_mine = comment.author_id == user.pk  # type: ignore[attr-defined]
            if comment.is_mine:
                label = None
            elif comment.author is not None and comment.author.is_staff and comment.author_id not in members:
                label = str(STAFF_LABEL)
            else:
                label = report.asset.publisher.name if report.asset else str(STAFF_LABEL)
            comment.author_label = label  # type: ignore[attr-defined]
        return comments

    def _get(self, user: User, report_id: int) -> ContentIssueReport:
        report = self.repo.get_for_user(user, report_id)
        if report is None:
            raise ItqanError(
                error_name="report_not_found",
                message=_("Issue report with ID {report_id} not found.").format(report_id=report_id),
                status_code=404,
            )
        return report

    def reply(self, user: User, report_id: int, body: str) -> ContentIssueReportComment:
        """Add the reporter's comment to their own open report and email the publisher's reviewers."""
        self._get(user, report_id)
        with transaction.atomic():
            # Checked under a row lock, so a publisher closing the report meanwhile cannot slip in
            # between the check and the insert: the close waits for this comment, or wins first.
            if self.repo.lock_status(user, report_id) not in OPEN_STATUSES:
                raise ItqanError(
                    error_name="report_closed",
                    message=_("This report is closed. Report a new issue from the asset page."),
                    status_code=409,
                )
            # The reporter always sees and answers their own report, so no publisher rights are involved.
            comment = IssueReportService(IssueReportRepository()).add_comment(
                report_id, user, body, may_view=False, may_reply=False
            )
        comment_id = comment.pk
        # The comment is saved by now: a broker that cannot take the email must not turn it into a 500.
        transaction.on_commit(lambda: self._email_reply(report_id, comment_id), robust=True)
        comment.is_mine = True  # type: ignore[attr-defined]
        comment.author_label = None  # type: ignore[attr-defined]
        return comment

    @staticmethod
    def _email_reply(report_id: int, comment_id: int) -> None:
        """Email the reply unless another reply on this report was emailed within the window."""
        from apps.content.tasks import send_issue_reporter_reply_email

        # cache.add is atomic: of two replies racing in the same window, only one claims it.
        key = reply_email_cache_key(report_id)
        if not cache.add(key, comment_id, REPLY_EMAIL_WINDOW_SECONDS):
            logger.info(f"Reply email skipped, one was sent recently [report_id={report_id}, comment_id={comment_id}]")
            return
        try:
            send_issue_reporter_reply_email.delay(comment_id)
        except Exception:
            # Nothing was queued: give the window back so the next reply can email.
            if cache.get(key) == comment_id:
                cache.delete(key)
            raise
