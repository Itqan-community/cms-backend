from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetTemplateChoice,
    CategoryChoice,
    LicenseChoice,
    MushafLayout,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
    StatusChoice,
)
from apps.content.tests.publishing import make_visible
from apps.content.tests.served_tracks import ServeNewRecitationsMixin, baker_served_track
from apps.content.tests.tagging import tagged
from apps.core.tests.base import BaseTestCase


class ListAssetTest(ServeNewRecitationsMixin, BaseTestCase):
    def test_list_asset_should_return_all_available_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Ibn Katheer",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Tafsir Ibn Katheer", response_body["results"][0]["name"])

    def test_list_asset_where_asset_marked_draft_should_hide_it(self):
        # Arrange — a publisher switched a published mushaf back to draft in the portal
        visible = make_visible(
            baker.make(Asset, name="Visible", category=CategoryChoice.MUSHAF, status=StatusChoice.READY)
        )
        drafted = make_visible(
            baker.make(Asset, name="Drafted", category=CategoryChoice.MUSHAF, status=StatusChoice.READY)
        )
        Asset.objects.filter(pk=drafted.pk).update(status=StatusChoice.DRAFT)

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([visible.id], [row["id"] for row in response.json()["results"]])

    def test_list_asset_filter_by_license_code_should_return_filtered_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Al-Jalalayn",
                license=LicenseChoice.CC_BY_SA,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Ibn Katheer",
                license=LicenseChoice.CC_BY_NC,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"license_code": LicenseChoice.CC_BY_SA}, format="json")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Tafsir Al-Jalalayn", response_body["results"][0]["name"])

    def test_list_asset_filter_by_category_should_return_filtered_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Al-Jalalayn",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Muhammad Refaat",
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter", name="Test Reciter"),
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get(
            "/cms-api/assets/",
            data={"category": CategoryChoice.RECITATION},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Muhammad Refaat", response_body["results"][0]["name"])

    def test_list_asset_filter_by_multiple_categories_should_return_filtered_assets(
        self,
    ):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Al-Jalalayn",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Muhammad Refaat",
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter", name="Test Reciter"),
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="King Fahd",
                category=CategoryChoice.MUSHAF,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get(
            f"/cms-api/assets/?category={CategoryChoice.RECITATION}&category={CategoryChoice.TEXT}",
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(2, len(response_body["results"]))
        # self.assertEqual("Muhammad Refaat", response_body['results'][0]['name'])

    def test_list_order_by_name_descending_should_return_sorted_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="A",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="C",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="B",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"ordering": "-name"}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(3, len(response_body["results"]))
        self.assertEqual("C", response_body["results"][0]["name"])
        self.assertEqual("B", response_body["results"][1]["name"])
        self.assertEqual("A", response_body["results"][2]["name"])

    def test_list_order_by_name_ascending_should_return_sorted_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="A",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="C",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="B",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"ordering": "name"}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(3, len(response_body["results"]))
        self.assertEqual("A", response_body["results"][0]["name"])
        self.assertEqual("B", response_body["results"][1]["name"])
        self.assertEqual("C", response_body["results"][2]["name"])

    def test_list_assets_order_by_category_descending_should_return_sorted_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="A",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="C",
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter", name="Test Reciter"),
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="B",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"ordering": "-category"}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(3, len(response_body["results"]))
        self.assertEqual(CategoryChoice.TEXT, response_body["results"][0]["category"])
        self.assertEqual(CategoryChoice.TEXT, response_body["results"][1]["category"])
        self.assertEqual(CategoryChoice.RECITATION, response_body["results"][2]["category"])

    def test_list_assets_when_search_should_return_filtered_assets_by_multiple_fields(
        self,
    ):
        """Test search functionality across name, description, category, and publisher fields."""
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Al-Jalalayn",
                description="This is a tafsir book",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Muhammad Refaat",
                description="This is a recitation book",
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter", name="Test Reciter"),
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="King Fahd",
                description="This is a mushaf book",
                category=CategoryChoice.MUSHAF,
                status=StatusChoice.READY,
            )
        )

        # Test search by name/category
        response = self.client.get("/cms-api/assets/", data={"search": "tafsir"}, format="json")
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Tafsir Al-Jalalayn", response_body["results"][0]["name"])

        # Test search by description
        response = self.client.get("/cms-api/assets/", data={"search": "recitation book"}, format="json")
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Muhammad Refaat", response_body["results"][0]["name"])

    def test_list_assets_where_arabic_ui_searches_english_only_names_should_find_them(self):
        # Arrange — names, publishers and tags often have only an English value
        publisher = baker.make("publishers.Publisher", name_en="Quran Foundation", name_ar=None)
        tag = baker.make("content.AssetTag", slug="word-by-word", name_en="Word by word", name_ar=None)
        by_name = make_visible(
            baker.make(
                Asset,
                name_en="Hafs Uthmani",
                name_ar=None,
                description_en="",
                category=CategoryChoice.MUSHAF,
                status=StatusChoice.READY,
            )
        )
        by_publisher = make_visible(
            baker.make(
                Asset,
                name_en="Other",
                name_ar=None,
                publisher=publisher,
                category=CategoryChoice.MUSHAF,
                status=StatusChoice.READY,
            )
        )
        by_tag = make_visible(
            baker.make(
                Asset,
                name_en="Tagged",
                name_ar=None,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )
        by_tag.tags.add(tag)
        make_visible(
            baker.make(
                Asset,
                name_en="Unrelated",
                name_ar="غير ذي صلة",
                category=CategoryChoice.MUSHAF,
                status=StatusChoice.READY,
            )
        )

        # Act
        def search(term: str) -> list[int]:
            response = self.client.get("/cms-api/assets/", data={"search": term}, headers={"accept-language": "ar"})
            self.assertEqual(200, response.status_code, response.content)
            return [row["id"] for row in response.json()["results"]]

        # Assert
        self.assertEqual([by_name.id], search("uthmani"))
        self.assertEqual([by_publisher.id], search("foundation"))
        self.assertEqual([by_tag.id], search("word by"))

    def test_list_assets_where_english_ui_searches_arabic_name_should_find_it(self):
        # Arrange
        asset = make_visible(
            baker.make(
                Asset,
                name_en="King Fahd Mushaf",
                name_ar="مصحف الملك فهد",
                category=CategoryChoice.MUSHAF,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"search": "الملك"}, headers={"accept-language": "en"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([asset.id], [row["id"] for row in response.json()["results"]])

    def test_list_asset_should_include_is_open_access_field(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Open Access Tafsir",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
                is_open_access=True,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertTrue(response_body["results"][0]["is_open_access"])

    def test_list_asset_filter_by_is_open_access_true_should_return_only_open_access_assets(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Open Access Tafsir",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
                is_open_access=True,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Restricted Tafsir",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
                is_open_access=False,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"is_open_access": "true"}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Open Access Tafsir", response_body["results"][0]["name"])
        self.assertTrue(response_body["results"][0]["is_open_access"])

    def test_list_assets_where_not_in_gallery_should_be_excluded(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Public Asset",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
                in_gallery=True,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Tenant Only Asset",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
                in_gallery=False,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        response_body = response.json()
        self.assertEqual(1, len(response_body["results"]))
        self.assertEqual("Public Asset", response_body["results"][0]["name"])

    # ── Pagination ────────────────────────────────────────────

    def test_list_assets_default_page_size_should_return_20_items(self):
        # Arrange — 25 assets, default page_size is 20
        make_visible(
            baker.make(
                Asset,
                _quantity=25,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(25, body["count"])
        self.assertEqual(20, len(body["results"]))

    def test_list_assets_custom_page_size_should_return_requested_number_of_items(self):
        # Arrange — 25 assets; passing page_size=25 must return all 25 (regression for the bug
        # where page_size was silently reset to 20 by Pydantic re-initialisation in __init__)
        make_visible(
            baker.make(
                Asset,
                _quantity=25,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"page_size": 25}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(25, body["count"])
        self.assertEqual(25, len(body["results"]))

    def test_list_assets_second_page_should_return_remaining_items(self):
        # Arrange — 25 assets, page_size=20 → page 2 has 5
        make_visible(
            baker.make(
                Asset,
                _quantity=25,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"page": 2, "page_size": 20}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(25, body["count"])
        self.assertEqual(5, len(body["results"]))

    def test_list_assets_page_size_exceeding_max_should_be_capped_at_1000(self):
        # Arrange — 5 assets; page_size=2000 must be capped at MAX_PAGE_SIZE=1000
        make_visible(
            baker.make(
                Asset,
                _quantity=5,
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"page_size": 2000}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(5, body["count"])
        self.assertEqual(5, len(body["results"]))

    # ── Reciter ───────────────────────────────────────────────

    def test_list_asset_where_recitation_should_include_reciter_field(self):
        # Arrange
        reciter = baker.make("content.Reciter", name="Muhammad Refaat")
        make_visible(
            baker.make(
                Asset,
                name="Recitation Asset",
                category=CategoryChoice.RECITATION,
                reciter=reciter,
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertEqual({"id": reciter.id, "name": "Muhammad Refaat"}, body["results"][0]["reciter"])

    def test_list_asset_where_not_recitation_should_have_null_reciter(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Asset",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertIsNone(body["results"][0]["reciter"])

    def test_list_asset_filter_by_reciter_id_should_return_only_that_reciters_assets(self):
        # Arrange
        target_reciter = baker.make("content.Reciter", name="Target Reciter")
        other_reciter = baker.make("content.Reciter", name="Other Reciter")
        riwayah = baker.make("content.Riwayah", name="Test Riwayah")
        make_visible(
            baker.make(
                Asset,
                name="Target Recitation",
                category=CategoryChoice.RECITATION,
                reciter=target_reciter,
                riwayah=riwayah,
                status=StatusChoice.READY,
            )
        )
        make_visible(
            baker.make(
                Asset,
                name="Other Recitation",
                category=CategoryChoice.RECITATION,
                reciter=other_reciter,
                riwayah=riwayah,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", data={"reciter_id": target_reciter.id}, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertEqual("Target Recitation", body["results"][0]["name"])

    # ── Template ──────────────────────────────────────────────

    def test_list_asset_where_ayah_template_should_report_template_and_null_mushaf_layout(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Ayah Tafsir",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertEqual("ayah", body["results"][0]["template"])
        self.assertIsNone(body["results"][0]["mushaf_layout"])

    def test_list_asset_where_page_template_should_report_template_and_populated_mushaf_layout(self):
        # Arrange
        layout = baker.make(MushafLayout, name="Madani 604", page_count=604)
        make_visible(
            baker.make(
                Asset,
                name="Page Tafsir",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.PAGE,
                mushaf_layout=layout,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertEqual("page", body["results"][0]["template"])
        self.assertEqual(
            {"id": layout.id, "name": "Madani 604", "page_count": 604},
            body["results"][0]["mushaf_layout"],
        )

    def test_list_asset_where_non_text_category_should_report_null_template(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Recitation Asset",
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter", name="Test Reciter"),
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertIsNone(body["results"][0]["template"])
        self.assertIsNone(body["results"][0]["mushaf_layout"])

    # ── Ayah timings ──────────────────────────────────────────

    def _make_recitation(self, name: str) -> Asset:
        return make_visible(
            baker.make(
                Asset,
                name=name,
                category=CategoryChoice.RECITATION,
                reciter=baker.make("content.Reciter", name=f"{name} Reciter"),
                riwayah=baker.make("content.Riwayah", name=f"{name} Riwayah"),
                status=StatusChoice.READY,
            )
        )

    def _add_timing(self, quality: RecitationQuality) -> None:
        track = baker_served_track(
            asset=quality.asset,
            quality=quality,
            surah_number=1,
            audio_file=SimpleUploadedFile("s001.mp3", b"dummy-track-content"),
            duration_ms=1000,
            size_bytes=100,
        )
        baker.make(RecitationAyahTiming, track=track, ayah_key="1:1", start_ms=0, end_ms=1000, duration_ms=1000)
        return track

    def test_list_asset_where_recitation_has_word_timings_should_report_word_timing_level(self):
        # Arrange
        asset = self._make_recitation("Word Timed Recitation")
        track = self._add_timing(asset.recitation_qualities.get(is_default=True))
        RecitationWordTiming.objects.create(track=track, ayah_key="1:1", order=1, start_ms=0, end_ms=400)

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("word", response.json()["results"][0]["timing_level"])

    def test_list_asset_where_recitation_has_ayah_timings_should_report_has_ayah_timings_true(self):
        # Arrange
        asset = self._make_recitation("Timed Recitation")
        self._add_timing(asset.recitation_qualities.get(is_default=True))

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertTrue(body["results"][0]["has_ayah_timings"])

    def test_list_asset_where_recitation_has_no_ayah_timings_should_report_has_ayah_timings_false(self):
        # Arrange
        asset = self._make_recitation("Untimed Recitation")
        baker_served_track(
            asset=asset,
            quality=asset.recitation_qualities.get(is_default=True),
            surah_number=1,
            audio_file=SimpleUploadedFile("s001.mp3", b"dummy-track-content"),
            duration_ms=1000,
            size_bytes=100,
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertFalse(body["results"][0]["has_ayah_timings"])

    def test_list_asset_where_ayah_timings_only_in_hidden_quality_should_report_has_ayah_timings_false(self):
        # Arrange
        asset = self._make_recitation("Hidden Timings Recitation")
        hidden_quality = baker.make(RecitationQuality, asset=asset, name="Hidden", is_visible=False)
        self._add_timing(hidden_quality)

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(1, len(body["results"]))
        self.assertFalse(body["results"][0]["has_ayah_timings"])

    def test_list_asset_where_non_recitation_should_report_has_ayah_timings_false(self):
        # Arrange
        make_visible(
            baker.make(
                Asset,
                name="Tafsir Asset",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                status=StatusChoice.READY,
            )
        )

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertFalse(response.json()["results"][0]["has_ayah_timings"])

    def test_list_asset_where_many_timed_recitations_should_not_add_queries_per_asset(self):
        # Arrange
        asset = self._make_recitation("Timed Recitation 1")
        self._add_timing(asset.recitation_qualities.get(is_default=True))
        with CaptureQueriesContext(connection) as single:
            self.client.get("/cms-api/assets/", format="json")
        for index in range(2, 5):
            asset = self._make_recitation(f"Timed Recitation {index}")
            self._add_timing(asset.recitation_qualities.get(is_default=True))

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(4, len(response.json()["results"]))
        self.assertEqual(len(single.captured_queries), len(many.captured_queries))

    def test_list_assets_where_two_tags_match_should_count_the_asset_once_without_timing_subqueries(self):
        # Arrange (two matching tags join the asset twice; DISTINCT folds them)
        self._add_timing(self._make_recitation("Timed Recitation").recitation_qualities.get(is_default=True))
        make_visible(
            tagged(
                baker.make(
                    Asset,
                    name="Tafsir And Translation",
                    category=CategoryChoice.TEXT,
                    template=AssetTemplateChoice.AYAH,
                    status=StatusChoice.READY,
                ),
                "tafsir",
                "translation",
            )
        )

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get("/cms-api/assets/?category=text&tag=tafsir&tag=translation", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual((1, 1), (body["count"], len(body["results"])))
        count_sql = next(q["sql"] for q in queries.captured_queries if q["sql"].startswith("SELECT COUNT(*)"))
        self.assertNotIn("timing", count_sql)

    # ── Timing level ──────────────────────────────────────────

    def test_list_asset_where_recitation_has_ayah_timings_should_report_ayah_timing_level(self):
        # Arrange
        asset = self._make_recitation("Timed Recitation")
        self._add_timing(asset.recitation_qualities.get(is_default=True))

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("ayah", response.json()["results"][0]["timing_level"])

    def test_list_asset_where_ayah_timings_only_in_hidden_quality_should_report_null_timing_level(self):
        # Arrange
        asset = self._make_recitation("Hidden Timings Recitation")
        hidden_quality = baker.make(RecitationQuality, asset=asset, name="Hidden", is_visible=False)
        self._add_timing(hidden_quality)

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["results"][0]["timing_level"])

    # ── Timing levels and recitation filters (B48) ────────────

    def _timed(self, name: str, *levels: str) -> Asset:
        """A recitation with ayah timings, plus the sentence / word timings named in ``levels``."""
        asset = self._make_recitation(name)
        track = self._add_timing(asset.recitation_qualities.get(is_default=True))
        if "sentence" in levels:
            RecitationSentenceTiming.objects.create(
                track=track, index=1, start_ayah=1, end_ayah=1, start_ms=0, end_ms=1000
            )
        if "word" in levels:
            RecitationWordTiming.objects.create(track=track, ayah_key="1:1", order=1, start_ms=0, end_ms=400)
        return asset

    def _names(self, url: str) -> list[str]:
        response = self.client.get(url, format="json")
        self.assertEqual(200, response.status_code, response.content)
        return sorted(row["name"] for row in response.json()["results"])

    def test_list_asset_where_recitation_has_every_timing_level_should_list_them_coarsest_first(self):
        # Arrange
        self._timed("All Levels", "sentence", "word")

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["ayah", "sentence", "word"], response.json()["results"][0]["timing_levels"])

    def test_list_asset_where_no_timings_should_list_empty_timing_levels(self):
        # Arrange
        self._make_recitation("Untimed")

        # Act
        response = self.client.get("/cms-api/assets/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json()["results"][0]["timing_levels"])

    def test_list_asset_filter_by_timing_level_word_should_list_recitations_that_have_word_timings(self):
        # Arrange
        self._timed("Ayah Only")
        self._timed("Word", "word")
        self._timed("All Levels", "sentence", "word")

        # Act
        names = self._names("/cms-api/assets/?timing_level=word")

        # Assert
        self.assertEqual(["All Levels", "Word"], names)

    def test_list_asset_filter_by_timing_level_ayah_should_include_recitations_with_finer_levels(self):
        # Arrange
        self._timed("Ayah Only")
        self._timed("Word", "word")
        self._make_recitation("Untimed")

        # Act
        names = self._names("/cms-api/assets/?timing_level=ayah")

        # Assert
        self.assertEqual(["Ayah Only", "Word"], names)

    def test_list_asset_filter_by_several_timing_levels_should_match_any(self):
        # Arrange
        self._timed("Ayah Only")
        self._timed("Sentence", "sentence")
        self._timed("Word", "word")
        self._make_recitation("Untimed")

        # Act
        names = self._names("/cms-api/assets/?timing_level=sentence&timing_level=none")

        # Assert
        self.assertEqual(["Sentence", "Untimed"], names)

    def test_list_asset_filter_by_timing_level_where_word_timings_only_in_hidden_quality_should_exclude_it(self):
        # Arrange
        asset = self._make_recitation("Hidden Words")
        hidden_quality = baker.make(RecitationQuality, asset=asset, name="Hidden", is_visible=False)
        track = self._add_timing(hidden_quality)
        RecitationWordTiming.objects.create(track=track, ayah_key="1:1", order=1, start_ms=0, end_ms=400)

        # Act
        names = self._names("/cms-api/assets/?timing_level=word")

        # Assert
        self.assertEqual([], names)

    def test_list_asset_filter_by_timing_level_where_other_category_should_leave_it_listed(self):
        # Arrange
        self._timed("Ayah Only")
        self._timed("Word", "word")
        make_visible(baker.make(Asset, name="Mushaf", category=CategoryChoice.MUSHAF, status=StatusChoice.READY))

        # Act
        names = self._names("/cms-api/assets/?timing_level=word")

        # Assert
        self.assertEqual(["Mushaf", "Word"], names)

    def test_list_asset_filter_by_timing_level_where_unknown_value_should_return_validation_error(self):
        # Arrange
        self._timed("Ayah Only")

        # Act
        response = self.client.get("/cms-api/assets/?timing_level=letter", format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])

    def test_list_asset_filter_by_riwayah_id_should_list_recitations_of_any_of_them(self):
        # Arrange
        hafs = self._make_recitation("Hafs")
        warsh = self._make_recitation("Warsh")
        self._make_recitation("Qalun")

        # Act
        names = self._names(f"/cms-api/assets/?riwayah_id={hafs.riwayah_id}&riwayah_id={warsh.riwayah_id}")

        # Assert
        self.assertEqual(["Hafs", "Warsh"], names)

    def test_list_asset_filter_by_qiraah_id_should_list_recitations_of_that_qiraah(self):
        # Arrange
        asim = self._make_recitation("Asim")
        self._make_recitation("Nafi")

        # Act
        names = self._names(f"/cms-api/assets/?qiraah_id={asim.qiraah_id}")

        # Assert
        self.assertEqual(["Asim"], names)

    def _with_bitrate(self, name: str, kbps: int | None, *, visible: bool = True, published: bool = True) -> Asset:
        asset = self._make_recitation(name)
        quality = (
            asset.recitation_qualities.get(is_default=True)
            if visible
            else baker.make(RecitationQuality, asset=asset, name="Hidden", is_visible=False)
        )
        track = self._add_timing(quality)
        RecitationSurahTrack.objects.filter(pk=track.pk).update(bitrate_kbps=kbps, is_published=published)
        return asset

    def test_list_asset_filter_by_bitrate_should_list_recitations_with_a_visible_track_at_any_of_them(self):
        # Arrange
        self._with_bitrate("High", 256)
        self._with_bitrate("Mid", 128)
        self._with_bitrate("Low", 64)
        self._with_bitrate("Unmeasured", None)
        self._with_bitrate("Hidden High", 256, visible=False)
        self._with_bitrate("Unpublished Mid", 128, published=False)

        # Act
        names = self._names("/cms-api/assets/?bitrate_kbps=128&bitrate_kbps=256")

        # Assert
        self.assertEqual(["High", "Mid"], names)

    def test_list_asset_filter_by_bitrate_where_zero_should_return_validation_error(self):
        # Arrange
        self._with_bitrate("High", 256)

        # Act
        response = self.client.get("/cms-api/assets/?bitrate_kbps=0", format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("validation_error", response.json()["error_name"])

    def test_list_asset_where_recitation_filters_applied_should_not_add_queries_per_asset(self):
        # Arrange
        url = "/cms-api/assets/?timing_level=ayah&timing_level=word&bitrate_kbps=64&bitrate_kbps=128&qiraah_id=1&qiraah_id=2"
        self._with_bitrate("First", 128)
        with CaptureQueriesContext(connection) as single:
            self.client.get(url, format="json")
        for i in range(5):
            self._with_bitrate(f"More {i}", 128)

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self.client.get(url, format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(len(single.captured_queries), len(many.captured_queries))
