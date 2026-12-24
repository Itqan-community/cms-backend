from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from django.utils.translation import gettext_lazy as _

from apps.content.models import ContentIssueReport, ContentIssueReportComment
from apps.content.repositories.developer_issue_reports import DeveloperIssueReportRepository
from apps.core.ninja_utils.errors import ItqanError

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.users.models import User

logger = logging.getLogger(__name__)

OPEN_STATUSES = (ContentIssueReport.StatusChoice.PENDING, ContentIssueReport.StatusChoice.UNDER_REVIEW)
STAFF_LABEL = "Fanar"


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
        """Set ``is_mine`` and ``author_label`` on each comment: ``None`` for the user, the publisher's
        name for its members, ``"Fanar"`` for everyone else (staff)."""
        author_ids = [c.author_id for c in comments if c.author_id not in (None, user.pk)]
        members = (
            self.repo.member_user_ids(report.asset.publisher_id, author_ids) if report.asset and author_ids else set()
        )
        for comment in comments:
            comment.is_mine = comment.author_id == user.pk  # type: ignore[attr-defined]
            if comment.is_mine:
                label = None
            elif comment.author_id in members:
                label = report.asset.publisher.name
            else:
                label = STAFF_LABEL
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
