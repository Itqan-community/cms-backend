from __future__ import annotations

from typing import TYPE_CHECKING

from django.db.models import Count, F, Max, OuterRef, Q, QuerySet, Subquery
from django.db.models.functions import Greatest

from apps.content.models import ContentIssueReport, ContentIssueReportComment
from apps.publishers.models import PublisherMember

if TYPE_CHECKING:
    from apps.users.models import User


class DeveloperIssueReportRepository:
    @staticmethod
    def _annotated(qs: QuerySet[ContentIssueReport]) -> QuerySet[ContentIssueReport]:
        """Thread facts per report, so a list never loads the comments to show them."""
        last_comment = ContentIssueReportComment.objects.filter(report=OuterRef("pk")).order_by("-created_at", "-id")
        return (
            qs.select_related("asset", "asset__publisher")
            .annotate(
                comment_count=Count("comments"),
                last_activity_at=Greatest(F("created_at"), Max("comments__created_at")),
                last_comment_author_id=Subquery(last_comment.values("author_id")[:1]),
            )
            .order_by("-last_activity_at", "-id")
        )

    def list_for_user(self, user: User, status: str | None = None) -> QuerySet[ContentIssueReport]:
        """The user's own reports, most recently active first, with the asset, its publisher and thread facts."""
        qs = ContentIssueReport.objects.filter(reporter=user)
        if status:
            qs = qs.filter(status=status)
        return self._annotated(qs)

    def awaiting_reply_for_user(
        self, user: User, open_statuses: tuple[str, ...], limit: int
    ) -> QuerySet[ContentIssueReport]:
        """The user's open reports whose newest comment someone else wrote, most recently active first."""
        qs = ContentIssueReport.objects.filter(reporter=user, status__in=open_statuses)
        return (
            self._annotated(qs)
            .filter(comment_count__gt=0)
            .filter(Q(last_comment_author_id__isnull=True) | ~Q(last_comment_author_id=user.pk))[:limit]
        )

    def get_for_user(self, user: User, report_id: int) -> ContentIssueReport | None:
        """One of the user's own reports with the same annotations as the list; ``None`` for anyone else's."""
        return self._annotated(ContentIssueReport.objects.filter(reporter=user, pk=report_id)).first()

    def lock_status(self, user: User, report_id: int) -> str | None:
        """Lock one of the user's own reports until the transaction ends and return its current status."""
        return (
            ContentIssueReport.objects.select_for_update()
            .filter(reporter=user, pk=report_id)
            .values_list("status", flat=True)
            .first()
        )

    def comments_of(self, report: ContentIssueReport) -> list[ContentIssueReportComment]:
        return list(ContentIssueReportComment.objects.filter(report=report).select_related("author"))

    def member_user_ids(self, publisher_id: int, user_ids: list[int]) -> set[int]:
        """Which of ``user_ids`` are members of the publisher, in any status."""
        return set(
            PublisherMember.objects.filter(publisher_id=publisher_id, user_id__in=user_ids).values_list(
                "user_id", flat=True
            )
        )
