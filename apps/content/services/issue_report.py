from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.db.models import Q
from django.utils.html import strip_tags
from django.utils.translation import gettext as _

from apps.content.models import ContentIssueReport, ContentIssueReportComment
from apps.content.repositories.issue_report import IssueReportRepository
from apps.content.services.issue_context import validate_issue_context
from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.users.models import User


class IssueReportService:
    def __init__(self, repo: IssueReportRepository) -> None:
        self.repo = repo

    def create_issue_report(
        self,
        reporter: User,
        asset_id: int,
        description: str,
        context: dict[str, Any] | None = None,
        publisher_id: int | None = None,
    ) -> ContentIssueReport:
        """File a report; when ``publisher_id`` is given (the portal's selected publisher) the asset must be its."""
        clean_description = strip_tags(description).strip()

        if len(clean_description) < 10:
            raise ItqanError(
                error_name="description_too_short",
                message=_("Description must be at least 10 characters long."),
                status_code=400,
            )
        if len(clean_description) > 2000:
            raise ItqanError(
                error_name="description_too_long",
                message=_("Description cannot exceed 2000 characters."),
                status_code=400,
            )

        asset = self.repo.get_asset_by_id(asset_id)
        if not asset or (publisher_id is not None and asset.publisher_id != publisher_id):
            raise ItqanError(
                error_name="asset_not_found",
                message=_("Asset with ID {asset_id} not found.").format(asset_id=asset_id),
                status_code=404,
            )

        clean_context = validate_issue_context(asset, context)

        report = self.repo.create_issue_report(
            reporter=reporter,
            asset=asset,
            description=clean_description,
            status=ContentIssueReport.StatusChoice.PENDING,
            context=clean_context,
        )
        logger.info(f"Issue report created [report_id={report.pk}, reporter_id={reporter.pk}, asset_id={asset_id}]")
        return report

    def get_issue_reports(
        self,
        publisher_q: Q | None = None,
        filters: Any = None,
    ) -> QuerySet[ContentIssueReport]:
        filters_dict = filters.model_dump(exclude_none=True) if filters and hasattr(filters, "model_dump") else {}

        if "status" in filters_dict:
            filters_dict["status__in"] = filters_dict.pop("status")
        if "source" in filters_dict:
            # "app": sent by an app through the public API; "fanar": made on Fanar by a signed-in user.
            filters_dict["source_app__isnull"] = filters_dict.pop("source") != "app"

        return self.repo.list_issue_reports_qs(filters=filters_dict, q_filter=self._asset_scope(publisher_q))

    def get_issue_report(self, report_id: int, publisher_q: Q | None = None) -> ContentIssueReport | None:
        return self.repo.get_issue_report_by_id(report_id, q_filter=self._asset_scope(publisher_q))

    @staticmethod
    def _asset_scope(publisher_q: Q | None) -> Q | None:
        """Limit reports to assets matching ``publisher_q``; an empty Q (staff, no tenant) limits nothing."""
        if not publisher_q:
            return None
        from apps.content.models import Asset

        return Q(asset__in=Asset.objects.filter(publisher_q))

    def update_issue_report(
        self,
        report_id: int,
        user: User,
        description: str | None = None,
        status: ContentIssueReport.StatusChoice | None = None,
        publisher_q: Q | None = None,
        context: dict[str, Any] | None = None,
        update_context: bool = False,
    ) -> ContentIssueReport:
        """Update a report; ``context`` is applied only when ``update_context`` (so an explicit null clears it)."""
        report = self.get_issue_report(report_id, publisher_q=publisher_q)
        if not report:
            raise ItqanError(
                error_name="report_not_found",
                message=_("Issue report with ID {report_id} not found.").format(report_id=report_id),
                status_code=404,
            )

        if not user.is_staff:
            if report.reporter_id != user.pk:
                raise ItqanError(
                    error_name="permission_denied",
                    message=_("You can only update your own issue reports."),
                    status_code=403,
                )
            if report.status != ContentIssueReport.StatusChoice.PENDING:
                raise ItqanError(
                    error_name="report_not_editable",
                    message=_("You can only update pending issue reports."),
                    status_code=403,
                )
            status = None  # reporters cannot change status

        if description is not None:
            clean_description = strip_tags(description).strip()
            if len(clean_description) < 10:
                raise ItqanError(
                    error_name="description_too_short",
                    message=_("Description must be at least 10 characters long."),
                    status_code=400,
                )
            if len(clean_description) > 2000:
                raise ItqanError(
                    error_name="description_too_long",
                    message=_("Description cannot exceed 2000 characters."),
                    status_code=400,
                )
            description = clean_description

        # Only a context that is sent is checked, so an older report without one can still change status.
        if update_context:
            context = validate_issue_context(report.asset, context) if report.asset else None

        old_status = report.status
        updated = self.repo.update_issue_report(
            report, description=description, status=status, context=context, update_context=update_context
        )
        logger.info(f"Issue report updated [report_id={report_id}, updated_by={user.pk}]")

        if status is not None and status != old_status:
            from apps.content.tasks import send_issue_status_update_email

            send_issue_status_update_email.delay(report_id, old_status, status)

        return updated

    def delete_issue_report(self, report_id: int, user: User, publisher_q: Q | None = None) -> None:
        report = self.get_issue_report(report_id, publisher_q=publisher_q)
        if not report:
            raise ItqanError(
                error_name="report_not_found",
                message=_("Issue report with ID {report_id} not found.").format(report_id=report_id),
                status_code=404,
            )

        if not user.is_staff:
            if report.reporter_id != user.pk:
                raise ItqanError(
                    error_name="permission_denied",
                    message=_("You can only delete your own issue reports."),
                    status_code=403,
                )
            if report.status != ContentIssueReport.StatusChoice.PENDING:
                raise ItqanError(
                    error_name="report_not_editable",
                    message=_("You can only delete pending issue reports."),
                    status_code=403,
                )

        self.repo.delete_issue_report(report)
        logger.info(f"Issue report deleted [report_id={report_id}, deleted_by={user.pk}]")

    def add_comment(
        self, report_id: int, author: User, body: str, publisher_q: Q | None = None
    ) -> ContentIssueReportComment:
        """Add a comment to the thread of a report the author can see in the portal."""
        report = self.get_issue_report(report_id, publisher_q=publisher_q)
        if not report:
            raise ItqanError(
                error_name="report_not_found",
                message=_("Issue report with ID {report_id} not found.").format(report_id=report_id),
                status_code=404,
            )

        clean_body = strip_tags(body).strip()
        if not clean_body:
            raise ItqanError(
                error_name="comment_empty",
                message=_("Write a comment before sending it."),
                status_code=400,
            )
        if len(clean_body) > 2000:
            raise ItqanError(
                error_name="comment_too_long",
                message=_("A comment cannot exceed 2000 characters."),
                status_code=400,
            )

        comment = self.repo.create_comment(report=report, author=author, body=clean_body)
        if author.pk != report.reporter_id:
            from apps.content.tasks import send_issue_comment_email

            comment_id = comment.pk
            transaction.on_commit(lambda: send_issue_comment_email.delay(comment_id))
        logger.info(
            f"Issue report comment added [report_id={report_id}, comment_id={comment.pk}, author_id={author.pk}]"
        )
        return comment
