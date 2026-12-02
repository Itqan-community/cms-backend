"""The portal timing editor's API: one recitation track's ayah timings and their review state."""

from datetime import datetime
from typing import Literal

from ninja import Schema

from apps.content.services.admin.recitation_track_timings_service import RecitationTrackTimingsService
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.permission_required import permission_required
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.permission_utils import permission_class
from apps.core.permissions import PermissionChoice

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class TrackTimingAyahOut(Schema):
    ayah_key: str
    number: int
    text: str
    start_ms: int | None
    end_ms: int | None
    review_status: Literal["unreviewed", "approved", "flagged"] | None
    reviewed_by: str | None
    reviewed_at: datetime | None


class TrackTimingsOut(Schema):
    track_id: int
    asset_id: int
    quality_id: int
    surah_number: int
    duration_ms: int | None
    revision: str
    ayahs: list[TrackTimingAyahOut]


@router.get(
    "recitation-tracks/{int:track_id}/timings/",
    response={
        200: TrackTimingsOut,
        401: NinjaErrorResponse[Literal["authentication_error"]],
        403: NinjaErrorResponse[Literal["permission_denied"]],
        404: NinjaErrorResponse[Literal["track_not_found"]],
    },
)
@permission_required([permission_class(PermissionChoice.PORTAL_READ_RECITATION)])
def get_track_timings(request: Request, track_id: int):
    """Every ayah of the track's surah, with its Uthmani text, timing (null when untimed) and review state.

    `revision` fingerprints the timings; send it back when saving so a stale edit is refused.
    """
    service = RecitationTrackTimingsService()
    track = service.get_track(track_id, request.publisher_q("asset__publisher"))
    return service.read(track)
