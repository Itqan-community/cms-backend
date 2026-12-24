from typing import Any, Literal

from ninja import Field, Query, Schema
from ninja.pagination import paginate
from pydantic import AwareDatetime

from apps.content.models import ContentIssueReport
from apps.content.services.developer_issue_reports import DeveloperIssueReportService, is_awaiting_reply
from apps.content.services.issue_context import format_issue_context
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.paginations import NinjaPagination
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag

router = ItqanRouter(tags=[NinjaTag.ASSETS])

SUMMARY_LENGTH = 200


class DeveloperIssueReportAssetOut(Schema):
    id: int
    name: str
    category: str
    publisher_name: str

    @staticmethod
    def resolve_publisher_name(obj: Any) -> str:
        return obj.publisher.name


class DeveloperIssueReportOut(Schema):
    id: int
    status: str
    description: str = Field(description="The first 200 characters; the detail endpoint has the whole text")
    context_label: str
    created_at: AwareDatetime
    last_activity_at: AwareDatetime = Field(
        description="The report's creation or its newest comment, whichever is later"
    )
    comment_count: int
    awaiting_reply: bool = Field(description="Open, and the newest comment is not the reporter's")
    asset: DeveloperIssueReportAssetOut | None

    @staticmethod
    def resolve_description(obj: ContentIssueReport) -> str:
        return obj.description[:SUMMARY_LENGTH]

    @staticmethod
    def resolve_context_label(obj: ContentIssueReport) -> str:
        return format_issue_context(obj.context) if obj.context else ""

    @staticmethod
    def resolve_awaiting_reply(obj: ContentIssueReport) -> bool:
        return is_awaiting_reply(obj)


class DeveloperIssueReportCommentOut(Schema):
    id: int
    body: str
    created_at: AwareDatetime
    is_mine: bool
    author_label: str | None = Field(
        description="Null for your own comments; the publisher's name for its members; Fanar for staff"
    )


class DeveloperIssueReportDetailOut(DeveloperIssueReportOut):
    description: str
    comments: list[DeveloperIssueReportCommentOut]

    @staticmethod
    def resolve_description(obj: ContentIssueReport) -> str:
        return obj.description

    @staticmethod
    def resolve_comments(obj: Any) -> list[Any]:
        return obj.thread


@router.get("developers/issue-reports/", response=list[DeveloperIssueReportOut])
@paginate(NinjaPagination)
def list_developer_issue_reports(request: Request, status: ContentIssueReport.StatusChoice | None = Query(None)):
    """The signed-in developer's own issue reports, most recently active first."""
    return DeveloperIssueReportService().list(request.user, status)


@router.get(
    "developers/issue-reports/{report_id}/",
    response={200: DeveloperIssueReportDetailOut, 404: NinjaErrorResponse[Literal["report_not_found"]]},
)
def get_developer_issue_report(request: Request, report_id: int):
    """One of the developer's own reports with its whole thread, oldest comment first."""
    return DeveloperIssueReportService().get_thread(request.user, report_id)
