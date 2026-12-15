"""
Precomputed waveform peaks for the portal's timestamp editor.

The editor used to download a whole surah MP3 and decode it in the browser. A two-hour surah
decodes to gigabytes of PCM, which the browser refuses or runs out of memory on. Here the
decode runs once per track on a worker: ffmpeg resamples to low-rate mono PCM on disk, and
the samples are folded into min/max buckets small enough to ship to the browser (about
1.4 MB for two hours).

File format (``RecitationSurahTrack.waveform_peaks``): interleaved signed 8-bit pairs,
``[min_0, max_0, min_1, max_1, ...]``, one pair per 1/WAVEFORM_PEAKS_PER_SECOND seconds.
A bucket's min is never above 0 and its max never below 0, matching how the editor draws.
"""

from array import array
import logging
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
from typing import Any, BinaryIO

from botocore.exceptions import BotoCoreError, ClientError
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from apps.content.cache import invalidate_recitation_tracks_cache
from apps.content.models import RecitationSurahTrack
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.services.admin.audio_probe import file_sha256, probe_audio
from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)

WAVEFORM_PEAKS_PER_SECOND = 100
WAVEFORM_DECODE_SAMPLE_RATE = 8_000
FFMPEG_WAVEFORM_TIMEOUT_SECONDS = 1_200

_SAMPLES_PER_BUCKET = WAVEFORM_DECODE_SAMPLE_RATE // WAVEFORM_PEAKS_PER_SECOND
_BYTES_PER_SAMPLE = 2  # s16le
_READ_BUCKETS = 4_096


def reduce_pcm_to_peaks(pcm: BinaryIO, samples_per_bucket: int = _SAMPLES_PER_BUCKET) -> bytes:
    """Fold signed 16-bit little-endian mono PCM into signed 8-bit min/max pairs.

    Reads in bucket-aligned chunks so memory stays flat however long the track is. The last
    bucket may be short; a trailing odd byte (a torn sample) is dropped.
    """
    bucket_bytes = samples_per_bucket * _BYTES_PER_SAMPLE
    peaks = array("b")
    pending = b""

    while chunk := pcm.read(bucket_bytes * _READ_BUCKETS):
        pending += chunk
        usable = len(pending) - len(pending) % bucket_bytes
        _append_bucket_extremes(peaks, pending[:usable], samples_per_bucket)
        pending = pending[usable:]

    tail = pending[: len(pending) - len(pending) % _BYTES_PER_SAMPLE]
    if tail:
        _append_bucket_extremes(peaks, tail, samples_per_bucket)

    return peaks.tobytes()


def _append_bucket_extremes(peaks: array, data: bytes, samples_per_bucket: int) -> None:
    samples = array("h")
    samples.frombytes(data)
    if sys.byteorder == "big":
        samples.byteswap()

    for start in range(0, len(samples), samples_per_bucket):
        bucket = samples[start : start + samples_per_bucket]
        # >> 8 maps int16 [-32768, 32767] onto int8 [-128, 127] exactly.
        peaks.append(min(min(bucket), 0) >> 8)
        peaks.append(max(max(bucket), 0) >> 8)


def after_audio_fields_changed(track: RecitationSurahTrack) -> None:
    """After commit, clear the cached track responses of the track's recitation and rebuild the
    recitations JSON of its quality: both carry the audio fields. (They are saved with
    ``QuerySet.update``, which sends no ``post_save`` for the cache receiver; every row of a file
    belongs to the track's recitation.)"""
    from apps.content.tasks import sync_recitations_json_task

    asset_id, quality_id = track.asset_id, track.quality_id
    transaction.on_commit(lambda: invalidate_recitation_tracks_cache(asset_id), robust=True)
    transaction.on_commit(
        lambda: sync_recitations_json_task.delay(asset_id=asset_id, quality_id=quality_id), robust=True
    )


