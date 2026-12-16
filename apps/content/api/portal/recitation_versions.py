"""Portal: numbered versions of a recitation quality (B40)."""

import logging
from typing import Literal

from django.db.models import Count
from django.utils.translation import gettext_lazy as _
from ninja import Field, Schema
from pydantic import AwareDatetime

from apps.content.api.portal.recitation_qualities import _get_recitation_or_404
from apps.content.models import Asset, AssetVersion, RecitationQuality
from apps.content.services.asset_content import VersionBump, next_version_number
from apps.content.services.recitation_version import (
    FIRST_VERSION_NUMBER,
    RecitationVersionService,
    VersionStatus,
    version_status,
)
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import check_permission, permission_class
from apps.core.permissions import PermissionChoice

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])
logger = logging.getLogger(__name__)

BASE = "recitations/{recitation_slug}/qualities/{quality_slug}/versions/"


# --- Schemas ---


class RecitationVersionOut(Schema):
    id: int
    name: str
    label_en: str = ""
    label_ar: str = ""
    summary_en: str = ""
    summary_ar: str = ""
    created_by: str | None = None
    created_at: AwareDatetime
    tracks_count: int = Field(0, description="Surahs in this version")
    status: VersionStatus = Field(
        description=(
            "awaiting_review: some surah changes are not approved yet; approved: ready to publish; "
            "published: what apps get now; previously_published: published before, not now"
        )
    )
    is_published: bool = False
    first_published_at: AwareDatetime | None = None
    changes_count: int = Field(0, description="Surah changes to review")
    approved_count: int = Field(0, description="Surah changes approved")
    publishing_rolls_back: bool = Field(False, description="Publishing it goes back to before the published version")
    is_latest: bool = False
    delete_blocked_reason: Literal["version_not_latest", "version_published"] | None = None

    @staticmethod
    def resolve_created_by(obj: AssetVersion) -> str | None:
        return obj.created_by.name if obj.created_by_id and obj.created_by else None

    @staticmethod
    def resolve_label_en(obj: AssetVersion) -> str:
        return obj.label_en or ""

    @staticmethod
    def resolve_label_ar(obj: AssetVersion) -> str:
        return obj.label_ar or ""

    @staticmethod
    def resolve_summary_en(obj: AssetVersion) -> str:
        return obj.summary_en or ""

    @staticmethod
    def resolve_summary_ar(obj: AssetVersion) -> str:
        return obj.summary_ar or ""


class SurahChangeOut(Schema):
    surah_number: int
    change: Literal["added", "removed", "modified"]
    audio_changed: bool
    timings_changed: bool
    change_id: int | None = Field(None, description="The review row of this surah change (versions only)")
    review_state: Literal["approved", "commented"] | None = None
    comment: str = ""
    reviewed_by: str | None = None
    reviewed_at: AwareDatetime | None = None


class PendingChangesOut(Schema):
    latest_version: str | None = Field(None, description="Number of the latest version (null: none yet)")
    published_version: str | None = Field(None, description="Number of the version apps get (null: none yet)")
    next_minor: str
    next_major: str
    changes: list[SurahChangeOut] = Field(description="Draft changes since the latest version")
    copies_changed: bool = Field(
        False,
        description="New or remade lower-quality copies (generated qualities) the next version would publish",
    )


class CreateVersionIn(Schema):
    bump: VersionBump = "minor"
    label_en: str = Field(default="", max_length=255)
    label_ar: str = Field(default="", max_length=255)
    summary_en: str = ""
    summary_ar: str = ""


class UpdateVersionIn(Schema):
    label_en: str | None = Field(default=None, max_length=255)
    label_ar: str | None = Field(default=None, max_length=255)
    summary_en: str | None = None
    summary_ar: str | None = None


class ApproveChangesIn(Schema):
    change_ids: list[int] | None = Field(None, description="The changes to approve; all of the version's when omitted")


class ApproveChangesOut(Schema):
    approved: int


class ReviewChangeIn(Schema):
    state: Literal["approved", "commented"]
    comment: str = ""


class UnpublishIn(Schema):
    reason: str = Field(max_length=500, description="Why apps stop getting this quality; required")


class PublishVersionIn(Schema):
    reason: str = Field(default="", max_length=500, description="Required when publishing an older version")


# --- Helpers ---

_NOT_FOUND = (
    NinjaErrorResponse[Literal["recitation_not_found"]]
    | NinjaErrorResponse[Literal["quality_not_found"]]
    | NinjaErrorResponse[Literal["version_not_found"]]
)
# Generated (lower-bitrate) qualities are versioned and published with their source quality (B43).
_GENERATED = NinjaErrorResponse[Literal["generated_quality_read_only"]]
_AUTH = {
    401: NinjaErrorResponse[Literal["authentication_error"]],
    403: NinjaErrorResponse[Literal["permission_denied"]],
}


