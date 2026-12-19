import io
import shutil
from unittest.mock import patch
import zipfile

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
    StatusChoice,
)
from apps.content.services.asset_preview import AssetPreviewService
from apps.content.tests.publishing import publish
from apps.content.tests.quran_data import QuranDataMixin
from apps.content.tests.served_tracks import baker_served_track
from apps.core.tests.base import BaseTestCase
from apps.quran.models import Ayah

CDN = "https://storage.example.com"


def _zip(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return buffer.getvalue()


@override_settings(CLOUDFLARE_R2_PUBLIC_BASE_URL=CDN)
class RecitationPreviewTests(BaseTestCase):
    def _recitation(self, **kwargs) -> Asset:
        return baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            reciter=baker.make("content.Reciter"),
            riwayah=baker.make("content.Riwayah"),
            **{"status": StatusChoice.READY, "in_gallery": True, "is_open_access": True, **kwargs},
        )

    def _track(self, asset: Asset, surah: int, quality: RecitationQuality | None = None) -> RecitationSurahTrack:
        return baker_served_track(
            asset=asset,
            quality=quality or asset.recitation_qualities.get(is_default=True),
            surah_number=surah,
            audio_file=SimpleUploadedFile(f"{surah:03}.mp3", b"audio"),
            duration_ms=1000 * surah,
            size_bytes=5,
        )

    def test_recitation_preview_where_open_asset_has_four_tracks_should_return_first_three_on_cdn(self):
        # Arrange
        asset = self._recitation()
        for surah in (4, 1, 3, 2):
            self._track(asset, surah)

        # Act — anonymous: no access grant is needed
        response = self.client.get(f"/cms-api/assets/{asset.id}/recitation-preview/")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        tracks = response.json()["tracks"]
        self.assertEqual([t["surah_number"] for t in tracks], [1, 2, 3])
        self.assertEqual(tracks[0]["surah_name_en"], "Al-Fatihah")
        self.assertEqual(tracks[0]["duration_ms"], 1000)
        self.assertTrue(all(t["audio_url"].startswith(f"{CDN}/media/") for t in tracks), tracks)

    def test_recitation_preview_where_asset_restricted_should_return_signed_urls_not_cdn(self):
        # Arrange
        asset = self._recitation(is_open_access=False)
        self._track(asset, 1)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/recitation-preview/")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["tracks"][0]["audio_url"].startswith(CDN))

    def test_recitation_preview_where_tracks_only_in_other_quality_should_return_404(self):
        # Arrange
        asset = self._recitation()
        self._track(asset, 1, quality=baker.make(RecitationQuality, asset=asset, name="Echo"))

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/recitation-preview/")

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "recitation_preview_unavailable")

    def test_recitation_preview_where_default_quality_hidden_should_return_404(self):
        # Arrange
        asset = self._recitation()
        self._track(asset, 1)
        asset.recitation_qualities.filter(is_default=True).update(is_visible=False)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/recitation-preview/")

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "recitation_preview_unavailable")

    def test_recitation_preview_where_asset_draft_should_return_404(self):
        # Arrange
        asset = self._recitation(status=StatusChoice.DRAFT)
        self._track(asset, 1)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/recitation-preview/")

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "recitation_preview_unavailable")

    def test_recitation_preview_where_asset_not_in_gallery_should_return_404(self):
        # Arrange
        asset = self._recitation(in_gallery=False)
        self._track(asset, 1)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/recitation-preview/")

        # Assert
        self.assertEqual(response.status_code, 404, response.content)


FATIHA_1 = "بِسۡمِ ٱللَّهِ ٱلرَّحۡمَٰنِ ٱلرَّحِيمِ"
FATIHA_2 = "ٱلۡحَمۡدُ لِلَّهِ رَبِّ ٱلۡعَٰلَمِينَ"


