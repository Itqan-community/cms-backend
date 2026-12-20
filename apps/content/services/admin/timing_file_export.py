"""A quality's timings as Munajjam export files (format v2), the format the timing upload reads.

One JSON file per surah, plus ``khatmah_manifest.json``, zipped. The level decides how deep each
file goes, each level holding the ones above it:

- ``ayah``: the ``ayahs`` with no ``words``, and no ``breath_groups``;
- ``sentence``: also the ``breath_groups`` (sentences), without words;
- ``word``: also each ayah's ``words`` and the words recited inside each breath group.

A file uploaded again gives back the same timings: an empty ``words`` or ``breath_groups`` list
leaves the stored level alone (see ``asset_recitation_ayah_timestamps_upload_service``). Two keys
of Fanar's own carry what the format has no place for: ``fanar_revision`` (``upload_revision``:
everything an upload can overwrite on the surah when it was downloaded), so an upload over timings
changed since is refused, and a word's ``fanar_order`` and ``fanar_position``: its stored order
(which a skipped word can leave gapped) and its known place in the written ayah (from a v1
upload), which v2 leaves unknown.

Nothing here reads the database: the caller passes the rows.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import io
import json
from typing import Any, Literal
import zipfile

from apps.content.services.admin.timing_file_format import (
    MANIFEST_FILENAME,
    MAX_FORMAT_VERSION,
    NUMBERING_BY_RIWAYAH,
    TIME_ORIGIN,
    TIME_UNIT,
)
from apps.core.mixins.constants import QURAN_SURAHS

ExportLevel = Literal["ayah", "sentence", "word"]
LEVEL_DEPTH: dict[str, int] = {"ayah": 0, "sentence": 1, "word": 2}
WORD_SEGMENTATION = (
    "Aligned spoken segments in chronological order; may contain repetition or multiple written words. "
    "Array indexes are not Quran word positions. Basmalah follows the supplied text."
)


# What an upload writes on a track, field by field: the revision covers all of it.
REVISION_WORD_FIELDS = ("ayah_key", "order", "position", "text", "start_ms", "end_ms", "confidence", "repetition_type")
REVISION_SENTENCE_FIELDS = (
    "index",
    "start_ayah",
    "end_ayah",
    "text",
    "start_ms",
    "end_ms",
    "confidence",
    "repetition_type",
)
# The provenance an uploader states (format version, riwayah and numbering follow the file format
# and the recitation, so an export always rewrites them the same way).
REVISION_SOURCE_FIELDS = (
    "audio_sha256",
    "audio_file",
    "reciter_code",
    "made_by",
    "method",
    "alignment_engine",
)


def _ayah_sort_key(ayah_key: str) -> int:
    return int(ayah_key.split(":", 1)[1])


def upload_revision(
    ayahs: Iterable[tuple[str, int, int, float | None]],
    words: Iterable[dict],
    sentences: Iterable[dict],
    source: dict | None,
    audio_file: str,
) -> str:
    """Fingerprint of everything a timing upload can overwrite on one track, and the audio it is for.

    ``ayahs`` are ``(ayah_key, start_ms, end_ms, confidence)``; ``words`` and ``sentences`` are
    row dicts; ``source`` is the track's ``RecitationTimingSource`` values, or None (all blank
    counts the same, as an upload of a file without provenance stores it). Unlike the editor's
    ``timings_revision`` it also covers text, confidence, labels and provenance, since an upload
    rewrites them all, and the track's audio file, so timings made for other audio don't fit.
    """
    stated = [source.get(f) or "" for f in REVISION_SOURCE_FIELDS] if source else []
    payload = {
        "ayahs": sorted(([*a] for a in ayahs), key=lambda a: (_ayah_sort_key(a[0]), a[0])),
        "words": sorted(
            ([w[f] for f in REVISION_WORD_FIELDS] for w in words), key=lambda w: (_ayah_sort_key(w[0]), w[1])
        ),
        "sentences": sorted(([s[f] for f in REVISION_SENTENCE_FIELDS] for s in sentences), key=lambda s: s[0]),
        "source": stated if any(stated) else None,
        "audio_file": audio_file or "",
    }
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"), default=str)
    return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class AyahTimingRow:
    ayah_number: int
    start_ms: int
    end_ms: int
    confidence: float | None


@dataclass(frozen=True)
class WordTimingRow:
    ayah_number: int
    order: int
    text: str
    start_ms: int
    end_ms: int
    confidence: float | None
    repetition_type: str
    position: int | None = None


@dataclass(frozen=True)
class SentenceTimingRow:
    index: int
    start_ayah: int
    end_ayah: int
    text: str
    start_ms: int
    end_ms: int
    confidence: float | None
    repetition_type: str


@dataclass(frozen=True)
class TimingSourceMeta:
    """What the uploaded file said about itself (``RecitationTimingSource``); blank when unknown."""

    audio_sha256: str = ""
    audio_file: str = ""
    reciter_code: str = ""
    made_by: str = ""
    method: str = ""
    alignment_engine: str = ""


@dataclass(frozen=True)
class SurahTimings:
    surah_number: int
    audio_name: str
    ayahs: list[AyahTimingRow]
    ayah_texts: dict[int, str] = field(default_factory=dict)
    words: list[WordTimingRow] = field(default_factory=list)
    sentences: list[SentenceTimingRow] = field(default_factory=list)
    source: TimingSourceMeta = field(default_factory=TimingSourceMeta)
    # The track's timings revision (``timings_revision``) the file was built from.
    revision: str = ""


def _sec(ms: int) -> float:
    return round(ms / 1000, 3)


def _repetition(repetition_type: str) -> dict[str, Any]:
    return {"is_repetition": True, "repetition_type": repetition_type} if repetition_type else {}


def _word_json(word: WordTimingRow) -> dict[str, Any]:
    return {
        "word": word.text,
        "start": _sec(word.start_ms),
        "end": _sec(word.end_ms),
        "ayah_number": word.ayah_number,
        "confidence": word.confidence,
        **_repetition(word.repetition_type),
        "fanar_order": word.order,
        **({"fanar_position": word.position} if word.position is not None else {}),
    }


def surah_file_name(surah_number: int) -> str:
    """``001_الفاتحة.json``, as Munajjam names a batch's surah files."""
    return f"{surah_number:03}_{QURAN_SURAHS[surah_number]['name']}.json"


