"""
Recitation timings at their three levels, for apps that follow the audio:

- ``ayah``: when each ayah starts and ends (every timed recitation has it);
- ``sentence``: each breath group (what is recited between two pauses), which may run across ayahs;
- ``word``: each recited word, repetitions included, with its place in the ayah's text.

Entries come in play order (by start time). Live rows and the frozen copy in a version
(``RecitationTimingSnapshot.data``) share one row layout (``WORD_FIELDS`` / ``SENTENCE_FIELDS``),
so both are shaped here.
"""

from __future__ import annotations

from typing import Literal

from django.utils.translation import gettext_lazy as _

from apps.content.repositories.recitation_timing_levels import RecitationTimingLevelRepository
from apps.core.ninja_utils.errors import ItqanError

TimingLevelName = Literal["ayah", "word", "sentence"]
LEVELS: tuple[TimingLevelName, ...] = ("ayah", "sentence", "word")
SURAH_COUNT = 114


def levels_from_flags(has_ayah: bool, has_sentence: bool, has_word: bool) -> list[TimingLevelName]:
    """The levels a track has, coarsest first."""
    return [level for level, present in zip(LEVELS, (has_ayah, has_sentence, has_word), strict=True) if present]


def levels_of_track(track: object) -> list[TimingLevelName]:
    """Levels of a track annotated by ``with_timing_level_flags``."""
    return levels_from_flags(
        bool(getattr(track, "has_ayah_timings", False)),
        bool(getattr(track, "has_sentence_timings", False)),
        bool(getattr(track, "has_word_timings", False)),
    )


def levels_of_snapshot(snapshot: object | None) -> list[TimingLevelName]:
    if snapshot is None:
        return []
    return levels_from_flags(snapshot.ayah_count > 0, snapshot.sentence_count > 0, snapshot.word_count > 0)


def parse_surah_filter(values: list[str] | None) -> list[int] | None:
    """``?surah=`` values (comma-separated and/or repeated) as sorted unique surah numbers;
    None when the filter is absent. Anything but whole numbers 1-114 is a 400 ``validation_error``."""
    if not values:
        return None
    numbers: set[int] = set()
    for value in values:
        for part in value.split(","):
            part = part.strip()
            if not part:
                continue
            if not part.isdigit() or not 1 <= int(part) <= SURAH_COUNT:
                raise ItqanError(
                    error_name="validation_error",
                    message=_("surah must be a surah number from 1 to 114, got {value}.").format(value=part),
                    status_code=400,
                )
            numbers.add(int(part))
    return sorted(numbers) or None


def ayah_entries(rows: list) -> list[dict]:
    """Rows ``(ayah_key, start_ms, end_ms, ...)``."""
    entries = [{"ayah_key": r[0], "start_ms": r[1], "end_ms": r[2], "duration_ms": max(0, r[2] - r[1])} for r in rows]
    entries.sort(key=lambda e: (e["start_ms"], e["end_ms"]))
    return entries


def word_entries(rows: list) -> list[dict]:
    """Rows ``(ayah_key, order, position, text, start_ms, end_ms, confidence, repetition_type)``."""
    entries = [
        {
            "ayah_key": r[0],
            "order": r[1],
            "position": r[2],
            "text": r[3] or "",
            "start_ms": r[4],
            "end_ms": r[5],
            "repetition_type": r[7] or None,
        }
        for r in rows
    ]
    entries.sort(key=lambda e: (e["start_ms"], e["end_ms"], e["order"]))
    return entries


def sentence_entries(surah_number: int, rows: list) -> list[dict]:
    """Rows ``(index, start_ayah, end_ayah, text, start_ms, end_ms, confidence, repetition_type)``."""
    entries = [
        {
            "index": r[0],
            "start_ayah_key": f"{surah_number}:{r[1]}",
            "end_ayah_key": f"{surah_number}:{r[2]}",
            "text": r[3] or "",
            "start_ms": r[4],
            "end_ms": r[5],
            "repetition_type": r[7] or None,
        }
        for r in rows
    ]
    entries.sort(key=lambda e: (e["start_ms"], e["end_ms"], e["index"]))
    return entries


class RecitationTimingLevelService:
    def __init__(self, repo: RecitationTimingLevelRepository | None = None) -> None:
        self.repo = repo or RecitationTimingLevelRepository()

    def attach_live(self, results: list[dict], track_ids: list[int], *, words: bool, sentences: bool) -> None:
        """Add ``words_timings`` / ``sentences_timings`` to served track rows (``results[i]`` is
        ``track_ids[i]``), reading only these tracks' rows: one query per level asked for."""
        if words:
            rows = self.repo.word_rows(track_ids)
            for result, track_id in zip(results, track_ids, strict=True):
                result["words_timings"] = word_entries(rows.get(track_id, []))
        if sentences:
            rows = self.repo.sentence_rows(track_ids)
            for result, track_id in zip(results, track_ids, strict=True):
                result["sentences_timings"] = sentence_entries(result["surah_number"], rows.get(track_id, []))

    @staticmethod
    def attach_frozen(result: dict, data: dict | None, *, words: bool, sentences: bool) -> None:
        """The same from a version's frozen ``RecitationTimingSnapshot.data``."""
        if words:
            result["words_timings"] = word_entries((data or {}).get("words", []))
        if sentences:
            result["sentences_timings"] = sentence_entries(result["surah_number"], (data or {}).get("sentences", []))

    def preview(self, track: object, level: TimingLevelName) -> dict:
        """One track's timings at one level for the gallery: ``{surah_number, level, levels, entries}``.
        ``track`` is annotated by ``with_timing_level_flags``."""
        levels = levels_of_track(track)
        if level not in levels:
            raise ItqanError(
                error_name="timing_level_not_found",
                message=_("This surah has no timings at this level ({level}).").format(level=level),
                status_code=404,
            )
        surah = track.surah_number
        if level == "ayah":
            entries = ayah_entries(self.repo.ayah_rows(track.id))
        elif level == "word":
            entries = word_entries(self.repo.word_rows([track.id]).get(track.id, []))
        else:
            entries = sentence_entries(surah, self.repo.sentence_rows([track.id]).get(track.id, []))
        return {"surah_number": surah, "level": level, "levels": levels, "entries": entries}
