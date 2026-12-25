from typing import Literal

from ninja import Field, Schema
from pydantic import AwareDatetime

from apps.content.api.internal.developer_access import DeveloperAccessOut
from apps.content.api.internal.developer_issue_reports import DeveloperIssueReportOut
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.users.api.internal.api_keys import ApiKeyOutSchema
from apps.users.services.developer_dashboard import DeveloperDashboardService

router = ItqanRouter(tags=[NinjaTag.USERS])


class DeveloperDashboardCountsOut(Schema):
    assets_with_access: int = Field(description="Active grants")
    pending_requests: int
    open_reports: int = Field(description="Pending or under review")
    active_keys: int = Field(description="Not revoked and not expired")


class DeveloperDashboardChecklistOut(Schema):
    profile_completed: bool
    has_api_key: bool
    has_access: bool = Field(description="Any approved access request")
    made_api_call: bool = Field(description="Any successful API call from the user's apps, ever")
    installed_with_cli: bool = Field(description="Any CLI install or update from the user's apps")


class AttentionAssetOut(Schema):
    id: int
    name: str


class AttentionKeyOut(Schema):
    id: str
    name: str


class AttentionItemOut(Schema):
    type: Literal["access_rejected", "report_reply", "key_expiring", "key_expired", "asset_updated"]
    created_at: AwareDatetime = Field(
        description="Rejection, newest comment, expiry (or start of the 14-day warning) or version publish time"
    )
    asset: AttentionAssetOut | None = None
    report_id: int | None = None
    key: AttentionKeyOut | None = None
    rejection_reason: str | None = None
    version_name: str | None = None
    expires_at: AwareDatetime | None = None


class FailedEndpointOut(Schema):
    endpoint: str = Field(description="API route; empty for file requests")
    status_class: Literal["client_error", "server_error"]
    count: int
    last_seen_at: AwareDatetime


class FailedRequestsOut(Schema):
    total: int = Field(description="Failed requests from the user's apps in the last 7 days, bots excluded")
    top: list[FailedEndpointOut]


class DeveloperDashboardOut(Schema):
    counts: DeveloperDashboardCountsOut
    checklist: DeveloperDashboardChecklistOut
    attention: list[AttentionItemOut] = Field(description="Up to 10 items, newest first")
    recent_access: list[DeveloperAccessOut] = Field(description="The latest 5 access requests")
    recent_reports: list[DeveloperIssueReportOut] = Field(description="The 5 most recently active reports")
    keys: list[ApiKeyOutSchema]
    failed_requests: FailedRequestsOut


@router.get("developers/dashboard/", response=DeveloperDashboardOut)
def get_developer_dashboard(request: Request):
    """The signed-in developer's home page in one response: counts, getting-started checklist,
    items needing attention, recent requests and reports, API keys and failed requests."""
    return DeveloperDashboardService().get(request.user)
