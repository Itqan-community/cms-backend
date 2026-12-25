from __future__ import annotations

import logging
from pathlib import Path
import shutil
import subprocess
import tempfile
from typing import Any

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings
from django.db import transaction
from django.utils.translation import gettext_lazy as _

from apps.content.models import RecitationAyahTiming, RecitationSurahTrack
from apps.content.repositories.storage_deletion import StorageDeletionRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys
from apps.core.ninja_utils.errors import ItqanError
from apps.core.uploads import recitation_ayah_slice_key

logger = logging.getLogger(__name__)

FADE_DURATION_SECONDS = 0.02
# Per-ayah ffmpeg deadline: matches the repo's external-call convention of 30s
# (see _REQUEST_TIMEOUT_SECONDS in usage_tracking clients) and stays well below
# the 60s CELERY_TASK_SOFT_TIME_LIMIT so a stalled slice fails as slicing_failed
# instead of hanging the worker.
FFMPEG_SLICE_TIMEOUT_SECONDS = 30
# Ayahs cut by one ffmpeg run, each from its own seeked input of the decoded WAV. The batch saves
# a process start per ayah while bounding the command length and how much one failure throws away.
# The run's deadline is FFMPEG_SLICE_TIMEOUT_SECONDS per ayah in it.
FFMPEG_SLICES_PER_RUN = 25
# Deadline for decoding the whole source MP3 to WAV once per job. Al-Baqarah (2 h 5 min) decodes in
# about 35 s on the staging worker and 96 s with another job on the same two CPUs; this stays well
# under the slicing task's 1500 s soft time limit.
FFMPEG_DECODE_TIMEOUT_SECONDS = 600
# How far an ayah may end past the track's measured length and still be sliced (cut at the track
# end). The timings upload keeps such ends (it warns only beyond the same 500 ms) and the timing
# editor stores them as the track end: a recording's last breath or an encoder's padding puts the
# last ayah a little past the length. Refusing them failed every ayah of the track.
END_PAST_TRACK_TOLERANCE_MS = 500


def _split_ayah_key(ayah_key: str) -> tuple[str, str] | None:
    """Split a "surah:ayah" key into its two parts, or None when either part is not decimal."""
    parts = ayah_key.split(":")
    if len(parts) != 2 or not parts[0].isdecimal() or not parts[1].isdecimal():
        return None
    return parts[0], parts[1]


def is_canonical_ayah_key(ayah_key: str, surah_number: int) -> bool:
    """True when the key is the canonical "{surah}:{ayah}" decimal form (no leading zeros, ayah >= 1)."""
    parts = _split_ayah_key(ayah_key)
    if parts is None:
        return False
    ayah_number = int(parts[1])
    return parts[0] == str(surah_number) and parts[1] == str(ayah_number) and ayah_number >= 1


def timing_eligibility_reason(
    ayah_key: str, start_ms: int, end_ms: int, surah_number: int, track_duration_ms: int
) -> str | None:
    """
    Return why the slicer would reject this timing, or None when it is eligible.

    Single source of truth for the ayah-timing eligibility contract, shared by
    the slicer (which raises on rejection) and the storage sizing estimator
    (which excludes ineligible rows from its estimate and reports them
    separately). Eligibility is exactly: canonical "{surah}:{ayah}" key,
    start_ms >= 0, end_ms > start_ms, start_ms < track.duration_ms and
    end_ms <= track.duration_ms + END_PAST_TRACK_TOLERANCE_MS.
    """
    if not is_canonical_ayah_key(ayah_key, surah_number):
        return "invalid or non-canonical ayah key"
    if start_ms < 0:
        return "start_ms must not be negative"
    if end_ms <= start_ms:
        return "end_ms must be greater than start_ms"
    if start_ms >= track_duration_ms:
        return "start_ms must be inside the track"
    if end_ms > track_duration_ms + END_PAST_TRACK_TOLERANCE_MS:
        return "end_ms must not exceed the track duration"
    return None