def build_surah_file(surah: SurahTimings, level: ExportLevel, riwayah: str) -> dict[str, Any]:
    """One surah's Munajjam v2 file, holding the levels down to ``level``."""
    depth = LEVEL_DEPTH[level]
    words = sorted(surah.words, key=lambda w: (w.start_ms, w.ayah_number, w.order)) if depth >= 2 else []
    words_by_ayah: dict[int, list[WordTimingRow]] = {}
    for word in sorted(words, key=lambda w: (w.ayah_number, w.order)):
        words_by_ayah.setdefault(word.ayah_number, []).append(word)

    ayahs = [
        {
            "ayah_number": ayah.ayah_number,
            "start": _sec(ayah.start_ms),
            "end": _sec(ayah.end_ms),
            "text": surah.ayah_texts.get(ayah.ayah_number, ""),
            "similarity": ayah.confidence,
            "words": [_word_json(w) for w in words_by_ayah.get(ayah.ayah_number, [])],
        }
        for ayah in sorted(surah.ayahs, key=lambda a: (a.start_ms, a.ayah_number))
    ]
    breath_groups = []
    if depth >= 1:
        for sentence in sorted(surah.sentences, key=lambda s: (s.start_ms, s.index)):
            inside = [w for w in words if sentence.start_ms <= w.start_ms < sentence.end_ms]
            breath_groups.append(
                {
                    "group_index": sentence.index,
                    "start_time": _sec(sentence.start_ms),
                    "end_time": _sec(sentence.end_ms),
                    "duration": _sec(max(sentence.end_ms - sentence.start_ms, 0)),
                    "text": sentence.text,
                    "similarity": sentence.confidence,
                    "words": [_word_json(w) for w in inside],
                    "ayah_numbers": list(range(sentence.start_ayah, sentence.end_ayah + 1)),
                    **_repetition(sentence.repetition_type),
                }
            )

    source = surah.source
    payload: dict[str, Any] = {}
    if riwayah:
        payload["riwayah"] = riwayah
        payload["ayah_numbering_system"] = NUMBERING_BY_RIWAYAH[riwayah]
    payload |= {
        "time_unit": TIME_UNIT,
        "time_origin": TIME_ORIGIN,
        "word_segmentation": WORD_SEGMENTATION,
        "format_version": MAX_FORMAT_VERSION,
        "surah_number": surah.surah_number,
    }
    # Provenance only as stored: a blank one stays out rather than being made up.
    if source.made_by:
        payload["made_by"] = source.made_by
    if source.method:
        payload["method"] = source.method
    if source.audio_sha256:
        payload["audio_sha256"] = source.audio_sha256
    # As stored, so the upload writes back the same source (the manifest names the file anyway).
    if source.audio_file:
        payload["audio_file"] = source.audio_file
    if source.reciter_code:
        payload["reciter_code"] = source.reciter_code
    if source.alignment_engine:
        payload["alignment_engine"] = source.alignment_engine
    if surah.revision:
        payload["fanar_revision"] = surah.revision
    payload |= {
        "total_ayahs": len(ayahs),
        "total_breath_groups": len(breath_groups),
        "ayahs": ayahs,
        "breath_groups": breath_groups,
        "surah_name": QURAN_SURAHS[surah.surah_number]["name"],
    }
    return payload


