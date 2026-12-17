from __future__ import annotations

from datetime import timedelta
import logging
from typing import TYPE_CHECKING, Any

from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.html import strip_tags
from django.utils.translation import gettext as _

from apps.content.models import CategoryChoice, ContentIssueReport, ContentIssueReportComment
from apps.content.repositories.issue_report import IssueReportRepository
from apps.content.services.issue_context import validate_issue_context
from apps.core.ninja_utils.errors import ItqanError
from apps.core.permission_utils import check_permission
from apps.core.permissions import PermissionChoice
from apps.publishers.services.effective_permissions import effective_permissions

logger = logging.getLogger(__name__)

# How long an app's identical resend of a pending report returns the first one instead of a new report.
APP_REPORT_DEDUPE_WINDOW = timedelta(days=1)

if TYPE_CHECKING:
    from django.db.models import QuerySet

    from apps.content.models import Asset
    from apps.publishers.models import Publisher
    from apps.usage_tracking.models import UsageApp
    from apps.users.models import User


# Besides staff, a member holding one of these at the asset's publisher may change the status of
# reports on its assets (resolve, start review, dismiss): whoever may edit the asset fixes it.
TRIAGE_PERMISSIONS: dict[str, frozenset[str]] = {
    CategoryChoice.RECITATION: frozenset({PermissionChoice.PORTAL_UPDATE_RECITATION}),
    CategoryChoice.TEXT: frozenset(
        {PermissionChoice.PORTAL_UPDATE_TEXT_ASSET, PermissionChoice.PORTAL_EDIT_TEXT_ASSET_CONTENT}
    ),
    CategoryChoice.MUSHAF: frozenset({PermissionChoice.PORTAL_UPDATE_MUSHAF}),
    CategoryChoice.FONT: frozenset({PermissionChoice.PORTAL_UPDATE_FONT}),
}


def can_change_report_status(user: User, report: ContentIssueReport) -> bool:
    """Staff, or a member who may edit the report's asset at the asset's own publisher."""
    if user.is_staff:
        return True
    asset = report.asset
    needed = TRIAGE_PERMISSIONS.get(asset.category) if asset is not None else None
    return bool(needed) and not needed.isdisjoint(effective_permissions(user, asset.publisher_id))


def may_handle_issue_reports(user: User, permission: PermissionChoice, publisher: Publisher | None) -> bool:
    """Staff, or a member holding ``permission`` at ``publisher``: the one picked with ``X-Tenant``.

    Without a selected publisher no publisher role counts.
    """
    if user.is_staff:
        return True
    return publisher is not None and check_permission(user, permission, publisher=publisher)


