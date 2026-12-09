"""Portal: numbered versions of a recitation quality (B40)."""

import logging
from typing import Literal

from django.db.models import Count, Q
from django.utils.translation import gettext_lazy as _
from ninja import Field, Schema
from pydantic import AwareDatetime

from apps.content.api.portal.recitation_qualities import _get_recitation_or_404
from apps.content.models import Asset, AssetVersion, RecitationQuality
from apps.content.services.asset_content import VersionBump, next_version_number
from apps.content.services.recitation_version import FIRST_VERSION_NUMBER, RecitationVersionService
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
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
    unfrozen_count: int = Field(
        0, description="Surahs whose audio is still being copied to the version's own files (0 once done)"
    )
    is_latest: bool = False
    delete_blocked_reason: Literal["version_not_latest"] | None = None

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

    @staticmethod
    def resolve_is_latest(obj: AssetVersion) -> bool:
        return getattr(obj, "is_latest", False)

    @staticmethod
    def resolve_delete_blocked_reason(obj: AssetVersion) -> str | None:
        return None if getattr(obj, "is_latest", False) else "version_not_latest"


class SurahChangeOut(Schema):
    surah_number: int
    change: Literal["added", "removed", "modified"]
    audio_changed: bool
    timings_changed: bool


class PendingChangesOut(Schema):
    latest_version: str | None = Field(None, description="Number of the latest version (null: none yet)")
    next_minor: str
    next_major: str
    changes: list[SurahChangeOut]


class PublishVersionIn(Schema):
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


class RestoreVersionIn(Schema):
    summary_en: str | None = None
    summary_ar: str | None = None


# --- Helpers ---

_NOT_FOUND = (
    NinjaErrorResponse[Literal["recitation_not_found"]]
    | NinjaErrorResponse[Literal["quality_not_found"]]
    | NinjaErrorResponse[Literal["version_not_found"]]
)


def _get_quality_or_404(asset: Asset, quality_slug: str) -> RecitationQuality:
    try:
        return RecitationQuality.objects.select_related("asset").get(asset=asset, slug=quality_slug)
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


def _changes_out(changes) -> list[dict]:
    return [
        {
            "surah_number": c.surah_number,
            "change": c.change,
            "audio_changed": c.audio_changed,
            "timings_changed": c.timings_changed,
        }
        for c in changes
    ]


# --- Endpoints ---


@router.get(
    BASE,
    response={
        200: list[RecitationVersionOut],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def list_recitation_versions(request: Request, recitation_slug: str, quality_slug: str):
    """The quality's versions, newest first."""
    quality = _resolve(request, recitation_slug, quality_slug)
    versions = list(
        AssetVersion.objects.filter(recitation_quality=quality)
        .select_related("created_by")
        .annotate(
            tracks_count=Count("recitation_tracks"),
            unfrozen_count=Count("recitation_tracks", filter=Q(recitation_tracks__audio_frozen=False)),
        )
        .order_by("-created_at", "-id")
    )
    if versions:
        versions[0].is_latest = True
    return versions


@router.get(
    f"{BASE}pending/",
    response={
        200: PendingChangesOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def pending_recitation_version_changes(request: Request, recitation_slug: str, quality_slug: str):
    """What the live tracks changed since the latest version: what "Publish version" would freeze."""
    quality = _resolve(request, recitation_slug, quality_slug)
    service = RecitationVersionService()
    names = service.repo.version_names(quality.id)
    latest = service.repo.latest_version(quality.id)
    return {
        "latest_version": latest.name if latest else None,
        "next_minor": next_version_number(names, start=FIRST_VERSION_NUMBER, bump="minor"),
        "next_major": next_version_number(names, start=FIRST_VERSION_NUMBER, bump="major"),
        "changes": _changes_out(service.pending_changes(quality)),
    }


@router.post(
    BASE,
    response={
        201: RecitationVersionOut,
        400: NinjaErrorResponse[Literal["no_changes"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def publish_recitation_version(request: Request, recitation_slug: str, quality_slug: str, data: PublishVersionIn):
    """Freeze the quality's live tracks (audio and timings) into its next version number."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = RecitationVersionService().publish(quality, user=request.user, **data.dict())
    version.is_latest = True
    version.tracks_count = version.recitation_tracks.count()
    version.unfrozen_count = version.recitation_tracks.filter(audio_frozen=False).count()
    return 201, version


@router.get(
    f"{BASE}{{version_id}}/changes/",
    response={
        200: list[SurahChangeOut],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def recitation_version_changes(request: Request, recitation_slug: str, quality_slug: str, version_id: int):
    """What the version changed against the one before it."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    return _changes_out(RecitationVersionService().changes(version))


@router.patch(
    f"{BASE}{{version_id}}/",
    response={
        200: RecitationVersionOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def update_recitation_version(
    request: Request, recitation_slug: str, quality_slug: str, version_id: int, data: UpdateVersionIn
):
    """Edit a version's name (label) or summary; its number and content never change."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    version = RecitationVersionService().update(version, **data.dict())
    latest = RecitationVersionService().repo.latest_version(quality.id)
    version.is_latest = latest is not None and latest.pk == version.pk
    version.tracks_count = version.recitation_tracks.count()
    version.unfrozen_count = version.recitation_tracks.filter(audio_frozen=False).count()
    return version


@router.delete(
    f"{BASE}{{version_id}}/",
    response={
        204: None,
        400: NinjaErrorResponse[Literal["version_not_latest"]],
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_DELETE_RECITATION)])
def delete_recitation_version(request: Request, recitation_slug: str, quality_slug: str, version_id: int):
    """Delete the quality's newest version. The live tracks are not touched."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    RecitationVersionService().delete(version)
    return 204, None


@router.post(
    f"{BASE}{{version_id}}/restore/",
    response={
        200: RecitationVersionOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: _NOT_FOUND,
        409: NinjaErrorResponse[Literal["version_audio_unavailable"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_UPDATE_RECITATION)])
def restore_recitation_version(
    request: Request, recitation_slug: str, quality_slug: str, version_id: int, data: RestoreVersionIn
):
    """Make the live tracks equal to this version again and publish that as a new version."""
    quality = _resolve(request, recitation_slug, quality_slug)
    version = _get_version_or_404(quality, version_id)
    restored = RecitationVersionService().restore(version, user=request.user, **data.dict())
    restored.is_latest = True
    restored.tracks_count = restored.recitation_tracks.count()
    restored.unfrozen_count = restored.recitation_tracks.filter(audio_frozen=False).count()
    return restored
