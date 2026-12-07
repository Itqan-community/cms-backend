from unittest.mock import patch

from django.db import IntegrityError, connection, transaction
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.content.api.portal import recitation_timings
from apps.content.cache import invalidate_recitation_quality_cache
from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.content.services.admin.recitation_audio_slicing_service import timing_eligibility_reason
from apps.content.services.admin.recitation_track_timings_service import timings_revision
from apps.content.tasks import slice_recitation_track_task, sync_recitations_json_task
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.quran.models import Ayah, Surah
from apps.users.models import User


class TrackTimingsBaseTest(BaseTestCase):
    """A recitation with one surah-2 track (5 ayahs in the Quran data, the first 3 timed)."""

    AYAH_TEXTS = [
        "الٓمٓ",
        "ذَٰلِكَ ٱلۡكِتَٰبُ",
        "ٱلَّذِينَ يُؤۡمِنُونَ",
        "وَٱلَّذِينَ يُؤۡمِنُونَ",
        "أُوْلَٰٓئِكَ عَلَىٰ هُدٗى",
    ]

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(email="staff@example.com", name="Staff User", is_staff=True)
        self.publisher = baker.make(Publisher, name="Timing Publisher")
        qiraah = baker.make(Qiraah, name="Q")
        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r"),
            qiraah=qiraah,
            riwayah=baker.make(Riwayah, name="W", qiraah=qiraah),
            name="Recitation",
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.surah = baker.make(Surah, id=2, ayahs_count=len(self.AYAH_TEXTS), start_offset=7)
        for number, text in enumerate(self.AYAH_TEXTS, start=1):
            baker.make(
                Ayah, id=7 + number, surah=self.surah, number_in_surah=number, text=text, juz=1, hizb_quarter=1, page=2
            )
        self.track = baker.make(
            RecitationSurahTrack, asset=self.asset, quality=self.quality, surah_number=2, duration_ms=60_000
        )
        self.timings = {
            n: RecitationAyahTiming.objects.create(
                track=self.track, ayah_key=f"2:{n}", start_ms=(n - 1) * 10_000, end_ms=n * 10_000 - 500
            )
            for n in (1, 2, 3)
        }


class RecitationAyahTimingReviewFieldsTest(TrackTimingsBaseTest):
    def test_recitation_ayah_timing_where_created_should_default_to_unreviewed(self):
        # Arrange
        timing = self.timings[1]

        # Act
        timing.refresh_from_db()

        # Assert
        self.assertEqual("unreviewed", timing.review_status)
        self.assertIsNone(timing.reviewed_by)
        self.assertIsNone(timing.reviewed_at)


class RecitationWordAndSentenceTimingModelTest(TrackTimingsBaseTest):
    def test_recitation_ayah_timing_where_created_should_have_no_confidence(self):
        # Arrange
        timing = self.timings[1]

        # Act
        timing.refresh_from_db()

        # Assert
        self.assertIsNone(timing.confidence)

    def test_recitation_word_timing_where_created_should_store_order_position_and_repetition(self):
        # Arrange (setUp)
        # Act
        word = RecitationWordTiming.objects.create(
            track=self.track,
            ayah_key="2:1",
            order=2,
            position=1,
            text="الٓمٓ",
            start_ms=1_200,
            end_ms=1_900,
            confidence=0.9,
            repetition_type="waqf_ibtida",
        )

        # Assert
        word.refresh_from_db()
        self.assertEqual(
            ("2:1", 2, 1, 1_200, 1_900, 0.9, "waqf_ibtida"),
            (
                word.ayah_key,
                word.order,
                word.position,
                word.start_ms,
                word.end_ms,
                word.confidence,
                word.repetition_type,
            ),
        )
        self.assertEqual([word], list(self.track.word_timings.all()))

    def test_recitation_word_timing_where_order_repeats_in_ayah_should_fail(self):
        # Arrange
        RecitationWordTiming.objects.create(track=self.track, ayah_key="2:1", order=1, start_ms=0, end_ms=10)

        # Act / Assert
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecitationWordTiming.objects.create(track=self.track, ayah_key="2:1", order=1, start_ms=20, end_ms=30)

    def test_recitation_sentence_timing_where_created_should_default_to_not_repeated(self):
        # Arrange (setUp)
        # Act
        sentence = RecitationSentenceTiming.objects.create(
            track=self.track, index=1, start_ayah=1, end_ayah=2, text="…", start_ms=0, end_ms=19_500
        )

        # Assert
        sentence.refresh_from_db()
        self.assertEqual(("", None), (sentence.repetition_type, sentence.confidence))
        self.assertEqual([sentence], list(self.track.sentence_timings.all()))

    def test_recitation_sentence_timing_where_index_repeats_should_fail(self):
        # Arrange
        RecitationSentenceTiming.objects.create(
            track=self.track, index=1, start_ayah=1, end_ayah=1, start_ms=0, end_ms=10
        )

        # Act / Assert
        with self.assertRaises(IntegrityError), transaction.atomic():
            RecitationSentenceTiming.objects.create(
                track=self.track, index=1, start_ayah=2, end_ayah=2, start_ms=20, end_ms=30
            )


def timings_url(track_id: int) -> str:
    return f"/portal/recitation-tracks/{track_id}/timings/"