class RecitationAudioSlicingService:
    """
    Slice a surah MP3 track into one audio file per ayah using its ayah timings.

    Validation is all-or-nothing: every timing to slice (the whole track, or the requested
    ayahs) is checked before any download, ffmpeg run or upload, so invalid input never
    touches storage. Runtime
    failures are not rolled back - a failure partway through the loop leaves the
    already-written ayah objects in place. Those objects are deterministic
    (asset/quality/surah/ayah), so re-running the track overwrites them in place
    and converges to the full set; partial slices never accumulate.
    """

    def _get_s3_client(self):
        return boto3.client(
            "s3",
            endpoint_url=settings.CLOUDFLARE_R2_ENDPOINT,
            aws_access_key_id=settings.CLOUDFLARE_R2_ACCESS_KEY_ID,
            aws_secret_access_key=settings.CLOUDFLARE_R2_SECRET_ACCESS_KEY,
            region_name="auto",
            config=Config(signature_version="s3v4", s3={"addressing_style": "path"}),
        )

    def _to_r2_key(self, key: str) -> str:
        """R2 object keys must be prefixed with "media/" to work with our bucket configuration."""
        _MEDIA_PREFIX = "media/"
        return key if key.startswith(_MEDIA_PREFIX) else f"{_MEDIA_PREFIX}{key}"

    def _build_slice_key(
        self,
        asset_id: int,
        quality_id: int,
        surah_number: int,
        ayah_number: int,
        audio_name: str,
        start_ms: int,
        end_ms: int,
    ) -> str:
        """Content-addressed storage key for one sliced ayah (see ``recitation_ayah_slice_key``)."""
        return recitation_ayah_slice_key(asset_id, quality_id, surah_number, ayah_number, audio_name, start_ms, end_ms)

    def slice_track(self, track_id: int, ayah_keys: list[str] | None = None) -> dict[str, Any]:
        """Slice the ayahs of one track (all of them, or only ``ayah_keys``).

        Returns track/asset ids, sliced count and generated keys.
        """
        try:
            track = RecitationSurahTrack.objects.get(pk=track_id)
        except RecitationSurahTrack.DoesNotExist as exc:
            raise ItqanError(
                error_name="track_not_found",
                message=_("Recitation track {track_id} not found.").format(track_id=track_id),
                status_code=404,
            ) from exc

        if not track.is_published:
            # Drafts are never served, so their ayahs are not sliced (B40): publishing a
            # version creates the published rows, and those are sliced.
            return {"track_id": track.id, "asset_id": track.asset_id, "sliced": 0, "keys": []}

        timings = list(track.ayah_timings.all().order_by("start_ms"))
        if not timings:
            return {"track_id": track.id, "asset_id": track.asset_id, "sliced": 0, "keys": []}

        if ayah_keys is not None:
            # Only the requested ayahs are checked: an old invalid row elsewhere on the track
            # must not block re-slicing the ones just edited.
            wanted = set(ayah_keys)
            timings = [timing for timing in timings if timing.ayah_key in wanted]
            if not timings:
                return {"track_id": track.id, "asset_id": track.asset_id, "sliced": 0, "keys": []}
        self._validate_timings(track, timings)

        s3 = self._get_s3_client()
        keys: list[str] = []
        temp_dir = Path(tempfile.mkdtemp(prefix="ayah-slicing-"))
        try:
            source_path = temp_dir / "source.mp3"
            try:
                body = s3.get_object(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=self._to_r2_key(track.audio_file.name))[
                    "Body"
                ]
                try:
                    with open(source_path, "wb") as f:
                        shutil.copyfileobj(body, f)
                finally:
                    # Close always runs, but a cleanup failure must not mask a copy
                    # failure nor fail an otherwise-successful download.
                    try:
                        body.close()
                    except Exception:
                        logger.warning(
                            "Failed to close source audio stream for track %s",
                            track.id,
                            exc_info=True,
                        )
            except (ClientError, BotoCoreError) as exc:
                logger.warning("Failed to read source audio from storage for track %s", track.id, exc_info=True)
                raise ItqanError(
                    error_name="storage_error",
                    message=_("Failed to read source audio from storage for track {track_id}.").format(
                        track_id=track.id
                    ),
                    status_code=503,
                ) from exc

            audio_params = self._probe_audio_params(source_path)
            # Decode once, then cut every ayah from the WAV with input seeking: exact on PCM, cheap
            # (no decoding from the start of the file per ayah) and each cut's timestamps restart at
            # 0, so its fades land on its own edges.
            wav_path = temp_dir / "source.wav"
            self._decode_to_wav(source_path, wav_path)

            for start in range(0, len(timings), FFMPEG_SLICES_PER_RUN):
                batch = []
                for timing in timings[start : start + FFMPEG_SLICES_PER_RUN]:
                    ayah_number = self._parse_ayah_number(timing.ayah_key, track.surah_number)
                    key = self._build_slice_key(
                        track.asset_id,
                        track.quality_id,
                        track.surah_number,
                        ayah_number,
                        track.audio_file.name,
                        timing.start_ms,
                        timing.end_ms,
                    )
                    output_path = temp_dir / f"{track.surah_number:03}_{ayah_number:03}.mp3"
                    batch.append((timing, key, output_path))
                # An end inside the tolerance past the track is cut at the track end; the key keeps the stored times.
                self._run_ffmpeg(
                    wav_path,
                    [(path, t.start_ms, min(t.end_ms, track.duration_ms)) for t, _key, path in batch],
                    audio_params,
                )
                keys.extend(self._store_slices(s3, track, batch))
        finally:
            shutil.rmtree(temp_dir, ignore_errors=True)

        logger.info(f"Recitation track sliced [track_id={track.id}, asset_id={track.asset_id}, sliced={len(keys)}]")
        return {"track_id": track.id, "asset_id": track.asset_id, "sliced": len(keys), "keys": keys}

    def _store_slices(
        self, s3: Any, track: RecitationSurahTrack, batch: list[tuple[RecitationAyahTiming, str, Path]]
    ) -> list[str]:
        """Upload each cut slice and point its timing row at it; return the keys stored."""
        keys: list[str] = []
        for timing, key, output_path in batch:
            file_size = output_path.stat().st_size
            # Publish only if the timing is still what this job cut. The row stays locked
            # through the upload, so a save editing it waits until the slice is stored and
            # its own (later) job overwrites it; a save that landed first makes this job skip.
            with transaction.atomic():
                # Also keeps a cleanup of a deleted track's slices off this fixed key.
                lock_storage_keys([key])
                current = (
                    RecitationAyahTiming.objects.select_for_update()
                    .filter(pk=timing.pk)
                    .values_list("start_ms", "end_ms")
                    .first()
                )
                if current != (timing.start_ms, timing.end_ms):
                    logger.info(f"Skipped a stale ayah slice [track_id={track.id}, ayah_key={timing.ayah_key}]")
                    continue
                try:
                    with open(output_path, "rb") as f:
                        s3.put_object(
                            Bucket=settings.CLOUDFLARE_R2_BUCKET,
                            Key=self._to_r2_key(key),
                            Body=f,
                            ContentType="audio/mpeg",
                        )
                except (ClientError, BotoCoreError) as exc:
                    logger.warning("Failed to store sliced ayah audio for track %s", track.id, exc_info=True)
                    raise ItqanError(
                        error_name="storage_error",
                        message=_("Failed to store sliced ayah audio for track {track_id}.").format(track_id=track.id),
                        status_code=503,
                    ) from exc

                # Persist the sliced file reference on the timing row. The key is
                # content-addressed, so re-slicing unchanged content writes the same object;
                # a slice under an older name (the fixed pre-B40 key) is
                # kept for a while (apps may hold its URL), then deleted if unused (B40-245).
                # size_bytes comes from the actual on-disk file, not an approximation.
                old_name = timing.audio_file.name if timing.audio_file else ""
                if old_name and old_name != key:
                    StorageDeletionRepository().defer([old_name])
                timing.audio_file = key
                timing.size_bytes = file_size
                timing.save(update_fields=["audio_file", "size_bytes"])
            keys.append(key)
        return keys

    def _validate_timings(self, track: RecitationSurahTrack, timings: list[RecitationAyahTiming]) -> None:
        """Reject the whole track when any ayah timing is invalid, before any slicing."""
        for timing in timings:
            self._parse_ayah_number(timing.ayah_key, track.surah_number)
            reason = timing_eligibility_reason(
                timing.ayah_key, timing.start_ms, timing.end_ms, track.surah_number, track.duration_ms
            )
            if reason is not None:
                self._raise_invalid_timing(track, timing, reason)

    @staticmethod
    def _raise_invalid_timing(track: RecitationSurahTrack, timing: RecitationAyahTiming, reason: str) -> None:
        raise ItqanError(
            error_name="invalid_ayah_timing",
            message=_("Track {track_id} has invalid ayah timing for {ayah_key}: {reason}").format(
                track_id=track.id, ayah_key=timing.ayah_key, reason=reason
            ),
            status_code=400,
        )

    @staticmethod
    def _parse_ayah_number(ayah_key: str, surah_number: int) -> int:
        """Parse a canonical "surah:ayah" key and return the ayah number; reject malformed keys."""
        parts = _split_ayah_key(ayah_key)
        if parts is None:
            raise ItqanError(
                error_name="invalid_ayah_timing",
                message=_(
                    'Ayah key {ayah_key} has an invalid format; expected "surah:ayah" using decimal digits.'
                ).format(ayah_key=ayah_key),
                status_code=400,
            )
        ayah_number = int(parts[1])
        # Canonical form is "{surah}:{ayah}" in plain decimal digits: no leading
        # zeros, so "1:1" and "1:01" can never alias the same slice key silently.
        if parts[0] != str(surah_number) or parts[1] != str(ayah_number) or ayah_number < 1:
            raise ItqanError(
                error_name="invalid_ayah_timing",
                message=_('Ayah key {ayah_key} must be canonical "{surah}:{ayah}" with no leading zeros.').format(
                    ayah_key=ayah_key, surah=surah_number, ayah=ayah_number
                ),
                status_code=400,
            )
        return ayah_number

    def _probe_audio_params(self, source_path: Path) -> dict[str, int | None]:
        """
        Read source MP3 audio parameters with mutagen for output fidelity.

        Only plain integers that are reliably available from MP3 metadata are
        returned (bitrate in bits/second, sample rate in Hz, channel count).
        Any failure - unreadable file, missing attribute, unexpected type -
        yields None for the affected property so slicing never depends on a
        probe succeeding. Details are logged internally; users only ever see
        ffmpeg failures, never probe internals.
        """
        try:
            from mutagen.mp3 import MP3  # type: ignore[import-not-found]

            audio = MP3(source_path)
        except Exception:
            logger.warning("Failed to probe source audio metadata for %s", source_path, exc_info=True)
            return {"bitrate": None, "sample_rate": None, "channels": None}

        info = getattr(audio, "info", None)
        params: dict[str, int | None] = {}
        for name in ("bitrate", "sample_rate", "channels"):
            value = None
            if info is not None:
                try:
                    value = getattr(info, name, None)
                except Exception as exc:
                    logger.warning("Failed to read %s from source audio %s: %s", name, source_path, exc)
            params[name] = value if isinstance(value, int) and value > 0 else None
        return params

    def _decode_to_wav(self, source_path: Path, wav_path: Path) -> None:
        """Decode the source's audio stream (not its cover art) to 16-bit PCM WAV."""
        cmd = ["ffmpeg", "-y", "-i", str(source_path), "-map", "0:a:0", "-vn", "-c:a", "pcm_s16le", str(wav_path)]
        self._run(cmd, FFMPEG_DECODE_TIMEOUT_SECONDS, source_path)

    def _run_ffmpeg(
        self, wav_path: Path, slices: list[tuple[Path, int, int]], audio_params: dict[str, int | None]
    ) -> None:
        """Cut each (output_path, start_ms, end_ms) slice out of the decoded WAV in one ffmpeg run, with
        short boundary fades.

        Each slice reads its own input of the WAV, seeked to its start (-ss before -i) and limited
        to its length, so its timestamps start at 0 and the fades are timed on the slice itself.
        Cutting after -i instead ran the fades on the source's timeline: the fade-out ended a few
        seconds into the surah and every later ayah came out silent.
        """
        cmd = ["ffmpeg", "-y"]
        for _output_path, start_ms, end_ms in slices:
            cmd += ["-ss", f"{start_ms / 1000:.3f}", "-t", f"{(end_ms - start_ms) / 1000:.3f}", "-i", str(wav_path)]
        for index, (output_path, start_ms, end_ms) in enumerate(slices):
            cmd += ["-map", f"{index}:a:0"] + self._slice_output_args(end_ms - start_ms, audio_params)
            cmd.append(str(output_path))
        self._run(cmd, FFMPEG_SLICE_TIMEOUT_SECONDS * len(slices), slices[-1][0])

    @staticmethod
    def _run(cmd: list[str], timeout_seconds: int, subject: Path) -> None:
        """Run one ffmpeg command; any failure is ``slicing_failed`` (stderr is logged, never shown)."""
        try:
            completed = subprocess.run(
                cmd,
                capture_output=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
        except FileNotFoundError as exc:
            raise ItqanError(
                error_name="slicing_failed",
                message=_("ffmpeg binary not found; audio slicing is unavailable."),
                status_code=503,
            ) from exc
        except subprocess.TimeoutExpired as exc:
            logger.error("ffmpeg timed out slicing %s", subject, exc_info=True)
            raise ItqanError(
                error_name="slicing_failed",
                message=_("Slicing ayah audio timed out."),
                status_code=503,
            ) from exc
        if completed.returncode != 0:
            # Raw stderr is logged internally only; the user-facing message stays generic.
            logger.error("ffmpeg failed slicing %s: %s", subject, (completed.stderr or "").strip())
            raise ItqanError(
                error_name="slicing_failed",
                message=_("Failed to slice ayah audio with ffmpeg."),
                status_code=503,
            )

    @staticmethod
    def _slice_output_args(duration_ms: int, audio_params: dict[str, int | None]) -> list[str]:
        """The output options that fade a slice's edges and encode it; its input is already cut."""
        duration_s = duration_ms / 1000
        # Symmetrically clamp both fades so they always fit fully inside the
        # slice; slices >= 2 * FADE_DURATION_SECONDS keep the full configured
        # fade duration unchanged.
        fade_duration_s = min(FADE_DURATION_SECONDS, duration_s / 2)
        fade_out_start_s = duration_s - fade_duration_s
        fade_filter = f"afade=t=in:st=0:d={fade_duration_s},afade=t=out:st={fade_out_start_s:.3f}:d={fade_duration_s}"
        args = [
            "-af",
            fade_filter,
            "-c:a",
            "libmp3lame",
        ]
        # Preserve the source MP3 characteristics through the re-encode where
        # they are known. mutagen reports bitrate in bits/second and ffmpeg's
        # -b:a accepts a plain bits-per-second integer, so no conversion is
        # needed; -ar and -ac take Hz and channel count directly. Unknown
        # properties are omitted, keeping libmp3lame defaults.
        if audio_params.get("bitrate"):
            args += ["-b:a", str(audio_params["bitrate"])]
        if audio_params.get("sample_rate"):
            args += ["-ar", str(audio_params["sample_rate"])]
        if audio_params.get("channels"):
            args += ["-ac", str(audio_params["channels"])]
        return args
