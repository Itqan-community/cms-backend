from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetLanguage,
    AssetTemplateChoice,
    AssetVersion,
    CategoryChoice,
    LicenseChoice,
    MushafLayout,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationWordTiming,
    StatusChoice,
    UsageEvent,
    VersionStateChoice,
)
from apps.content.tests.publishing import publish
from apps.content.tests.served_tracks import baker_served_track
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User


class DetailAssetTest(BaseTestCase):
    def test_detail_assets_where_valid_id_should_return_full_payload_en(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Tafsir Ibn Katheer",
            description="A comprehensive tafsir of the Quran",
            long_description=(
                "This is a detailed explanation of the Quran by Ibn Katheer, covering various aspects of "
                "Islamic interpretation."
            ),
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC_BY_SA,
            thumbnail_url="thumbnails/tafseer.png",
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(asset.id, body["id"])
        self.assertEqual("Tafsir Ibn Katheer", body["name"])
        self.assertEqual("text", body["category"])
        self.assertEqual("A comprehensive tafsir of the Quran", body["description"])
        self.assertIn("publisher", body)
        self.assertIn("id", body["publisher"])  # Publisher structure
        self.assertIn("name", body["publisher"])  # Publisher structure
        self.assertIn("description", body["publisher"])  # Publisher structure
        self.assertIn("thumbnails/tafseer.png", body["thumbnail_url"])
        self.assertEqual("CC-BY-SA", body["license"])

    def test_detail_assets_where_response_schema_should_include_all_required_fields(
        self,
    ):
        # Arrange
        asset = baker.make(
            Asset,
            name="Schema Test Asset",
            description="Test asset for schema validation",
            long_description="Extended description for schema testing",
            license=LicenseChoice.CC_BY,
            category=CategoryChoice.MUSHAF,
            thumbnail_url="thumbs/schema.png",
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        required_fields = [
            "id",
            "category",
            "name",
            "description",
            "long_description",
            "thumbnail_url",
            "publisher",
            "license",
        ]
        for field in required_fields:
            self.assertIn(field, body, f"Missing required field: {field}")
        for field in ["id", "name", "description"]:
            self.assertIn(field, body["publisher"], f"Missing publisher field: {field}")
        # Verify license is a string
        self.assertIsInstance(body["license"], str, "License should be a string")

    def test_detail_assets_where_various_categories_should_return_correct_category_and_thumbnail(
        self,
    ):
        # Arrange
        assets = [
            baker.make(
                Asset,
                name="Tafsir Asset",
                description="desc",
                category=CategoryChoice.TEXT,
                template=AssetTemplateChoice.AYAH,
                license=LicenseChoice.CC0,
                thumbnail_url="thumbs/tafsir.png",
                status=StatusChoice.READY,
            ),
            baker.make(
                Asset,
                name="Recitation Asset",
                description="desc",
                category=CategoryChoice.RECITATION,
                license=LicenseChoice.CC0,
                thumbnail_url="thumbs/recitation.png",
                reciter=baker.make("content.Reciter", name="Test Reciter"),
                riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
                status=StatusChoice.READY,
            ),
            baker.make(
                Asset,
                name="Mushaf Asset",
                description="desc",
                category=CategoryChoice.MUSHAF,
                license=LicenseChoice.CC0,
                thumbnail_url="thumbs/mushaf.png",
                status=StatusChoice.READY,
            ),
        ]

        # Act + Assert
        for expected_category, expected_thumb, target in [
            ("text", "thumbs/tafsir.png", assets[0]),
            ("recitation", "thumbs/recitation.png", assets[1]),
            ("mushaf", "thumbs/mushaf.png", assets[2]),
        ]:
            with self.subTest(asset=target.name):
                response = self.client.get(f"/cms-api/assets/{target.id}/", format="json")
                self.assertEqual(200, response.status_code, response.content)
                body = response.json()
                self.assertEqual(expected_category, body["category"])
                self.assertIn(expected_thumb, body["thumbnail_url"])

    def test_detail_assets_where_language_ar_should_return_arabic_content_if_present(
        self,
    ):
        # Arrange
        self.authenticate_user(None, language="ar")
        asset = baker.make(
            Asset,
            name="اسم الأصل",
            description="وصف عربي",
            long_description="وصف عربي مطول",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            thumbnail_url="thumbs/localized.png",
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("وصف عربي", body["description"])  # Arabic content preserved
        self.assertEqual("وصف عربي مطول", body["long_description"])  # Arabic content preserved
        self.assertEqual("CC0", body["license"])  # CC0 license code
        self.assertIn("thumbs/localized.png", body["thumbnail_url"])

    def test_detail_assets_where_language_ar_missing_translations_should_fallback(self):
        # Arrange
        self.authenticate_user(None, language="ar")
        asset = baker.make(
            Asset,
            name="Asset Name",
            description="English description",
            long_description="English long description",
            category=CategoryChoice.RECITATION,
            license=LicenseChoice.CC0,
            thumbnail_url="thumbs/en-only.png",
            reciter=baker.make("content.Reciter", name="Test Reciter"),
            riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("English description", body["description"])  # fallback
        self.assertEqual("English long description", body["long_description"])  # fallback
        self.assertEqual("CC0", body["license"])  # CC0 license code
        self.assertIn("thumbs/en-only.png", body["thumbnail_url"])

    def test_detail_assets_where_id_format_invalid_should_return_400(self):
        # Arrange - Invalid integer formats should return 400 validation error
        invalid_formats = [
            "not-a-number",  # Non-numeric
            "123.45",  # Decimal
            "abc123",  # Mixed alphanumeric
        ]

        for invalid_format in invalid_formats:
            with self.subTest(invalid_format=invalid_format):
                # Act
                response = self.client.get(f"/cms-api/assets/{invalid_format}/", format="json")

                # Assert - Invalid formats result in 400 validation error
                self.assertEqual(
                    400,
                    response.status_code,
                    f"Failed for format: {invalid_format}, response: {response.content}",
                )

    def test_detail_assets_where_path_is_empty_should_return_404(self):
        # Arrange
        empty_path = ""

        # Act
        response = self.client.get(f"/cms-api/assets/{empty_path}/", format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)

    def test_detail_assets_where_authenticated_user_should_create_usage_event(self):
        # Arrange
        user = baker.make(User, email="test@example.com", is_active=True)
        asset = baker.make(
            Asset,
            name="Usage Event Test Asset",
            description="Test asset for usage event tracking",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC_BY,
            thumbnail_url="thumbnails/test.png",
            status=StatusChoice.READY,
        )

        # Act
        self.authenticate_user(user)
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json", headers={"CF-IPCountry": "EG"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)

        # Verify usage event was created in database
        usage_events = UsageEvent.objects.filter(
            developer_user=user,
            usage_kind=UsageEvent.UsageKindChoice.VIEW,
            asset_id=asset.id,
        )
        self.assertEqual(1, usage_events.count())

        usage_event = usage_events.first()
        self.assertEqual(usage_event.developer_user, user)
        self.assertEqual(usage_event.usage_kind, UsageEvent.UsageKindChoice.VIEW)
        self.assertEqual(usage_event.asset_id, asset.id)
        self.assertEqual(usage_event.effective_license, asset.license)
        self.assertEqual({"country": "EG"}, usage_event.metadata)

    def test_detail_assets_where_anonymous_user_should_not_create_usage_event(self):
        # Arrange - Clear authentication for anonymous user
        self.authenticate_user(None)
        asset = baker.make(
            Asset,
            name="Anonymous Test Asset",
            description="Test asset for anonymous access",
            category=CategoryChoice.MUSHAF,
            license=LicenseChoice.CC0,
            thumbnail_url="thumbnails/anonymous.png",
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)

        # Verify no usage event was created for anonymous user
        usage_events = UsageEvent.objects.filter(
            usage_kind=UsageEvent.UsageKindChoice.VIEW,
            asset_id=asset.id,
        )
        self.assertEqual(0, usage_events.count())

    def test_detail_assets_where_authenticated_user_should_include_request_metadata(
        self,
    ):
        # Arrange
        user = baker.make(User, email="metadata@example.com", is_active=True)
        self.authenticate_user(user)
        asset = baker.make(
            Asset,
            name="Metadata Test Asset",
            description="Test asset for request metadata",
            category=CategoryChoice.RECITATION,
            license=LicenseChoice.CC_BY_SA,
            thumbnail_url="thumbnails/metadata.png",
            reciter=baker.make("content.Reciter", name="Test Reciter"),
            riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
            status=StatusChoice.READY,
        )

        # Act - Include custom headers
        response = self.client.get(
            f"/cms-api/assets/{asset.id}/",
            format="json",
            headers={
                "user-agent": "Test Agent/1.0",
                "x-forwarded-for": "192.168.1.100",
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)

        # Verify usage event was created with correct metadata
        usage_events = UsageEvent.objects.filter(
            developer_user=user,
            usage_kind=UsageEvent.UsageKindChoice.VIEW,
            asset_id=asset.id,
        )
        self.assertEqual(1, usage_events.count())

        usage_event = usage_events.first()
        self.assertEqual(usage_event.user_agent, "Test Agent/1.0")
        # Note: IP address capture depends on Django test client configuration
        # In real requests, this would capture the client IP

    def test_detail_assets_where_open_access_should_return_is_open_access_true(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Open Access Asset",
            description="An open access asset",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            is_open_access=True,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertIn("is_open_access", body)
        self.assertTrue(body["is_open_access"])

    def test_detail_assets_where_not_in_gallery_should_return_404(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Tenant Only Asset",
            description="A tenant-only asset",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            in_gallery=False,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        body = response.json()
        self.assertEqual("not_found", body["error_name"])

    def test_detail_assets_where_thumbnail_url_is_null_should_return_valid_response(
        self,
    ):
        # Arrange
        asset = baker.make(
            Asset,
            name="Asset Without Thumbnail",
            description="Test asset without thumbnail",
            long_description="This asset has no thumbnail URL to test optional field",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            thumbnail_url=None,  # Test the optional field
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(asset.id, body["id"])
        self.assertEqual("Asset Without Thumbnail", body["name"])
        self.assertEqual(body["thumbnail_url"], None)
        self.assertEqual("CC0", body["license"])

        # Verify other required fields are still present
        self.assertIn("publisher", body)
        self.assertIn("snapshots", body)

    def test_detail_assets_response_should_include_access_status_field(self):
        asset = baker.make(
            Asset,
            name="Access Status Asset",
            description="desc",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC_BY_SA,
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("access_status", response.json())

    def test_detail_assets_where_recitation_should_include_reciter_field(self):
        # Arrange
        reciter = baker.make("content.Reciter", name="Muhammad Refaat")
        asset = baker.make(
            Asset,
            name="Recitation Asset",
            description="desc",
            category=CategoryChoice.RECITATION,
            license=LicenseChoice.CC0,
            reciter=reciter,
            riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual({"id": reciter.id, "name": "Muhammad Refaat"}, body["reciter"])

    def test_detail_assets_where_not_recitation_should_have_null_reciter(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Tafsir Asset",
            description="desc",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["reciter"])

    def test_detail_assets_where_ayah_template_should_report_template_and_null_mushaf_layout(self):
        # Arrange
        asset = baker.make(
            Asset,
            name="Ayah Tafsir",
            description="desc",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("ayah", body["template"])
        self.assertIsNone(body["mushaf_layout"])

    def test_detail_assets_where_page_template_should_report_template_and_populated_mushaf_layout(self):
        # Arrange
        layout = baker.make(MushafLayout, name="Madani 604", page_count=604)
        asset = baker.make(
            Asset,
            name="Page Tafsir",
            description="desc",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.PAGE,
            mushaf_layout=layout,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual("page", body["template"])
        self.assertEqual(
            {"id": layout.id, "name": "Madani 604", "page_count": 604},
            body["mushaf_layout"],
        )

    def test_detail_assets_where_non_text_category_should_report_null_template(self):
        # Arrange
        reciter = baker.make("content.Reciter", name="Test Reciter")
        asset = baker.make(
            Asset,
            name="Recitation Asset",
            description="desc",
            category=CategoryChoice.RECITATION,
            license=LicenseChoice.CC0,
            reciter=reciter,
            riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
            status=StatusChoice.READY,
        )

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertIsNone(body["template"])
        self.assertIsNone(body["mushaf_layout"])


class DetailAssetAvailableLanguagesTest(BaseTestCase):
    """`available_languages` lists only languages that have a published version."""

    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="ML Publisher")
        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            name="Multi Tafsir",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            language="ar",
        )

    def test_available_languages_excludes_committed_but_unpublished_language(self):
        # Arrange — es has a committed version that was never published (e.g. under review)
        ar_lang = self.asset.get_or_create_source_language()
        es_lang = AssetLanguage.objects.create(asset=self.asset, language="es", status=StatusChoice.READY)
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=ar_lang, state=VersionStateChoice.PUBLISHED))
        baker.make(AssetVersion, asset=self.asset, asset_language=es_lang, state=VersionStateChoice.PUBLISHED)

        # Act
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/", format="json")

        # Assert
        self.assertEqual(["ar"], response.json()["available_languages"])

    def test_available_languages_excludes_draft_only(self):
        ar_lang = self.asset.get_or_create_source_language()
        es_lang = AssetLanguage.objects.create(asset=self.asset, language="es")
        # ar published, es only a draft
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=ar_lang, state=VersionStateChoice.PUBLISHED))
        baker.make(AssetVersion, asset=self.asset, asset_language=es_lang, state=VersionStateChoice.DRAFT)

        response = self.client.get(f"/cms-api/assets/{self.asset.id}/", format="json")

        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["ar"], response.json()["available_languages"])

    def test_available_languages_lists_all_available(self):
        ar_lang = self.asset.get_or_create_source_language()
        es_lang = AssetLanguage.objects.create(asset=self.asset, language="es", status=StatusChoice.READY)
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=ar_lang, state=VersionStateChoice.PUBLISHED))
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=es_lang, state=VersionStateChoice.PUBLISHED))

        response = self.client.get(f"/cms-api/assets/{self.asset.id}/", format="json")

        self.assertEqual(["ar", "es"], response.json()["available_languages"])

    def test_available_languages_excludes_published_but_pending_language(self):
        # A translation with a published version is still hidden until it is
        # marked available (its AssetLanguage.status stays DRAFT).
        ar_lang = self.asset.get_or_create_source_language()
        es_lang = AssetLanguage.objects.create(asset=self.asset, language="es", status=StatusChoice.DRAFT)
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=ar_lang, state=VersionStateChoice.PUBLISHED))
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=es_lang, state=VersionStateChoice.PUBLISHED))

        response = self.client.get(f"/cms-api/assets/{self.asset.id}/", format="json")

        self.assertEqual(["ar"], response.json()["available_languages"])

    def test_available_languages_empty_when_asset_not_ready(self):
        self.asset.status = StatusChoice.DRAFT
        self.asset.save(update_fields=["status"])
        ar_lang = self.asset.get_or_create_source_language()
        publish(baker.make(AssetVersion, asset=self.asset, asset_language=ar_lang, state=VersionStateChoice.PUBLISHED))

        response = self.client.get(f"/cms-api/assets/{self.asset.id}/", format="json")

        self.assertEqual([], response.json()["available_languages"])

    # ── Timing level ──────────────────────────────────────────

    def _timed_recitation(self, *, visible: bool = True) -> Asset:
        asset = baker.make(
            Asset,
            name="Timed Recitation",
            category=CategoryChoice.RECITATION,
            reciter=baker.make("content.Reciter", name="Timed Reciter"),
            riwayah=baker.make("content.Riwayah", name="Timed Riwayah"),
            status=StatusChoice.READY,
        )
        quality = (
            asset.recitation_qualities.get(is_default=True)
            if visible
            else baker.make(RecitationQuality, asset=asset, name="Hidden", is_visible=False)
        )
        track = baker_served_track(asset=asset, quality=quality, surah_number=1, duration_ms=1000)
        baker.make(RecitationAyahTiming, track=track, ayah_key="1:1", start_ms=0, end_ms=1000)
        return asset

    def test_detail_assets_where_recitation_has_ayah_timings_should_report_ayah_timing_level(self):
        # Arrange
        asset = self._timed_recitation()

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("ayah", response.json()["timing_level"])

    def test_detail_assets_where_recitation_has_word_timings_should_report_word_timing_level(self):
        # Arrange
        asset = self._timed_recitation()
        track = RecitationSurahTrack.objects.get(asset=asset)
        RecitationWordTiming.objects.create(track=track, ayah_key="1:1", order=1, start_ms=0, end_ms=400)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("word", response.json()["timing_level"])

    def test_detail_assets_where_timings_only_in_hidden_quality_should_report_null_timing_level(self):
        # Arrange
        asset = self._timed_recitation(visible=False)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["timing_level"])

    def test_detail_assets_where_recitation_has_ayah_sentence_and_word_timings_should_list_every_level(self):
        # Arrange
        asset = self._timed_recitation()
        track = RecitationSurahTrack.objects.get(asset=asset)
        RecitationWordTiming.objects.create(track=track, ayah_key="1:1", order=1, start_ms=0, end_ms=400)
        RecitationSentenceTiming.objects.create(track=track, index=1, start_ayah=1, end_ayah=1, start_ms=0, end_ms=1000)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(["ayah", "sentence", "word"], response.json()["timing_levels"])
        self.assertEqual("word", response.json()["timing_level"])

    def test_detail_assets_where_timings_only_in_hidden_quality_should_list_no_timing_levels(self):
        # Arrange
        asset = self._timed_recitation(visible=False)

        # Act
        response = self.client.get(f"/cms-api/assets/{asset.id}/", format="json")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([], response.json()["timing_levels"])
