"""Generated qualities and the Marqoom audio fields in the consumer APIs (QUESTIONS 231)."""

from django.core.cache import cache as django_cache
from django.core.files.uploadedfile import SimpleUploadedFile
from model_bakery import baker
from oauth2_provider.models import Application

from apps.content.models import Asset, CategoryChoice, RecitationQuality, RecitationSurahTrack, StatusChoice
from apps.content.tests.served_tracks import served_track
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User

_SHA = "ab" * 32


class GeneratedQualityFieldsTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        django_cache.clear()
        self.publisher = baker.make(Publisher)
        self.domain = baker.make("publishers.Domain", domain="genq-fields.com", publisher=self.publisher)
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=self.publisher,
            status=StatusChoice.READY,
            is_open_access=True,
            reciter=baker.make("content.Reciter", name="GenQ Reciter"),
            riwayah=baker.make("content.Riwayah", name="GenQ Riwayah"),
            qiraah=baker.make("content.Qiraah", name="GenQ Qiraah"),
        )
        self.default = self.asset.recitation_qualities.get(is_default=True)
        self.small = RecitationQuality.objects.create(
            asset=self.asset, name="64 kbps", name_en="64 kbps", generated_from=self.default, generated_bitrate_kbps=64
        )
        # Consumers read the published rows (B40), which keep no link to their source track:
        # "generated" comes from the quality.
        self.source = served_track(
            asset=self.asset,
            quality=self.default,
            surah_number=1,
            duration_ms=1000,
            size_bytes=512,
            audio_file=SimpleUploadedFile("001.mp3", b"src"),
            bitrate_kbps=128,
            sha256=_SHA,
            sample_rate_hz=44_100,
            channels=2,
        )
        served_track(
            asset=self.asset,
            quality=self.small,
            surah_number=1,
            duration_ms=1000,
            size_bytes=256,
            audio_file=SimpleUploadedFile("001-64.mp3", b"copy"),
            bitrate_kbps=64,
            sha256="cd" * 32,
            sample_rate_hz=44_100,
            channels=2,
        )
        self.user = User.objects.create_user(email="genq-fields@example.com", name="Fields User")
        self.app = Application.objects.create(
            user=self.user, name="GenQ App", client_type="confidential", authorization_grant_type="password"
        )

    def _qualities(self, payload):
        rows = payload["results"] if isinstance(payload, dict) else payload
        row = next(r for r in rows if r["id"] == self.asset.id)
        return {q["slug"]: q for q in row["qualities"]}

    def _assert_quality_fields(self, qualities):
        self.assertEqual(
            {"generated": False, "generated_from": None, "bitrate_kbps": None},
            {k: qualities[self.default.slug][k] for k in ("generated", "generated_from", "bitrate_kbps")},
        )
        self.assertEqual(
            {"generated": True, "generated_from": self.default.slug, "bitrate_kbps": 64},
            {k: qualities[self.small.slug][k] for k in ("generated", "generated_from", "bitrate_kbps")},
        )

    def _assert_track_fields(self, track, *, generated, sha256, bitrate_kbps):
        self.assertEqual(
            {
                "generated": generated,
                "bitrate_kbps": bitrate_kbps,
                "sha256": sha256,
                "sample_rate_hz": 44_100,
                "channels": 2,
            },
            {k: track[k] for k in ("generated", "bitrate_kbps", "sha256", "sample_rate_hz", "channels")},
        )

    def test_public_recitation_list_should_label_generated_qualities(self):
        # Arrange
        self.authenticate_client(self.app)

        # Act
        response = self.client.get("/recitations/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self._assert_quality_fields(self._qualities(response.json()))

    def test_public_tracks_should_return_the_audio_fields_of_the_requested_quality(self):
        # Arrange
        self.authenticate_client(self.app)

        # Act
        source = self.client.get(f"/recitations/{self.asset.id}/")
        copy = self.client.get(f"/recitations/{self.asset.id}/?quality={self.small.slug}")

        # Assert
        self.assertEqual(200, source.status_code, source.content)
        self._assert_track_fields(source.json()["results"][0], generated=False, sha256=_SHA, bitrate_kbps=128)
        self._assert_track_fields(copy.json()["results"][0], generated=True, sha256="cd" * 32, bitrate_kbps=64)

    def test_public_tracks_where_audio_fields_unknown_should_return_nulls(self):
        # Arrange
        RecitationSurahTrack.objects.filter(pk=self.source.pk).update(
            bitrate_kbps=None, sha256="", sample_rate_hz=None, channels=None
        )
        self.authenticate_client(self.app)

        # Act
        response = self.client.get(f"/recitations/{self.asset.id}/")

        # Assert
        track = response.json()["results"][0]
        self.assertEqual(
            [None, None, None, None], [track[k] for k in ("bitrate_kbps", "sha256", "sample_rate_hz", "channels")]
        )

    def test_tenant_endpoints_should_label_generated_qualities_and_return_audio_fields(self):
        # Arrange
        self.authenticate_user(self.user, domain=self.domain)

        # Act
        listing = self.client.get("/tenant/recitations/", format="json")
        tracks = self.client.get(f"/tenant/recitation-tracks/{self.asset.id}/?quality={self.small.slug}", format="json")

        # Assert
        self.assertEqual(200, listing.status_code, listing.content)
        self._assert_quality_fields(self._qualities(listing.json()))
        self.assertEqual(200, tracks.status_code, tracks.content)
        self._assert_track_fields(tracks.json()["results"][0], generated=True, sha256="cd" * 32, bitrate_kbps=64)

    def test_internal_endpoints_should_label_generated_qualities_and_return_audio_fields(self):
        # Arrange
        self.authenticate_user(self.user)

        # Act
        listing = self.client.get("/cms-api/recitations/")
        tracks = self.client.get(f"/cms-api/recitation-tracks/{self.asset.id}/")

        # Assert
        self.assertEqual(200, listing.status_code, listing.content)
        self._assert_quality_fields(self._qualities(listing.json()))
        self.assertEqual(200, tracks.status_code, tracks.content)
        self._assert_track_fields(tracks.json()["results"][0], generated=False, sha256=_SHA, bitrate_kbps=128)
