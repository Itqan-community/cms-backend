from unittest import mock

from django.core.cache import cache
from django.test import override_settings
from model_bakery import baker

from apps.content.cache import invalidate_recitation_tracks_cache, recitation_generation_cache_key
from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationWordTiming,
)
from apps.content.services.recitation import RecitationService
from apps.content.tests.quran_data import QuranDataMixin
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase
from apps.quran.models import Ayah
from apps.users.models import APIKey, User

FATIHA_1 = "بِسۡمِ ٱللَّهِ ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ"
FATIHA_2 = "ٱلۡحَمۡدُ لِلَّهِ رَبِّ ٱلۡعَٰلَمِينَ"


class PublicRecitationTrackTimingsTest(QuranDataMixin, RecitationVersionTestMixin, BaseTestCase):
    """`GET /recitations/{id}/` with `surah=`, `include_words` and `include_sentences` (A14).
    Word and sentence text is served in our Quran text, whatever the timing file's spelling."""

    def setUp(self):
        super().setUp()
        cache.clear()
        self.bake_quran()
        Ayah.objects.filter(surah_id=1, number_in_surah=1).update(text=FATIHA_1)
        Ayah.objects.filter(surah_id=1, number_in_surah=2).update(text=FATIHA_2)
        self.make_recitation()
        for surah in (1, 67):
            self.make_track(surah)
        # The timing file's spelling (other diacritics) of 1:1's first word and first sentence
        RecitationWordTiming.objects.update(text="بِسْمِ", position=None)
        RecitationSentenceTiming.objects.update(text="بِسْمِ ٱللَّهِ ٱلرَّحْمَـٰنِ ٱلرَّحِيمِ")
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
        # Arrange: two words of 1:2 timed as one segment, and a restart of 1:1's first word
        RecitationWordTiming.objects.create(
            track=self.published,
            ayah_key="1:2",
            order=1,
            position=None,
            text="رَبِّ ٱلْعَـٰلَمِينَ",
            start_ms=1000,
            end_ms=1400,
        )
        RecitationWordTiming.objects.create(
            track=self.published,
            ayah_key="1:1",
            order=2,
            position=None,
            text="بِسْمِ",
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
                "end_position": 1,
                "text": "بِسۡمِ",
                "start_ms": 0,
                "end_ms": 500,
                "repetition_type": None,
            },
        )
        self.assertEqual((words[1]["position"], words[1]["repetition_type"]), (1, "waqf_ibtida"))
        self.assertEqual(
            (words[2]["position"], words[2]["end_position"], words[2]["text"]), (3, 4, "رَبِّ ٱلۡعَٰلَمِينَ")
        )
        self.assertNotIn("sentences_timings", response.json()["results"][0])

    def test_list_recitation_tracks_where_include_sentences_should_place_them_on_our_text_across_ayahs(self):
        # Arrange
        RecitationSentenceTiming.objects.create(
            track=self.published,
            index=2,
            start_ayah=1,
            end_ayah=2,
            text="ٱلرَّحِيمِ ٱلْحَمْدُ لِلَّهِ",
            start_ms=1000,
            end_ms=2000,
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
                "start_position": 4,
                "end_ayah_key": "1:2",
                "end_position": 2,
                "text": "ٱلرَّحِيمِ ٱلۡحَمۡدُ لِلَّهِ",
                "start_ms": 1000,
                "end_ms": 2000,
                "repetition_type": None,
            },
        )

    def test_list_recitation_tracks_where_word_matches_nothing_should_have_no_place_and_empty_text(self):
        # Arrange: a word that is not in the ayah, and no place given by the file
        RecitationWordTiming.objects.filter(track=self.published).update(text="كَلِمَةٌ")

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        word = response.json()["results"][0]["words_timings"][0]
        self.assertEqual((word["position"], word["end_position"], word["text"]), (None, None, ""))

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
        bad_values = ("0", "115", "abc", "1,x", "²", "٣", "1_0", "9" * 5000)

        for value in bad_values:
            # Act
            response = self._get(f"surah={value}")

            # Assert
            self.assertEqual(response.status_code, 400, value)
            self.assertEqual(response.json()["error_name"], "validation_error", value)

    def test_list_recitation_tracks_where_only_draft_changed_should_serve_the_published_words(self):
        # Arrange
        RecitationWordTiming.objects.filter(track__is_published=False).update(start_ms=7000, end_ms=7500)

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        self.assertEqual(response.json()["results"][0]["words_timings"][0]["start_ms"], 0)

    def test_list_recitation_tracks_where_version_and_includes_should_serve_frozen_words_and_sentences(self):
        # Arrange: the live rows change after version 1.0 was frozen
        RecitationWordTiming.objects.filter(track=self.published).update(start_ms=7000, end_ms=7500)
        RecitationSentenceTiming.objects.filter(track=self.published).delete()

        # Act
        response = self._get("version=1.0&surah=1&include_words=true&include_sentences=true")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], 1)
        track = body["results"][0]
        self.assertEqual(track["words_timings"][0]["start_ms"], 0)
        self.assertEqual(track["words_timings"][0]["text"], "بِسۡمِ")
        self.assertEqual(track["sentences_timings"][0]["text"], FATIHA_1)
        self.assertEqual(track["timing_levels"], ["ayah", "sentence", "word"])

    def test_list_recitation_tracks_where_includes_change_should_not_share_a_cached_response(self):
        # Arrange: warm the plain response first
        self._get("surah=1")

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert
        self.assertIn("words_timings", response.json()["results"][0])

    def test_list_recitation_tracks_where_one_variant_rebuilt_after_invalidation_should_not_revive_the_others(self):
        # Arrange: two cached variants, then a publication changes the words and invalidates
        self._get("surah=1&include_words=true")
        self._get("surah=1")
        RecitationWordTiming.objects.filter(track=self.published).update(start_ms=7000, end_ms=7500)
        invalidate_recitation_tracks_cache(self.asset.id)

        # Act: the plain variant is rebuilt first, recreating the asset's meta
        self._get("surah=1")
        response = self._get("surah=1&include_words=true")

        # Assert: the word variant is rebuilt too, not served from before the change
        self.assertEqual(response.json()["results"][0]["words_timings"][0]["start_ms"], 7000)

    def test_list_recitation_tracks_where_variant_rebuilt_while_generation_current_should_keep_the_others_cached(
        self,
    ):
        # Arrange
        self._get("surah=1&include_words=true")

        # Act / Assert: another variant is built under the same generation
        self._get("surah=1")
        with self.assertNumQueries(0):
            self._get("surah=1&include_words=true")

    def test_list_recitation_tracks_where_ayah_request_rewrites_the_meta_should_keep_the_track_list_cached(self):
        # Arrange
        self._get("surah=1&include_words=true")

        # Act: a single-ayah cache miss writes the shared asset meta
        ayah = self.client.get(f"/recitations/{self.asset.id}/ayah/1:1/")

        # Assert
        self.assertEqual(ayah.status_code, 200, ayah.content)
        with self.assertNumQueries(0):
            self._get("surah=1&include_words=true")

    def test_list_recitation_tracks_where_asset_missing_should_leave_nothing_cached(self):
        # Arrange
        missing = self.asset.id + 1000

        # Act
        response = self.client.get(f"/recitations/{missing}/")

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertIsNone(cache.get(recitation_generation_cache_key(missing)))

    def test_list_recitation_tracks_where_invalidated_while_building_should_not_serve_the_stored_response(self):
        # Arrange: a publication commits while this request reads the tracks
        real = RecitationService.get_asset_tracks

        def tracks_then_publish(service, *args, **kwargs):
            result = real(service, *args, **kwargs)
            invalidate_recitation_tracks_cache(self.asset.id)
            return result

        with mock.patch.object(RecitationService, real.__name__, tracks_then_publish):
            self._get("surah=1&include_words=true")
        RecitationWordTiming.objects.filter(track=self.published).update(start_ms=7000, end_ms=7500)

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert: the late response belongs to the retired generation and is rebuilt
        self.assertEqual(response.json()["results"][0]["words_timings"][0]["start_ms"], 7000)

    def test_list_recitation_tracks_where_version_snapshot_keeps_key_order_should_serve_ayahs_in_play_order(self):
        # Arrange: a frozen snapshot holding ayahs in key order, recited out of that order
        snapshot = RecitationTimingSnapshot.objects.filter(data__ayahs__isnull=False).order_by("id").first()
        snapshot.data["ayahs"] = [["1:1", 1000, 1500, None], ["1:2", 0, 500, None]]
        snapshot.save(update_fields=["data"])

        # Act
        response = self._get("version=1.0&surah=1")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        ayahs = response.json()["results"][0]["ayahs_timings"]
        self.assertEqual([a["ayah_key"] for a in ayahs], ["1:2", "1:1"])

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_list_recitation_tracks_where_a_late_request_stores_the_open_decision_should_still_require_a_grant(
        self,
    ):
        # Arrange: a request for Al-Mulk reads the asset while it is open; meanwhile the publisher
        # restricts it and a granted caller caches Al-Fatiha's words; then the first request
        # stores its own answer and the asset's open-access decision
        user = User.objects.create_user(email="dev@example.com", name="Developer")
        _, key = APIKey.objects.create_key(name="granted", user=user)
        access_request = baker.make(
            AssetAccessRequest, developer_user=user, asset=self.asset, status=AssetAccessRequest.StatusChoice.APPROVED
        )
        baker.make(AssetAccess, asset_access_request=access_request, user=user, asset=self.asset, expires_at=None)
        real = RecitationService.get_asset_tracks
        restricted: list[int] = []

        def read_then_restrict(service, *args, **kwargs):
            result = real(service, *args, **kwargs)
            if not restricted:
                restricted.append(Asset.objects.filter(pk=self.asset.pk).update(is_open_access=False))
                invalidate_recitation_tracks_cache(self.asset.id)
                granted = self.client.get(
                    f"/recitations/{self.asset.id}/?surah=1&include_words=true", headers={"x-api-key": key}
                )
                self.assertEqual(granted.status_code, 200, granted.content)
            return result

        with mock.patch.object(RecitationService, real.__name__, read_then_restrict):
            self._get("surah=67&include_words=true")

        # Act
        response = self._get("surah=1&include_words=true")

        # Assert: Al-Fatiha's current answer is not served on the late open-access decision
        self.assertEqual(response.status_code, 401, response.content)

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

        # Act / Assert: this page's words and their surahs' ayah text; nothing once cached
        with self.assertNumQueries(5):
            self._get("include_words=true")
        with self.assertNumQueries(0):
            self._get("include_words=true")
