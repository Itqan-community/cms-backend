from django.core.cache import cache

from apps.content.models import RecitationAyahTiming
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.tests.base import BaseTestCase
from config.settings.base import CLOUDFLARE_R2_PUBLIC_BASE_URL


class PublicRecitationVersionsTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        cache.clear()
        self.make_recitation()
        self.track = self.make_track(1)
        self.service = RecitationVersionService()
        self.v1 = self.create_and_publish(summary_en="First", summary_ar="الأول")
        RecitationAyahTiming.objects.filter(track=self.track, ayah_key="1:2").update(end_ms=1500)

    def test_list_recitation_tracks_where_version_given_should_serve_that_version(self):
        # Arrange
        url = f"/recitations/{self.asset.id}/?version=1.0"

        # Act
        response = self.client.get(url)

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body["count"], 1)
        track = body["results"][0]
        self.assertEqual(
            track["ayahs_timings"][1], {"ayah_key": "1:2", "start_ms": 1000, "end_ms": 2000, "duration_ms": 1000}
        )
        self.assertTrue(track["audio_url"].startswith(f"{CLOUDFLARE_R2_PUBLIC_BASE_URL}/media/"))

    def test_list_recitation_tracks_where_no_version_should_serve_the_published_version_not_the_draft(self):
        # Arrange / Act
        response = self.client.get(f"/recitations/{self.asset.id}/")

        # Assert
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["results"][0]["ayahs_timings"][1]["end_ms"], 2000)

    def test_list_recitation_tracks_where_version_created_but_not_published_should_return_version_not_found(self):
        # Arrange
        self.service.create(self.quality, user=self.user)

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/?version=1.1")

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_name"], "version_not_found")

    def test_list_recitation_tracks_where_version_unknown_should_return_version_not_found(self):
        # Arrange / Act
        response = self.client.get(f"/recitations/{self.asset.id}/?version=9.9")

        # Assert
        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json()["error_name"], "version_not_found")

    def test_list_recitation_versions_where_published_should_list_only_published_ones_newest_first(self):
        # Arrange
        self.create_and_publish(summary_en="Second")
        RecitationAyahTiming.objects.filter(track=self.track, ayah_key="1:1").update(end_ms=900)
        self.service.create(self.quality, user=self.user, summary_en="Unpublished")

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/versions/")

        # Assert
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual([v["name"] for v in body], ["1.1", "1.0"])
        self.assertEqual(body[1]["summary"], "First")
        self.assertEqual(body[1]["tracks_count"], 1)

    def test_list_recitation_versions_where_restricted_and_anonymous_should_return_401(self):
        # Arrange
        self.asset.is_open_access = False
        self.asset.save(update_fields=["is_open_access"])

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/versions/")

        # Assert
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json()["error_name"], "authentication_required")