def can_view_issue_reports(user: User, publisher: Publisher | None) -> bool:
    """Whether ``user`` may see the issue reports of ``publisher``'s assets: the issues page, and the
    open issues the timing editor and the text grid show."""
    return may_handle_issue_reports(user, PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS, publisher)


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
        clean_description = self._clean_description(description)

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

    def create_app_issue_report(
        self,
        source_app: UsageApp,
        asset: Asset,
        description: str,
        context: dict[str, Any] | None = None,
        contact_email: str = "",
    ) -> tuple[ContentIssueReport, bool]:
        """File a report an app sends for one of its users; returns ``(report, created)``.

        A resend of a still-pending report (same app, asset, text, place and address within
        ``APP_REPORT_DEDUPE_WINDOW``) returns that report instead of filing it twice, so a retried
        request or a double tap does not reach the publisher as two issues.
        """
        clean_description = self._clean_description(description)
        clean_context = validate_issue_context(asset, context)
        clean_email = contact_email.strip().lower()
        if clean_email:
            try:
                validate_email(clean_email)
            except ValidationError:
                raise ItqanError(
                    error_name="invalid_contact_email",
                    message=_("Enter a valid contact email address."),
                    status_code=400,
                ) from None

        # Reports from one app take turns, so two identical sends at once (a double tap) cannot both
        # miss the resend check and file twice.
        with transaction.atomic():
            self.repo.lock_source_app(source_app)
            existing = self.repo.find_pending_app_report(
                source_app=source_app,
                asset=asset,
                description=clean_description,
                context=clean_context,
                contact_email=clean_email,
                since=timezone.now() - APP_REPORT_DEDUPE_WINDOW,
            )
            if existing is not None:
                logger.info(f"App issue report resent [report_id={existing.pk}, app_id={source_app.pk}]")
                return existing, False

            report = self.repo.create_issue_report(
                reporter=None,
                asset=asset,
                description=clean_description,
                status=ContentIssueReport.StatusChoice.PENDING,
                context=clean_context,
                source_app=source_app,
                contact_email=clean_email,
            )
        logger.info(f"App issue report created [report_id={report.pk}, app_id={source_app.pk}, asset_id={asset.pk}]")
        return report, True

    @staticmethod
    def _clean_description(description: str) -> str:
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
        return clean_description

    def get_issue_reports(
        self,
        publisher_q: Q | None = None,
        filters: Any = None,
        reporter: User | None = None,
    ) -> QuerySet[ContentIssueReport]:
        """Reports on assets in ``publisher_q``; only ``reporter``'s own when given (no right to see others')."""
        filters_dict = filters.model_dump(exclude_none=True) if filters and hasattr(filters, "model_dump") else {}

        if "status" in filters_dict:
            filters_dict["status__in"] = filters_dict.pop("status")
        if "source" in filters_dict:
            # "app": sent by an app through the public API; "fanar": made on Fanar by a signed-in user.
            filters_dict["source_app__isnull"] = filters_dict.pop("source") != "app"

        return self.repo.list_issue_reports_qs(filters=filters_dict, q_filter=self._scope(publisher_q, reporter))

    def get_issue_report(
        self, report_id: int, publisher_q: Q | None = None, reporter: User | None = None
    ) -> ContentIssueReport | None:
        return self.repo.get_issue_report_by_id(report_id, q_filter=self._scope(publisher_q, reporter))

    @classmethod
    def _scope(cls, publisher_q: Q | None, reporter: User | None) -> Q | None:
        """``_asset_scope``, narrowed to ``reporter``'s own reports when given."""
        scope = cls._asset_scope(publisher_q)
        if reporter is None:
            return scope
        own = Q(reporter_id=reporter.pk)
        return own if scope is None else scope & own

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
        reporter: User | None = None,
    ) -> ContentIssueReport:
        """Update a report; ``context`` is applied only when ``update_context`` (so an explicit null clears it).

        With ``reporter``, only that user's own reports are found, as for reading one: someone who may not view a
        publisher's reports cannot triage them either, nor learn their contents from the response.
        """
        report = self.get_issue_report(report_id, publisher_q=publisher_q, reporter=reporter)
        if not report:
            raise ItqanError(
                error_name="report_not_found",
                message=_("Issue report with ID {report_id} not found.").format(report_id=report_id),
                status_code=404,
            )

        if not user.is_staff:
            triager = can_change_report_status(user, report)
            # A triager may change the status alone; the text and location stay the reporter's.
            edits_report = not triager or description is not None or update_context
            if edits_report and report.reporter_id != user.pk:
                raise ItqanError(
                    error_name="permission_denied",
                    message=_("You can only update your own issue reports."),
                    status_code=403,
                )
            if edits_report and report.status != ContentIssueReport.StatusChoice.PENDING:
                raise ItqanError(
                    error_name="report_not_editable",
                    message=_("You can only update pending issue reports."),
                    status_code=403,
                )
            if not triager:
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

            # The status is saved by now: a broker that cannot take the email must not turn the
            # saved change into a 500 (a retry would see no change and send nothing).
            transaction.on_commit(
                lambda: send_issue_status_update_email.delay(report_id, old_status, status), robust=True
            )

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
        self,
        report_id: int,
        author: User,
        body: str,
        publisher_q: Q | None = None,
        *,
        may_view: bool = True,
        may_reply: bool = True,
    ) -> ContentIssueReportComment:
        """Add a comment to the thread of a report the author can see in the portal.

        ``may_view`` / ``may_reply``: whether the author may see / answer other people's reports at the
        selected publisher. The reporter always sees and answers their own.
        """
        report = self.get_issue_report(report_id, publisher_q=publisher_q, reporter=None if may_view else author)
        if not report:
            raise ItqanError(
                error_name="report_not_found",
                message=_("Issue report with ID {report_id} not found.").format(report_id=report_id),
                status_code=404,
            )
        if not may_reply and report.reporter_id != author.pk:
            raise ItqanError(
                error_name="permission_denied",
                message=_("You do not have permission to reply to issue reports."),
                status_code=403,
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
