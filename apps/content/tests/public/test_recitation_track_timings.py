from django.core.cache import cache

from apps.content.models import (
    Asset,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
)
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase


class PublicRecitationTrackTimingsTest(RecitationVersionTestMixin, BaseTestCase):
    """`GET /recitations/{id}/` with `surah=`, `include_words` and `include_sentences` (A14)."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.make_recitation()
        for surah in (1, 67):
            self.make_track(surah)
        self.create_and_publish()
        self.published = RecitationSurahTrack.objects.get(asset=self.asset, surah_number=1, is_published=True)

    def _get(self, query: str = ""):
        return self.client.get(f"/recitations/{self.asset.id}/" + (f"?{query}" if query else ""))

    def test_list_recitation_tracks_where_no_include_should_keep_the_old_shape_and_add_timing_levels(self):
        # Arrange / Act
        response = self._get()

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        track = response.json()["results"][0]
        self.assertEqual(track["timing_levels"], ["ayah", "sentence", "word"])
        self.assertNotIn("words_timings", track)
        self.assertNotIn("sentences_timings", track)
        self.assertEqual(len(track["ayahs_timings"]), 2)

    def test_list_recitation_tracks_where_include_words_should_return_words_in_play_order_with_repetitions(self):
        # Arrange: a word of 1:2 ("1:2" sorts after "1:10" as text) and a restart of 1:1's first word
        RecitationWordTiming.objects.create(
            track=self.published, ayah_key="1:2", order=1, position=1, text="b", start_ms=1000, end_ms=1400
        )
        RecitationWordTiming.objects.create(
            track=self.published,
            ayah_key="1:1",
            order=2,
            position=1,
            text="w",
            start_ms=600,
            end_ms=900,
            repetition_type="waqf_ibtida",
        )

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        words = response.json()["results"][0]["words_timings"]
        self.assertEqual([(w["ayah_key"], w["order"]) for w in words], [("1:1", 1), ("1:1", 2), ("1:2", 1)])
        self.assertEqual(
            words[0],
            {
                "ayah_key": "1:1",
                "order": 1,
                "position": 1,
                "text": "w",
                "start_ms": 0,
                "end_ms": 500,
                "repetition_type": None,
            },
        )
        self.assertEqual(words[1]["repetition_type"], "waqf_ibtida")
        self.assertNotIn("sentences_timings", response.json()["results"][0])

    def test_list_recitation_tracks_where_include_sentences_should_return_sentences_with_ayah_keys(self):
        # Arrange
        RecitationSentenceTiming.objects.create(
            track=self.published, index=2, start_ayah=1, end_ayah=2, text="t", start_ms=1000, end_ms=2000
        )

        # Act
        response = self._get("surah=1&include_sentences=true")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        sentences = response.json()["results"][0]["sentences_timings"]
        self.assertEqual(
            sentences[1],
            {
                "index": 2,
                "start_ayah_key": "1:1",
                "end_ayah_key": "1:2",
                "text": "t",
                "start_ms": 1000,
                "end_ms": 2000,
                "repetition_type": None,
            },
        )

    def test_list_recitation_tracks_where_include_words_and_surah_has_none_should_return_empty_list(self):
        # Arrange
        RecitationWordTiming.objects.filter(track=self.published).delete()

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        track = response.json()["results"][0]
        self.assertEqual(track["words_timings"], [])
        self.assertEqual(track["timing_levels"], ["ayah", "sentence"])

    def test_list_recitation_tracks_where_surah_filter_should_return_only_those_surahs_and_count_them(self):
        # Arrange / Act
        comma = self._get("surah=67,2")
        repeated = self._get("surah=67&surah=2")

        # Assert
        for response in (comma, repeated):
            self.assertEqual(response.status_code, 200, response.content)
            body = response.json()
            self.assertEqual([t["surah_number"] for t in body["results"]], [67])
            self.assertEqual(body["count"], 1)

    def test_list_recitation_tracks_where_surah_invalid_should_return_validation_error(self):
        # Arrange
        bad_values = ("0", "115", "abc", "1,x")

        for value in bad_values:
            # Act
            response = self._get(f"surah={value}")

            # Assert
            self.assertEqual(response.status_code, 400, value)
            self.assertEqual(response.json()["error_name"], "validation_error", value)

    def test_list_recitation_tracks_where_only_draft_changed_should_serve_the_published_words(self):
        # Arrange
        RecitationWordTiming.objects.filter(track__is_published=False).update(text="draft")

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        self.assertEqual(response.json()["results"][0]["words_timings"][0]["text"], "w")

    def test_list_recitation_tracks_where_version_and_includes_should_serve_frozen_words_and_sentences(self):
        # Arrange: the live rows change after version 1.0 was frozen
        RecitationWordTiming.objects.filter(track=self.published).update(text="later")
        RecitationSentenceTiming.objects.filter(track=self.published).delete()

        # Act
        response = self._get("version=1.0&surah=1&include_words=true&include_sentences=true")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], 1)
        track = body["results"][0]
        self.assertEqual(track["words_timings"][0]["text"], "w")
        self.assertEqual(track["sentences_timings"][0]["text"], "s")
        self.assertEqual(track["timing_levels"], ["ayah", "sentence", "word"])

    def test_list_recitation_tracks_where_includes_change_should_not_share_a_cached_response(self):
        # Arrange: warm the plain response first
        self._get("surah=1")

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        self.assertIn("words_timings", response.json()["results"][0])

    def test_list_recitation_tracks_where_restricted_and_anonymous_should_return_authentication_required(self):
        # Arrange
        Asset.objects.filter(pk=self.asset.pk).update(is_open_access=False)

        # Act
        response = self._get("include_words=true")

        # Assert
        self.assertEqual(response.status_code, 401, response.content)
        self.assertEqual(response.json()["error_name"], "authentication_required")

    def test_list_recitation_tracks_where_include_words_should_add_one_query_and_none_when_warm(self):
        # Arrange: asset, tracks with their level flags, ayah timings
        with self.assertNumQueries(3):
            self._get()
        cache.clear()

        # Act / Assert: one more query, for this page's words only; nothing once cached
        with self.assertNumQueries(4):
            self._get("include_words=true")
        with self.assertNumQueries(0):
            self._get("include_words=true")
