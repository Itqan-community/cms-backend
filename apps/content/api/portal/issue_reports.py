import logging
from typing import Annotated, Any, Literal

from django.utils.translation import gettext_lazy as _
from ninja import FilterLookup, FilterSchema, Query, Schema
from ninja.pagination import paginate
from pydantic import AwareDatetime, Field

from apps.content.models import Asset, ContentIssueReport, ContentIssueReportComment
from apps.content.repositories.issue_report import IssueReportRepository
from apps.content.services.issue_report import IssueReportService, may_handle_issue_reports
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.ordering_base import ordering
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.searching_base import searching
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permissions import PermissionChoice
from apps.publishers.middlewares.publisher_middleware import get_portal_publisher
from apps.users.models import User

router = ItqanRouter(tags=[NinjaTag.ISSUE_REPORTS])
logger = logging.getLogger(__name__)


class IssueReportOutReporter(Schema):
    id: int
    name: str
    email: str | None = Field(None, description="Staff only; publisher members reach the reporter through comments")


class IssueReportOutSourceApp(Schema):
    name: str
    slug: str


class IssueReportOut(Schema):
    id: int
    reporter: IssueReportOutReporter | None = Field(
        description="Null for a report an app sent through the public API; see source_app"
    )
    source_app: IssueReportOutSourceApp | None = Field(
        None, description="The app that sent the report on behalf of one of its users; null for a report made on Fanar"
    )
    contact_email: str | None = Field(
        None, description="Staff only: the address an app's user left for replies; empty string when none"
    )
    can_reply_by_email: bool = Field(
        description="True when a comment on the thread reaches the reporter by email (an account or a contact address)"
    )
    asset_id: int
    asset_name: str
    asset_category: str | None
    asset_template: str | None = Field(None, description="The asset's row template (text assets)")
    description: str
    context: dict[str, Any] | None = Field(
        None, description="Where in the asset the issue is; the shape depends on the asset category"
    )
    context_label: str = Field(description='The context in words, e.g. "Al-Baqarah 2:255"; empty when none')
    status: str
    created_at: AwareDatetime
    updated_at: AwareDatetime

    @staticmethod
    def resolve_reporter(obj: ContentIssueReport, context: dict) -> dict[str, Any] | None:
        """The reporter's address is shown to staff only, so a publisher cannot contact them outside Fanar."""
        request = context["request"]
        reporter = obj.reporter
        if reporter is None:
            return None
        return {
            "id": reporter.id,
            "name": reporter.name,
            "email": reporter.email if request.user.is_staff else None,
        }

    @staticmethod
    def resolve_source_app(obj: ContentIssueReport) -> dict[str, str] | None:
        app = obj.source_app
        return {"name": app.name, "slug": app.slug} if app is not None else None

    @staticmethod
    def resolve_contact_email(obj: ContentIssueReport, context: dict) -> str | None:
        """Like the reporter's account address, an app user's address is shown to staff only."""
        return obj.contact_email if context["request"].user.is_staff else None

    @staticmethod
    def resolve_can_reply_by_email(obj: ContentIssueReport) -> bool:
        return bool(obj.reply_email)


class IssueReportCreateIn(Schema):
    asset_id: int
    description: str
    context: dict[str, Any] | None = Field(
        None,
        description=(
            "Where in the asset the issue is. Required by category: {surah, ayah} for recitation and text, "
            "{surah, ayah, word?} for word-based text (word: position in the ayah), {page} for page-based text "
            "and mushaf, {page?, glyph?} with at least one for font; other categories take none (omit or null)"
        ),
    )


class IssueReportUpdateIn(Schema):
    description: str | None = None
    status: ContentIssueReport.StatusChoice | None = None
    context: dict[str, Any] | None = Field(
        None,
        description=(
            "Omit to keep the context. When sent it must be complete for the asset's category "
            "(see create); null is accepted only for categories that take no location"
        ),
    )