def _get_quality_or_404(asset: Asset, quality_slug: str) -> RecitationQuality:
    try:
        return RecitationQuality.objects.select_related("asset", "published_version").get(
            asset=asset, slug=quality_slug
        )
    except RecitationQuality.DoesNotExist as exc:
        raise ItqanError(
            error_name="quality_not_found",
            message=_("Quality {slug} not found for this recitation.").format(slug=quality_slug),
            status_code=404,
        ) from exc


def _resolve(request: Request, recitation_slug: str, quality_slug: str) -> RecitationQuality:
    return _get_quality_or_404(_get_recitation_or_404(request, recitation_slug), quality_slug)


def _get_version_or_404(quality: RecitationQuality, version_id: int) -> AssetVersion:
    try:
        return AssetVersion.objects.select_related("created_by").get(pk=version_id, recitation_quality=quality)
    except AssetVersion.DoesNotExist as exc:
        raise ItqanError(
            error_name="version_not_found",
            message=_("Version {id} not found for this quality.").format(id=version_id),
            status_code=404,
        ) from exc


def _decorate(versions: list[AssetVersion], quality: RecitationQuality, latest_id: int | None) -> list[AssetVersion]:
    """Fill the computed fields of RecitationVersionOut (1 query for all review counts)."""
    service = RecitationVersionService()
    counts = service.review_counts([v.id for v in versions])
    published = quality.published_version
    for v in versions:
        total, approved = counts.get(v.id, (0, 0))
        v.changes_count, v.approved_count = total, approved
        v.status = version_status(v, quality, (total, approved))
        v.is_published = quality.published_version_id == v.id
        v.publishing_rolls_back = published is not None and not v.is_published and v.publishing_rolls_back(published)
        v.is_latest = v.id == latest_id
        if v.first_published_at is not None:
            v.delete_blocked_reason = "version_published"
        elif not v.is_latest:
            v.delete_blocked_reason = "version_not_latest"
        else:
            v.delete_blocked_reason = None
        if not hasattr(v, "tracks_count"):
            v.tracks_count = v.recitation_tracks.count()
    return versions


def _one(version: AssetVersion, quality: RecitationQuality) -> AssetVersion:
    quality.refresh_from_db(fields=["published_version"])
    latest = RecitationVersionService().repo.latest_version(quality.id)
    return _decorate([version], quality, latest.id if latest else None)[0]


def _changes_out(changes) -> list[dict]:
    return [
        {
            "surah_number": c.surah_number,
            "change": c.change,
            "audio_changed": c.audio_changed,
            "timings_changed": c.timings_changed,
            "change_id": c.change_id,
            "review_state": c.review_state,
            "comment": c.comment,
            "reviewed_by": c.reviewed_by,
            "reviewed_at": c.reviewed_at,
        }
        for c in changes
    ]


def _pending_out(quality: RecitationQuality) -> dict:
    service = RecitationVersionService()
    names = service.repo.version_names(quality.id)
    latest = service.repo.latest_version(quality.id)
    quality.refresh_from_db(fields=["published_version"])
    published = quality.published_version
    return {
        "latest_version": latest.name if latest else None,
        "published_version": published.name if published else None,
        "next_minor": next_version_number(names, start=FIRST_VERSION_NUMBER, bump="minor"),
        "next_major": next_version_number(names, start=FIRST_VERSION_NUMBER, bump="major"),
        "changes": _changes_out(service.pending_changes(quality)),
        "copies_changed": service.copies_changed(quality),
    }


def _require_review(request: Request) -> None:
    check_permission(
        request.user, PermissionChoice.PORTAL_REVIEW_CONTENT, raise_exception=True, publisher=request.publisher
    )


# --- Endpoints ---


@router.get(BASE, response={200: list[RecitationVersionOut], **_AUTH, 404: _NOT_FOUND})
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def list_recitation_versions(request: Request, recitation_slug: str, quality_slug: str):
    """The quality's versions, newest first, with their review and publishing state."""
    quality = _resolve(request, recitation_slug, quality_slug)
    versions = list(
        AssetVersion.objects.filter(recitation_quality=quality)
        .select_related("created_by")
        .annotate(tracks_count=Count("recitation_tracks"))
        .order_by("-created_at", "-id")
    )
    return _decorate(versions, quality, versions[0].id if versions else None)


@router.get(f"{BASE}pending/", response={200: PendingChangesOut, **_AUTH, 404: _NOT_FOUND})
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def pending_recitation_version_changes(request: Request, recitation_slug: str, quality_slug: str):
    """What the draft changed since the latest version: what "Create version" would freeze."""
    return _pending_out(_resolve(request, recitation_slug, quality_slug))


