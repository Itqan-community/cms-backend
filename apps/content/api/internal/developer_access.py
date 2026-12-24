from typing import Any

from django.core.exceptions import ObjectDoesNotExist
from ninja import Field, Query, Schema
from ninja.pagination import paginate
from pydantic import AwareDatetime

from apps.content.models import AssetAccess, AssetAccessRequest
from apps.content.services.developer_access import DeveloperAccessService
from apps.core.ninja_utils.paginations import NinjaPagination
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.utils.media_urls import public_media_url

router = ItqanRouter(tags=[NinjaTag.ASSETS])


class DeveloperAccessAssetOut(Schema):
    id: int
    name: str
    category: str
    publisher_name: str
    thumbnail_url: str | None

    @staticmethod
    def resolve_publisher_name(obj: Any) -> str:
        return obj.publisher.name

    @staticmethod
    def resolve_thumbnail_url(obj: Any, context: dict) -> str | None:
        file = obj.thumbnail_url
        if not file:
            return None
        request = context["request"]
        # Open assets' images go through the CDN; restricted ones keep the signed link.
        return public_media_url(file, request) if obj.is_open_access else request.build_absolute_uri(file.url)


class DeveloperAccessGrantOut(Schema):
    granted_at: AwareDatetime
    expires_at: AwareDatetime | None
    is_active: bool
    is_expired: bool
    effective_license: str


class DeveloperAccessVersionOut(Schema):
    name: str
    published_at: AwareDatetime | None


def _grant_of(obj: AssetAccessRequest) -> AssetAccess | None:
    try:
        return obj.access_grant
    except ObjectDoesNotExist:
        return None


class DeveloperAccessOut(Schema):
    id: int
    status: str
    intended_use: str
    purpose: str
    created_at: AwareDatetime
    decided_at: AwareDatetime | None
    rejection_reason: str | None
    asset: DeveloperAccessAssetOut
    access: DeveloperAccessGrantOut | None
    latest_version: DeveloperAccessVersionOut | None
    updated_since_grant: bool
    install_name: str | None = Field(
        None,
        description="The asset's name for the quran-pm CLI, as in `quran-pm add <install_name>`; "
        "null when the CLI can't install it.",
    )

    @staticmethod
    def resolve_purpose(obj: AssetAccessRequest) -> str:
        return obj.developer_access_reason

    @staticmethod
    def resolve_decided_at(obj: AssetAccessRequest) -> Any:
        return obj.approved_at or obj.rejected_at

    @staticmethod
    def resolve_rejection_reason(obj: AssetAccessRequest) -> str | None:
        if obj.status == AssetAccessRequest.StatusChoice.REJECTED and obj.rejection_reason:
            return obj.rejection_reason
        return None

    @staticmethod
    def resolve_access(obj: AssetAccessRequest) -> AssetAccess | None:
        return _grant_of(obj)

    @staticmethod
    def resolve_latest_version(obj: AssetAccessRequest) -> Any:
        return getattr(obj, "latest_version", None)

    @staticmethod
    def resolve_install_name(obj: AssetAccessRequest) -> str | None:
        return getattr(obj, "install_name", None)

    @staticmethod
    def resolve_updated_since_grant(obj: AssetAccessRequest) -> bool:
        grant = _grant_of(obj)
        version = getattr(obj, "latest_version", None)
        if grant is None or version is None:
            return False
        return version.published_at > grant.granted_at


class DeveloperAccessPagination(NinjaPagination):
    """Pages the requests, then resolves every row's served version in one batch."""

    def paginate_queryset(self, queryset: Any, pagination: Any, **params: Any) -> Any:
        page = super().paginate_queryset(queryset, pagination, **params)
        page["results"] = DeveloperAccessService().attach_latest_versions(list(page["results"]))
        return page


@router.get("developers/access/", response=list[DeveloperAccessOut])
@paginate(DeveloperAccessPagination)
def list_developer_access(request: Request, status: AssetAccessRequest.StatusChoice | None = Query(None)):
    """The signed-in developer's access requests and grants, newest first."""
    return DeveloperAccessService().list(request.user, status)