class IssueReportFilter(FilterSchema):
    status: Annotated[list[ContentIssueReport.StatusChoice] | None, FilterLookup(q="status__in")] = None
    reporter_id: Annotated[int | None, FilterLookup(q="reporter_id")] = None
    source: Annotated[
        Literal["fanar", "app"] | None,
        Field(description="`fanar`: made on Fanar by a signed-in user; `app`: sent by an app"),
    ] = None


class IssueReportAssetMushafLayoutOut(Schema):
    page_count: int


class IssueReportAssetOut(Schema):
    id: int
    name: str
    category: str
    template: str | None = None
    mushaf_layout: IssueReportAssetMushafLayoutOut | None = None


class IssueReportCommentAuthorOut(Schema):
    id: int
    name: str
    is_reporter: bool = Field(description="True when the reporter wrote the comment")


class IssueReportCommentOut(Schema):
    id: int
    author: IssueReportCommentAuthorOut | None = Field(description="Null when the author's account was deleted")
    body: str
    created_at: AwareDatetime

    @staticmethod
    def resolve_author(obj: ContentIssueReportComment, context: dict) -> dict[str, Any] | None:
        if obj.author is None:
            return None
        return {"id": obj.author.id, "name": obj.author.name, "is_reporter": obj.author_id == obj.report.reporter_id}


class IssueReportCommentIn(Schema):
    body: str = Field(description="1-2000 characters; HTML tags are removed")


def _get_service() -> IssueReportService:
    return IssueReportService(IssueReportRepository())


def _may(request: Request, permission: PermissionChoice) -> bool:
    """Staff, or a member holding ``permission`` at the selected publisher (``X-Tenant``).

    Without ``X-Tenant`` no publisher role counts, so a member sees only their own reports there.
    """
    return may_handle_issue_reports(request.user, permission, get_portal_publisher(request))


def _own_reports_unless_viewer(request: Request) -> User | None:
    """``None`` for a user who may view the selected publisher's reports, else the user (own reports only)."""
    return None if _may(request, PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS) else request.user


@router.get("issue-report-assets/", response=list[IssueReportAssetOut])
@paginate
@ordering(ordering_fields=["name"])
# Both languages' names, whatever the UI language: an asset named in only one must still be found.
@searching(search_fields=["name_ar", "name_en"])
def list_issue_report_assets(request: Request):
    """The assets a report can be filed against from the portal: the selected publisher's (`X-Tenant`).

    Unlike the gallery list, drafts and assets outside the gallery are included.
    """
    return Asset.objects.select_related("mushaf_layout").filter(request.publisher_q()).order_by("name", "id")


@router.post(
    "issue-reports/",
    response={
        201: IssueReportOut,
        400: NinjaErrorResponse[Literal["invalid_issue_context"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]],
    },
)
def create_issue_report(request: Request, data: IssueReportCreateIn):
    logger.info(f"Creating issue report [asset_id={data.asset_id}, user_id={request.user.id}]")
    service = _get_service()
    # With a publisher selected (X-Tenant) the asset must be that publisher's; a consumer reporting
    # from the gallery sends no tenant and may report any asset.
    portal_publisher = get_portal_publisher(request)
    report = service.create_issue_report(
        reporter=request.user,
        asset_id=data.asset_id,
        description=data.description,
        context=data.context,
        publisher_id=portal_publisher.id if portal_publisher else None,
    )
    logger.info(f"Issue report created [report_id={report.id}, user_id={request.user.id}]")
    return 201, report


@router.get("issue-reports/", response=list[IssueReportOut])
@paginate
@ordering(ordering_fields=["created_at", "status"])
def list_issue_reports(request: Request, filters: IssueReportFilter = Query()):
    """The selected publisher's reports with `portal_view_issue_reports` there (staff: all); else your own."""
    return _get_service().get_issue_reports(
        publisher_q=request.publisher_q(), filters=filters, reporter=_own_reports_unless_viewer(request)
    )