@router.post(
    BASE,
    response={
        201: RecitationVersionOut,
        400: NinjaErrorResponse[Literal["no_changes"]]
        | NinjaErrorResponse[Literal["generation_in_progress"]]
        | _GENERATED,
        **_AUTH,
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def create_recitation_version(request: Request, recitation_slug: str, quality_slug: str, data: CreateVersionIn):
    """Freeze the quality's draft (audio and timings) into its next version number, for review."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = RecitationVersionService().create(quality, user=request.user, **data.dict())
    return 201, _one(version, quality)


@router.get(f"{BASE}{{version_id}}/changes/", response={200: list[SurahChangeOut], **_AUTH, 404: _NOT_FOUND})
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def recitation_version_changes(request: Request, recitation_slug: str, quality_slug: str, version_id: int):
    """What the version changed against the one before it, with each surah's review."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    return _changes_out(RecitationVersionService().changes(version))


@router.post(
    f"{BASE}{{version_id}}/changes/approve/",
    response={
        200: ApproveChangesOut,
        400: NinjaErrorResponse[Literal["version_already_published"]] | _GENERATED,
        **_AUTH,
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def approve_recitation_version_changes(
    request: Request, recitation_slug: str, quality_slug: str, version_id: int, data: ApproveChangesIn
):
    """Approve the version's surah changes (all of them when no ids are given). Needs "Review content"."""
    _require_review(request)
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    return {"approved": RecitationVersionService().approve(version, user=request.user, change_ids=data.change_ids)}


@router.patch(
    f"{BASE}{{version_id}}/changes/{{change_id}}/",
    response={
        200: SurahChangeOut,
        400: NinjaErrorResponse[Literal["version_already_published"]]
        | NinjaErrorResponse[Literal["comment_required"]]
        | _GENERATED,
        **_AUTH,
        404: _NOT_FOUND | NinjaErrorResponse[Literal["change_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def review_recitation_version_change(
    request: Request, recitation_slug: str, quality_slug: str, version_id: int, change_id: int, data: ReviewChangeIn
):
    """Approve one surah change, or comment on what needs fixing. Needs "Review content"."""
    _require_review(request)
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    change = RecitationVersionService().review(
        version, change_id, state=data.state, comment=data.comment, user=request.user
    )
    return _changes_out([change])[0]


@router.post(
    f"{BASE}{{version_id}}/publish/",
    response={
        200: RecitationVersionOut,
        400: NinjaErrorResponse[Literal["version_not_approved"]]
        | NinjaErrorResponse[Literal["rollback_reason_required"]]
        | NinjaErrorResponse[Literal["version_removed"]]
        | _GENERATED,
        **_AUTH,
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_PUBLISH_CONTENT)])
def publish_recitation_version(
    request: Request, recitation_slug: str, quality_slug: str, version_id: int, data: PublishVersionIn
):
    """Make an approved version the one apps get. An older version needs a reason (a rollback)."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    version = RecitationVersionService().publish(version, user=request.user, reason=data.reason)
    return _one(version, quality)


@router.post(
    f"{BASE}unpublish/",
    response={
        204: None,
        400: NinjaErrorResponse[Literal["not_published"]] | NinjaErrorResponse[Literal["reason_required"]] | _GENERATED,
        **_AUTH,
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_PUBLISH_CONTENT)])
def unpublish_recitation_quality(request: Request, recitation_slug: str, quality_slug: str, data: UnpublishIn):
    """Stop serving the quality: apps get nothing from it until a version is published again."""
    quality = _resolve(request, recitation_slug, quality_slug)
    RecitationVersionService().unpublish(quality, user=request.user, reason=data.reason)
    return 204, None


@router.patch(f"{BASE}{{version_id}}/", response={200: RecitationVersionOut, 400: _GENERATED, **_AUTH, 404: _NOT_FOUND})
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def update_recitation_version(
    request: Request, recitation_slug: str, quality_slug: str, version_id: int, data: UpdateVersionIn
):
    """Edit a version's name (label) or summary; its number and content never change."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    return _one(RecitationVersionService().update(version, **data.dict()), quality)


@router.delete(
    f"{BASE}{{version_id}}/",
    response={
        204: None,
        400: NinjaErrorResponse[Literal["version_not_latest"]]
        | NinjaErrorResponse[Literal["version_published"]]
        | _GENERATED,
        **_AUTH,
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_DELETE_RECITATION)])
def delete_recitation_version(request: Request, recitation_slug: str, quality_slug: str, version_id: int):
    """Delete the quality's newest version, unless it was ever published. The draft is not touched."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    RecitationVersionService().delete(version)
    return 204, None


@router.post(
    f"{BASE}{{version_id}}/restore/",
    response={
        200: PendingChangesOut,
        400: _GENERATED | NinjaErrorResponse[Literal["generation_in_progress"]],
        **_AUTH,
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def restore_recitation_version(request: Request, recitation_slug: str, quality_slug: str, version_id: int):
    """Load this version into the draft (nothing is published); returns the draft's changes."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    RecitationVersionService().restore(version, user=request.user)
    return _pending_out(quality)
