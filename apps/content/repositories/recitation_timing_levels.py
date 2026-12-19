from __future__ import annotations

from collections import defaultdict

from django.db.models import Exists, OuterRef, QuerySet

from apps.content.models import (
    RecitationAyahTiming,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
)
from apps.quran.models import Ayah

WORD_FIELDS = ("ayah_key", "order", "position", "text", "start_ms", "end_ms", "confidence", "repetition_type")
SENTENCE_FIELDS = ("index", "start_ayah", "end_ayah", "text", "start_ms", "end_ms", "confidence", "repetition_type")


def with_timing_level_flags(qs: QuerySet[RecitationSurahTrack]) -> QuerySet[RecitationSurahTrack]:
    """Annotate tracks with ``has_ayah_timings`` / ``has_sentence_timings`` / ``has_word_timings``
    (correlated subqueries in the same query)."""
    return qs.annotate(
        has_ayah_timings=Exists(RecitationAyahTiming.objects.filter(track=OuterRef("pk"))),
        has_sentence_timings=Exists(RecitationSentenceTiming.objects.filter(track=OuterRef("pk"))),
        has_word_timings=Exists(RecitationWordTiming.objects.filter(track=OuterRef("pk"))),
    )


class RecitationTimingLevelRepository:
    """Reads of word and sentence timings, in the row layout `RecitationTimingSnapshot.data` uses."""

    def ayah_rows(self, track_id: int) -> list[tuple]:
        """``(ayah_key, start_ms, end_ms)`` in play order."""
        return list(
            RecitationAyahTiming.objects.filter(track_id=track_id)
            .order_by("start_ms", "id")
            .values_list("ayah_key", "start_ms", "end_ms")
        )

    def word_rows(self, track_ids: list[int]) -> dict[int, list[tuple]]:
        """Rows ``WORD_FIELDS`` per track, in one query."""
        return self._grouped(RecitationWordTiming, track_ids, WORD_FIELDS)

    def sentence_rows(self, track_ids: list[int]) -> dict[int, list[tuple]]:
        """Rows ``SENTENCE_FIELDS`` per track, in one query."""
        return self._grouped(RecitationSentenceTiming, track_ids, SENTENCE_FIELDS)

    def ayah_texts(self, surah_numbers: set[int]) -> dict[int, dict[int, str]]:
        """Our text of every ayah of these surahs: ``{surah: {ayah number: text}}``, one query."""
        texts: dict[int, dict[int, str]] = defaultdict(dict)
        for surah, number, text in Ayah.objects.filter(surah_id__in=surah_numbers).values_list(
            "surah_id", "number_in_surah", "text"
        ):
            texts[surah][number] = text
        return texts

    @staticmethod
    def _grouped(model, track_ids: list[int], fields: tuple[str, ...]) -> dict[int, list[tuple]]:
        rows: dict[int, list[tuple]] = defaultdict(list)
        if track_ids:
            for row in model.objects.filter(track_id__in=track_ids).values_list("track_id", *fields):
                rows[row[0]].append(row[1:])
        return rows