@override_settings(CLOUDFLARE_R2_PUBLIC_BASE_URL=CDN)
class RecitationPreviewTimingsTests(QuranDataMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.bake_quran()
        Ayah.objects.filter(surah_id=1, number_in_surah=1).update(text=FATIHA_1)
        Ayah.objects.filter(surah_id=1, number_in_surah=2).update(text=FATIHA_2)
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            reciter=baker.make("content.Reciter"),
            riwayah=baker.make("content.Riwayah"),
            status=StatusChoice.READY,
            in_gallery=True,
            is_open_access=False,
        )
        self.tracks = {
            surah: baker_served_track(
                asset=self.asset,
                quality=self.asset.recitation_qualities.get(is_default=True),
                surah_number=surah,
                audio_file=SimpleUploadedFile(f"{surah:03}.mp3", b"audio"),
                duration_ms=2000,
                size_bytes=5,
            )
            for surah in (1, 2, 3, 4)
        }
        track = self.tracks[1]
        RecitationAyahTiming.objects.create(track=track, ayah_key="1:2", start_ms=1000, end_ms=2000)
        RecitationAyahTiming.objects.create(track=track, ayah_key="1:1", start_ms=0, end_ms=1000)
        RecitationWordTiming.objects.create(
            track=track, ayah_key="1:1", order=1, position=None, text="بِسْمِ ٱللَّهِ", start_ms=0, end_ms=400
        )
        RecitationSentenceTiming.objects.create(
            track=track, index=1, start_ayah=1, end_ayah=2, text="ٱلرَّحِيمِ ٱلْحَمْدُ", start_ms=0, end_ms=2000
        )

    def _url(self, surah: int, level: str = "ayah") -> str:
        return f"/cms-api/assets/{self.asset.id}/recitation-preview/surahs/{surah}/timings/?level={level}"

    def test_recitation_preview_where_tracks_have_timings_should_list_each_tracks_timing_levels(self):
        # Arrange
        url = f"/cms-api/assets/{self.asset.id}/recitation-preview/"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        tracks = response.json()["tracks"]
        levels = {t["surah_number"]: t["timing_levels"] for t in tracks}
        self.assertEqual(levels, {1: ["ayah", "sentence", "word"], 2: [], 3: []})
        self.assertEqual([t["track_id"] for t in tracks], [self.tracks[s].pk for s in (1, 2, 3)])

    def test_recitation_preview_timings_where_ayah_level_should_return_entries_in_play_order_and_ayah_texts(self):
        # Arrange
        url = self._url(1)

        # Act — anonymous, restricted asset: the preview surahs are a sample
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual([e["ayah_key"] for e in body["entries"]], ["1:1", "1:2"])
        self.assertEqual(body["ayahs"], [{"ayah_key": "1:1", "text": FATIHA_1}, {"ayah_key": "1:2", "text": FATIHA_2}])
        self.assertEqual(body["levels"], ["ayah", "sentence", "word"])

    def test_recitation_preview_timings_where_word_level_should_return_words_in_our_text(self):
        # Arrange: the file times two words as one segment, in its own spelling
        url = self._url(1, "word")

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        word = response.json()["entries"][0]
        self.assertEqual((word["position"], word["end_position"], word["text"]), (1, 2, "بِسۡمِ ٱللَّهِ"))

    def test_recitation_preview_timings_where_sentence_level_should_place_it_across_ayahs_in_our_text(self):
        # Arrange
        url = self._url(1, "sentence")

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        sentence = response.json()["entries"][0]
        self.assertEqual(
            (
                sentence["start_ayah_key"],
                sentence["start_position"],
                sentence["end_ayah_key"],
                sentence["end_position"],
            ),
            ("1:1", 4, "1:2", 1),
        )
        self.assertEqual(sentence["text"], "ٱلرَّحِيمِ ٱلۡحَمۡدُ")

    def test_recitation_preview_timings_where_track_played_is_no_longer_offered_should_not_serve_another(self):
        # Arrange: the preview listed the default's track; then another quality became the default
        played = self.client.get(f"/cms-api/assets/{self.asset.id}/recitation-preview/").json()["tracks"][0]
        other = RecitationQuality.objects.create(asset=self.asset, name="With echo", name_en="With echo")
        successor = baker_served_track(
            asset=self.asset,
            quality=other,
            surah_number=1,
            audio_file=SimpleUploadedFile("001-echo.mp3", b"audio"),
            duration_ms=3000,
            size_bytes=5,
        )
        RecitationAyahTiming.objects.create(track=successor, ayah_key="1:1", start_ms=500, end_ms=1500)
        RecitationQuality.objects.filter(asset=self.asset).update(is_default=False)
        RecitationQuality.objects.filter(pk=other.pk).update(is_default=True)

        # Act
        played_timings = self.client.get(self._url(1) + f"&track={played['track_id']}")
        current_timings = self.client.get(self._url(1) + f"&track={successor.pk}")

        # Assert: neither recording's timings stand in for the other's
        self.assertEqual(played_timings.status_code, 404, played_timings.content)
        self.assertEqual(played_timings.json()["error_name"], "recitation_preview_unavailable")
        self.assertEqual(current_timings.status_code, 200, current_timings.content)
        self.assertEqual(current_timings.json()["entries"][0]["start_ms"], 500)

    def test_recitation_preview_timings_where_track_is_not_this_surahs_should_return_recitation_preview_unavailable(
        self,
    ):
        # Arrange: surah 2's track asked for surah 1
        url = self._url(1) + f"&track={self.tracks[2].pk}"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "recitation_preview_unavailable")

    def test_recitation_preview_timings_where_surah_outside_preview_should_return_recitation_preview_unavailable(
        self,
    ):
        # Arrange: surah 4 is a track, but the preview plays only the first three
        url = self._url(4)

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "recitation_preview_unavailable")

    def test_recitation_preview_timings_where_preview_surah_has_no_timings_should_return_timing_level_not_found(
        self,
    ):
        # Arrange
        url = self._url(2)

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "timing_level_not_found")

    def test_recitation_preview_timings_where_asset_not_in_gallery_should_return_404(self):
        # Arrange
        Asset.objects.filter(pk=self.asset.pk).update(in_gallery=False)

        # Act
        response = self.client.get(self._url(1))

        # Assert
        self.assertEqual(response.status_code, 404, response.content)