def build_manifest(
    surahs: list[SurahTimings], riwayah: str, reciter_code: str, generated_at: datetime
) -> dict[str, Any]:
    """``khatmah_manifest.json``: an index of the surah files, as Munajjam writes it for a batch."""
    manifest: dict[str, Any] = {
        "title": "Munajjam Khatmah Alignment Manifest",
        "generated_at": generated_at.isoformat(),
    }
    if riwayah:
        manifest["riwayah"] = riwayah
        manifest["ayah_numbering_system"] = NUMBERING_BY_RIWAYAH[riwayah]
    manifest |= {
        "time_unit": TIME_UNIT,
        "time_origin": TIME_ORIGIN,
        "word_segmentation": WORD_SEGMENTATION,
        "format_version": MAX_FORMAT_VERSION,
        "reciter_code": reciter_code,
        "total_files": len(surahs),
        "completed": len(surahs),
        "skipped": 0,
        "errors": 0,
        "items": [
            {
                "surah_number": s.surah_number,
                "surah_name": QURAN_SURAHS[s.surah_number]["name"],
                "file_name": s.source.audio_file or s.audio_name,
                **({"audio_sha256": s.source.audio_sha256} if s.source.audio_sha256 else {}),
                "reciter_code": s.source.reciter_code or reciter_code,
                "status": "completed",
                "json_file": surah_file_name(s.surah_number),
                "error": None,
            }
            for s in surahs
        ],
    }
    return manifest


def build_export_zip(
    surahs: list[SurahTimings], level: ExportLevel, riwayah: str, reciter_code: str, generated_at: datetime
) -> bytes:
    """The zip of one file per surah plus the manifest."""
    ordered = sorted(surahs, key=lambda s: s.surah_number)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for surah in ordered:
            payload = build_surah_file(surah, level, riwayah)
            archive.writestr(surah_file_name(surah.surah_number), json.dumps(payload, ensure_ascii=False, indent=2))
        manifest = build_manifest(ordered, riwayah, reciter_code, generated_at)
        archive.writestr(MANIFEST_FILENAME, json.dumps(manifest, ensure_ascii=False, indent=2))
    return buffer.getvalue()
