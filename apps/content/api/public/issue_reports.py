"""Issue reports apps send for their end users, so a "report a mistake" button reaches the publisher.

The report lands in the publisher's portal like one made on Fanar, marked with the app that sent it.
End users have no Fanar account: the app is the source, and an optional contact address is where
the publisher's replies and status changes are emailed.
"""

import logging
from typing import Any, Literal

from django.utils.translation import gettext_lazy as _
from ninja import Schema
from pydantic import AwareDatetime, Field, model_validator

from apps.content.repositories.issue_report import IssueReportRepository
from apps.content.services.asset_access import enforce_asset_access_on_public_api
from apps.content.services.issue_report import IssueReportService
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.ninja_utils.throttle import (
    PublicApiAnonRateThrottle,
    PublicApiUserRateThrottle,
    PublicIssueReportAppRateThrottle,
    PublicIssueReportEndUserRateThrottle,
)
from apps.usage_tracking.services.usage_apps import app_for_key
from apps.users.models import APIKey

router = ItqanRouter(tags=[NinjaTag.ISSUE_REPORTS])
logger = logging.getLogger(__name__)

_CONTEXT_DESCRIPTION = (
    "Where in the asset the issue is. Required by category: `{surah, ayah}` for recitations and "
    "ayah-based text (tafsir, translation), `{surah, ayah, word}` for word-based text (`word`: the word's "
    "position in the ayah, from 1), `{page}` for page-based text and mushafs, `{page?, glyph?}` with at "
    "least one for fonts. Other categories take none (omit it or send null)."
)


class PublicIssueReportIn(Schema):
    asset_id: int | None = Field(None, description="The asset's id. Send this or `asset_slug`, not both.")
    asset_slug: str | None = Field(
        None, max_length=255, description="The asset's slug, as the package registry names it. Send this or `asset_id`."
    )
    description: str = Field(
        ..., description="What is wrong, in your user's words: 10-2000 characters after HTML tags are removed."
    )
    context: dict[str, Any] | None = Field(None, description=_CONTEXT_DESCRIPTION)
    contact_email: str | None = Field(
        None,
        max_length=254,
        description=(
            "An address your user chose to leave for replies. The publisher's replies and status changes "
            "are emailed there; the publisher never sees it. Only send it with your user's consent."
        ),
    )

    @model_validator(mode="after")
    def _one_asset_reference(self) -> "PublicIssueReportIn":
        if (self.asset_id is None) == (self.asset_slug is None):
            raise ValueError("Send exactly one of asset_id and asset_slug.")
        return self

    model_config = {
        "json_schema_extra": {
            "examples": [
                {
                    "asset_slug": "mishari-alafasy-hafs",
                    "description": "The recitation of this ayah stops before its last word.",
                    "context": {"surah": 2, "ayah": 255},
                    "contact_email": "listener@example.com",
                }
            ]
        }
    }


class PublicIssueReportOut(Schema):
    id: int
    asset_id: int
    asset_slug: str = Field(description="The reported asset's slug")
    description: str = Field(description="The description as stored, HTML tags removed")
    context: dict[str, Any] | None = Field(None, description="The location, normalised")
    context_label: str = Field(description='The location in words, e.g. "Al-Baqarah 2:255"; empty when none')
    status: Literal["pending", "under_review", "resolved", "dismissed"]
    created: bool = Field(
        description=(
            "False when this is a resend of a report your app sent in the last day that is still pending "
            "(same asset, description, context and contact email): that report is returned instead of a new one."
        )
    )
    created_at: AwareDatetime


@router.post(
    "issue-reports/",
    response={
        200: PublicIssueReportOut,
        201: PublicIssueReportOut,
        400: NinjaErrorResponse[Literal["validation_error"]]
        | NinjaErrorResponse[Literal["invalid_issue_context"]]
        | NinjaErrorResponse[Literal["description_too_short"]]
        | NinjaErrorResponse[Literal["description_too_long"]]
        | NinjaErrorResponse[Literal["invalid_contact_email"]]
        | NinjaErrorResponse[Literal["invalid_external_user_id"]],
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]],
    },
    # The endpoint's own budgets come on top of the API-wide ones, which an operation-level list replaces.
    throttle=[
        PublicApiUserRateThrottle(),
        PublicApiAnonRateThrottle(),
        PublicIssueReportAppRateThrottle(),
        PublicIssueReportEndUserRateThrottle(),
    ],
)
def create_public_issue_report(request: Request, data: PublicIssueReportIn):
    """Report a mistake in an asset on behalf of one of your app's users; needs an API key.

    The report reaches the asset's publisher in their portal, marked as sent by your app. Restricted
    assets follow the same access rules as their content (an approved access request). Resending
    a report that is still pending returns it with `200` and `created: false` instead of filing it
    twice.

    Reports are rate limited per app and per end user of your app (429 when exceeded). The end user
    is your `X-External-User-Id` header when you send one, else the caller's IP, so an app that
    relays reports from its own server should send that header.
    """
    api_key = request.auth
    if not isinstance(api_key, APIKey):
        raise ItqanError(
            error_name="authentication_required",
            message=_("An API key is required to report an issue."),
            status_code=401,
        )

    repo = IssueReportRepository()
    asset = repo.get_consumer_asset(asset_id=data.asset_id, slug=data.asset_slug)
    if asset is None:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset {asset} not found.").format(asset=data.asset_id or data.asset_slug),
            status_code=404,
        )
    enforce_asset_access_on_public_api(request.user, asset)

    report, created = IssueReportService(repo).create_app_issue_report(
        source_app=app_for_key(api_key),
        asset=asset,
        description=data.description,
        context=data.context,
        contact_email=data.contact_email or "",
    )
    return (201 if created else 200), {
        "id": report.pk,
        "asset_id": asset.pk,
        "asset_slug": asset.slug,
        "description": report.description,
        "context": report.context,
        "context_label": report.context_label,
        "status": report.status,
        "created": created,
        "created_at": report.created_at,
    }
