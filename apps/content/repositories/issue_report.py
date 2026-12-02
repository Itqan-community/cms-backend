from __future__ import annotations

from datetime import datetime
from typing import TYPE_CHECKING, Any

from django.db.models import Q

from apps.content.models import Asset, ContentIssueReport, ContentIssueReportComment, StatusChoice, consumer_visible_q

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.usage_tracking.models import UsageApp
    from apps.users.models import User


class IssueReportRepository:
    def get_asset_by_id(self, asset_id: int) -> Asset | None:
        # The mushaf layout bounds a page in the report's context.
        return Asset.objects.select_related("mushaf_layout").filter(id=asset_id).first()

    def get_consumer_asset(self, *, asset_id: int | None = None, slug: str | None = None) -> Asset | None:
        """An asset consumers can get (ready and listed), by id or slug; None for anything else."""
        lookup = Q(id=asset_id) if asset_id is not None else Q(slug=slug)
        return (
            Asset.objects.select_related("mushaf_layout")
            .filter(lookup, consumer_visible_q(), status=StatusChoice.READY)
            .first()
        )

    def lock_source_app(self, source_app: UsageApp) -> None:
        """Hold the app's row until the transaction ends; callers must be inside ``transaction.atomic``."""
        from apps.usage_tracking.models import UsageApp

        UsageApp.objects.select_for_update().filter(pk=source_app.pk).values_list("pk", flat=True).first()

    def find_pending_app_report(
        self,
        *,
        source_app: UsageApp,
        asset: Asset,
        description: str,
        context: dict[str, Any] | None,
        contact_email: str,
        since: datetime,
    ) -> ContentIssueReport | None:
        """The same app's still-pending report with the same text, place and address, sent after ``since``."""
        return (
            ContentIssueReport.objects.filter(
                source_app=source_app,
                asset=asset,
                description=description,
                contact_email=contact_email,
                status=ContentIssueReport.StatusChoice.PENDING,
                created_at__gte=since,
            )
            # A JSON null and SQL NULL differ, so a missing context needs its own lookup.
            .filter(Q(context__isnull=True) if context is None else Q(context=context))
            .order_by("created_at")
            .first()
        )

    def create_issue_report(
        self,
        reporter: User | None,
        asset: Asset,
        description: str,
        status: ContentIssueReport.StatusChoice = ContentIssueReport.StatusChoice.PENDING,
        context: dict[str, Any] | None = None,
        source_app: UsageApp | None = None,
        contact_email: str = "",
    ) -> ContentIssueReport:
        return ContentIssueReport.objects.create(
            reporter=reporter,
            asset=asset,
            description=description,
            status=status,
            context=context,
            source_app=source_app,
            contact_email=contact_email,
        )

    def list_issue_reports_qs(
        self, filters: dict[str, Any] | None = None, q_filter: Q | None = None
    ) -> QuerySet[ContentIssueReport]:
        qs = ContentIssueReport.objects.select_related("reporter", "source_app", "asset").order_by("-created_at")

        if filters:
            qs = qs.filter(**filters)

        if q_filter:
            qs = qs.filter(q_filter)

        return qs

    def get_issue_report_by_id(self, report_id: int, q_filter: Q | None = None) -> ContentIssueReport | None:
        qs = ContentIssueReport.objects.select_related("reporter", "source_app", "asset", "asset__mushaf_layout")
        if q_filter:
            qs = qs.filter(q_filter)
        try:
            return qs.get(id=report_id)
        except ContentIssueReport.DoesNotExist:
            return None

    def update_issue_report(
        self,
        report: ContentIssueReport,
        description: str | None = None,
        status: ContentIssueReport.StatusChoice | None = None,
        context: dict[str, Any] | None = None,
        update_context: bool = False,
    ) -> ContentIssueReport:
        update_fields = ["updated_at"]
        if update_context:
            report.context = context
            update_fields.append("context")
        if description is not None:
            report.description = description
            update_fields.append("description")
        if status is not None:
            report.status = status
            update_fields.append("status")
        report.save(update_fields=update_fields)
        return report

    def delete_issue_report(self, report: ContentIssueReport) -> None:
        report.delete()

    def create_comment(self, report: ContentIssueReport, author: User, body: str) -> ContentIssueReportComment:
        comment = ContentIssueReportComment.objects.create(report=report, author=author, body=body)
        # The output marks the reporter's own comments, so keep the loaded report on the comment.
        comment.report = report
        return comment
