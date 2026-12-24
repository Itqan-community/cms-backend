"""Uploading Munajjam alignment files keeps their word and sentence (breath group) timings."""

from __future__ import annotations

import json
from pathlib import Path

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
    Reciter,
    Riwayah,
)
from apps.content.services.admin.asset_recitation_ayah_timestamps_upload_service import (
    AUDIO_LENGTH_TOLERANCE_MS,
    bulk_upload_recitation_ayah_timestamps,
)
from apps.core.tests.base import BaseTestCase

FIXTURES = Path(__file__).parent / "fixtures" / "munajjam"


def fixture_file(name: str) -> SimpleUploadedFile:
    return SimpleUploadedFile(name, (FIXTURES / name).read_bytes(), content_type="application/json")


def payload_file(payload: dict, name: str = "upload.json") -> SimpleUploadedFile:
    return SimpleUploadedFile(name, json.dumps(payload).encode(), content_type="application/json")


class TimingLevelsUploadTest(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter", slug="test-reciter"),
            riwayah=baker.make(Riwayah, name="Hafs an Asim"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.fatiha = RecitationSurahTrack.objects.create(
            asset=self.asset, quality=self.quality, surah_number=1, audio_file=SimpleUploadedFile("001.mp3", b"x")
        )
        self.baqarah = RecitationSurahTrack.objects.create(
            asset=self.asset, quality=self.quality, surah_number=2, audio_file=SimpleUploadedFile("002.mp3", b"x")
        )

    def _upload(self, *files):
        return bulk_upload_recitation_ayah_timestamps(asset_id=self.asset.id, files=list(files))

    def test_upload_where_file_has_words_and_breath_groups_should_store_all_levels(self):
        # Arrange (setUp)
        # Act
        stats = self._upload(fixture_file("001.json"))

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual((29, 7), (stats["words_total"], stats["sentences_total"]))
        self.assertEqual(7, RecitationAyahTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())
        ayah = RecitationAyahTiming.objects.get(track=self.fatiha, ayah_key="1:1")
        self.assertEqual(0.98, ayah.confidence)
        first = RecitationWordTiming.objects.get(track=self.fatiha, ayah_key="1:1", order=1)
        self.assertEqual(
            ("بِسْمِ", 1, 6_110, 6_630, 1.0, ""),
            (first.text, first.position, first.start_ms, first.end_ms, first.confidence, first.repetition_type),
        )
        sentence = RecitationSentenceTiming.objects.get(track=self.fatiha, index=1)
        self.assertEqual(
            (1, 1, 6_110, 12_072), (sentence.start_ayah, sentence.end_ayah, sentence.start_ms, sentence.end_ms)
        )

    def test_upload_where_reciter_repeats_words_should_keep_order_and_point_to_the_repeated_position(self):
        # Arrange (2:74: the reciter stops after word 25 and restarts from word 24)
        # Act
        self._upload(fixture_file("002_ayah_74.json"))

        # Assert
        words = {w.order: w for w in RecitationWordTiming.objects.filter(track=self.baqarah, ayah_key="2:74")}
        self.assertEqual(39, len(words))
        self.assertEqual(("", 25), (words[25].repetition_type, words[25].position))
        self.assertEqual(("waqf_ibtida", 24), (words[26].repetition_type, words[26].position))
        self.assertEqual(("waqf_ibtida", 25), (words[27].repetition_type, words[27].position))
        self.assertEqual(("", 26), (words[28].repetition_type, words[28].position))

    def test_upload_where_breath_groups_should_number_sentences_in_time_order_and_keep_repetitions(self):
        # Arrange (setUp)
        # Act
        self._upload(fixture_file("002_ayah_74.json"))

        # Assert
        sentences = list(RecitationSentenceTiming.objects.filter(track=self.baqarah).order_by("index"))
        self.assertEqual([1, 2, 3, 4, 5], [s.index for s in sentences])
        self.assertEqual(["", "", "", "waqf_ibtida", ""], [s.repetition_type for s in sentences])
        self.assertEqual(sorted(s.start_ms for s in sentences), [s.start_ms for s in sentences])

    def test_upload_where_called_should_lock_the_quality_tracks_like_an_editor_save(self):
        # Arrange (an editor save locks its track row; the upload must wait for it, not race it)
        files = [fixture_file("001.json")]

        # Act
        with CaptureQueriesContext(connection) as queries:
            self._upload(*files)

        # Assert
        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        self.assertTrue(any("content_recitationsurahtrack" in sql for sql in locks), locks)

    def test_upload_where_an_approved_ayah_moves_should_send_it_back_to_unreviewed(self):
        # Arrange (as an editor save does: an approval was given to times that are gone)
        self._upload(fixture_file("001.json"))
        RecitationAyahTiming.objects.filter(track=self.fatiha, ayah_key__in=["1:1", "1:2"]).update(
            review_status=RecitationAyahTiming.ReviewStatus.APPROVED
        )
        RecitationAyahTiming.objects.filter(track=self.fatiha, ayah_key="1:3").update(
            review_status=RecitationAyahTiming.ReviewStatus.FLAGGED
        )
        moved = payload_file(
            {
                "surah_id": 1,
                "ayahs": [
                    {"ayah_number": 1, "start": 6.2, "end": 12.072},
                    {"ayah_number": 3, "start": 20.0, "end": 26.0},
                ],
            }
        )

        # Act
        self._upload(moved)

        # Assert
        status = dict(
            RecitationAyahTiming.objects.filter(track=self.fatiha, ayah_key__in=["1:1", "1:2", "1:3"]).values_list(
                "ayah_key", "review_status"
            )
        )
        self.assertEqual({"1:1": "unreviewed", "1:2": "approved", "1:3": "flagged"}, status)

    def test_upload_where_same_file_uploaded_twice_should_replace_words_and_sentences(self):
        # Arrange
        self._upload(fixture_file("001.json"))

        # Act
        self._upload(fixture_file("001.json"))

        # Assert
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())

    def test_upload_where_ayah_only_file_moves_an_ayah_should_drop_words_and_sentences(self):
        # Arrange
        self._upload(fixture_file("001.json"))

        # Act (finer timings no longer match an ayah that moved)
        stats = self._upload(payload_file({"surah_id": 1, "ayahs": [{"ayah_number": 1, "start": 6.5, "end": 12.072}]}))

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertFalse(RecitationWordTiming.objects.filter(track=self.fatiha).exists())
        self.assertFalse(RecitationSentenceTiming.objects.filter(track=self.fatiha).exists())

    def test_upload_where_ayah_only_file_adds_an_ayah_should_drop_words_and_sentences(self):
        # Arrange (words exist, but ayah 1:7 has no ayah timing yet)
        self._upload(fixture_file("001.json"))
        RecitationAyahTiming.objects.filter(track=self.fatiha, ayah_key="1:7").delete()

        # Act
        self._upload(payload_file({"surah_id": 1, "ayahs": [{"ayah_number": 7, "start": 40.0, "end": 50.0}]}))

        # Assert
        self.assertFalse(RecitationWordTiming.objects.filter(track=self.fatiha).exists())
        self.assertFalse(RecitationSentenceTiming.objects.filter(track=self.fatiha).exists())

    def test_upload_where_ayah_only_file_keeps_the_times_should_keep_words_and_sentences(self):
        # Arrange
        self._upload(fixture_file("001.json"))

        # Act
        self._upload(payload_file({"surah_id": 1, "ayahs": [{"ayah_number": 1, "start": 6.11, "end": 12.072}]}))

        # Assert
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())

    def test_upload_where_a_word_ends_before_it_starts_should_store_it_for_review(self):
        # Arrange (real files have a few of these; the editor flags them, the upload keeps them)
        payload = {
            "surah_id": 1,
            "ayahs": [
                {
                    "ayah_number": 1,
                    "start": 1.0,
                    "end": 3.0,
                    "words": [
                        {"word": "بِسْمِ", "start": 1.0, "end": 1.5, "ayah_number": 1},
                        {"word": "ٱللَّهِ", "start": 1.9, "end": 1.6, "ayah_number": 1},
                    ],
                }
            ],
        }

        # Act
        stats = self._upload(payload_file(payload))

        # Assert
        self.assertEqual([], stats["file_errors"])
        word = RecitationWordTiming.objects.get(track=self.fatiha, ayah_key="1:1", order=2)
        self.assertEqual((1_900, 1_600, None), (word.start_ms, word.end_ms, word.confidence))

    def test_upload_where_finer_rows_have_unusable_times_should_skip_and_count_them(self):
        # Arrange (negative or missing times can't be stored; the ayah and the good rows still are)
        payload = {
            "surah_id": 1,
            "ayahs": [
                {
                    "ayah_number": 1,
                    "start": 0.0,
                    "end": 3.0,
                    "words": [
                        {"word": "a", "start": -0.02, "end": 0.5},
                        {"word": "b", "start": 0.6},
                        {"word": "c", "start": 0.7, "end": "soon"},
                        {"word": "d", "start": 0.9, "end": 1.4},
                    ],
                }
            ],
            "breath_groups": [
                {"start_time": -1, "end_time": 1.0, "text": "x", "ayah_numbers": [1]},
                {"end_time": 2.0, "text": "y", "ayah_numbers": [1]},
                {"start_time": 1.0, "end_time": 3.0, "text": "z", "ayah_numbers": [1]},
            ],
        }

        # Act
        stats = self._upload(payload_file(payload))

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual(
            (1, 3, 1, 2),
            (stats["words_total"], stats["words_skipped"], stats["sentences_total"], stats["sentences_skipped"]),
        )
        self.assertTrue(RecitationAyahTiming.objects.filter(track=self.fatiha, ayah_key="1:1").exists())
        word = RecitationWordTiming.objects.get(track=self.fatiha)
        self.assertEqual((4, 4), (word.order, word.position))
        sentence = RecitationSentenceTiming.objects.get(track=self.fatiha)
        self.assertEqual((1, 1_000, 3_000), (sentence.index, sentence.start_ms, sentence.end_ms))

    def test_upload_where_a_time_overflows_should_skip_that_row_only(self):
        # Arrange ("1e309" parses to infinity, which has no millisecond value)
        payload = {
            "surah_id": 1,
            "ayahs": [
                {
                    "ayah_number": 1,
                    "start": 0.0,
                    "end": 3.0,
                    "words": [{"word": "a", "start": "1e309", "end": 0.5}, {"word": "b", "start": 0.6, "end": 1.0}],
                }
            ],
            "breath_groups": [{"start_time": 0, "end_time": "1e309", "text": "x", "ayah_numbers": [1]}],
        }

        # Act
        stats = self._upload(payload_file(payload))

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual(
            (1, 1, 0, 1),
            (stats["words_total"], stats["words_skipped"], stats["sentences_total"], stats["sentences_skipped"]),
        )
        self.assertTrue(RecitationAyahTiming.objects.filter(track=self.fatiha, ayah_key="1:1").exists())

    def test_upload_where_a_time_is_slightly_negative_should_skip_that_row_not_round_it_to_zero(self):
        # Arrange (-0.0001 s rounds to 0 ms; it is still a negative time; 0.0004 s stays valid)
        payload = {
            "surah_id": 1,
            "ayahs": [
                {
                    "ayah_number": 1,
                    "start": 0.0,
                    "end": 3.0,
                    "words": [{"word": "a", "start": -0.0001, "end": 0.5}, {"word": "b", "start": 0.0004, "end": 1.0}],
                }
            ],
            "breath_groups": [
                {"start_time": -0.0001, "end_time": 1.0, "text": "x", "ayah_numbers": [1]},
                {"start_time": 0, "end_time": 2.0, "text": "y", "ayah_numbers": [1]},
            ],
        }

        # Act
        stats = self._upload(payload_file(payload))

        # Assert
        self.assertEqual(
            (1, 1, 1, 1),
            (stats["words_total"], stats["words_skipped"], stats["sentences_total"], stats["sentences_skipped"]),
        )
        self.assertEqual(0, RecitationWordTiming.objects.get(track=self.fatiha, ayah_key="1:1", order=2).start_ms)

    def test_upload_where_breath_group_spans_two_ayahs_should_keep_both_ends(self):
        # Arrange (the real files have 44 of these)
        payload = {
            "surah_id": 1,
            "ayahs": [{"ayah_number": 3, "start": 0.0, "end": 2.0}, {"ayah_number": 4, "start": 2.0, "end": 4.0}],
            "breath_groups": [{"start_time": 0.0, "end_time": 4.0, "text": "x", "ayah_numbers": [4, 3]}],
        }

        # Act
        self._upload(payload_file(payload))

        # Assert
        sentence = RecitationSentenceTiming.objects.get(track=self.fatiha)
        self.assertEqual((3, 4), (sentence.start_ayah, sentence.end_ayah))

    def test_upload_where_a_later_file_fails_should_report_nothing_saved(self):
        # Arrange (everything runs in one transaction: a failure rolls back the earlier files too)
        broken = payload_file(
            {
                "surah_id": 2,
                "ayahs": [{"ayah_number": 1, "start": 0, "end": 1}, {"ayah_number": 1, "start": 1, "end": 2}],
            },
            name="002.json",
        )

        # Act
        stats = self._upload(fixture_file("001.json"), broken)

        # Assert
        self.assertNotEqual([], stats["file_errors"])
        self.assertEqual(
            (0, 0, 0, 0),
            (stats["created_total"], stats["updated_total"], stats["words_total"], stats["sentences_total"]),
        )
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.fatiha).exists())

    def test_upload_where_file_has_no_finer_levels_should_report_zero(self):
        # Arrange (setUp)
        # Act
        stats = self._upload(payload_file({"surah_id": 1, "ayahs": [{"ayah_number": 1, "start": 1.0, "end": 2.0}]}))

        # Assert
        self.assertEqual((0, 0), (stats["words_total"], stats["sentences_total"]))
        self.assertIsNone(RecitationAyahTiming.objects.get(track=self.fatiha, ayah_key="1:1").confidence)

    def _many(self, count: int) -> SimpleUploadedFile:
        words = [{"word": "w", "start": i / 100, "end": i / 100 + 0.005} for i in range(count)]
        groups = [
            {"start_time": i / 100, "end_time": i / 100 + 0.005, "text": "g", "ayah_numbers": [1]} for i in range(count)
        ]
        return payload_file(
            {
                "surah_id": 1,
                "ayahs": [{"ayah_number": 1, "start": 0, "end": 10, "words": words}],
                "breath_groups": groups,
            }
        )

    def test_upload_where_many_words_are_replaced_should_not_add_queries_per_row(self):
        # Arrange (a re-upload replaces the stored rows; deleting them must not go row by row)
        self._upload(self._many(50))
        with CaptureQueriesContext(connection) as few:
            self._upload(self._many(50))
        self._upload(self._many(500))

        # Act
        with CaptureQueriesContext(connection) as many:
            stats = self._upload(self._many(500))

        # Assert
        self.assertEqual((500, 500), (stats["words_total"], stats["sentences_total"]))
        self.assertEqual(len(few.captured_queries), len(many.captured_queries))

    def _fatiha_without(self, level: str) -> SimpleUploadedFile:
        payload = json.loads((FIXTURES / "001.json").read_bytes())
        if level == "breath_groups":
            payload.pop("breath_groups")
        else:
            for ayah in payload["ayahs"]:
                ayah.pop("words")
        # Tell the re-uploaded rows apart from the stored ones.
        for ayah in payload["ayahs"]:
            for word in ayah.get("words", []):
                word["end"] = round(word["end"] - 0.001, 3)
        for group in payload.get("breath_groups", []):
            group["end_time"] = round(group["end_time"] - 0.001, 3)
        return payload_file(payload, name="001.json")

    def test_upload_where_file_has_words_but_no_breath_groups_should_replace_words_and_keep_sentences(self):
        # Arrange
        self._upload(fixture_file("001.json"))

        # Act
        stats = self._upload(self._fatiha_without("breath_groups"))

        # Assert
        self.assertEqual((29, 0), (stats["words_total"], stats["sentences_total"]))
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(6_629, RecitationWordTiming.objects.get(track=self.fatiha, ayah_key="1:1", order=1).end_ms)

    def test_upload_where_file_has_breath_groups_but_no_words_should_replace_sentences_and_keep_words(self):
        # Arrange
        self._upload(fixture_file("001.json"))

        # Act
        stats = self._upload(self._fatiha_without("words"))

        # Assert
        self.assertEqual((0, 7), (stats["words_total"], stats["sentences_total"]))
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(12_071, RecitationSentenceTiming.objects.get(track=self.fatiha, index=1).end_ms)

    def test_upload_where_file_sends_empty_word_and_breath_group_arrays_should_keep_both_levels(self):
        # Arrange (the finer tables have no history: an empty level counts as absent, not a wipe)
        self._upload(fixture_file("001.json"))
        payload = json.loads((FIXTURES / "001.json").read_bytes())
        for ayah in payload["ayahs"]:
            ayah["words"] = []
        payload["breath_groups"] = []

        # Act
        stats = self._upload(payload_file(payload, name="001.json"))

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual((0, 0), (stats["words_total"], stats["sentences_total"]))
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())

    def test_upload_where_every_word_time_is_unusable_should_keep_the_stored_words(self):
        # Arrange (the word table has no history: a file with nothing usable must not wipe it)
        self._upload(fixture_file("001.json"))
        payload = json.loads((FIXTURES / "001.json").read_bytes())
        for ayah in payload["ayahs"]:
            for word in ayah["words"]:
                word["start"] = -1
        payload.pop("breath_groups")

        # Act
        stats = self._upload(payload_file(payload, name="001.json"))

        # Assert
        self.assertEqual((0, 29), (stats["words_total"], stats["words_skipped"]))
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(7, RecitationSentenceTiming.objects.filter(track=self.fatiha).count())

    def test_upload_where_several_files_should_fill_each_track(self):
        # Arrange
        files = [fixture_file("001.json"), fixture_file("002_ayah_74.json")]

        # Act
        stats = self._upload(*files)

        # Assert
        self.assertEqual((29 + 39, 7 + 5), (stats["words_total"], stats["sentences_total"]))
        self.assertEqual(29, RecitationWordTiming.objects.filter(track=self.fatiha).count())
        self.assertEqual(39, RecitationWordTiming.objects.filter(track=self.baqarah).count())

    def test_upload_where_a_file_has_no_track_should_report_it_and_import_the_rest(self):
        # Arrange
        no_track = payload_file(
            {
                "surah_id": 3,
                "ayahs": [{"ayah_number": 1, "start": 0, "end": 1, "words": [{"word": "a", "start": 0, "end": 1}]}],
            },
            name="003.json",
        )

        # Act
        stats = self._upload(fixture_file("001.json"), no_track)

        # Assert
        self.assertEqual([3], stats["missing_tracks"])
        self.assertEqual(29, stats["words_total"])
        self.assertFalse(RecitationWordTiming.objects.filter(track__surah_number=3).exists())

    def test_upload_where_file_is_malformed_should_report_it_and_log_a_warning_not_an_error(self):
        # Arrange
        malformed = payload_file({"ayahs": []}, name="001_الفاتحة.json")
        logger_name = "apps.content.services.admin.asset_recitation_ayah_timestamps_upload_service"

        # Act
        with self.assertLogs(logger_name, level="WARNING") as logs:
            stats = self._upload(malformed)

        # Assert
        self.assertEqual(1, len(stats["file_errors"]))
        self.assertIn("001_الفاتحة.json", stats["file_errors"][0])
        self.assertEqual(["WARNING"], [record.levelname for record in logs.records])


