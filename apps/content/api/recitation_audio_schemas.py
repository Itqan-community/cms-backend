"""Quality and audio-file fields shared by the consumer recitation APIs (public, tenant, internal).

Generated qualities are lower-bitrate copies the server made from another quality's uploads;
the audio fields follow the Marqoom v2 spec. All fields are additive, so existing clients
are unaffected.
"""

from __future__ import annotations

from typing import Any

from ninja import Field, Schema

from apps.content.models import Asset, RecitationQuality, RecitationSurahTrack


class RecitationQualityOut(Schema):
    name: str
    slug: str
    is_default: bool
    generated: bool = Field(
        False, description="True for a quality the server generated from another one (a lower-bitrate copy)."
    )
    generated_from: str | None = Field(None, description="Slug of the quality it was generated from.")
    bitrate_kbps: int | None = Field(None, description="Generated qualities: the bitrate of their files, in kbps.")


def quality_rows(asset: Asset, qualities: list[RecitationQuality]) -> list[dict[str, Any]]:
    """Serialize ``qualities`` of ``asset``; reads the prefetched qualities, so no extra query."""
    slugs = {q.id: q.slug for q in asset.recitation_qualities.all()}
    return [
        {
            "name": q.name,
            "slug": q.slug,
            "is_default": q.is_default,
            "generated": q.generated_from_id is not None,
            "generated_from": slugs.get(q.generated_from_id),
            "bitrate_kbps": q.generated_bitrate_kbps,
        }
        for q in qualities
    ]


class TrackAudioFieldsOut(Schema):
    generated: bool = Field(
        False, description="True when the file is a server-made copy of another quality's (a generated quality)."
    )
    bitrate_kbps: int | None = Field(None, description="Bitrate of the file in kbps; null until it is measured.")
    sha256: str | None = Field(None, description="SHA-256 of the file (hex); null until it is measured.")
    sample_rate_hz: int | None = Field(None, description="Sample rate of the file in Hz; null until measured.")
    channels: int | None = Field(None, description="Number of audio channels; null until measured.")

    @staticmethod
    def resolve_generated(obj: RecitationSurahTrack) -> bool:
        # The quality, not the row: published rows are rebuilt from a version and keep no
        # link to their source track (B40). Served track queries select_related the quality.
        return obj.quality.generated_from_id is not None

    @staticmethod
    def resolve_sha256(obj: RecitationSurahTrack) -> str | None:
        return obj.sha256 or None


def track_audio_fields(track: RecitationSurahTrack, quality: RecitationQuality | None = None) -> dict[str, Any]:
    """The TrackAudioFieldsOut values of a track, for views that build their JSON by hand.

    Pass ``quality`` when the track's quality isn't loaded with it.
    """
    quality = quality or track.quality
    return {
        "generated": quality.generated_from_id is not None,
        "bitrate_kbps": track.bitrate_kbps,
        "sha256": track.sha256 or None,
        "sample_rate_hz": track.sample_rate_hz,
        "channels": track.channels,
    }
