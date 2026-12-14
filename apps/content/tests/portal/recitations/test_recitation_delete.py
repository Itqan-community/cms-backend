"""Deleting a recitation (B40 decision, option B): allowed only while nothing of it was ever
published; afterwards it is refused and the publisher is told to unpublish or hide it."""

from unittest import mock

from django.core.files.storage import default_storage
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    RecitationTimingSnapshot,
    RecitationVersionTrack,
    StatusChoice,
)
from apps.content.services.recitation_version import RecitationVersionService
from apps.content.tests.services.test_recitation_version_service import RecitationVersionTestMixin
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase


class RecitationDeleteTest(RecitationVersionTestMixin, BaseTestCase):
    def setUp(self):
        super().setUp()
        self.make_recitation()
        self.authenticate_user(self.user)
        self.give_permission(self.user, PermissionChoice.PORTAL_DELETE_RECITATION)
        self.url = f"/portal/recitations/{self.asset.slug}/"

    def delete(self):
        with mock.patch("apps.content.tasks.delete_recitation_track_files_task.delay") as cleanup:
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.delete(self.url)
        return response, cleanup

    def test_delete_recitation_where_never_published_should_remove_drafts_versions_and_files(self):
        # Arrange: two draft surahs and an unpublished, approved version
        t1 = self.make_track(1)
        self.make_track(2)
        self.create_approved()
        audio = t1.audio_file.name

        # Act
        response, cleanup = self.delete()

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertFalse(Asset.objects.filter(pk=self.asset.pk).exists())
        self.assertFalse(RecitationSurahTrack.objects.filter(asset_id=self.asset.pk).exists())
        self.assertFalse(RecitationAyahTiming.objects.filter(track__asset_id=self.asset.pk).exists())
        self.assertFalse(AssetVersion.objects.filter(asset_id=self.asset.pk).exists())
        self.assertFalse(RecitationVersionTrack.objects.exists())
        self.assertFalse(RecitationTimingSnapshot.objects.exists())
        cleanup.assert_called_once()
        self.assertIn(audio, cleanup.call_args.args[0])

    def test_delete_recitation_where_never_published_should_delete_the_audio_after_commit(self):
        # Arrange
        audio = self.make_track(1).audio_file.name
        self.assertTrue(default_storage.exists(audio))

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(self.url)

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertFalse(default_storage.exists(audio))

    def test_delete_recitation_where_a_version_was_published_should_refuse(self):
        # Arrange
        self.make_track(1)
        self.create_and_publish()

        # Act
        response, cleanup = self.delete()

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("related_objects_exist", response.json()["error_name"])
        self.assertIn("unpublish", response.json()["message"].lower())
        self.assertTrue(Asset.objects.filter(pk=self.asset.pk).exists())
        cleanup.assert_not_called()

    def test_delete_recitation_where_published_then_unpublished_should_still_refuse(self):
        # Arrange
        self.make_track(1)
        self.create_and_publish()
        with self.captureOnCommitCallbacks(execute=False):
            RecitationVersionService().unpublish(self.quality, user=self.user, reason="Wrong reciter")

        # Act
        response, _cleanup = self.delete()

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("related_objects_exist", response.json()["error_name"])
        self.assertTrue(Asset.objects.filter(pk=self.asset.pk).exists())

    def test_delete_recitation_where_many_surahs_should_not_query_per_track(self):
        # Arrange
        for surah in range(1, 4):
            self.make_track(surah)
        self.create_approved()
        with CaptureQueriesContext(connection) as small:
            self.delete()
        self.make_recitation_again()
        for surah in range(1, 11):
            self.make_track(surah)
        self.create_approved()

        # Act
        with CaptureQueriesContext(connection) as large:
            response, _cleanup = self.delete()

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertEqual(len(small.captured_queries), len(large.captured_queries))

    def make_recitation_again(self):
        """A second recitation of the same publisher, after the first one was deleted."""
        publisher, reciter = self.asset.publisher, self.asset.reciter
        self.asset = baker.make(
            Asset,
            publisher=publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=reciter,
            qiraah=baker.make(Qiraah),
            slug="versions-recitation-2",
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.url = f"/portal/recitations/{self.asset.slug}/"
