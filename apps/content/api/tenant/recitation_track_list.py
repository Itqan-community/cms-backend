from typing import Literal

from django.db.models import Q
from django.utils.translation import gettext_lazy as _
from ninja import Query, Schema
from ninja.pagination import paginate
from pydantic import Field

from apps.content.api.recitation_audio_schemas import TrackAudioFieldsOut
from apps.content.models import RecitationSurahTrack, Reciter
from apps.content.repositories.recitation import RecitationRepository
from apps.content.services.asset_access import enforce_asset_access_on_public_api
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import reject_renamed_folder_param
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.utils.media_urls import public_media_url

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class ReciterOut(Schema):
    id: int
    name: str
    image_url: str | None
    bio: str

    @staticmethod
    def resolve_image_url(obj: Reciter, context: dict) -> str | None:
        # Reciter photos are public: serve them from the CDN.
        return public_media_url(obj.image_url, context["request"]) if obj.image_url else None


class RecitationSurahTrackOut(TrackAudioFieldsOut):
    surah_number: int
    surah_name: str
    surah_name_en: str
    audio_url: str
    duration_ms: int
    size_bytes: int
    reciter: ReciterOut = Field(alias="asset.reciter")

    @staticmethod
    def resolve_audio_url(obj: RecitationSurahTrack, context: dict) -> str:
        # Open recitations go through the CDN (cached and counted in the usage reports).
        # Restricted ones keep the signed, expiring link, after the access check below.
        request = context["request"]
        if obj.asset.is_open_access:
            return public_media_url(obj.audio_file, request)
        return request.build_absolute_uri(obj.audio_file.url)

    @staticmethod
    def resolve_surah_name(obj: RecitationSurahTrack):
        return QURAN_SURAHS[obj.surah_number]["name"]

    @staticmethod
    def resolve_surah_name_en(obj: RecitationSurahTrack) -> str:
        return QURAN_SURAHS[obj.surah_number]["name_en"]


@router.get(
    "recitation-tracks/{asset_id}/",
    response={
        400: NinjaErrorResponse[Literal["folder_param_renamed"]],
        200: list[RecitationSurahTrackOut],
        401: NinjaErrorResponse[Literal["authentication_required"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]] | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
@paginate
def list_recitation_tracks(request: Request, asset_id: int, quality: str | None = Query(None)):
    reject_renamed_folder_param(request)
    repo = RecitationRepository()
    service = RecitationService(repo)

    # The service check handles presence and publisher ownership
    # For now, we use a helper to maintain the 404 behavior
    asset = repo.get_asset_object(asset_id, request.publisher_q("publisher") & Q(in_tenants=True))
    if not asset:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset with id {id} not found.").format(id=asset_id),
            status_code=404,
        )
    # Restricted recitations need an approved access request, as on the public API.
    enforce_asset_access_on_public_api(getattr(request, "user", None), asset)

    tracks = service.get_asset_tracks(
        asset_id,
        request.publisher_q("asset__publisher") & Q(asset__in_tenants=True),
        quality=quality,
        require_visible_quality=True,
    )

    return tracks
