"""Munajjam alignment files: the export format (v1 and v2) and its Marqoom metadata.

Format v2 follows Marqoom Terminology v0.1 and Marqoom Quranic Audio Data v0.1. A file names its
surah ``surah_number`` (v1: ``surah_id``) and declares ``riwayah`` (v1: ``riwaya``, legacy codes),
``ayah_numbering_system``, ``time_unit`` (always ``second``), ``time_origin``
(``start_of_audio_file``) and ``audio_sha256``, the fingerprint binding the timings to the exact
audio file. An unsupported riwayah, a numbering system that doesn't fit the riwayah or the
recitation, a non-second time unit or another time origin is refused rather than stored as wrong
timings. A v1 file without metadata takes the recitation's riwayah.

A batch export also writes ``khatmah_manifest.json`` (an ``items`` list, one per surah, with each
audio file's ``audio_sha256``); uploaded with the surah files, it is checked against them.
"""

from __future__ import annotations

from dataclasses import dataclass
import re

from django.utils.translation import gettext_lazy as _

from apps.content.models import Riwayah

# The newest export format_version this importer understands.
MAX_FORMAT_VERSION = 2
TIME_UNIT = "second"
TIME_ORIGIN = "start_of_audio_file"

HAFS = "hafs_an_asim"
WARSH = "warsh_an_nafi"
# The riwayahs Munajjam exports, with the ayah numbering each is counted in.
NUMBERING_BY_RIWAYAH = {HAFS: "kufi", WARSH: "madani_last"}
# Older exports' riwayah codes.
LEGACY_RIWAYAH_CODES = {"hafsh": HAFS, "hafs": HAFS, "warsh": WARSH}
# How a recitation's riwayah (free-text names in the CMS) is recognised as a Marqoom code.
RIWAYAH_NAME_MARKERS = {HAFS: ("hafs", "حفص"), WARSH: ("warsh", "ورش")}

SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MANIFEST_FILENAME = "khatmah_manifest.json"


@dataclass(frozen=True)
class TimingFileMeta:
    """A file's declared metadata, checked for shape. Blank when the file doesn't say."""

    format_version: int
    surah_number: int | None
    riwayah: str
    ayah_numbering_system: str
    audio_sha256: str
    audio_file: str
    reciter_code: str
    made_by: str
    method: str
    alignment_engine: str


def _text(payload: dict, key: str, max_length: int) -> str:
    value = payload.get(key)
    return "" if value is None else str(value).strip()[:max_length]


def _whole_number(raw) -> int | None:
    """``raw`` as an int when it is a whole number (``2``, ``2.0``, ``"2"``), else None. Never truncates."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    if isinstance(raw, float):
        return int(raw) if raw.is_integer() else None
    if isinstance(raw, str) and raw.strip().isdigit():
        return int(raw.strip())
    return None


def _surah_number(raw) -> int:
    surah_number = _whole_number(raw) or 0
    if not 1 <= surah_number <= 114:
        raise ValueError(_("Invalid surah_number {value}: expected 1 to 114").format(value=raw))
    return surah_number


def _riwayah_code(payload: dict) -> str:
    """``riwayah ?? riwaya``, legacy codes normalised; "" when the file doesn't say."""
    raw = payload.get("riwayah")
    if raw is None:
        raw = payload.get("riwaya")
    if raw is None or str(raw).strip() == "":
        return ""
    code = str(raw).strip().lower()
    code = LEGACY_RIWAYAH_CODES.get(code, code)
    if code not in NUMBERING_BY_RIWAYAH:
        raise ValueError(_("Unsupported riwayah {value}").format(value=raw))
    return code


