import json
from typing import Literal

from django.db.models import Q
from django.http import HttpResponse
from django.utils.translation import gettext_lazy as _
from ninja import Query, Schema

from apps.content.cache import (
    public_recitation_cache_control,
    quality_cache_token,
    read_recitation_cache,
    recitation_range_cache_key,
    store_recitation_cache,
)
from apps.content.repositories.recitation import RecitationRepository
from apps.content.services.asset_access import enforce_asset_access_on_public_api
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import reject_renamed_folder_param
from apps.content.services.recitation_range import RecitationRangeService
from apps.core.ninja_utils.errors import ItqanError, NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag

router = ItqanRouter(tags=[NinjaTag.RECITATIONS])


class RangeAyahTimingOut(Schema):
    # One ayah inside the combined clip: absolute offsets in the source surah
    # file plus offset_ms relative to the clip start (0-based) for players.
    ayah_key: str
    start_ms: int
    end_ms: int
    duration_ms: int
    offset_ms: int


class RecitationRangeOut(Schema):
    # Combined audio for a contiguous ayah range: served as JSON + R2 URL so
    # the clip itself stays CDN-cacheable and repeats never re-encode.
    # Query params use ?from=&to= (aliased on input); the response exposes
    # plain from_ayah/to_ayah keys to avoid alias-serialization surprises.
    asset_id: int
    surah_number: int
    from_ayah: int
    to_ayah: int
    quality: str
    audio_url: str
    duration_ms: int
    size_bytes: int
    ayahs_timings: list[RangeAyahTimingOut]


@router.get(
    "recitations/{asset_id}/{surah_number}/range/",
    response={
        400: NinjaErrorResponse[Literal["folder_param_renamed"]] | NinjaErrorResponse[Literal["validation_error"]],
        200: RecitationRangeOut,
        401: NinjaErrorResponse[Literal["authentication_required"]] | NinjaErrorResponse[Literal["invalid_api_key"]],
        403: NinjaErrorResponse[Literal["access_denied"]],
        404: NinjaErrorResponse[Literal["asset_not_found"]]
        | NinjaErrorResponse[Literal["track_not_found"]]
        | NinjaErrorResponse[Literal["quality_not_found"]],
    },
)
def get_recitation_range(
    request: Request,
    asset_id: int,
    surah_number: int,
    from_ayah: int = Query(..., alias="from", ge=1),
    to_ayah: int = Query(..., alias="to", ge=1),
    quality: str | None = Query(None),
):
    reject_renamed_folder_param(request)
    # Key on the *requested* quality (not the resolved one) so the warm path
    # needs no DB read; quality_cache_token keeps raw names safe in the key.
    # "from" is a Python keyword, hence the from_ayah alias above.
    _resp_key = recitation_range_cache_key(asset_id, surah_number, from_ayah, to_ayah, quality_cache_token(quality))

    # Read before the DB, so a change committed meanwhile retires what this request stores.
    generation, drawn, cached_resp, is_open_access = read_recitation_cache(asset_id, _resp_key)
    if cached_resp is not None:
        # Warm path: enforce access from cached metadata (no DB query), then
        # attribute usage before returning the pre-serialized JSON bytes.
        if not is_open_access:
            enforce_asset_access_on_public_api(
                getattr(request, "user", None),
                asset_id=asset_id,
                is_open_access=is_open_access,
            )

        resp = HttpResponse(cached_resp, content_type="application/json")
        resp["Cache-Control"] = public_recitation_cache_control(is_open_access)
        return resp

    # Cache miss - hit DB.
    repo = RecitationRepository()
    service = RecitationService(repo)

    asset = repo.get_asset_object(asset_id, Q(in_public_api=True))
    if not asset:
        raise ItqanError(
            error_name="asset_not_found",
            message=_("Asset with id {id} not found.").format(id=asset_id),
            status_code=404,
        )

    enforce_asset_access_on_public_api(getattr(request, "user", None), asset)

    # Publisher comes from the served Asset (select_related in get_asset_object).
    publisher_name = asset.publisher.name if asset.publisher_id else None
    asset_meta = {
        "name_ar": asset.name_ar,
        "publisher_id": asset.publisher_id,
        "publisher_name": publisher_name,
        "is_open_access": asset.is_open_access,
    }

    # Validate the range (400 on bad order/bounds/gaps) and resolve track+quality.
    track, resolved_quality, subset, start_ms, end_ms = service.get_range_segment(
        asset_id,
        surah_number,
        from_ayah,
        to_ayah,
        quality=quality,
        require_visible_quality=True,
    )

    # Serve the persisted clip when present; otherwise cut once from the surah
    # track (fades only at outer boundaries) and upload it under a
    # deterministic key so the next identical request is a cache/R2 hit.
    built = RecitationRangeService().get_or_build_range_audio(
        track, resolved_quality, surah_number, from_ayah, to_ayah, start_ms, end_ms, subset
    )

    payload = {
        "asset_id": asset.id,
        "surah_number": surah_number,
        "from_ayah": from_ayah,
        "to_ayah": to_ayah,
        "quality": resolved_quality.slug,
        "audio_url": built["audio_url"],
        "duration_ms": built["duration_ms"],
        "size_bytes": built["size_bytes"],
        "ayahs_timings": [
            {
                "ayah_key": t.ayah_key,
                "start_ms": t.start_ms,
                "end_ms": t.end_ms,
                "duration_ms": t.duration_ms,
                "offset_ms": t.start_ms - start_ms,
            }
            for t in subset
        ],
    }

    response_bytes = json.dumps(payload).encode()
    store_recitation_cache(asset_id, generation, drawn, asset_meta, resp_key=_resp_key, body=response_bytes)

    resp = HttpResponse(response_bytes, content_type="application/json")
    resp["Cache-Control"] = public_recitation_cache_control(asset.is_open_access)
    return resp
