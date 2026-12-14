"""B40-245: ayah slices replaced by a publish (or a re-slice) stay in storage for 15 days, so
apps holding their URLs keep playing, then a scheduled cleanup deletes the unused ones."""

from datetime import timedelta
from unittest.mock import patch

from django.utils import timezone
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    StatusChoice,
    StorageDeletion,
)
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.tasks import delete_expired_storage_files_task
from apps.content.tests.served_tracks import served_track
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher


class ReplacedSliceRetentionTests(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            publisher=baker.make(Publisher),
            status=StatusChoice.READY,
            reciter=baker.make("content.Reciter"),
            riwayah=baker.make("content.Riwayah"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)

    def published_track_with_slice(self, slice_name: str) -> RecitationSurahTrack:
        track = served_track(asset=self.asset, quality=self.quality, surah_number=1, audio_file="a/001.mp3")
        RecitationAyahTiming.objects.create(
            track=track, ayah_key="1:1", start_ms=0, end_ms=1000, audio_file=slice_name, size_bytes=10
        )
        return track

    def test_delete_recitation_tracks_where_slices_deferred_should_keep_them_for_15_days(self):
        # Arrange
        track = self.published_track_with_slice("a/ayah_001_old.mp3")

        # Act
        names = RecitationTrackRepository().delete_recitation_tracks([track], defer_slices=True)

        # Assert
        self.assertNotIn("a/ayah_001_old.mp3", names)
        self.assertIn("a/001.mp3", names)
        deferred = StorageDeletion.objects.get(name="a/ayah_001_old.mp3")
        self.assertAlmostEqual(deferred.delete_after, timezone.now() + timedelta(days=15), delta=timedelta(minutes=1))

    @patch("apps.content.tasks.default_storage_delete")
    def test_delete_expired_storage_files_where_replaced_more_than_15_days_ago_should_delete_it(self, delete):
        # Arrange
        StorageDeletion.objects.create(name="a/ayah_001_old.mp3", delete_after=timezone.now() - timedelta(minutes=1))

        # Act
        delete_expired_storage_files_task()

        # Assert
        delete.assert_called_once_with("a/ayah_001_old.mp3")
        self.assertFalse(StorageDeletion.objects.exists())

    @patch("apps.content.tasks.default_storage_delete")
    def test_delete_expired_storage_files_where_slice_still_in_use_should_never_delete_it(self, delete):
        # Arrange: due, but a published ayah (e.g. a version published again) names it
        self.published_track_with_slice("a/ayah_001_back.mp3")
        StorageDeletion.objects.create(name="a/ayah_001_back.mp3", delete_after=timezone.now() - timedelta(days=1))

        # Act
        delete_expired_storage_files_task()

        # Assert
        delete.assert_not_called()
        self.assertFalse(StorageDeletion.objects.exists())

    @patch("apps.content.tasks.default_storage_delete")
    def test_delete_expired_storage_files_where_replaced_recently_should_keep_it(self, delete):
        # Arrange
        StorageDeletion.objects.create(name="a/ayah_001_new.mp3", delete_after=timezone.now() + timedelta(days=14))

        # Act
        delete_expired_storage_files_task()

        # Assert
        delete.assert_not_called()
        self.assertTrue(StorageDeletion.objects.filter(name="a/ayah_001_new.mp3").exists())

    @patch("apps.content.tasks.default_storage_delete", side_effect=OSError("storage down"))
    def test_delete_expired_storage_files_where_delete_fails_should_retry_it_the_next_day(self, delete):
        # Arrange
        StorageDeletion.objects.create(name="a/ayah_001_old.mp3", delete_after=timezone.now() - timedelta(days=1))

        # Act
        delete_expired_storage_files_task()

        # Assert
        retry = StorageDeletion.objects.get(name="a/ayah_001_old.mp3")
        self.assertGreater(retry.delete_after, timezone.now() + timedelta(hours=23))
