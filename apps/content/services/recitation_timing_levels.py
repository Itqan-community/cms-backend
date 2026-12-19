"""
Recitation timings at their three levels, for apps that follow the audio:

- ``ayah``: when each ayah starts and ends (every timed recitation has it);
- ``sentence``: each breath group (what is recited between two pauses), which may run across ayahs;
- ``word``: each recited word, repetitions included, with its place in the ayah's text.

Entries come in play order (by start time), and their text is always ours: each word and sentence
is placed on our Quran text (``quran_text_matching``), never shown in the timing file's spelling. Live rows and the frozen copy in a version
(``RecitationTimingSnapshot.data``) share one row layout (``WORD_FIELDS`` / ``SENTENCE_FIELDS``),
so both are shaped here.
"""

from __future__ import annotations

from typing import Literal

from django.utils.translation import gettext_lazy as _

from apps.content.repositories.recitation_timing_levels import RecitationTimingLevelRepository
from apps.content.services.quran_text_matching import place_sentences, place_words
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
            # ASCII digits only: "²" passes isdigit() but not int(), and int() refuses
            # thousands of digits.
            try:
                number = int(part) if part.isascii() and part.isdigit() else 0
            except ValueError:
                number = 0
            if not 1 <= number <= SURAH_COUNT:
                raise ItqanError(
                    error_name="validation_error",
                    message=_("surah must be a surah number from 1 to 114, got {value}.").format(value=part),
                    status_code=400,
                )
            numbers.add(number)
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
            "end_position": r[2],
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
            "start_position": None,
            "end_ayah_key": f"{surah_number}:{r[2]}",
            "end_position": None,
            "text": r[3] or "",
            "start_ms": r[4],
            "end_ms": r[5],
            "repetition_type": r[7] or None,
        }
        for r in rows
    ]
    entries.sort(key=lambda e: (e["start_ms"], e["end_ms"], e["index"]))
    return entries


def placed_words(rows: list, ayah_texts: dict[int, str]) -> list[dict]:
    """Word entries in play order, placed on our text of their surah (``{ayah number: text}``)."""
    entries = word_entries(rows)
    place_words(entries, ayah_texts)
    return entries


def placed_sentences(surah_number: int, rows: list, ayah_texts: dict[int, str]) -> list[dict]:
    """Sentence entries in play order, placed on our text of the surah."""
    entries = sentence_entries(surah_number, rows)
    place_sentences(entries, ayah_texts)
    return entries


class RecitationTimingLevelService:
    def __init__(self, repo: RecitationTimingLevelRepository | None = None) -> None:
        self.repo = repo or RecitationTimingLevelRepository()

    def attach_live(self, results: list[dict], track_ids: list[int], *, words: bool, sentences: bool) -> None:
        """Add ``words_timings`` / ``sentences_timings`` to served track rows (``results[i]`` is
        ``track_ids[i]``), reading only these tracks' rows: one query per level asked for, plus
        one for the ayah text they are placed on."""
        word_rows = self.repo.word_rows(track_ids) if words else {}
        sentence_rows = self.repo.sentence_rows(track_ids) if sentences else {}
        data = [
            {"words": word_rows.get(track_id, []), "sentences": sentence_rows.get(track_id, [])}
            for track_id in track_ids
        ]
        self.attach_frozen(results, data, words=words, sentences=sentences)

    def attach_frozen(self, results: list[dict], data: list[dict | None], *, words: bool, sentences: bool) -> None:
        """The same from the frozen ``RecitationTimingSnapshot.data`` of each served row (``data[i]``
        is ``results[i]``'s; None for a track without timings)."""
        if not (words or sentences) or not results:
            return
        texts = self.repo.ayah_texts({result["surah_number"] for result in results})
        for result, frozen in zip(results, data, strict=True):
            surah = result["surah_number"]
            if words:
                result["words_timings"] = placed_words((frozen or {}).get("words", []), texts.get(surah, {}))
            if sentences:
                result["sentences_timings"] = placed_sentences(
                    surah, (frozen or {}).get("sentences", []), texts.get(surah, {})
                )

    def preview(self, track: object, level: TimingLevelName, ayah_texts: dict[int, str]) -> dict:
        """One track's timings at one level for the gallery: ``{surah_number, level, levels, entries}``.
        ``track`` is annotated by ``with_timing_level_flags``; ``ayah_texts`` is its surah's text."""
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
            entries = placed_words(self.repo.word_rows([track.id]).get(track.id, []), ayah_texts)
        else:
            entries = placed_sentences(surah, self.repo.sentence_rows([track.id]).get(track.id, []), ayah_texts)
        return {"surah_number": surah, "level": level, "levels": levels, "entries": entries}