class GetTrackTimingsTest(TrackTimingsBaseTest):
    def test_get_track_timings_where_surah_has_untimed_ayahs_should_list_every_ayah_with_text(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(self.track.id, body["track_id"])
        self.assertEqual(self.asset.id, body["asset_id"])
        self.assertEqual(self.quality.id, body["quality_id"])
        self.assertEqual(2, body["surah_number"])
        self.assertEqual(60_000, body["duration_ms"])
        self.assertEqual(286, len(body["ayahs"]))  # every ayah of Al-Baqarah, timed or not
        self.assertEqual("", body["ayahs"][5]["text"])  # no Quran text row seeded for 2:6
        first, fourth = body["ayahs"][0], body["ayahs"][3]
        self.assertEqual(
            {"ayah_key": "2:1", "number": 1, "text": self.AYAH_TEXTS[0], "start_ms": 0, "end_ms": 9_500},
            {k: first[k] for k in ("ayah_key", "number", "text", "start_ms", "end_ms")},
        )
        self.assertEqual("unreviewed", first["review_status"])
        self.assertEqual("2:4", fourth["ayah_key"])
        self.assertEqual(self.AYAH_TEXTS[3], fourth["text"])
        self.assertIsNone(fourth["start_ms"])
        self.assertIsNone(fourth["review_status"])
        self.assertEqual(40, len(body["revision"]))

    def test_get_track_timings_where_track_of_other_publisher_should_404(self):
        # Arrange
        outsider = User.objects.create_user(email="outsider@example.com", name="Outsider")
        other_publisher = baker.make(Publisher, name="Other")
        baker.make(
            PublisherMember,
            publisher=other_publisher,
            user=outsider,
            group=baker.make("auth.Group", name="Other readers"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(outsider)
        self.give_permission(outsider, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])

    def test_get_track_timings_where_reviewed_should_return_reviewer_name(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        reviewed_at = timezone.now()
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(
            review_status="approved", reviewed_by=self.staff_user, reviewed_at=reviewed_at
        )

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        second = response.json()["ayahs"][1]
        self.assertEqual("approved", second["review_status"])
        self.assertEqual("Staff User", second["reviewed_by"])
        self.assertIsNotNone(second["reviewed_at"])

    def test_get_track_timings_where_review_changes_should_keep_revision(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        before = self.client.get(timings_url(self.track.id)).json()["revision"]
        RecitationAyahTiming.objects.filter(pk=self.timings[1].pk).update(review_status="approved")

        # Act
        after = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Assert
        self.assertEqual(before, after)

    def test_get_track_timings_where_called_should_use_constant_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self.client.get(timings_url(self.track.id))  # warm auth/permission caches

        # Act / Assert
        with CaptureQueriesContext(connection) as small:
            self.client.get(timings_url(self.track.id))
        for n in (4, 5):
            RecitationAyahTiming.objects.create(
                track=self.track, ayah_key=f"2:{n}", start_ms=n * 10_000, end_ms=n * 10_000 + 5_000
            )
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(timings_url(self.track.id))
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))
        self.assertLessEqual(len(large.captured_queries), 10)  # + the word and sentence reads

    def _add_finer_levels(self):
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(confidence=0.82)
        RecitationWordTiming.objects.create(
            track=self.track, ayah_key="2:2", order=2, position=2, text="ٱلۡكِتَٰبُ", start_ms=11_000, end_ms=12_000
        )
        RecitationWordTiming.objects.create(
            track=self.track,
            ayah_key="2:2",
            order=3,
            position=1,
            text="ذَٰلِكَ",
            start_ms=12_100,
            end_ms=12_600,
            confidence=0.7,
            repetition_type="waqf_ibtida",
        )
        RecitationWordTiming.objects.create(
            track=self.track, ayah_key="2:2", order=1, position=1, text="ذَٰلِكَ", start_ms=10_000, end_ms=10_900
        )
        RecitationWordTiming.objects.create(
            track=self.track, ayah_key="2:1", order=1, position=1, text="الٓمٓ", start_ms=0, end_ms=9_500
        )
        RecitationSentenceTiming.objects.create(
            track=self.track, index=2, start_ayah=2, end_ayah=2, text="ب", start_ms=10_000, end_ms=19_500
        )
        RecitationSentenceTiming.objects.create(
            track=self.track,
            index=1,
            start_ayah=1,
            end_ayah=1,
            text="أ",
            start_ms=0,
            end_ms=9_500,
            confidence=0.98,
            repetition_type="verse_retake",
        )

    def test_get_track_timings_where_finer_levels_should_list_words_and_sentences_in_order(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self._add_finer_levels()

        # Act
        response = self.client.get(timings_url(self.track.id))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(["ayah", "sentence", "word"], body["levels"])
        self.assertEqual(0.82, body["ayahs"][1]["confidence"])
        self.assertIsNone(body["ayahs"][0]["confidence"])
        self.assertEqual(
            [("2:1", 1), ("2:2", 1), ("2:2", 2), ("2:2", 3)], [(w["ayah_key"], w["order"]) for w in body["words"]]
        )
        self.assertEqual(
            {
                "ayah_key": "2:2",
                "order": 3,
                "position": 1,
                "text": "ذَٰلِكَ",
                "start_ms": 12_100,
                "end_ms": 12_600,
                "confidence": 0.7,
                "repetition_type": "waqf_ibtida",
            },
            body["words"][3],
        )
        self.assertEqual([1, 2], [x["index"] for x in body["sentences"]])
        self.assertEqual(
            {
                "index": 1,
                "start_ayah": 1,
                "end_ayah": 1,
                "text": "أ",
                "start_ms": 0,
                "end_ms": 9_500,
                "confidence": 0.98,
                "repetition_type": "verse_retake",
            },
            body["sentences"][0],
        )

    def test_get_track_timings_where_only_ayah_timings_should_report_ayah_level_and_empty_lists(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        body = self.client.get(timings_url(self.track.id)).json()

        # Assert
        self.assertEqual((["ayah"], [], []), (body["levels"], body["words"], body["sentences"]))

    def test_get_track_timings_where_a_word_or_sentence_moves_should_change_revision(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self._add_finer_levels()
        before = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Act
        RecitationWordTiming.objects.filter(track=self.track, ayah_key="2:1").update(end_ms=9_400)
        after_word = self.client.get(timings_url(self.track.id)).json()["revision"]
        RecitationSentenceTiming.objects.filter(track=self.track, index=2).update(start_ms=10_100)
        after_sentence = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Assert
        self.assertEqual(3, len({before, after_word, after_sentence}))

    def test_get_track_timings_where_a_sentence_text_changes_should_change_revision(self):
        # Arrange (two editors changing a sentence's text must not overwrite each other)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self._add_finer_levels()
        before = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Act
        RecitationSentenceTiming.objects.filter(track=self.track, index=1).update(text="أ ب")
        after = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Assert
        self.assertNotEqual(before, after)

    def test_get_track_timings_where_finer_levels_grow_should_use_constant_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self._add_finer_levels()
        self.client.get(timings_url(self.track.id))  # warm auth/permission caches

        # Act / Assert
        with CaptureQueriesContext(connection) as small:
            self.client.get(timings_url(self.track.id))
        for order in range(4, 40):
            RecitationWordTiming.objects.create(
                track=self.track, ayah_key="2:2", order=order, start_ms=13_000 + order, end_ms=13_001 + order
            )
        RecitationSentenceTiming.objects.create(
            track=self.track, index=3, start_ayah=3, end_ayah=3, start_ms=20_000, end_ms=29_500
        )
        with CaptureQueriesContext(connection) as large:
            response = self.client.get(timings_url(self.track.id))
        self.assertEqual(200, response.status_code)
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))
        self.assertLessEqual(len(large.captured_queries), 10)


class PutTrackTimingsTest(TrackTimingsBaseTest):
    def setUp(self):
        super().setUp()
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self.revision = timings_revision(RecitationAyahTiming.objects.filter(track=self.track))

    def _put(self, ayahs, revision=None):
        return self.client.put(
            timings_url(self.track.id),
            data={"revision": revision or self.revision, "ayahs": ayahs},
            content_type="application/json",
        )

    def _rows(self, **changes):
        rows = {n: {"ayah_key": f"2:{n}", "start_ms": (n - 1) * 10_000, "end_ms": n * 10_000 - 500} for n in (1, 2, 3)}
        for key, (start, end) in changes.items():
            number = int(key.split("_")[1])
            rows[number] = {"ayah_key": f"2:{number}", "start_ms": start, "end_ms": end}
        return list(rows.values())

    def _assert_validation(self, response, ayah_key, code):
        self.assertEqual(400, response.status_code, response.content)
        body = response.json()
        self.assertEqual("validation_error", body["error_name"])
        self.assertIn({"ayah_key": ayah_key, "code": code}, body["extra"])

    def test_put_track_timings_where_valid_should_update_changed_rows_and_return_new_revision(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        rows = self._rows(a_2=(10_100, 19_400))

        # Act
        response = self._put(rows)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(["2:2"], body["changed"])
        self.assertNotEqual(self.revision, body["revision"])
        self.timings[2].refresh_from_db()
        self.assertEqual(
            (10_100, 19_400, 9_300), (self.timings[2].start_ms, self.timings[2].end_ms, self.timings[2].duration_ms)
        )
        self.assertEqual(10_100, body["ayahs"][1]["start_ms"])

    def test_put_track_timings_where_tool_timings_change_should_mark_the_source_tool_manual(self):
        # Arrange (as Munajjam's editor does: tool timings adjusted by hand become "tool+manual")
        self.authenticate_user(self.staff_user)
        RecitationTimingSource.objects.create(track=self.track, format_version=2, made_by="munajjam", method="tool")

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("tool+manual", RecitationTimingSource.objects.get(track=self.track).method)

    def test_put_track_timings_where_nothing_changes_should_keep_the_source_method(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        RecitationTimingSource.objects.create(track=self.track, format_version=2, made_by="munajjam", method="tool")

        # Act
        response = self._put(self._rows())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("tool", RecitationTimingSource.objects.get(track=self.track).method)

    def test_put_track_timings_where_revision_is_stale_should_409(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        RecitationAyahTiming.objects.filter(pk=self.timings[1].pk).update(end_ms=9_000)

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        body = response.json()
        self.assertEqual("timings_conflict", body["error_name"])
        current = self.client.get(timings_url(self.track.id)).json()["revision"]
        self.assertEqual({"revision": current}, body["extra"])
        self.timings[2].refresh_from_db()
        self.assertEqual(10_000, self.timings[2].start_ms)

    def test_put_track_timings_where_overlap_should_400_with_ayah_code(self):
        # Arrange: ayah 3 starts before ayah 2 ends
        self.authenticate_user(self.staff_user)
        rows = self._rows(a_3=(19_000, 29_500))

        # Act
        response = self._put(rows)

        # Assert
        self._assert_validation(response, "2:3", "overlap")

    def test_put_track_timings_where_overlap_and_another_row_error_should_report_both(self):
        # Arrange: ayah 2 moves into ayah 1, and ayah 3 is sent zero-length
        self.authenticate_user(self.staff_user)
        rows = self._rows(a_2=(9_000, 19_500), a_3=(25_000, 25_000))

        # Act
        response = self._put(rows)

        # Assert
        self._assert_validation(response, "2:2", "overlap")
        self._assert_validation(response, "2:3", "start_not_before_end")

    def test_put_track_timings_where_changed_ayah_lies_inside_an_earlier_non_adjacent_ayah_should_400(self):
        # Arrange: stored 2:1 runs over 2:2 (an old overlap, left alone); 2:3 moves inside 2:1
        self.authenticate_user(self.staff_user)
        RecitationAyahTiming.objects.filter(pk=self.timings[1].pk).update(end_ms=15_000)
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(start_ms=5_000, end_ms=6_000)
        revision = timings_revision(RecitationAyahTiming.objects.filter(track=self.track))

        # Act
        response = self._put([{"ayah_key": "2:3", "start_ms": 7_000, "end_ms": 8_000}], revision=revision)

        # Assert
        self._assert_validation(response, "2:3", "overlap")
        self.assertNotIn({"ayah_key": "2:2", "code": "overlap"}, response.json()["extra"])

    def test_put_track_timings_where_ayah_not_in_surah_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "2:287", "start_ms": 30_000, "end_ms": 31_000}])

        # Assert
        self._assert_validation(response, "2:287", "ayah_not_in_surah")

    def test_put_track_timings_where_other_surah_key_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "3:1", "start_ms": 30_000, "end_ms": 31_000}])

        # Assert
        self._assert_validation(response, "3:1", "ayah_not_in_surah")

    def test_put_track_timings_where_duplicate_ayah_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(self._rows() + [{"ayah_key": "2:1", "start_ms": 0, "end_ms": 9_500}])

        # Assert
        self._assert_validation(response, "2:1", "duplicate_ayah")

    def test_put_track_timings_where_start_not_before_end_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(self._rows(a_2=(15_000, 15_000)))

        # Assert
        self._assert_validation(response, "2:2", "start_not_before_end")

    def test_put_track_timings_where_end_after_track_should_400(self):
        # Arrange (duration 60 000 ms + 500 ms tolerance)
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "2:4", "start_ms": 50_000, "end_ms": 60_501}])

        # Assert
        self._assert_validation(response, "2:4", "end_after_track")

    def test_put_track_timings_where_ms_past_the_column_range_should_400(self):
        # Arrange (2**31 does not fit the integer column: refuse it before the database)
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "2:4", "start_ms": 30_000, "end_ms": 2**31}])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])
        self.assertNotIn("end_after_track", response.content.decode())

    def test_put_track_timings_where_track_duration_unknown_should_400(self):
        # Arrange (no length: nothing to check the ends against, and the slicer refuses the track)
        self.authenticate_user(self.staff_user)
        RecitationSurahTrack.objects.filter(pk=self.track.pk).update(duration_ms=0)

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("track_duration_unknown", response.json()["error_name"])
        self.timings[2].refresh_from_db()
        self.assertEqual(10_000, self.timings[2].start_ms)

    def test_put_track_timings_where_end_within_tolerance_should_clamp_to_track_end(self):
        # Arrange (the slicer refuses an end past the track, so a tolerated end is stored as the track end)
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "2:4", "start_ms": 50_000, "end_ms": 60_500}])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        created = RecitationAyahTiming.objects.get(track=self.track, ayah_key="2:4")
        self.assertEqual((60_000, 10_000), (created.end_ms, created.duration_ms))
        self.assertIsNone(
            timing_eligibility_reason(
                created.ayah_key, created.start_ms, created.end_ms, self.track.surah_number, self.track.duration_ms
            )
        )

    def test_put_track_timings_where_start_inside_tolerance_should_400(self):
        # Arrange (clamping the end to 60 000 leaves nothing after the start)
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "2:4", "start_ms": 60_100, "end_ms": 60_400}])

        # Assert
        self._assert_validation(response, "2:4", "start_not_before_end")

    def test_put_track_timings_where_ayah_key_not_canonical_should_400(self):
        for key in ("2:01", "2:\u0663", "2:\u00b2", "2:+1", " 2:1", "2:-1", "02:1", "2:1 ", "2:0"):
            with self.subTest(key=key):
                # Arrange
                self.authenticate_user(self.staff_user)

                # Act
                response = self._put([{"ayah_key": key, "start_ms": 30_000, "end_ms": 39_500}])

                # Assert
                self._assert_validation(response, key, "ayah_not_in_surah")
                self.assertFalse(RecitationAyahTiming.objects.filter(track=self.track, ayah_key=key).exists())

    def test_put_track_timings_where_approved_ayah_changes_should_reset_review(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(
            review_status="approved", reviewed_by=self.staff_user, reviewed_at=timezone.now()
        )

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.timings[2].refresh_from_db()
        self.assertEqual("unreviewed", self.timings[2].review_status)
        self.assertIsNone(self.timings[2].reviewed_by)
        self.assertIsNone(self.timings[2].reviewed_at)

    def test_put_track_timings_where_flagged_ayah_changes_should_stay_flagged(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(
            review_status="flagged", reviewed_by=self.staff_user, reviewed_at=timezone.now()
        )

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.timings[2].refresh_from_db()
        self.assertEqual("flagged", self.timings[2].review_status)

    def test_put_track_timings_where_unchanged_rows_sent_should_not_touch_them(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        before = {t.pk: t.updated_at for t in RecitationAyahTiming.objects.filter(track=self.track)}

        # Act
        response = self._put(self._rows())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json()["changed"])
        self.assertEqual(self.revision, response.json()["revision"])
        after = {t.pk: t.updated_at for t in RecitationAyahTiming.objects.filter(track=self.track)}
        self.assertEqual(before, after)

    def test_put_track_timings_where_saved_should_sync_json_invalidate_cache_and_slice_changed(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        rows = self._rows(a_2=(10_100, 19_400))

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__) as sync,
            patch.object(recitation_timings, invalidate_recitation_quality_cache.__name__) as invalidate,
            patch.object(slice_recitation_track_task, slice_recitation_track_task.delay.__name__) as slice_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._put(rows)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sync.assert_called_once_with(asset_id=self.asset.id, quality_id=self.quality.id)
        invalidate.assert_called_once()
        self.assertEqual(self.asset.id, invalidate.call_args.args[0])
        slice_delay.assert_called_once_with(self.track.id, ayah_keys=["2:2"])

    def test_put_track_timings_where_nothing_changed_should_not_sync_or_slice(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__) as sync,
            patch.object(slice_recitation_track_task, slice_recitation_track_task.delay.__name__) as slice_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._put(self._rows())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sync.assert_not_called()
        slice_delay.assert_not_called()

    def test_put_track_timings_where_saved_should_record_history_user(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        latest = RecitationAyahTiming.history.filter(id=self.timings[2].pk).order_by("-history_date").first()
        self.assertEqual(self.staff_user.id, latest.history_user_id)
        self.assertEqual(10_100, latest.start_ms)

    def test_put_track_timings_where_new_ayah_key_sent_should_create_row(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put([{"ayah_key": "2:4", "start_ms": 30_000, "end_ms": 39_500}])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["2:4"], response.json()["changed"])
        created = RecitationAyahTiming.objects.get(track=self.track, ayah_key="2:4")
        self.assertEqual(
            (30_000, 39_500, 9_500, "unreviewed"),
            (created.start_ms, created.end_ms, created.duration_ms, created.review_status),
        )

    def test_put_track_timings_where_saved_should_queue_the_json_rebuild_on_its_own(self):
        # Arrange (the rebuild is a retrying task that takes the quality lock itself: see
        # test_recitation_json_sync_task)
        self.authenticate_user(self.staff_user)

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__) as sync,
            patch.object(recitation_timings, invalidate_recitation_quality_cache.__name__),
            patch.object(slice_recitation_track_task, slice_recitation_track_task.delay.__name__),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sync.assert_called_once_with(asset_id=self.asset.id, quality_id=self.quality.id)

    def test_put_track_timings_where_json_sync_fails_should_still_clear_cache_and_slice(self):
        # Arrange (the timings are committed before the after-commit work runs)
        self.authenticate_user(self.staff_user)

        # Act
        with (
            patch.object(
                sync_recitations_json_task,
                sync_recitations_json_task.delay.__name__,
                side_effect=RuntimeError("broker down"),
            ),
            patch.object(recitation_timings, invalidate_recitation_quality_cache.__name__) as invalidate,
            patch.object(slice_recitation_track_task, slice_recitation_track_task.delay.__name__) as slice_delay,
            self.assertLogs("django.test", level="ERROR"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        invalidate.assert_called_once()
        slice_delay.assert_called_once_with(self.track.id, ayah_keys=["2:2"])

    def test_put_track_timings_where_reader_without_upload_permission_should_403(self):
        # Arrange
        reader = User.objects.create_user(email="reader@example.com", name="Reader", is_staff=True)
        self.authenticate_user(reader)
        self.give_permission(reader, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self._put(self._rows(a_2=(10_100, 19_400)))

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])

    def test_put_track_timings_where_called_should_use_constant_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self._put(self._rows(a_2=(10_100, 19_400)))  # warm caches
        revision = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Act
        with CaptureQueriesContext(connection) as two_rows:
            self._put(self._rows(a_1=(100, 9_400), a_2=(10_200, 19_300)), revision=revision)
        revision = self.client.get(timings_url(self.track.id)).json()["revision"]
        with CaptureQueriesContext(connection) as three_rows:
            response = self._put(
                self._rows(a_1=(200, 9_300), a_2=(10_300, 19_200), a_3=(20_100, 29_400)), revision=revision
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            len(two_rows.captured_queries),
            len(three_rows.captured_queries),
            "\n".join(q["sql"][:160] for q in three_rows.captured_queries),
        )


class PutFinerTimingsTest(TrackTimingsBaseTest):
    """Saving word and sentence (breath group) timings from the editor."""

    def setUp(self):
        super().setUp()
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        for order, (start, end) in enumerate([(10_000, 10_900), (11_000, 12_000), (12_100, 12_600)], start=1):
            RecitationWordTiming.objects.create(
                track=self.track, ayah_key="2:2", order=order, position=order, start_ms=start, end_ms=end
            )
        for index, (ayah, start, end) in enumerate([(1, 0, 9_500), (2, 10_000, 19_500), (3, 20_000, 29_500)], start=1):
            RecitationSentenceTiming.objects.create(
                track=self.track,
                index=index,
                start_ayah=ayah,
                end_ayah=ayah,
                text=f"s{index}",
                start_ms=start,
                end_ms=end,
                confidence=0.9,
                repetition_type="waqf_ibtida" if index == 2 else "",
            )

    def _revision(self):
        return self.client.get(timings_url(self.track.id)).json()["revision"]

    def _put(self, *, words=None, sentences=None, revision=None):
        body = {"revision": revision or self._revision(), "ayahs": []}
        if words is not None:
            body["words"] = words
        if sentences is not None:
            body["sentences"] = sentences
        return self.client.put(timings_url(self.track.id), data=body, content_type="application/json")

    def _sentences(self, **changes):
        rows = {
            1: {"start_ayah": 1, "end_ayah": 1, "start_ms": 0, "end_ms": 9_500, "text": "s1"},
            2: {"start_ayah": 2, "end_ayah": 2, "start_ms": 10_000, "end_ms": 19_500, "text": "s2"},
            3: {"start_ayah": 3, "end_ayah": 3, "start_ms": 20_000, "end_ms": 29_500, "text": "s3"},
        }
        for key, value in changes.items():
            rows[int(key.split("_")[1])] = value
        return [row for row in rows.values() if row is not None]

    def _word(self, order, start, end, ayah_key="2:2"):
        return {"ayah_key": ayah_key, "order": order, "start_ms": start, "end_ms": end}

    def _assert_finer_validation(self, response, item):
        self.assertEqual(400, response.status_code, response.content)
        body = response.json()
        self.assertEqual("validation_error", body["error_name"])
        self.assertIn(item, [{k: v for k, v in e.items() if v is not None} for e in body["extra"]])

    def test_put_track_timings_where_word_moves_should_save_it_and_skip_slicing_and_publishing(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__) as sync,
            patch.object(slice_recitation_track_task, slice_recitation_track_task.delay.__name__) as slice_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._put(words=[self._word(2, 11_050, 12_000)])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["2:2"], response.json()["changed"])
        word = RecitationWordTiming.objects.get(track=self.track, ayah_key="2:2", order=2)
        self.assertEqual((11_050, 12_000), (word.start_ms, word.end_ms))
        self.assertEqual(11_050, response.json()["words"][1]["start_ms"])
        sync.assert_not_called()
        slice_delay.assert_not_called()

    def test_put_track_timings_where_10000_words_should_pass_the_size_limit(self):
        # Arrange ("close tiny gaps" on Al-Baqarah can change most of its ~6.1k words at once)
        self.authenticate_user(self.staff_user)
        words = [self._word(order, order * 10, order * 10 + 5) for order in range(10, 10_010)]

        # Act
        response = self._put(words=words)

        # Assert (past the schema: refused only because these words don't exist)
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("word_not_found", response.json()["extra"][0]["code"])

    def test_put_track_timings_where_10001_words_or_sentences_should_be_refused_by_the_schema(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        words = [self._word(order, 0, 5) for order in range(1, 10_002)]
        sentences = [
            {"start_ayah": 1, "end_ayah": 1, "start_ms": i, "end_ms": i + 1, "text": ""} for i in range(10_001)
        ]

        for field, body in (("words", {"words": words}), ("sentences", {"sentences": sentences})):
            with self.subTest(field=field):
                # Act
                response = self._put(**body)

                # Assert
                self.assertEqual(400, response.status_code, response.content)
                self.assertEqual("validation_error", response.json()["error_name"])
                self.assertIn(field, str(response.json()["extra"][0]["loc"]))

    def test_put_track_timings_where_word_unknown_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(words=[self._word(9, 13_000, 13_500)])

        # Assert
        self._assert_finer_validation(
            response, {"ayah_key": "2:2", "code": "word_not_found", "level": "word", "order": 9}
        )

    def test_put_track_timings_where_a_word_is_sent_twice_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(words=[self._word(2, 11_050, 12_000), self._word(2, 11_100, 12_000)])

        # Assert
        self._assert_finer_validation(
            response, {"ayah_key": "2:2", "code": "duplicate_word", "level": "word", "order": 2}
        )

    def test_put_track_timings_where_word_start_not_before_end_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(words=[self._word(2, 11_500, 11_500)])

        # Assert
        self._assert_finer_validation(
            response, {"ayah_key": "2:2", "code": "word_start_not_before_end", "level": "word", "order": 2}
        )

    def test_put_track_timings_where_word_ends_after_track_should_400(self):
        # Arrange (the word's ayah is checked too, so stretch the ayah's last word only)
        self.authenticate_user(self.staff_user)
        RecitationAyahTiming.objects.filter(pk=self.timings[2].pk).update(end_ms=60_000)

        # Act
        response = self._put(words=[self._word(3, 12_100, 61_000)])

        # Assert
        self._assert_finer_validation(
            response, {"ayah_key": "2:2", "code": "word_end_after_track", "level": "word", "order": 3}
        )

    def test_put_track_timings_where_word_overlaps_its_neighbour_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(words=[self._word(2, 10_800, 12_000)])

        # Assert
        self._assert_finer_validation(
            response, {"ayah_key": "2:2", "code": "word_overlap", "level": "word", "order": 2}
        )

    def test_put_track_timings_where_word_leaves_its_ayah_should_400(self):
        # Arrange (ayah 2:2 runs 10 000–19 500; 500 ms of slack either side)
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(words=[self._word(1, 9_000, 10_900)])

        # Assert
        self._assert_finer_validation(
            response, {"ayah_key": "2:2", "code": "word_outside_ayah", "level": "word", "order": 1}
        )

    def test_put_track_timings_where_sentence_split_should_renumber_and_keep_unchanged_metadata(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        split = [
            {"start_ayah": 2, "end_ayah": 2, "start_ms": 10_000, "end_ms": 14_000, "text": "s2a"},
            {"start_ayah": 2, "end_ayah": 2, "start_ms": 14_000, "end_ms": 19_500, "text": "s2b"},
        ]

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__),
            patch.object(slice_recitation_track_task, slice_recitation_track_task.delay.__name__) as slice_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._put(sentences=self._sentences(s_2=None, s_3=None) + split + self._sentences()[2:])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["2:2"], response.json()["changed"])
        rows = list(RecitationSentenceTiming.objects.filter(track=self.track).order_by("index"))
        self.assertEqual(
            [
                (1, 0, 9_500, 0.9, ""),
                (2, 10_000, 14_000, None, ""),
                (3, 14_000, 19_500, None, ""),
                (4, 20_000, 29_500, 0.9, ""),
            ],
            [(r.index, r.start_ms, r.end_ms, r.confidence, r.repetition_type) for r in rows],
        )
        slice_delay.assert_not_called()

    def test_put_track_timings_where_sentences_unchanged_should_change_nothing(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(sentences=self._sentences())

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json()["changed"])
        self.assertEqual("waqf_ibtida", RecitationSentenceTiming.objects.get(track=self.track, index=2).repetition_type)

    def test_put_track_timings_where_sentences_empty_should_remove_them(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._put(sentences=[])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["2:1", "2:2", "2:3"], response.json()["changed"])
        self.assertFalse(RecitationSentenceTiming.objects.filter(track=self.track).exists())
        self.assertNotIn("sentence", response.json()["levels"])

    def test_put_track_timings_where_sentences_invalid_should_report_each_with_its_index(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        sentences = self._sentences(
            s_2={"start_ayah": 2, "end_ayah": 2, "start_ms": 9_000, "end_ms": 19_500, "text": "s2"},
            s_3={"start_ayah": 3, "end_ayah": 3, "start_ms": 29_500, "end_ms": 29_500, "text": "s3"},
        ) + [
            {"start_ayah": 5, "end_ayah": 4, "start_ms": 40_000, "end_ms": 45_000, "text": "x"},
            {"start_ayah": 6, "end_ayah": 6, "start_ms": 50_000, "end_ms": 61_000, "text": "y"},
        ]

        # Act
        response = self._put(sentences=sentences)

        # Assert
        for item in (
            {"ayah_key": "2:2", "code": "sentence_overlap", "level": "sentence", "index": 2},
            {"ayah_key": "2:3", "code": "sentence_start_not_before_end", "level": "sentence", "index": 3},
            {"ayah_key": "2:5", "code": "sentence_ayahs_invalid", "level": "sentence", "index": 4},
            {"ayah_key": "2:6", "code": "sentence_end_after_track", "level": "sentence", "index": 5},
        ):
            with self.subTest(code=item["code"]):
                self._assert_finer_validation(response, item)

    def test_put_track_timings_where_stored_sentences_are_bad_but_unchanged_should_still_save(self):
        # Arrange (an uploaded file left a sentence ending before it starts and one past the track)
        self.authenticate_user(self.staff_user)
        RecitationSentenceTiming.objects.create(
            track=self.track, index=4, start_ayah=4, end_ayah=4, text="bad", start_ms=40_000, end_ms=39_000
        )
        RecitationSentenceTiming.objects.create(
            track=self.track, index=5, start_ayah=5, end_ayah=5, text="late", start_ms=50_000, end_ms=61_000
        )
        stored_bad = [
            {"start_ayah": 4, "end_ayah": 4, "start_ms": 40_000, "end_ms": 39_000, "text": "bad"},
            {"start_ayah": 5, "end_ayah": 5, "start_ms": 50_000, "end_ms": 61_000, "text": "late"},
        ]
        moved = {"start_ayah": 3, "end_ayah": 3, "start_ms": 20_100, "end_ms": 29_500, "text": "s3"}

        # Act
        response = self._put(sentences=self._sentences(s_3=moved) + stored_bad)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(20_100, RecitationSentenceTiming.objects.get(track=self.track, index=3).start_ms)

    def test_put_track_timings_where_stored_sentence_runs_past_the_track_should_come_back_untouched(self):
        # Arrange (60 000 ms track: sent back as stored, these must be neither refused nor shortened)
        self.authenticate_user(self.staff_user)
        for index, (start, end) in ((4, (59_000, 60_200)), (5, (60_000, 60_200))):
            RecitationSentenceTiming.objects.create(
                track=self.track, index=index, start_ayah=index, end_ayah=index, text="t", start_ms=start, end_ms=end
            )
        stored = [
            {"start_ayah": 4, "end_ayah": 4, "start_ms": 59_000, "end_ms": 60_200, "text": "t"},
            {"start_ayah": 5, "end_ayah": 5, "start_ms": 60_000, "end_ms": 60_200, "text": "t"},
        ]
        moved = {"start_ayah": 3, "end_ayah": 3, "start_ms": 20_100, "end_ms": 29_500, "text": "s3"}

        # Act
        response = self._put(sentences=self._sentences(s_3=moved) + stored)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        ends = list(
            RecitationSentenceTiming.objects.filter(track=self.track, start_ayah__in=[4, 5])
            .order_by("start_ayah")
            .values_list("end_ms", flat=True)
        )
        self.assertEqual([60_200, 60_200], ends)

    def test_put_track_timings_where_two_stored_sentences_share_offsets_should_keep_each_ones_metadata(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        RecitationSentenceTiming.objects.create(
            track=self.track,
            index=4,
            start_ayah=4,
            end_ayah=4,
            text="a",
            start_ms=40_000,
            end_ms=45_000,
            confidence=0.5,
            repetition_type="waqf_ibtida",
        )
        RecitationSentenceTiming.objects.create(
            track=self.track,
            index=5,
            start_ayah=5,
            end_ayah=5,
            text="b",
            start_ms=40_000,
            end_ms=45_000,
            confidence=0.7,
            repetition_type="",
        )
        stored = [
            {"start_ayah": 4, "end_ayah": 4, "start_ms": 40_000, "end_ms": 45_000, "text": "a"},
            {"start_ayah": 5, "end_ayah": 5, "start_ms": 40_000, "end_ms": 45_000, "text": "b"},
        ]
        moved = {"start_ayah": 3, "end_ayah": 3, "start_ms": 20_100, "end_ms": 29_500, "text": "s3"}

        # Act
        response = self._put(sentences=self._sentences(s_3=moved) + stored)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        metadata = {
            row[0]: row[1:]
            for row in RecitationSentenceTiming.objects.filter(track=self.track, start_ayah__in=[4, 5]).values_list(
                "start_ayah", "confidence", "repetition_type"
            )
        }
        self.assertEqual({4: (0.5, "waqf_ibtida"), 5: (0.7, "")}, metadata)

    def test_put_track_timings_where_a_stored_sentence_is_sent_twice_should_400(self):
        # Arrange (only one copy matches the stored row; the other is an added overlapping duplicate)
        self.authenticate_user(self.staff_user)
        sentences = self._sentences() + [self._sentences()[1]]

        # Act
        response = self._put(sentences=sentences)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual(["sentence_overlap"], [e["code"] for e in response.json()["extra"]])

    def test_put_track_timings_where_word_changed_by_someone_else_should_409(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        stale = self._revision()
        RecitationWordTiming.objects.filter(track=self.track, order=1).update(end_ms=10_800)

        # Act
        response = self._put(words=[self._word(2, 11_050, 12_000)], revision=stale)

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("timings_conflict", response.json()["error_name"])

    def test_put_track_timings_where_more_words_change_should_use_constant_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self._put(words=[self._word(1, 10_000, 10_850)])  # warm caches

        # Act
        revision = self._revision()
        with CaptureQueriesContext(connection) as one:
            self._put(words=[self._word(1, 10_000, 10_800)], revision=revision)
        revision = self._revision()
        with CaptureQueriesContext(connection) as three:
            response = self._put(
                words=[self._word(1, 10_000, 10_700), self._word(2, 11_000, 11_900), self._word(3, 12_100, 12_500)],
                revision=revision,
            )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(one.captured_queries), len(three.captured_queries))


def review_url(track_id: int) -> str:
    return f"/portal/recitation-tracks/{track_id}/timings/review/"


class ReviewTrackTimingsTest(TrackTimingsBaseTest):
    def setUp(self):
        super().setUp()
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

    def _post(self, ayah_keys, status, revision=None):
        data = {"ayah_keys": ayah_keys, "status": status}
        if revision is not None:
            data["revision"] = revision
        return self.client.post(review_url(self.track.id), data=data, content_type="application/json")

    def test_review_track_timings_where_revision_is_stale_should_409(self):
        # Arrange (the reviewer read the timings, then someone saved new ones)
        self.authenticate_user(self.staff_user)
        read = self.client.get(timings_url(self.track.id)).json()["revision"]
        RecitationAyahTiming.objects.filter(pk=self.timings[1].pk).update(end_ms=9_000)

        # Act
        response = self._post(["2:1"], "approved", revision=read)

        # Assert
        self.assertEqual(409, response.status_code, response.content)
        self.assertEqual("timings_conflict", response.json()["error_name"])
        self.timings[1].refresh_from_db()
        self.assertEqual("unreviewed", self.timings[1].review_status)

    def test_review_track_timings_where_revision_is_current_should_review(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        read = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Act
        response = self._post(["2:1"], "approved", revision=read)

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.timings[1].refresh_from_db()
        self.assertEqual("approved", self.timings[1].review_status)

    def test_review_track_timings_where_called_should_lock_the_track(self):
        # Arrange (a save locks the track too, so a review never interleaves with one)
        self.authenticate_user(self.staff_user)

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self._post(["2:1"], "flagged")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        locks = [q["sql"] for q in queries.captured_queries if "FOR UPDATE" in q["sql"]]
        self.assertEqual(1, len(locks), locks)
        self.assertIn("content_recitationsurahtrack", locks[0])

    def test_review_track_timings_where_approve_should_set_reviewer_and_time(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        before = timezone.now()

        # Act
        response = self._post(["2:1", "2:2"], "approved")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(2, body["reviewed_count"])
        self.assertEqual(3, body["timed_count"])
        self.assertEqual(["2:1", "2:2"], [a["ayah_key"] for a in body["ayahs"]])
        self.assertTrue(
            all(a["review_status"] == "approved" and a["reviewed_by"] == "Staff User" for a in body["ayahs"])
        )
        self.timings[1].refresh_from_db()
        self.assertEqual(self.staff_user, self.timings[1].reviewed_by)
        self.assertGreaterEqual(self.timings[1].reviewed_at, before)

    def test_review_track_timings_where_unreviewed_should_clear_reviewer(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self._post(["2:1"], "flagged")

        # Act
        response = self._post(["2:1"], "unreviewed")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.timings[1].refresh_from_db()
        self.assertEqual(
            ("unreviewed", None, None),
            (self.timings[1].review_status, self.timings[1].reviewed_by, self.timings[1].reviewed_at),
        )
        self.assertEqual(0, response.json()["reviewed_count"])

    def test_review_track_timings_where_untimed_key_should_400_ayah_not_timed_and_write_nothing(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._post(["2:1", "2:4"], "approved")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("ayah_not_timed", response.json()["error_name"])
        self.assertEqual(["2:4"], response.json()["extra"])
        self.timings[1].refresh_from_db()
        self.assertEqual("unreviewed", self.timings[1].review_status)

    def test_review_track_timings_where_other_publisher_should_404(self):
        # Arrange
        outsider = User.objects.create_user(email="outsider2@example.com", name="Outsider")
        baker.make(
            PublisherMember,
            publisher=baker.make(Publisher, name="Elsewhere"),
            user=outsider,
            group=baker.make("auth.Group", name="Elsewhere uploaders"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )
        self.authenticate_user(outsider)
        self.give_permission(outsider, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self._post(["2:1"], "approved")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])

    def test_review_track_timings_where_called_should_not_change_revision_or_sync_json(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        revision = self.client.get(timings_url(self.track.id)).json()["revision"]

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__) as sync,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self._post(["2:1"], "approved")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sync.assert_not_called()
        self.assertEqual(revision, self.client.get(timings_url(self.track.id)).json()["revision"])

    def test_review_track_timings_where_301_keys_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._post([f"2:{n}" for n in range(1, 302)], "approved")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])

    def test_review_track_timings_where_empty_keys_should_400(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        response = self._post([], "approved")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])

    def test_review_track_timings_where_saved_should_record_history_user(self):
        # Arrange
        self.authenticate_user(self.staff_user)

        # Act
        self._post(["2:3"], "flagged")

        # Assert
        latest = RecitationAyahTiming.history.filter(id=self.timings[3].pk).order_by("-history_date").first()
        self.assertEqual(("flagged", self.staff_user.id), (latest.review_status, latest.history_user_id))

    def test_review_track_timings_where_called_should_use_constant_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self._post(["2:1"], "approved")

        # Act
        with CaptureQueriesContext(connection) as one:
            self._post(["2:1"], "flagged")
        with CaptureQueriesContext(connection) as three:
            response = self._post(["2:1", "2:2", "2:3"], "flagged")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(one.captured_queries), len(three.captured_queries))
