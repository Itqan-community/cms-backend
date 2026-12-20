"""ffprobe and SHA-256 of an audio file: the Marqoom v2 audio fields of a recitation track.

Used by the waveform peaks job (every upload) and the lower-quality generation job.
"""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
from pathlib import Path
import subprocess
from typing import Any

from django.utils.translation import gettext_lazy as _

from apps.core.ninja_utils.errors import ItqanError

logger = logging.getLogger(__name__)

FFPROBE_TIMEOUT_SECONDS = 120
_SHA256_CHUNK = 1024 * 1024


@dataclass(frozen=True)
class AudioProbe:
    bitrate_kbps: int | None
    sample_rate_hz: int | None
    channels: int | None
    duration_ms: int


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        while chunk := fh.read(_SHA256_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()


def _run(cmd: list[str], timeout: int, what: str) -> subprocess.CompletedProcess:
    try:
        completed = subprocess.run(cmd, capture_output=True, encoding="utf-8", errors="replace", timeout=timeout)
    except FileNotFoundError as exc:
        raise ItqanError(
            error_name="ffmpeg_unavailable",
            message=_("ffmpeg binary not found; lower qualities cannot be generated."),
            status_code=500,
        ) from exc
    except subprocess.TimeoutExpired as exc:
        logger.error("%s timed out", what)
        raise ItqanError(
            error_name="transcode_failed",
            message=_("Processing the audio timed out."),
            status_code=500,
        ) from exc
    if completed.returncode != 0:
        logger.error("%s failed: %s", what, (completed.stderr or "").strip()[:2000])
        raise ItqanError(
            error_name="transcode_failed",
            message=_("ffmpeg could not process the audio file."),
            status_code=500,
        )
    return completed


def probe_audio(path: Path) -> AudioProbe:
    """Bitrate, sample rate, channels and duration of the first audio stream, via ffprobe."""
    completed = _run(
        [
            "ffprobe",
            "-v",
            "error",
            "-select_streams",
            "a:0",
            "-show_entries",
            "stream=bit_rate,sample_rate,channels,duration:format=bit_rate,duration",
            "-of",
            "json",
            str(path),
        ],
        FFPROBE_TIMEOUT_SECONDS,
        f"ffprobe of {path.name}",
    )
    try:
        data = json.loads(completed.stdout or "{}")
    except ValueError:
        data = {}
    stream = (data.get("streams") or [{}])[0]
    fmt = data.get("format") or {}

    def _int(value: Any) -> int | None:
        try:
            return int(float(value))
        except (TypeError, ValueError):
            return None

    bit_rate = _int(stream.get("bit_rate")) or _int(fmt.get("bit_rate"))
    duration = stream.get("duration") or fmt.get("duration")
    try:
        duration_ms = max(0, round(float(duration) * 1000))
    except (TypeError, ValueError):
        duration_ms = 0
    return AudioProbe(
        # Under 0.5 kbps rounds to 0: no usable measurement, so unknown.
        bitrate_kbps=(round(bit_rate / 1000) or None) if bit_rate else None,
        sample_rate_hz=_int(stream.get("sample_rate")),
        channels=_int(stream.get("channels")),
        duration_ms=duration_ms,
    )
