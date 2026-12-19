"""Gallery: a sample of what a recitation sounds like or a font looks like."""

from typing import Literal

from django.shortcuts import get_object_or_404
from ninja import Field, Path, Query, Schema

from apps.content.api.recitation_timing_schemas import (
    AyahTimingEntryOut,
    SentenceTimingEntryOut,
    WordTimingEntryOut,
)
from apps.content.models import Asset
from apps.content.services.asset_preview import AssetPreviewService
from apps.content.services.recitation_timing_levels import TimingLevelName, levels_of_track
from apps.core.mixins.constants import QURAN_SURAHS
from apps.core.ninja_utils.errors import NinjaErrorResponse
from apps.core.ninja_utils.request import Request
from apps.core.ninja_utils.router import ItqanRouter
from apps.core.ninja_utils.tags import NinjaTag
from apps.core.ninja_utils.types import AbsoluteUrl
from apps.core.utils.consistent_reads import consistent_reads

router = ItqanRouter(tags=[NinjaTag.ASSETS])


class PreviewTrackOut(Schema):
    track_id: int = Field(description="The recording; pass it as `track` when asking for its timings")
    surah_number: int
    surah_name: str
    surah_name_en: str
    audio_url: AbsoluteUrl
    duration_ms: int
    timing_levels: list[TimingLevelName]


class RecitationPreviewOut(Schema):
    tracks: list[PreviewTrackOut]


class PreviewAyahOut(Schema):
    ayah_key: str
    text: str


class RecitationPreviewTimingsOut(Schema):
    surah_number: int
    level: TimingLevelName
    levels: list[TimingLevelName]
    entries: list[AyahTimingEntryOut] | list[WordTimingEntryOut] | list[SentenceTimingEntryOut]
    ayahs: list[PreviewAyahOut]


class SampleAyahOut(Schema):
    ayah: int
    text: str


class FontPreviewOut(Schema):
    font_url: AbsoluteUrl
    file_name: str
    format: Literal["woff2", "woff", "truetype", "opentype"]
    sample: list[SampleAyahOut]


def _gallery_asset(request: Request, id: int) -> Asset:
    return get_object_or_404(Asset, request.publisher_q("publisher"), in_gallery=True, id=id)


@router.get(
    "assets/{id}/recitation-preview/",
    response={200: RecitationPreviewOut, 404: NinjaErrorResponse[Literal["recitation_preview_unavailable"]]},
    auth=None,
)
def asset_recitation_preview(request: Request, id: int):
    """The first few surahs of a recitation's default quality, to play in the gallery."""
    tracks = AssetPreviewService().recitation_tracks(_gallery_asset(request, id), request)
    return {
        "tracks": [
            {
                "track_id": track.pk,
                "surah_number": track.surah_number,
                "surah_name": QURAN_SURAHS[track.surah_number]["name"],
                "surah_name_en": QURAN_SURAHS[track.surah_number]["name_en"],
                "audio_url": url,
                "duration_ms": track.duration_ms,
                "timing_levels": levels_of_track(track),
            }
            for track, url in tracks
        ]
    }


@router.get(
    "assets/{id}/recitation-preview/surahs/{surah_number}/timings/",
    response={
        200: RecitationPreviewTimingsOut,
        404: NinjaErrorResponse[Literal["recitation_preview_unavailable"]]
        | NinjaErrorResponse[Literal["timing_level_not_found"]],
    },
    auth=None,
)
def asset_recitation_preview_timings(
    request: Request,
    id: int,
    surah_number: int = Path(..., ge=1, le=114),
    level: TimingLevelName = Query("ayah"),
    track: int | None = Query(None, description="The preview track's `track_id`: the recording being played"),
):
    """One preview surah's ayah, word or sentence timings and its ayahs' text, to highlight
    what is being recited while the gallery plays it."""
    # One snapshot for the gallery check and the recording chosen, so a recording published
    # after the asset left the gallery is never served as its preview.
    with consistent_reads():
        return AssetPreviewService().recitation_timings(_gallery_asset(request, id), surah_number, level, track)


@router.get(
    "assets/{id}/font-preview/",
    response={200: FontPreviewOut, 404: NinjaErrorResponse[Literal["font_preview_unavailable"]]},
    auth=None,
)
def asset_font_preview(request: Request, id: int, language: str | None = None):
    """A font's file (the font inside a zip upload) and Al-Fatiha to render in it,
    for one language (default: the source)."""
    preview = AssetPreviewService().font(_gallery_asset(request, id), language, request)
    return {
        "font_url": preview.url,
        "file_name": preview.file_name,
        "format": preview.format,
        "sample": [{"ayah": ayah.number_in_surah, "text": ayah.text} for ayah in preview.sample],
    }
