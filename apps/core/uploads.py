import hashlib
import secrets
from typing import TYPE_CHECKING
import uuid

from apps.core.slugs import slugify_text

if TYPE_CHECKING:
    from apps.content.models import (
        Asset,
        AssetPreview,
        AssetVersion,
        RecitationAyahTiming,
        RecitationSurahTrack,
        Reciter,
    )
    from apps.publishers.models import Publisher


def upload_to_publisher_icons(instance: "Publisher", filename: str) -> str:
    """
    Generate upload path for publisher icon images
    Format: uploads/publishers/{publisher_id}/icon.{ext}
    """
    ext = filename.split(".")[-1].lower()
    filename = f"icon.{ext}"
    return f"uploads/publishers/{instance.id}/{filename}"


def upload_to_asset_thumbnails(instance: "Asset", filename: str) -> str:
    """
    Generate upload path for asset thumbnail images
    Format: uploads/assets/{asset_id}/thumbnail.{ext}
    """
    ext = filename.split(".")[-1].lower()
    filename = f"thumbnail.{ext}"
    return f"uploads/assets/{instance.id}/{filename}"


def upload_to_asset_preview_images(instance: "AssetPreview", filename: str) -> str:
    """
    Generate upload path for asset preview images
    Format: uploads/assets/{asset_id}/preview/{filename}
    """
    safe_filename = slugify_text(filename.rsplit(".", 1)[0], max_length=255) + "." + filename.split(".")[-1].lower()
    return f"uploads/assets/{instance.asset_id}/preview/{safe_filename}"


def upload_to_asset_files(instance: "AssetVersion", filename: str) -> str:
    """
    Generate upload path for asset version files
    Format: uploads/assets/{asset_id}/versions/{asset_version_id}/{filename}
    """
    # Keep original filename for downloadable assets
    safe_filename = slugify_text(filename.rsplit(".", 1)[0], max_length=255) + "." + filename.split(".")[-1].lower()
    version_id = instance.pk or f"tmp-{uuid.uuid4().hex[:8]}"
    return f"uploads/assets/{instance.asset_id}/versions/{version_id}/{safe_filename}"


def draft_state_digest(audio_name: str, timings_fingerprint: str | None) -> str:
    """A short digest of a draft track's audio and timings: a replacement key carries it (see below)."""
    return hashlib.sha256(f"{audio_name}|{timings_fingerprint or ''}".encode()).hexdigest()[:12]


def recitation_draft_audio_key(
    asset_id: int,
    quality_id: int,
    surah_number: int,
    ext: str = "mp3",
    replaces_track_id: int | None = None,
    replaces_state: str | None = None,
) -> str:
    """A new, never reused storage key for an uploaded surah track (B40).

    Each upload gets a fresh random token, so an upload never overwrites a file that a
    published track or a recitation version still serves. A replacement upload's key ends
    ``-r{track id}-{state}``: the draft track it deletes when it finishes, and the digest
    (``draft_state_digest``) of the audio and timings that track had at start, so a restore (or
    any other edit) that changed them meanwhile isn't deleted. Storage binds the key to its upload, so finish
    can neither change nor drop them.
    """
    replaces = f"-r{replaces_track_id}-{replaces_state}" if replaces_track_id else ""
    return (
        f"uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}-{secrets.token_hex(6)}{replaces}.{ext}"
    )


def upload_to_recitation_surah_track_files(instance: "RecitationSurahTrack", filename: str) -> str:
    """
    Generate upload path for recitation surah track audio files (admin uploads).
    Format: uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}-{token}.{ext}
    """
    ext = filename.split(".")[-1].lower() if "." in filename else "mp3"
    return recitation_draft_audio_key(instance.asset_id, instance.quality_id, int(instance.surah_number), ext)


def upload_to_recitation_track_waveform_peaks(instance: "RecitationSurahTrack", filename: str) -> str:
    """
    Generate upload path for a recitation track's precomputed waveform peaks.
    Format: uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}/waveform_peaks.bin

    Sits in the same per-quality, per-surah directory as the sliced ayah files, so variants
    of one surah never share a peaks file.
    """
    return (
        f"uploads/assets/{instance.asset_id}/recitations/{instance.quality_id}/"
        f"{int(instance.surah_number):03}/waveform_peaks.bin"
    )


def upload_to_reciter_image(instance: "Reciter", filename: str) -> str:
    """
    Generate upload path for publisher icon images
    Format: uploads/reciters/{reciter_id}/image.{ext}
    """
    ext = filename.split(".")[-1].lower()
    filename = f"icon.{ext}"
    return f"uploads/reciters/{instance.id}/{filename}"


# Part of every ayah slice's key. 2: slices cut before it were silent past the first seconds of the
# surah (their fades ran on the surah's timeline), so every slice gets a new name once re-cut, and
# no cache serves the silent file under the new URL.
AYAH_SLICE_FORMAT = 2


def recitation_ayah_slice_key(
    asset_id: int,
    quality_id: int,
    surah_number: int,
    ayah_number: int,
    audio_name: str,
    start_ms: int,
    end_ms: int,
) -> str:
    """
    Content-addressed storage key for one sliced per-ayah audio file (B40).

    Format: uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}/ayah_{ayah_number:03}_{token}.mp3

    ``token`` digests exactly what decides the slice's bytes: the source audio's storage
    name (never overwritten), the ayah's start and end, and ``AYAH_SLICE_FORMAT`` (raised
    when the slicer starts cutting differently). A served slice URL therefore never changes
    content, and a new cut always gets a new name. Non-security digest (blake2b), like the
    ayah-range clip keys.
    """
    digest = hashlib.blake2b(digest_size=6)
    digest.update(f"{audio_name}\x00{start_ms}:{end_ms}\x00{AYAH_SLICE_FORMAT}".encode())
    return (
        f"uploads/assets/{asset_id}/recitations/{quality_id}/{surah_number:03}/"
        f"ayah_{ayah_number:03}_{digest.hexdigest()}.mp3"
    )


def upload_to_recitation_ayah_audio(instance: "RecitationAyahTiming", filename: str) -> str:
    """
    Storage key for one sliced per-ayah audio file: the same content-addressed key the
    slicer writes (``recitation_ayah_slice_key``). Never coupled to user input.
    """
    track = instance.track
    return recitation_ayah_slice_key(
        track.asset_id,
        track.quality_id,
        int(track.surah_number),
        int(instance.ayah_key.split(":")[1]),
        track.audio_file.name,
        instance.start_ms,
        instance.end_ms,
    )