@override_settings(CLOUDFLARE_R2_PUBLIC_BASE_URL=CDN)
class FontPreviewTests(QuranDataMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.bake_quran()
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.FONT,
            status=StatusChoice.READY,
            language="ar",
            in_gallery=True,
            is_open_access=True,
        )
        self.url = f"/cms-api/assets/{self.asset.id}/font-preview/"
        self.versions: list[AssetVersion] = []

    def tearDown(self):
        # Extracted fonts land in the real MEDIA_ROOT: remove this test's.
        for version in self.versions:
            shutil.rmtree(version.file_url.storage.path(f"previews/fonts/{version.pk}"), ignore_errors=True)
        super().tearDown()

    def _publish(self, name: str, content: bytes) -> AssetVersion:
        rendition = self.asset.get_or_create_source_language()
        rendition.status = StatusChoice.READY
        rendition.save()
        version = publish(
            baker.make(
                AssetVersion,
                asset=self.asset,
                asset_language=rendition,
                file_url=SimpleUploadedFile(name, content),
            )
        )
        self.versions.append(version)
        return version

    def test_font_preview_where_version_is_a_font_file_should_return_it_with_fatiha_sample(self):
        # Arrange
        version = self._publish("almadinah.otf", b"OTTO-font")

        # Act — anonymous: no access grant is needed
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["font_url"], f"{CDN}/media/{version.file_url.name}")
        self.assertEqual(body["format"], "opentype")
        self.assertEqual(body["file_name"], version.file_url.name.rsplit("/", 1)[-1])
        self.assertEqual(body["sample"], [{"ayah": 1, "text": "ayah 1"}, {"ayah": 2, "text": "ayah 2"}])

    def test_font_preview_where_version_is_zip_should_extract_preferred_font_once(self):
        # Arrange
        version = self._publish(
            "uthmanic.zip",
            _zip(
                {
                    "data/hafs.csv": b"csv",
                    "__MACOSX/font/._hafs.ttf": b"meta",
                    "font/hafs.ttf": b"ttf-bytes",
                    "font/hafs.woff2": b"woff2-bytes",
                }
            ),
        )
        storage = version.file_url.storage

        # Act
        first = self.client.get(self.url)
        with patch.object(AssetPreviewService, AssetPreviewService._extract.__name__) as extract:
            second = self.client.get(self.url)

        # Assert
        self.assertEqual(first.status_code, 200, first.content)
        body = first.json()
        self.assertEqual(body["format"], "woff2")
        self.assertEqual(body["file_name"], "hafs.woff2")
        name = body["font_url"].removeprefix(f"{CDN}/media/")
        self.assertTrue(name.startswith(f"previews/fonts/{version.pk}/"), name)
        with storage.open(name) as extracted:
            self.assertEqual(extracted.read(), b"woff2-bytes")
        self.assertEqual(second.json(), body)
        extract.assert_not_called()

    def test_font_preview_where_name_cache_evicted_should_reuse_extracted_file(self):
        # Arrange
        self._publish("uthmanic.zip", _zip({"font/hafs.ttf": b"ttf-bytes"}))
        first = self.client.get(self.url).json()
        cache.clear()

        # Act
        with patch.object(AssetPreviewService, AssetPreviewService._extract.__name__) as extract:
            response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.json(), first)
        extract.assert_not_called()

    def test_font_preview_where_asset_restricted_should_return_signed_url_not_cdn(self):
        # Arrange
        Asset.objects.filter(pk=self.asset.pk).update(is_open_access=False)
        self._publish("uthmanic.zip", _zip({"font/hafs.ttf": b"ttf-bytes"}))

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        self.assertFalse(response.json()["font_url"].startswith(CDN))
        self.assertEqual(response.json()["format"], "truetype")

    def test_font_preview_where_zip_has_no_font_should_return_404(self):
        # Arrange
        self._publish("data.zip", _zip({"data/hafs.csv": b"csv"}))

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "font_preview_unavailable")

    def test_font_preview_where_preferred_member_corrupt_should_fall_back_to_next_font(self):
        # Arrange — flipping stored bytes breaks the woff2 member's CRC
        upload = _zip({"font/hafs.woff2": b"woff2-bytes", "font/hafs.ttf": b"ttf-bytes"})
        self._publish("uthmanic.zip", upload.replace(b"woff2-bytes", b"woff2-BYTES"))

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()["file_name"], "hafs.ttf")
        self.assertEqual(response.json()["format"], "truetype")

    def test_font_preview_where_every_font_member_corrupt_should_return_404_and_not_retry(self):
        # Arrange
        self._publish("uthmanic.zip", _zip({"font/hafs.ttf": b"ttf-bytes"}).replace(b"ttf-bytes", b"ttf-BYTES"))

        # Act
        first = self.client.get(self.url)
        with patch.object(AssetPreviewService, AssetPreviewService._extract.__name__) as extract:
            second = self.client.get(self.url)

        # Assert
        self.assertEqual(first.status_code, 404, first.content)
        self.assertEqual(first.json()["error_name"], "font_preview_unavailable")
        self.assertEqual(second.status_code, 404, second.content)
        extract.assert_not_called()

    def test_font_preview_where_upload_is_not_a_zip_should_return_404(self):
        # Arrange
        self._publish("setup.rar", b"Rar!not-a-zip")

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "font_preview_unavailable")

    def test_font_preview_where_no_published_version_should_return_404(self):
        # Arrange — a language with no published version

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "font_preview_unavailable")

    def test_font_preview_where_language_hidden_should_return_404(self):
        # Arrange
        self._publish("almadinah.otf", b"OTTO-font")
        self.asset.languages.update(status=StatusChoice.DRAFT)

        # Act
        response = self.client.get(self.url)

        # Assert
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()["error_name"], "font_preview_unavailable")