class RecitationWaveformPeaksService:
    """Compute and store the waveform peaks of one recitation track."""

    def __init__(self, repository: RecitationTrackRepository | None = None) -> None:
        self.repository = repository or RecitationTrackRepository()

    def compute_for_track(self, track_id: int, audio_fields_only: bool = False) -> dict[str, Any]:
        """Decode the track's audio and store its peaks; returns track/asset ids and the peaks size.

        Also stores the Marqoom audio fields (bitrate, sample rate, channels, sha256) of every
        upload. ``audio_fields_only`` skips the waveform (the backfill of those fields).
        """
        try:
            track = RecitationSurahTrack.objects.get(pk=track_id)
        except RecitationSurahTrack.DoesNotExist as exc:
            raise ItqanError(
                error_name="track_not_found",
                message=_("Recitation track {track_id} not found.").format(track_id=track_id),
                status_code=404,
            ) from exc

        if not track.audio_file:
            return {"track_id": track.id, "asset_id": track.asset_id, "peaks_bytes": 0}

        temp_dir = Path(tempfile.mkdtemp(prefix="waveform-peaks-"))
        try:
            source_path = temp_dir / "source.mp3"
            pcm_path = temp_dir / "samples.pcm"
            self._download_audio(track, source_path)
            self._save_audio_fields(track, source_path, required=audio_fields_only)
            if audio_fields_only:
                return {"track_id": track.id, "asset_id": track.asset_id, "peaks_bytes": 0}
            self._decode_to_pcm(track, source_path, pcm_path)
            with open(pcm_path, "rb") as pcm:
                peaks = reduce_pcm_to_peaks(pcm)
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        try:
            self.repository.save_waveform_peaks(track, peaks)
        except (ClientError, BotoCoreError, OSError) as exc:
            logger.warning("Failed to store waveform peaks for track %s", track.id, exc_info=True)
            raise ItqanError(
                error_name="storage_error",
                message=_("Failed to store the waveform of track {track_id}.").format(track_id=track.id),
                status_code=503,
            ) from exc

        logger.info(f"Waveform peaks computed [track_id={track.id}, asset_id={track.asset_id}, bytes={len(peaks)}]")
        return {"track_id": track.id, "asset_id": track.asset_id, "peaks_bytes": len(peaks)}

    def _save_audio_fields(self, track: RecitationSurahTrack, source: Path, *, required: bool = False) -> None:
        """Best effort: a file ffprobe cannot read still gets its waveform. ``required`` (the
        fields are all the job is for): the probe's error is raised, so the job is a failure."""
        try:
            probe = probe_audio(source)
        except ItqanError:
            if required:
                raise
            logger.warning("Audio fields not stored for track %s: ffprobe failed", track.id, exc_info=True)
            return
        # The file that was downloaded: the track may point at another one by now.
        if self.repository.save_audio_fields(track.audio_file.name, probe, file_sha256(source)):
            after_audio_fields_changed(track)

    @staticmethod
    def _download_audio(track: RecitationSurahTrack, target: Path) -> None:
        try:
            with track.audio_file.open("rb") as source, open(target, "wb") as out:
                shutil.copyfileobj(source, out)
        except FileNotFoundError as exc:
            # The track points at an object that is not in storage: retrying cannot help.
            raise ItqanError(
                error_name="source_audio_missing",
                message=_("The source audio of track {track_id} is missing from storage.").format(track_id=track.id),
                status_code=404,
            ) from exc
        except (ClientError, BotoCoreError, OSError) as exc:
            logger.warning("Failed to read source audio from storage for track %s", track.id, exc_info=True)
            raise ItqanError(
                error_name="storage_error",
                message=_("Failed to read source audio from storage for track {track_id}.").format(track_id=track.id),
                status_code=503,
            ) from exc

    @staticmethod
    def _decode_to_pcm(track: RecitationSurahTrack, source: Path, target: Path) -> None:
        cmd = [
            "ffmpeg",
            "-nostdin",
            "-hide_banner",
            "-loglevel",
            "error",
            "-i",
            str(source),
            "-vn",
            "-ac",
            "1",
            "-ar",
            str(WAVEFORM_DECODE_SAMPLE_RATE),
            "-f",
            "s16le",
            "-y",
            str(target),
        ]
        try:
            completed = subprocess.run(
                cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=FFMPEG_WAVEFORM_TIMEOUT_SECONDS
            )
        except FileNotFoundError as exc:
            raise ItqanError(
                error_name="ffmpeg_unavailable",
                message=_("ffmpeg binary not found; waveforms cannot be computed."),
                status_code=500,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            logger.error("ffmpeg timed out decoding the waveform of track %s", track.id)
            raise ItqanError(
                error_name="waveform_failed",
                message=_("Decoding the audio of track {track_id} timed out.").format(track_id=track.id),
                status_code=500,
            ) from exc

        if completed.returncode != 0:
            logger.error(
                "ffmpeg failed decoding the waveform of track %s: %s", track.id, (completed.stderr or "").strip()
            )
            raise ItqanError(
                error_name="waveform_failed",
                message=_("Could not decode the audio of track {track_id}.").format(track_id=track.id),
                status_code=500,
            )
