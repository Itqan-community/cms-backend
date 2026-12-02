from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker
from oauth2_provider.models import Application

from apps.content.models import (
    Asset,
    AssetTemplateChoice,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User


class RecitationsListTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.publisher1 = baker.make(Publisher, name="Publisher One")
        self.publisher2 = baker.make(Publisher, name="Publisher Two")
        self.reciter1 = baker.make(Reciter, name="Reciter One")
        self.reciter2 = baker.make(Reciter, name="Reciter Two")
        # Name these explicitly. Left to model_bakery, `name` (and so `name_en`) becomes
        # a 255-char random string, and riwayah/qiraah names are in this endpoint's
        # search_fields -- so a random run could contain a search term like "two" and
        # make an unrelated asset match. That made this suite flaky in CI.
        self.riwayah1 = baker.make(Riwayah, name="Hafs", qiraah=baker.make(Qiraah, name="Asim"))
        self.riwayah2 = baker.make(Riwayah, name="Warsh", qiraah=baker.make(Qiraah, name="Nafi"))

        # Valid assets that should be returned
        self.asset1 = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=self.publisher1,
            status=StatusChoice.READY,
            reciter=self.reciter1,
            riwayah=self.riwayah1,
            name="First Recitation",
            description="Beautiful recitation",
        )
        self.asset2 = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=self.publisher2,
            status=StatusChoice.READY,
            reciter=self.reciter2,
            riwayah=self.riwayah2,
            name="Second Recitation",
            description="Calm recitation",
        )

        mp3_file = SimpleUploadedFile("a.mp3", b"fake-bytes")
        RecitationSurahTrack.objects.create(asset=self.asset1, surah_number=1, audio_file=mp3_file)
        mp3_file2 = SimpleUploadedFile("b.mp3", b"fake-bytes-2")
        RecitationSurahTrack.objects.create(asset=self.asset1, surah_number=2, audio_file=mp3_file2)
        mp3_file3 = SimpleUploadedFile("c.mp3", b"fake-bytes-3")
        RecitationSurahTrack.objects.create(asset=self.asset2, surah_number=1, audio_file=mp3_file3)

        # Assets that should NOT be returned
        baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=self.publisher1,
            status=StatusChoice.DRAFT,
            reciter=self.reciter1,
            riwayah=baker.make("content.Riwayah", name="Test Riwayah1"),
        )
        baker.make(
            Asset,
            category=CategoryChoice.TEXT,
            template=AssetTemplateChoice.AYAH,
            publisher=self.publisher1,
            status=StatusChoice.READY,
        )
        self.user = User.objects.create_user(email="oauthuser@example.com", name="OAuth User")
        self.app = Application.objects.create(
            user=self.user,
            name="App 1",
            client_type="confidential",
            authorization_grant_type="password",
        )

    def test_list_recitations_should_return_only_ready_recitation_assets(self):
        # Arrange
        self.authenticate_client(application=self.app)

        # Act
        response = self.client.get("/recitations/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        items = body["results"]

        # Only two valid assets should be returned
        self.assertEqual(2, len(items))
        returned_ids = {item["id"] for item in items}
        self.assertIn(self.asset1.id, returned_ids)
        self.assertIn(self.asset2.id, returned_ids)

        # Check required fields and shapes
        for item in items:
            self.assertIn("id", item)
            self.assertIn("name", item)
            self.assertIn("description", item)
            self.assertIn("publisher", item)
            self.assertIn("reciter", item)
            self.assertIn("riwayah", item)
            self.assertIn("surahs_count", item)
            self.assertIsInstance(item["publisher"], dict)
            self.assertIsInstance(item["reciter"], dict)
            self.assertIsInstance(item["riwayah"], dict)
            self.assertSetEqual(set(item["publisher"].keys()), {"id", "name"})
            self.assertSetEqual(set(item["reciter"].keys()), {"id", "name"})
            self.assertSetEqual(set(item["riwayah"].keys()), {"id", "name"})

        # Validate surahs_count by asset
        asset1_item = next(i for i in items if i["id"] == self.asset1.id)
        asset2_item = next(i for i in items if i["id"] == self.asset2.id)
        self.assertEqual(2, asset1_item["surahs_count"])
        self.assertEqual(1, asset2_item["surahs_count"])

    def test_list_recitations_filter_by_publisher(self):
        # Arrange
        self.authenticate_client(application=self.app)

        # Act
        response = self.client.get(f"/recitations/?publisher_id={self.publisher1.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]

        self.assertEqual(1, len(items))
        self.assertEqual(self.asset1.id, items[0]["id"])
        self.assertEqual(self.publisher1.id, items[0]["publisher"]["id"])
        self.assertEqual(self.publisher1.name, items[0]["publisher"]["name"])

    def test_list_recitations_filter_by_reciter(self):
        # Arrange
        self.authenticate_client(application=self.app)

        # Act
        response = self.client.get(f"/recitations/?reciter_id={self.reciter2.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]

        self.assertEqual(1, len(items))
        self.assertEqual(self.reciter2.id, items[0]["reciter"]["id"])
        self.assertEqual(self.reciter2.name, items[0]["reciter"]["name"])

    def test_list_recitations_filter_by_riwayah(self):
        # Arrange
        self.authenticate_client(application=self.app)

        # Act
        response = self.client.get(f"/recitations/?riwayah_id={self.riwayah1.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]

        self.assertEqual(1, len(items))
        self.assertEqual(self.riwayah1.id, items[0]["riwayah"]["id"])
        self.assertEqual(self.riwayah1.name, items[0]["riwayah"]["name"])

    def test_list_recitations_search_should_match_name_description_publisher_or_reciter(self):
        # Arrange
        self.authenticate_client(application=self.app)

        # Act
        # Search by part of description
        response = self.client.get("/recitations/?search=Beautiful")

        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]
        self.assertEqual(1, len(items))
        self.assertEqual(self.asset1.id, items[0]["id"])

        # Assert
        # Search by reciter name
        response = self.client.get("/recitations/?search=Reciter Two")
        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]
        self.assertEqual(1, len(items))
        self.assertEqual(self.asset2.id, items[0]["id"])

    def test_list_recitations_ordering_by_name(self):
        # Arrange
        self.authenticate_client(application=self.app)

        # Act
        response = self.client.get("/recitations/?ordering=name")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]

        names = [item["name"] for item in items]
        self.assertEqual(sorted(names), names)

    def test_list_recitations_where_surahs_count_should_reflect_related_tracks(self):
        # Arrange done in setUp: asset1 has 2 tracks, asset2 has 1 track
        self.authenticate_client(application=self.app)

        # Act
        response = self.client.get("/recitations/")
        self.assertEqual(200, response.status_code, response.content)
        items = response.json()["results"]

        # Assert
        asset1_item = next(i for i in items if i["id"] == self.asset1.id)
        asset2_item = next(i for i in items if i["id"] == self.asset2.id)
        self.assertEqual(2, asset1_item["surahs_count"])
        self.assertEqual(1, asset2_item["surahs_count"])

    # ── Timing level ──────────────────────────────────────────

    def _add_timing(self, asset, quality=None):
        track = baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=quality or asset.recitation_qualities.get(is_default=True),
            surah_number=108,
            duration_ms=60_000,
        )
        baker.make(RecitationAyahTiming, track=track, ayah_key="108:1", start_ms=0, end_ms=900)
        return track

    def test_list_recitations_where_sentence_timings_should_return_sentence_timing_level(self):
        # Arrange
        self.authenticate_client(application=self.app)
        track = self._add_timing(self.asset1)
        RecitationSentenceTiming.objects.create(track=track, index=1, start_ayah=1, end_ayah=1, start_ms=0, end_ms=900)

        # Act
        response = self.client.get("/recitations/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        levels = {row["id"]: row["timing_level"] for row in response.json()["results"]}
        self.assertEqual("sentence", levels[self.asset1.id])

    def test_list_recitations_where_some_timed_should_return_timing_level_per_recitation(self):
        # Arrange
        self.authenticate_client(application=self.app)
        self._add_timing(self.asset1)

        # Act
        response = self.client.get("/recitations/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        levels = {row["id"]: row["timing_level"] for row in response.json()["results"]}
        self.assertEqual({self.asset1.id: "ayah", self.asset2.id: None}, levels)

    def test_list_recitations_where_only_hidden_quality_timed_should_return_null_timing_level(self):
        # Arrange
        self.authenticate_client(application=self.app)
        hidden = baker.make(RecitationQuality, asset=self.asset1, name="Hidden", slug="hidden", is_visible=False)
        self._add_timing(self.asset1, quality=hidden)

        # Act
        response = self.client.get("/recitations/", {"id": [self.asset1.id]})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["results"][0]["timing_level"])

    def test_list_recitations_where_many_timed_should_not_add_queries_per_row(self):
        # Arrange
        self.authenticate_client(application=self.app)
        self._add_timing(self.asset1)
        with CaptureQueriesContext(connection) as single:
            self.client.get("/recitations/")
        self._add_timing(self.asset2)
        for index in range(3):
            extra = baker.make(
                Asset,
                category=CategoryChoice.RECITATION,
                publisher=self.publisher1,
                status=StatusChoice.READY,
                reciter=self.reciter1,
                riwayah=self.riwayah1,
                name=f"Timed {index}",
            )
            self._add_timing(extra)

        # Act
        with CaptureQueriesContext(connection) as many:
            response = self.client.get("/recitations/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(5, len(response.json()["results"]))
        self.assertEqual(len(single.captured_queries), len(many.captured_queries))