def read_meta(payload: dict, *, require_surah: bool = True) -> TimingFileMeta:
    """Check a file's (or a manifest's) declared format and return its metadata.

    Raises ValueError, with a message for the uploader, on anything this importer can't honour.
    """
    version = payload.get("format_version", 1)
    format_version = _whole_number(version) or 0
    if not 1 <= format_version <= MAX_FORMAT_VERSION:
        raise ValueError(_("Unsupported format_version {value}").format(value=version))

    unit = payload.get("time_unit")
    if unit is not None and unit != TIME_UNIT:
        raise ValueError(_("Unsupported time_unit {value}: times must be in seconds").format(value=unit))
    origin = payload.get("time_origin")
    if origin is not None and origin != TIME_ORIGIN:
        raise ValueError(_("Unsupported time_origin {value}: times must start at the audio file").format(value=origin))

    raw_surah = payload.get("surah_number", payload.get("surah_id"))
    if raw_surah is None and require_surah:
        raise ValueError(_("Missing surah_number in uploaded JSON"))
    surah_number = None if raw_surah is None else _surah_number(raw_surah)

    riwayah = _riwayah_code(payload)
    numbering = _text(payload, "ayah_numbering_system", 30).lower()
    if riwayah and numbering and numbering != NUMBERING_BY_RIWAYAH[riwayah]:
        raise ValueError(
            _("ayah_numbering_system {numbering} does not fit riwayah {riwayah} (expected {expected})").format(
                numbering=numbering, riwayah=riwayah, expected=NUMBERING_BY_RIWAYAH[riwayah]
            )
        )

    sha = _text(payload, "audio_sha256", 64)
    if sha and not SHA256_RE.match(sha):
        raise ValueError(_("Invalid audio_sha256: expected 64 lowercase hexadecimal characters"))

    return TimingFileMeta(
        format_version=format_version,
        surah_number=surah_number,
        riwayah=riwayah,
        ayah_numbering_system=numbering,
        audio_sha256=sha,
        audio_file=_text(payload, "audio_file", 512),
        reciter_code=_text(payload, "reciter_code", 100),
        made_by=_text(payload, "made_by", 100),
        method=_text(payload, "method", 30),
        alignment_engine=_text(payload, "alignment_engine", 50),
    )


def riwayah_code_of(riwayah: Riwayah | None) -> str:
    """The Marqoom code of a recitation's riwayah, or "" when it isn't one Munajjam exports."""
    if riwayah is None:
        return ""
    names = " ".join(str(getattr(riwayah, field, "") or "") for field in ("name", "name_en", "name_ar", "slug")).lower()
    matches = [code for code, markers in RIWAYAH_NAME_MARKERS.items() if any(m in names for m in markers)]
    return matches[0] if len(matches) == 1 else ""


def check_against_recitation(meta: TimingFileMeta, recitation_riwayah: str) -> None:
    """Refuse a file declaring a riwayah or numbering the recitation isn't in.

    ``recitation_riwayah`` is the recitation's Marqoom code ("" when it isn't Hafs or Warsh). A
    file that declares nothing (v1) is taken to be in the recitation's riwayah.
    """
    if meta.riwayah and meta.riwayah != recitation_riwayah:
        raise ValueError(_("riwayah {riwayah} does not match this recitation's riwayah").format(riwayah=meta.riwayah))
    if meta.ayah_numbering_system and not meta.riwayah:
        expected = NUMBERING_BY_RIWAYAH.get(recitation_riwayah)
        if meta.ayah_numbering_system != expected:
            raise ValueError(
                _("ayah_numbering_system {numbering} does not match this recitation's numbering").format(
                    numbering=meta.ayah_numbering_system
                )
            )


def is_manifest(payload: dict) -> bool:
    """A batch export's ``khatmah_manifest.json``: an index of surah files, no timings."""
    return isinstance(payload.get("items"), list) and "ayahs" not in payload


def manifest_hashes(payload: dict) -> dict[int, str]:
    """The manifest's ``audio_sha256`` per surah (completed items that carry one)."""
    hashes: dict[int, str] = {}
    for item in payload["items"]:
        if not isinstance(item, dict) or item.get("status", "completed") != "completed":
            continue
        sha = str(item.get("audio_sha256") or "").strip()
        if item.get("surah_number") is None or not sha:
            continue
        if not SHA256_RE.match(sha):
            raise ValueError(_("Invalid audio_sha256: expected 64 lowercase hexadecimal characters"))
        hashes[_surah_number(item["surah_number"])] = sha
    return hashes
