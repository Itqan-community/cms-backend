from unittest.mock import patch
from urllib.parse import quote

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from model_bakery import baker

from apps.content.api.internal import assets_download
from apps.content.api.internal.assets_download import generate_presigned_download_url
from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    AssetLanguage,
    AssetTemplateChoice,
    AssetVersion,
    CategoryChoice,
    LicenseChoice,
    StatusChoice,
    UsageEvent,
)
from apps.content.tests.publishing import publish
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User


class TestAssetDownload(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Test Publisher")
        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            name="Test Asset",
            description="Test asset description",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC_BY_SA,
            status=StatusChoice.READY,
        )
        self.user = baker.make(User, email="test@example.com")

        # Create access for the user
        self.access_request = baker.make(
            AssetAccessRequest,
            developer_user=self.user,
            asset=self.asset,
            status=AssetAccessRequest.StatusChoice.APPROVED,
        )
        self.access_grant = baker.make(
            AssetAccess,
            user=self.user,
            asset=self.asset,
            asset_access_request=self.access_request,
            expires_at=None,  # Never expires, so is_active will be True
        )

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_without_access_should_return_403(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = False

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        mock_user_has_access.assert_called_once_with(self.user, self.asset)

    def test_download_asset_without_authentication_should_return_401(self):
        # Act (without authentication)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(401, response.status_code, response.content)

    def test_download_asset_with_non_existent_asset_should_return_404(self):
        # Arrange
        non_existent_asset_id = 99999

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{non_existent_asset_id}/download/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_with_no_versions_should_return_404(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True
        # No asset versions created

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_with_no_file_should_return_404(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True
        publish(baker.make(AssetVersion, asset=self.asset, file_url=None))  # No file

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_with_valid_file_should_return_file_response(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True

        # Create a mock file
        mock_file = SimpleUploadedFile("test_123abc.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=self.asset, name="Version 1", file_url=mock_file))

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")
        body = response.json()

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("download_url", body)
        self.assertIn("/test_123abc", body["download_url"])

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_with_csv_file_should_return_correct_content_type(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True

        # Create a CSV file
        mock_file = SimpleUploadedFile("test_123abc.csv", b"fake csv content", content_type="text/csv")
        publish(baker.make(AssetVersion, asset=self.asset, name="CSV Version", file_url=mock_file))

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")
        body = response.json()

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("download_url", body)
        self.assertIn("/test_123abc", body["download_url"])

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_where_newer_version_unpublished_should_return_published_version(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True

        # Create multiple versions
        older_file = SimpleUploadedFile("old.pdf", b"old content", content_type="application/pdf")
        newer_file = SimpleUploadedFile("new_123abc.pdf", b"new content", content_type="application/pdf")

        older_version = publish(baker.make(AssetVersion, asset=self.asset, name="Old Version", file_url=older_file))
        # A newer commit that has not been published (e.g. still under review)
        newer_version = baker.make(AssetVersion, asset=self.asset, name="New Version", file_url=newer_file)

        # Make newer version actually newer by setting created_at
        newer_version.created_at = older_version.created_at + timezone.timedelta(days=1)
        newer_version.save()

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")
        body = response.json()

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("download_url", body)
        self.assertIn("/old", body["download_url"])
        self.assertNotIn("/new_123abc", body["download_url"])

    def test_download_asset_with_invalid_id_format_should_return_400(self):
        # Arrange
        invalid_formats = [
            "not-a-number",
            "123.45",
            "abc123",
        ]

        for invalid_format in invalid_formats:
            with self.subTest(invalid_format=invalid_format):
                # Act
                self.authenticate_user(self.user)
                response = self.client.get(f"/cms-api/assets/{invalid_format}/download/")

                # Assert
                self.assertEqual(
                    400,
                    response.status_code,
                    f"Failed for format: {invalid_format}, response: {response.content}",
                )

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_should_create_usage_event_for_authenticated_user(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True

        # Create a mock file
        mock_file = SimpleUploadedFile("test.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=self.asset, name="Download Test", file_url=mock_file))

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)

        # Verify usage event was created in database
        usage_events = UsageEvent.objects.filter(
            developer_user=self.user,
            usage_kind=UsageEvent.UsageKindChoice.FILE_DOWNLOAD,
            asset_id=self.asset.id,
        )
        self.assertEqual(1, usage_events.count())

        usage_event = usage_events.first()
        self.assertEqual(usage_event.developer_user, self.user)
        self.assertEqual(usage_event.usage_kind, UsageEvent.UsageKindChoice.FILE_DOWNLOAD)
        self.assertEqual(usage_event.asset_id, self.asset.id)
        self.assertEqual(usage_event.effective_license, self.asset.license)
        self.assertIsInstance(usage_event.metadata, dict)

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_should_not_create_usage_event_when_permission_denied(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = False  # No access

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(403, response.status_code, response.content)

        # Verify no usage event was created when access denied
        usage_events = UsageEvent.objects.filter(
            developer_user=self.user,
            usage_kind=UsageEvent.UsageKindChoice.FILE_DOWNLOAD,
            asset_id=self.asset.id,
        )
        self.assertEqual(0, usage_events.count())

    def test_download_open_access_asset_without_access_record_should_return_file_response(self):
        # Arrange — open access asset, brand-new user with no AssetAccess grant
        public_asset = baker.make(
            Asset,
            publisher=self.publisher,
            name="Open Access Asset",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            is_open_access=True,
        )
        mock_file = SimpleUploadedFile("public_123abc.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=public_asset, name="Version 1", file_url=mock_file))
        user_without_access = baker.make(User, email="noaccess@example.com")

        # Act — real user_has_access runs and short-circuits on is_open_access
        self.authenticate_user(user_without_access)
        response = self.client.get(f"/cms-api/assets/{public_asset.id}/download/")
        body = response.json()

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("download_url", body)
        self.assertIn("/public_123abc", body["download_url"])

    def test_download_open_access_asset_should_create_usage_event(self):
        # Arrange
        public_asset = baker.make(
            Asset,
            publisher=self.publisher,
            name="Open Access Asset Usage",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            is_open_access=True,
        )
        mock_file = SimpleUploadedFile("public.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=public_asset, name="Version 1", file_url=mock_file))
        user_without_access = baker.make(User, email="publicusage@example.com")

        # Act
        self.authenticate_user(user_without_access)
        response = self.client.get(f"/cms-api/assets/{public_asset.id}/download/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        usage_events = UsageEvent.objects.filter(
            developer_user=user_without_access,
            usage_kind=UsageEvent.UsageKindChoice.FILE_DOWNLOAD,
            asset_id=public_asset.id,
        )
        self.assertEqual(1, usage_events.count())

    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_should_include_request_metadata_in_usage_event(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True

        # Create a mock file
        mock_file = SimpleUploadedFile("test.csv", b"fake csv content", content_type="text/csv")
        publish(baker.make(AssetVersion, asset=self.asset, name="Metadata Test", file_url=mock_file))

        # Act - Include custom headers
        self.authenticate_user(self.user)
        response = self.client.get(
            f"/cms-api/assets/{self.asset.id}/download/",
            headers={
                "user-agent": "Download Agent/2.0",
                "x-forwarded-for": "192.168.1.200",
            },
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)

        # Verify usage event was created with correct metadata
        usage_events = UsageEvent.objects.filter(
            developer_user=self.user,
            usage_kind=UsageEvent.UsageKindChoice.FILE_DOWNLOAD,
            asset_id=self.asset.id,
        )
        self.assertEqual(1, usage_events.count())

        usage_event = usage_events.first()
        self.assertEqual(usage_event.user_agent, "Download Agent/2.0")
        # Note: IP address capture depends on Django test client configuration
        # In real requests, this would capture the client IP

    def test_download_asset_where_not_in_gallery_should_return_404(self):
        # Arrange
        tenant_only_asset = baker.make(
            Asset,
            publisher=self.publisher,
            name="Tenant Only Asset",
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            in_gallery=False,
        )

        # Act
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{tenant_only_asset.id}/download/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("not_found", response.json()["error_name"])

    @override_settings(
        CLOUDFLARE_R2_ENDPOINT="https://account.r2.cloudflarestorage.com",
        CLOUDFLARE_R2_PUBLIC_BASE_URL="https://storage.example.com",
        GALLERY_DOWNLOADS_VIA_CDN=True,
    )
    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_where_cdn_enabled_and_open_should_return_custom_domain_link(self, mock_user_has_access):
        # Arrange
        mock_user_has_access.return_value = True
        self.asset.is_open_access = True
        self.asset.save(update_fields=["is_open_access"])
        mock_file = SimpleUploadedFile("test.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=self.asset, name="CDN Test", file_url=mock_file))
        self.authenticate_user(self.user)

        # Act
        response = self.client.get(
            f"/cms-api/assets/{self.asset.id}/download/",
            headers={"x-forwarded-for": "203.0.113.7", "CF-IPCountry": "EG"},
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        data = response.json()
        self.assertTrue(data["download_url"].startswith("https://storage.example.com/media/uploads/"))
        self.assertNotIn("X-Amz", data["download_url"])
        self.assertIn("?download=", data["download_url"])
        self.assertTrue(data["download_url"].endswith(quote(data["filename"])))
        event = UsageEvent.objects.get(asset_id=self.asset.id, usage_kind=UsageEvent.UsageKindChoice.FILE_DOWNLOAD)
        self.assertEqual(
            ("cdn", "EG", "203.0.113.7"), (event.metadata["delivery"], event.metadata["country"], event.ip_address)
        )

    @override_settings(
        CLOUDFLARE_R2_ENDPOINT="https://account.r2.cloudflarestorage.com", GALLERY_DOWNLOADS_VIA_CDN=False
    )
    @patch("apps.content.api.internal.assets_download.generate_presigned_download_url", return_value="https://signed")
    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_where_cdn_disabled_should_return_presigned_link(self, mock_user_has_access, _signed):
        # Arrange
        mock_user_has_access.return_value = True
        self.asset.is_open_access = True
        self.asset.save(update_fields=["is_open_access"])
        mock_file = SimpleUploadedFile("test.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=self.asset, name="Presigned Test", file_url=mock_file))
        self.authenticate_user(self.user)

        # Act
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("https://signed", response.json()["download_url"])
        event = UsageEvent.objects.get(asset_id=self.asset.id, usage_kind=UsageEvent.UsageKindChoice.FILE_DOWNLOAD)
        self.assertEqual("presigned", event.metadata["delivery"])

    @override_settings(
        CLOUDFLARE_R2_ENDPOINT="https://account.r2.cloudflarestorage.com",
        CLOUDFLARE_R2_PUBLIC_BASE_URL="",
        GALLERY_DOWNLOADS_VIA_CDN=True,
    )
    @patch("apps.content.api.internal.assets_download.generate_presigned_download_url", return_value="https://signed")
    @patch("apps.content.api.internal.assets_download.user_has_access")
    def test_download_asset_where_cdn_enabled_but_no_public_url_should_return_presigned_link(
        self, mock_user_has_access, _signed
    ):
        # Arrange
        mock_user_has_access.return_value = True
        self.asset.is_open_access = True
        self.asset.save(update_fields=["is_open_access"])
        mock_file = SimpleUploadedFile("test.pdf", b"fake pdf content", content_type="application/pdf")
        publish(baker.make(AssetVersion, asset=self.asset, name="No Public URL", file_url=mock_file))
        self.authenticate_user(self.user)

        # Act
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("https://signed", response.json()["download_url"])


class TestAssetDownloadLanguage(BaseTestCase):
    """Per-language download resolution for multi-language assets."""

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
            is_open_access=True,
            language="ar",
        )
        self.user = baker.make(User, email="ml@example.com")
        ar_lang = self.asset.get_or_create_source_language()
        es_lang = AssetLanguage.objects.create(asset=self.asset, language="es", status=StatusChoice.READY)
        publish(
            baker.make(
                AssetVersion,
                asset=self.asset,
                asset_language=ar_lang,
                name="ar v1",
                file_url=SimpleUploadedFile("ar_source.csv", b"ar", content_type="text/csv"),
            )
        )
        publish(
            baker.make(
                AssetVersion,
                asset=self.asset,
                asset_language=es_lang,
                name="es v1",
                file_url=SimpleUploadedFile("es_trans.csv", b"es", content_type="text/csv"),
            )
        )

    def test_download_with_language_serves_that_language_file(self):
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/?language=es")
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("/es_trans", response.json()["download_url"])

    def test_download_without_language_serves_source(self):
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")
        self.assertEqual(200, response.status_code, response.content)
        self.assertIn("/ar_source", response.json()["download_url"])

    def test_download_unknown_language_returns_404(self):
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/?language=zz")
        self.assertEqual(404, response.status_code, response.content)

    def test_download_pending_language_returns_404(self):
        # A translation that exists and has a published file but has NOT been marked
        # available (status DRAFT) must not be downloadable by consumers.
        AssetLanguage.objects.filter(asset=self.asset, language="es").update(status=StatusChoice.DRAFT)
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/?language=es")
        self.assertEqual(404, response.status_code, response.content)

    def test_download_source_of_draft_asset_returns_404(self):
        # The source rendition's availability follows the asset: a DRAFT asset is
        # not consumable even without a language filter.
        Asset.objects.filter(pk=self.asset.pk).update(status=StatusChoice.DRAFT)
        self.authenticate_user(self.user)
        response = self.client.get(f"/cms-api/assets/{self.asset.id}/download/")
        self.assertEqual(404, response.status_code, response.content)


@override_settings(CLOUDFLARE_R2_ENDPOINT="https://r2.example.com")
class TestAssetDownloadFilename(BaseTestCase):
    """The downloaded file is named like the portal's version export:
    {english name}-{language}-{version name}{extension}."""

    def setUp(self):
        super().setUp()
        self.publisher = baker.make(Publisher, name="Name Publisher")
        self.user = baker.make(User, email="names@example.com")

    def _asset(self, **kwargs) -> Asset:
        asset = baker.make(
            Asset,
            publisher=self.publisher,
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            license=LicenseChoice.CC0,
            status=StatusChoice.READY,
            is_open_access=True,
            language="ar",
            **kwargs,
        )
        publish(
            baker.make(
                AssetVersion,
                asset=asset,
                asset_language=asset.get_or_create_source_language(),
                name="v 1",
                file_url=SimpleUploadedFile("upload_8f3a.csv", b"1,1,text", content_type="text/csv"),
            )
        )
        return asset

    def _download_filename(self, asset: Asset) -> str:
        with patch.object(
            assets_download,
            generate_presigned_download_url.__name__,
            return_value="https://signed.example.com/file",
        ) as presign:
            self.authenticate_user(self.user)
            response = self.client.get(f"/cms-api/assets/{asset.id}/download/")
        self.assertEqual(200, response.status_code, response.content)
        return presign.call_args.kwargs["filename"]

    def test_download_asset_where_object_storage_should_name_file_with_name_language_and_version(self):
        # Arrange
        asset = self._asset(name="تفسير حسان", name_en="Hassaan Tafsir", name_ar="تفسير حسان")

        # Act
        filename = self._download_filename(asset)

        # Assert
        self.assertEqual(filename, "Hassaan_Tafsir-ar-v_1.csv")

    def test_download_asset_where_no_english_name_should_fall_back_to_slug(self):
        # Arrange
        asset = self._asset(name="تفسير", name_en="", name_ar="تفسير", slug="tafsir-slug")

        # Act
        filename = self._download_filename(asset)

        # Assert
        self.assertEqual(filename, "tafsir-slug-ar-v_1.csv")

    def test_download_asset_where_downloaded_should_return_the_file_name_for_the_client(self):
        # Arrange
        asset = self._asset(name="تفسير حسان", name_en="Hassaan Tafsir", name_ar="تفسير حسان")

        # Act
        with patch.object(assets_download, generate_presigned_download_url.__name__, return_value="https://signed"):
            self.authenticate_user(self.user)
            response = self.client.get(f"/cms-api/assets/{asset.id}/download/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(response.json()["filename"], "Hassaan_Tafsir-ar-v_1.csv")
