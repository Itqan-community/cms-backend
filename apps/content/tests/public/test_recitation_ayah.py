import json
from unittest import mock

from django.core.cache import cache
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from model_bakery import baker

from apps.content.cache import (
    DEFAULT_QUALITY_CACHE_TOKEN,
    invalidate_recitation_tracks_cache,
    recitation_ayah_response_cache_key,
)
from apps.content.models import (
    Asset,
    AssetAccess,
    AssetAccessRequest,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    StatusChoice,
)
from apps.content.services.recitation import RecitationService
from apps.content.tests.served_tracks import baker_served_track
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import APIKey, User


class RecitationAyahAudioPublicApiTest(BaseTestCase):
    """Test suite for single-ayah recitation audio public API endpoint."""

    def setUp(self):
        """Set up test fixtures for asset, track, timings, and developer credentials."""
        super().setUp()
        cache.clear()
        self.publisher = baker.make(Publisher)
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=self.publisher,
            status=StatusChoice.READY,
            is_open_access=True,
            in_public_api=True,
            reciter=baker.make("content.Reciter", name="Test Reciter"),
            riwayah=baker.make("content.Riwayah", name="Test Riwayah"),
        )
        self.default_quality = self.asset.recitation_qualities.get(is_default=True)
        self.track = baker_served_track(
            asset=self.asset,
            quality=self.default_quality,
            surah_number=2,
            duration_ms=40000,
            size_bytes=640000,
            audio_file=SimpleUploadedFile("s002.mp3", b"dummy-track-content"),
        )
        self.timing = baker.make(
            RecitationAyahTiming,
            track=self.track,
            ayah_key="2:255",
            start_ms=10000,
            end_ms=25000,
            duration_ms=15000,
        )
        self.user = User.objects.create_user(email="dev@example.com", name="Developer User")

    def _authenticate_with_api_key(self, user: User) -> None:
        """Helper to create and attach an API key to the test client."""
        _, raw_key = APIKey.objects.create_key(name="test-key", user=user)
        self.client.credentials(HTTP_X_API_KEY=raw_key)

    def _grant_access(self, user: User, asset: Asset) -> AssetAccess:
        """Helper to grant approved access for a developer user to a private asset."""
        req = baker.make(
            AssetAccessRequest,
            developer_user=user,
            asset=asset,
            status=AssetAccessRequest.StatusChoice.APPROVED,
        )
        return baker.make(AssetAccess, asset_access_request=req, user=user, asset=asset, expires_at=None)

    def test_get_ayah_audio_where_valid_request_should_return_200_and_audio_metadata(self):
        """Verify that a valid ayah request returns 200 with timing, size, and audio URL."""
        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        data = response.json()
        self.assertEqual("2:255", data["ayah_key"])
        self.assertEqual(2, data["surah_number"])
        self.assertEqual(255, data["ayah_number"])
        self.assertEqual(15000, data["duration_ms"])
        # Estimated size: 640000 * 15000 // 40000 = 240000
        self.assertEqual(240000, data["size_bytes"])
        expected_suffix = f"uploads/assets/{self.asset.id}/recitations/{self.default_quality.id}/002/ayah_255.mp3"
        self.assertTrue(data["audio_url"].endswith(expected_suffix))
        self.assertEqual("private, max-age=300", response.headers.get("Cache-Control"))

    def test_get_ayah_audio_where_open_asset_should_never_let_shared_caches_store_the_response(self):
        # Arrange: a shared (CDN) copy would outlive the asset being restricted.
        url = f"/recitations/{self.asset.id}/ayah/2:255/"

        # Act
        cold = self.client.get(url)
        warm = self.client.get(url)

        # Assert
        for response in (cold, warm):
            self.assertEqual(200, response.status_code, response.content)
            cache_control = response.headers.get("Cache-Control")
            self.assertEqual("private, max-age=300", cache_control)
            self.assertNotIn("public", cache_control)
            self.assertNotIn("s-maxage", cache_control)

    def test_get_ayah_audio_where_quality_param_provided_should_resolve_variant_quality(self):
        """Verify that passing quality parameter resolves the variant quality's audio slice."""
        # Arrange - variant quality
        echo_quality = baker.make(
            RecitationQuality,
            asset=self.asset,
            name="With Echo",
            name_en="With Echo",
            slug="with-echo",
            is_default=False,
            is_visible=True,
        )
        echo_track = baker_served_track(
            asset=self.asset,
            quality=echo_quality,
            surah_number=2,
            duration_ms=42000,
            size_bytes=650000,
            audio_file=SimpleUploadedFile("echo_s002.mp3", b"dummy-echo-track"),
        )
        baker.make(
            RecitationAyahTiming,
            track=echo_track,
            ayah_key="2:255",
            start_ms=11000,
            end_ms=27000,
            duration_ms=16000,
        )

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/?quality=with-echo")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        data = response.json()
        expected_suffix = f"uploads/assets/{self.asset.id}/recitations/{echo_quality.id}/002/ayah_255.mp3"
        self.assertTrue(data["audio_url"].endswith(expected_suffix))
        self.assertEqual(16000, data["duration_ms"])

    def test_get_ayah_audio_where_quality_not_found_should_return_404_quality_not_found(self):
        """Verify that requesting an unresolvable quality returns 404 quality_not_found."""
        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/?quality=nonexistent-quality")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("quality_not_found", response.json().get("error_name"))

    def test_get_ayah_audio_where_variant_quality_is_hidden_should_return_404_quality_not_found(self):
        """Verify that requesting a hidden variant quality returns 404 quality_not_found."""
        # Arrange - hidden variant quality
        hidden_quality = baker.make(
            RecitationQuality,
            asset=self.asset,
            name="Hidden Variant",
            name_en="Hidden Variant",
            slug="hidden-variant",
            is_default=False,
            is_visible=False,
        )
        hidden_track = baker_served_track(
            asset=self.asset,
            quality=hidden_quality,
            surah_number=2,
            duration_ms=40000,
            size_bytes=640000,
        )
        baker.make(
            RecitationAyahTiming,
            track=hidden_track,
            ayah_key="2:255",
            start_ms=10000,
            end_ms=25000,
            duration_ms=15000,
        )

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/?quality=hidden-variant")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("quality_not_found", response.json().get("error_name"))

    def test_get_ayah_audio_where_default_quality_is_hidden_should_return_404_quality_not_found(self):
        """Verify that requesting default ayah audio when the default quality is hidden returns 404."""
        # Arrange
        self.default_quality.is_visible = False
        self.default_quality.save(update_fields=["is_visible"])

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("quality_not_found", response.json().get("error_name"))

    def test_get_ayah_audio_where_asset_not_found_should_return_404_asset_not_found(self):
        """Verify that requesting a non-existent asset ID returns 404 asset_not_found."""
        # Act
        response = self.client.get("/recitations/999999/ayah/2:255/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json().get("error_name"))

    def test_get_ayah_audio_where_ayah_not_found_should_return_404_ayah_not_found(self):
        """Verify that requesting an ayah that has no timing record returns 404 ayah_not_found."""
        # Act - Surah 2 Ayah 1 (not created in timing)
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:1/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("ayah_not_found", response.json().get("error_name"))

    def test_get_ayah_audio_where_invalid_ayah_key_format_should_return_404_ayah_not_found(self):
        """Verify that malformed or out-of-range ayah keys return 404 ayah_not_found."""
        # Act - Non-canonical ayah keys
        cases = ["invalid", "2", "2:abc", "115:1", "0:1", "1:0"]
        for key in cases:
            response = self.client.get(f"/recitations/{self.asset.id}/ayah/{key}/")
            self.assertEqual(404, response.status_code, f"Expected 404 for key {key}, got {response.status_code}")
            self.assertEqual("ayah_not_found", response.json().get("error_name"))

    def test_get_ayah_audio_where_asset_not_in_public_api_should_return_404_asset_not_found(self):
        """Verify that tenant-restricted assets return 404 asset_not_found on public API."""
        # Arrange
        self.asset.in_public_api = False
        self.asset.save(update_fields=["in_public_api"])

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json().get("error_name"))

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_get_ayah_audio_where_a_late_request_stores_the_open_decision_should_still_require_a_grant(self):
        # Arrange: a request reads the asset while it is open; meanwhile the publisher restricts it
        # and a granted caller caches the current answer; then the first request stores its own
        url = f"/recitations/{self.asset.id}/ayah/2:255/"
        _, key = APIKey.objects.create_key(name="granted", user=self.user)
        self._grant_access(self.user, self.asset)
        real = RecitationService.get_ayah_audio_data
        restricted: list[int] = []

        def read_then_restrict(service, *args, **kwargs):
            data = real(service, *args, **kwargs)
            if not restricted:
                restricted.append(Asset.objects.filter(pk=self.asset.pk).update(is_open_access=False))
                invalidate_recitation_tracks_cache(self.asset.id)
                self.assertEqual(200, self.client.get(url, headers={"x-api-key": key}).status_code)
            return data

        with mock.patch.object(RecitationService, real.__name__, read_then_restrict):
            self.client.get(url)

        # Act
        response = self.client.get(url)

        # Assert: the late open-access decision is not trusted
        self.assertEqual(401, response.status_code, response.content)

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_get_ayah_audio_where_private_asset_without_api_key_should_return_401(self):
        """Verify that private assets requested without an API key return 401."""
        # Arrange
        self.asset.is_open_access = False
        self.asset.save(update_fields=["is_open_access"])

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_required", response.json().get("error_name"))

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_get_ayah_audio_where_private_asset_with_key_but_no_grant_should_return_403(self):
        """Verify that private assets requested without an approved grant return 403."""
        # Arrange
        self.asset.is_open_access = False
        self.asset.save(update_fields=["is_open_access"])
        self._authenticate_with_api_key(self.user)

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("access_denied", response.json().get("error_name"))

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_get_ayah_audio_where_private_asset_with_approved_grant_should_return_200(self):
        """Verify that private assets with an approved developer grant return 200 with private cache headers."""
        # Arrange
        self.asset.is_open_access = False
        self.asset.save(update_fields=["is_open_access"])
        self._authenticate_with_api_key(self.user)
        self._grant_access(self.user, self.asset)

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("private, no-cache", response.headers.get("Cache-Control"))
        data = response.json()
        self.assertEqual("2:255", data["ayah_key"])

    def test_get_ayah_audio_where_cached_should_serve_from_cache_on_second_request(self):
        """Verify that identical subsequent requests are served from Redis response cache."""
        # Act - 1st request
        first_resp = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")
        self.assertEqual(200, first_resp.status_code, first_resp.content)

        # Verify cached bytes exist
        cache_key = recitation_ayah_response_cache_key(self.asset.id, DEFAULT_QUALITY_CACHE_TOKEN, "2:255")
        cached_raw = cache.get(cache_key)
        self.assertIsNotNone(cached_raw)
        cached_json = json.loads(cached_raw[1])  # `(generation, body)`
        self.assertEqual("2:255", cached_json["ayah_key"])

        # Act - 2nd request (cache hit)
        second_resp = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")
        self.assertEqual(200, second_resp.status_code, second_resp.content)
        self.assertEqual(first_resp.json(), second_resp.json())

    @override_settings(ENFORCE_ASSET_ACCESS_ON_PUBLIC_API=True)
    def test_get_ayah_audio_where_asset_becomes_private_should_invalidate_cache_and_require_auth(self):
        """Verify that modifying an asset's visibility invalidates cache and requires auth on subsequent requests."""
        # Act 1: Initial public request warms the cache
        resp1 = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")
        self.assertEqual(200, resp1.status_code, resp1.content)

        # Act 2: Admin modifies asset to private (bust deferred to on_commit).
        self.asset.is_open_access = False
        with self.captureOnCommitCallbacks(execute=True):
            self.asset.save()

        # Act 3: Subsequent unauthenticated request must be rejected (401), not served from stale cache
        resp2 = self.client.get(f"/recitations/{self.asset.id}/ayah/2:255/")
        self.assertEqual(401, resp2.status_code, resp2.content)
        self.assertEqual("authentication_required", resp2.json().get("error_name"))