@router.get(
    "issue-reports/{report_id}/",
    response={200: IssueReportOut, 404: NinjaErrorResponse[Literal["report_not_found"]]},
)
def get_issue_report(request: Request, report_id: int):
    """Needs `portal_view_issue_reports` at the selected publisher, unless it is your own report."""
    report = _get_service().get_issue_report(
        report_id, publisher_q=request.publisher_q(), reporter=_own_reports_unless_viewer(request)
    )
    if not report:
        raise ItqanError(error_name="report_not_found", message=_("Issue report not found."), status_code=404)
    return report


@router.patch(
    "issue-reports/{report_id}/",
    response={
        200: IssueReportOut,
        400: NinjaErrorResponse[Literal["invalid_issue_context"]],
        404: NinjaErrorResponse[Literal["report_not_found"]],
    },
)
def update_issue_report(request: Request, report_id: int, data: IssueReportUpdateIn):
    """Needs `portal_view_issue_reports` at the selected publisher, unless it is your own report; changing the
    status also needs edit rights on the asset."""
    logger.info(f"Updating issue report [report_id={report_id}, user_id={request.user.id}]")
    report = _get_service().update_issue_report(
        report_id=report_id,
        user=request.user,
        description=data.description,
        status=data.status,
        context=data.context,
        update_context="context" in data.model_fields_set,
        publisher_q=request.publisher_q(),
        reporter=_own_reports_unless_viewer(request),
    )
    logger.info(f"Issue report updated [report_id={report_id}, user_id={request.user.id}]")
    return report


@router.delete(
    "issue-reports/{report_id}/",
    response={204: None, 404: NinjaErrorResponse[Literal["report_not_found"]]},
)
def delete_issue_report(request: Request, report_id: int):
    logger.info(f"Deleting issue report [report_id={report_id}, user_id={request.user.id}]")
    _get_service().delete_issue_report(report_id=report_id, user=request.user, publisher_q=request.publisher_q())
    logger.info(f"Issue report deleted [report_id={report_id}, user_id={request.user.id}]")
    return 204, None


@router.get(
    "issue-reports/{report_id}/comments/",
    response={200: list[IssueReportCommentOut], 404: NinjaErrorResponse[Literal["report_not_found"]]},
)
def list_issue_report_comments(request: Request, report_id: int):
    """The report's comment thread, oldest first. Needs `portal_view_issue_reports`, unless it is your own report."""
    report = _get_service().get_issue_report(
        report_id, publisher_q=request.publisher_q(), reporter=_own_reports_unless_viewer(request)
    )
    if not report:
        raise ItqanError(error_name="report_not_found", message=_("Issue report not found."), status_code=404)
    comments = list(ContentIssueReportComment.objects.filter(report=report).select_related("author"))
    for comment in comments:
        comment.report = report  # marks the reporter's comments without a join
    return comments


@router.post(
    "issue-reports/{report_id}/comments/",
    response={
        201: IssueReportCommentOut,
        400: NinjaErrorResponse[Literal["comment_empty"]] | NinjaErrorResponse[Literal["comment_too_long"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["report_not_found"]],
    },
)
def create_issue_report_comment(request: Request, report_id: int, data: IssueReportCommentIn):
    """Needs `portal_reply_issue_reports` at the selected publisher, unless it is your own report."""
    logger.info(f"Adding issue report comment [report_id={report_id}, user_id={request.user.id}]")
    comment = _get_service().add_comment(
        report_id=report_id,
        author=request.user,
        body=data.body,
        publisher_q=request.publisher_q(),
        may_view=_may(request, PermissionChoice.PORTAL_VIEW_ISSUE_REPORTS),
        may_reply=_may(request, PermissionChoice.PORTAL_REPLY_ISSUE_REPORTS),
    )
    return 201, comment