V2_BASE = {
    "format_version": 2,
    "surah_number": 1,
    "riwayah": "hafs_an_asim",
    "ayah_numbering_system": "kufi",
    "time_unit": "second",
    "time_origin": "start_of_audio_file",
    "audio_sha256": "a" * 64,
    "made_by": "munajjam",
    "method": "tool",
    "ayahs": [{"ayah_number": 1, "start": 1.0, "end": 2.0}],
}


class TimingFormatV2UploadTest(BaseTestCase):
    """Munajjam's export format v2 (Marqoom Terminology and Audio Data v0.1)."""

    def setUp(self) -> None:
        self.hafs = baker.make(Riwayah, name="Hafs an Asim")
        self.asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter", slug="test-reciter"),
            riwayah=self.hafs,
        )
        self.fatiha = RecitationSurahTrack.objects.create(
            asset=self.asset,
            quality=RecitationQuality.objects.get(asset=self.asset, is_default=True),
            surah_number=1,
            audio_file=SimpleUploadedFile("001.mp3", b"x"),
        )

    def _upload(self, *files):
        return bulk_upload_recitation_ayah_timestamps(asset_id=self.asset.id, files=list(files))

    def test_upload_where_file_is_format_v2_should_store_ayahs_words_and_sentences(self):
        # Arrange (a real v2 file: El-Minshawi, Al-Fatiha)
        file = fixture_file("001_v2.json")

        # Act
        stats = self._upload(file)

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual((7, 29, 7), (stats["created_total"], stats["words_total"], stats["sentences_total"]))
        ayah = RecitationAyahTiming.objects.get(track=self.fatiha, ayah_key="1:1")
        self.assertEqual((6_630, 11_395, 0.93), (ayah.start_ms, ayah.end_ms, ayah.confidence))
        first = RecitationWordTiming.objects.get(track=self.fatiha, ayah_key="1:1", order=1)
        self.assertEqual(("بِسْمِ", 6_630, 7_280), (first.text, first.start_ms, first.end_ms))
        sentence = RecitationSentenceTiming.objects.get(track=self.fatiha, index=1)
        self.assertEqual(
            (1, 1, 6_630, 11_395), (sentence.start_ayah, sentence.end_ayah, sentence.start_ms, sentence.end_ms)
        )

    def test_upload_where_file_is_format_v2_should_not_take_word_indexes_as_positions(self):
        # Arrange ("Array indexes are not Quran word positions": segments may hold several words)
        file = fixture_file("001_v2.json")

        # Act
        self._upload(file)

        # Assert
        self.assertFalse(RecitationWordTiming.objects.filter(track=self.fatiha, position__isnull=False).exists())

    def test_upload_where_format_v2_word_has_word_index_should_keep_it_as_its_position(self):
        # Arrange (a Rased/tazmin file numbers each word itself)
        payload = json.loads((FIXTURES / "001_v2.json").read_bytes())
        words = payload["ayahs"][0]["words"]
        for index, word in enumerate(words, start=1):
            word["word_index"] = index

        # Act
        self._upload(payload_file(payload, "001.json"))

        # Assert
        positions = RecitationWordTiming.objects.filter(track=self.fatiha, ayah_key="1:1").order_by("order")
        self.assertEqual(list(range(1, len(words) + 1)), [word.position for word in positions])

    def test_upload_where_file_is_format_v1_should_still_count_word_positions(self):
        # Arrange (v1: one written word per entry)
        file = fixture_file("001.json")

        # Act
        self._upload(file)

        # Assert
        word = RecitationWordTiming.objects.get(track=self.fatiha, ayah_key="1:1", order=2)
        self.assertEqual(2, word.position)

    def test_upload_where_file_is_format_v2_should_record_its_source(self):
        # Arrange
        file = fixture_file("001_v2.json")

        # Act
        self._upload(file)

        # Assert
        source = RecitationTimingSource.objects.get(track=self.fatiha)
        self.assertEqual(
            (
                2,
                "ab30836ef0b726668a2e3d6f885f9a39e32dbf6002d53d2d1f203b47605738df",
                "QR_MK_El-Minshawi_As-Hf_mdd_BR192_001.mp3",
                "el-minshawi",
                "hafs_an_asim",
                "kufi",
                "munajjam",
                "tool",
                "hybrid",
            ),
            (
                source.format_version,
                source.audio_sha256,
                source.audio_file,
                source.reciter_code,
                source.riwayah,
                source.ayah_numbering_system,
                source.made_by,
                source.method,
                source.alignment_engine,
            ),
        )

    def test_upload_where_file_is_legacy_v1_should_normalise_riwaya_and_replace_the_source(self):
        # Arrange (a v2 upload first, then the old export with "riwaya": "hafsh")
        self._upload(fixture_file("001_v2.json"))

        # Act
        stats = self._upload(fixture_file("001.json"))

        # Assert
        self.assertEqual([], stats["file_errors"])
        source = RecitationTimingSource.objects.get(track=self.fatiha)
        self.assertEqual(
            (1, "", "hafs_an_asim", "kufi"),
            (source.format_version, source.audio_sha256, source.riwayah, source.ayah_numbering_system),
        )

    def test_upload_where_file_has_no_metadata_should_take_the_recitation_riwayah(self):
        # Arrange
        file = payload_file({"surah_id": 1, "ayahs": [{"ayah_number": 1, "start": 0, "end": 1}]})

        # Act
        stats = self._upload(file)

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual("hafs_an_asim", RecitationTimingSource.objects.get(track=self.fatiha).riwayah)

    def test_upload_where_file_declares_another_riwayah_should_refuse_it(self):
        # Arrange (a Warsh export on a Hafs recitation)
        file = payload_file({**V2_BASE, "riwayah": "warsh_an_nafi", "ayah_numbering_system": "madani_last"})

        # Act
        stats = self._upload(file)

        # Assert
        self.assertEqual(1, len(stats["file_errors"]))
        self.assertIn("warsh_an_nafi", stats["file_errors"][0])
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.fatiha).exists())

    def test_upload_where_recitation_is_warsh_should_accept_a_warsh_file(self):
        # Arrange
        self.asset.riwayah = baker.make(Riwayah, name="Warsh an Nafi")
        self.asset.save()
        file = payload_file({**V2_BASE, "riwayah": "warsh_an_nafi", "ayah_numbering_system": "madani_last"})

        # Act
        stats = self._upload(file)

        # Assert
        self.assertEqual([], stats["file_errors"])
        self.assertEqual("madani_last", RecitationTimingSource.objects.get(track=self.fatiha).ayah_numbering_system)

    def test_upload_where_file_declares_unsupported_metadata_should_refuse_it(self):
        # Arrange
        files = [
            payload_file({**V2_BASE, "time_unit": "millisecond"}, name="unit.json"),
            payload_file({**V2_BASE, "time_origin": "start_of_surah"}, name="origin.json"),
            payload_file({**V2_BASE, "format_version": 3}, name="version.json"),
            payload_file({**V2_BASE, "format_version": 2.9}, name="fractional_version.json"),
            payload_file({**V2_BASE, "surah_number": 115}, name="surah.json"),
            payload_file({**V2_BASE, "surah_number": 1.9}, name="fractional_surah.json"),
            payload_file({**V2_BASE, "riwayah": "qalun_an_nafi"}, name="riwayah.json"),
            payload_file({**V2_BASE, "ayah_numbering_system": "madani_last"}, name="numbering.json"),
            payload_file({**V2_BASE, "audio_sha256": "not-a-hash"}, name="sha.json"),
            payload_file({"ayahs": V2_BASE["ayahs"]}, name="missing.json"),
        ]

        # Act
        stats = self._upload(*files)

        # Assert
        self.assertEqual(
            [
                "unit.json",
                "origin.json",
                "version.json",
                "fractional_version.json",
                "surah.json",
                "fractional_surah.json",
                "riwayah.json",
                "numbering.json",
                "sha.json",
                "missing.json",
            ],
            [error.split(":")[0] for error in stats["file_errors"]],
        )
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.fatiha).exists())

    def test_upload_where_khatmah_manifest_is_included_should_check_hashes_and_not_import_it(self):
        # Arrange
        manifest = {
            "title": "Munajjam Khatmah Alignment Manifest",
            "format_version": 2,
            "riwayah": "hafs_an_asim",
            "ayah_numbering_system": "kufi",
            "items": [{"surah_number": 1, "audio_sha256": "a" * 64, "status": "completed"}],
        }

        # Act
        stats = self._upload(payload_file(manifest, name="khatmah_manifest.json"), payload_file(V2_BASE))

        # Assert
        self.assertEqual(([], 1), (stats["file_errors"], stats["created_total"]))

    def test_upload_where_file_hash_differs_from_manifest_should_refuse_the_file(self):
        # Arrange
        manifest = {"items": [{"surah_number": 1, "audio_sha256": "b" * 64, "status": "completed"}]}

        # Act
        stats = self._upload(
            payload_file(manifest, name="khatmah_manifest.json"), payload_file(V2_BASE, name="001.json")
        )

        # Assert
        self.assertEqual(1, len(stats["file_errors"]))
        self.assertTrue(stats["file_errors"][0].startswith("001.json: "))
        self.assertIn("khatmah_manifest.json", stats["file_errors"][0])
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.fatiha).exists())

    def test_upload_where_timings_run_past_the_audio_should_warn(self):
        # Arrange (the ayah ends at 2s: 501ms past a 1.499s track, just over the tolerance)
        RecitationSurahTrack.objects.filter(pk=self.fatiha.pk).update(duration_ms=2_000 - AUDIO_LENGTH_TOLERANCE_MS - 1)

        # Act
        stats = self._upload(payload_file(V2_BASE))

        # Assert
        self.assertEqual(([], 1), (stats["file_errors"], stats["created_total"]))
        self.assertEqual(1, len(stats["warnings"]))
        self.assertIn("2.000", stats["warnings"][0])

    def test_upload_where_timings_run_past_the_audio_within_the_tolerance_should_not_warn(self):
        # Arrange (the ayah ends at 2s: exactly the tolerance past a 1.5s track)
        RecitationSurahTrack.objects.filter(pk=self.fatiha.pk).update(duration_ms=2_000 - AUDIO_LENGTH_TOLERANCE_MS)

        # Act
        stats = self._upload(payload_file(V2_BASE))

        # Assert: stored, with no warning.
        self.assertEqual(([], 1, []), (stats["file_errors"], stats["created_total"], stats["warnings"]))

    def test_upload_where_timings_fit_the_audio_should_not_warn(self):
        # Arrange
        RecitationSurahTrack.objects.filter(pk=self.fatiha.pk).update(duration_ms=2_000)

        # Act
        stats = self._upload(payload_file(V2_BASE))

        # Assert
        self.assertEqual([], stats["warnings"])
