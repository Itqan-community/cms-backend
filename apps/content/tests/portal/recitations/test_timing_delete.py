import json
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

from apps.content.api.portal import timing_delete
from apps.content.cache import invalidate_recitation_quality_cache
from apps.content.models import (
    Asset,
    AssetVersion,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.content.tasks import delete_storage_files_task
from apps.content.tests.served_tracks import serve_quality, served_track
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User

URL = "/portal/timing/"


class TimingDeleteBaseTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(email="staff@example.com", name="Staff User", is_staff=True)
        self.non_staff_user = User.objects.create_user(email="user@example.com", name="Regular User", is_staff=False)
        self.member_publisher = baker.make(Publisher, name="Timing Member Publisher")
        baker.make(
            PublisherMember,
            publisher=self.member_publisher,
            user=self.non_staff_user,
            group=baker.make("auth.Group", name="Timing deleter"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

        self.publisher = baker.make(Publisher, name="Test Publisher")
        reciter = baker.make(Reciter, name="Test Reciter", slug="test-reciter")
        qiraah = baker.make(Qiraah, name="Test Qiraah")
        self.asset = baker.make(
            Asset,
            publisher=self.publisher,
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=reciter,
            qiraah=qiraah,
            riwayah=baker.make(Riwayah, name="Test Riwayah", qiraah=qiraah),
            name="Test Recitation",
        )
        self.default_quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.echo_quality = RecitationQuality.objects.create(asset=self.asset, name="With echo", name_en="With echo")

        self.default_track = self._make_track(self.default_quality, surah_number=1)
        self.default_track_2 = self._make_track(self.default_quality, surah_number=2)
        self.echo_track = self._make_track(self.echo_quality, surah_number=1)

        for track in (self.default_track, self.default_track_2, self.echo_track):
            for ayah in (1, 2):
                RecitationAyahTiming.objects.create(
                    track=track,
                    ayah_key=f"{track.surah_number}:{ayah}",
                    start_ms=(ayah - 1) * 1000,
                    end_ms=ayah * 1000,
                )

    def _make_track(self, quality: RecitationQuality, surah_number: int) -> RecitationSurahTrack:
        return baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=quality,
            surah_number=surah_number,
        )


class TimingDeleteSuccessTest(TimingDeleteBaseTest):
    def test_delete_timing_where_quality_never_published_should_return_no_export_url(self):
        # Arrange: apps don't get this quality, so its export is withdrawn.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertIsNone(response.json()["synced_file_url"])

    def test_delete_timing_where_quality_given_should_delete_only_that_qualitys_timings(self):
        # Arrange: a published quality, whose export is served.
        serve_quality(self.echo_quality)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        body = response.json()
        self.assertEqual(self.asset.id, body["asset_id"])
        self.assertEqual(self.echo_quality.id, body["quality_id"])
        self.assertEqual(2, body["deleted_total"])
        self.assertIn(self.echo_quality.slug, body["synced_filename"])
        self.assertIsNotNone(body["synced_file_url"])
        self.assertFalse(RecitationAyahTiming.objects.filter(track=self.echo_track).exists())
        self.assertEqual(4, RecitationAyahTiming.objects.filter(track__quality=self.default_quality).count())
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=self.echo_track.pk).exists())

    def test_delete_timing_should_lock_the_quality_before_its_tracks_as_version_creation_does(self):
        # Arrange
        from apps.content.repositories.recitation import RecitationRepository  # imported late: import cycle

        # Act
        with CaptureQueriesContext(connection) as ctx:
            RecitationRepository().delete_ayah_timings(self.asset.id, self.echo_quality.id)

        # Assert
        locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"]]
        self.assertIn('"content_recitationquality"', locks[0])
        self.assertIn('"content_recitationsurahtrack"', locks[1])

    def test_delete_timing_where_track_has_words_and_sentences_should_delete_them_too(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        for track in (self.echo_track, self.default_track):
            RecitationWordTiming.objects.create(track=track, ayah_key="1:1", order=1, start_ms=0, end_ms=500)
            RecitationSentenceTiming.objects.create(
                track=track, index=1, start_ayah=1, end_ayah=1, start_ms=0, end_ms=1000
            )
            RecitationTimingSource.objects.create(track=track, format_version=2, audio_sha256="a" * 64)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertFalse(RecitationWordTiming.objects.filter(track=self.echo_track).exists())
        self.assertFalse(RecitationSentenceTiming.objects.filter(track=self.echo_track).exists())
        self.assertFalse(RecitationTimingSource.objects.filter(track=self.echo_track).exists())
        self.assertTrue(RecitationTimingSource.objects.filter(track=self.default_track).exists())
        self.assertTrue(RecitationWordTiming.objects.filter(track=self.default_track).exists())
        self.assertTrue(RecitationSentenceTiming.objects.filter(track=self.default_track).exists())

    def test_delete_timing_where_quality_omitted_should_delete_default_qualitys_timings(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(self.default_quality.id, response.json()["quality_id"])
        self.assertEqual(4, response.json()["deleted_total"])
        self.assertFalse(RecitationAyahTiming.objects.filter(track__quality=self.default_quality).exists())
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=self.echo_track).count())

    def test_delete_timing_where_deleted_should_delete_draft_timings_and_keep_the_published_export(self):
        # Arrange - the published version of surah 1 has its own timing rows (B40)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        published = served_track(asset=self.asset, quality=self.default_quality, surah_number=1, audio_file="p/1.mp3")
        RecitationAyahTiming.objects.create(track=published, ayah_key="1:1", start_ms=0, end_ms=900)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.default_quality.id}")

        # Assert - the drafts lost their timings; apps still get the published ones
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(4, response.json()["deleted_total"])
        self.assertFalse(
            RecitationAyahTiming.objects.filter(track__in=[self.default_track, self.default_track_2]).exists()
        )
        self.assertTrue(RecitationAyahTiming.objects.filter(track=published).exists())
        version = AssetVersion.objects.get(asset=self.asset, name=self.default_quality.slug)
        with version.file_url.open("rb") as f:
            payload = json.loads(f.read().decode("utf-8"))
        self.assertEqual([1], [t["surah_number"] for t in payload])
        self.assertEqual([900], [a["end_ms"] for a in payload[0]["ayahs_timings"]])

    def test_delete_timing_where_no_timings_should_return_zero_deleted(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        RecitationAyahTiming.objects.filter(track=self.echo_track).delete()

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(0, response.json()["deleted_total"])

    def test_delete_timing_where_ayahs_were_sliced_should_delete_sliced_audio_files(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        timing = RecitationAyahTiming.objects.filter(track=self.echo_track).first()
        timing.audio_file.save("1-1.mp3", ContentFile(b"ID3 fake mp3"), save=True)
        sliced_name = timing.audio_file.name
        self.assertTrue(default_storage.exists(sliced_name))

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertFalse(default_storage.exists(sliced_name))

    def test_delete_timing_where_nothing_was_sliced_should_not_queue_file_cleanup(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        with (
            patch.object(delete_storage_files_task, delete_storage_files_task.delay.__name__) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        delay.assert_not_called()

    def test_delete_timing_where_deleted_should_record_history_tombstones(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        timing_ids = list(RecitationAyahTiming.objects.filter(track=self.echo_track).values_list("id", flat=True))

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            set(timing_ids),
            set(RecitationAyahTiming.history.filter(history_type="-").values_list("id", flat=True)),
        )

    def test_delete_timing_where_deleted_should_invalidate_quality_cache(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        with patch.object(timing_delete, invalidate_recitation_quality_cache.__name__) as invalidate:
            response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={self.echo_quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        invalidate.assert_called_once_with(self.asset.id, self.echo_quality)


class TimingDeleteErrorTest(TimingDeleteBaseTest):
    def test_delete_timing_where_unauthenticated_should_return_401(self):
        # Arrange
        url = f"{URL}?asset_id={self.asset.id}"

        # Act
        response = self.client.delete(url)

        # Assert
        self.assertEqual(401, response.status_code, response.content)
        self.assertEqual("authentication_error", response.json()["error_name"])
        self.assertEqual(6, RecitationAyahTiming.objects.count())

    def test_delete_timing_where_user_lacks_permission_should_return_403(self):
        # Arrange
        self.authenticate_user(self.non_staff_user)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}")

        # Assert
        self.assertEqual(403, response.status_code, response.content)
        self.assertEqual("permission_denied", response.json()["error_name"])
        self.assertEqual(6, RecitationAyahTiming.objects.count())

    def test_delete_timing_where_asset_belongs_to_another_publisher_should_return_404(self):
        # Arrange
        # The permission is global, but the user belongs only to member_publisher.
        self.authenticate_user(self.non_staff_user)
        self.give_permission(self.non_staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])
        self.assertEqual(6, RecitationAyahTiming.objects.count())

    def test_delete_timing_where_asset_not_found_should_return_404(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.delete(f"{URL}?asset_id=99999")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("asset_not_found", response.json()["error_name"])

    def test_delete_timing_where_quality_belongs_to_another_asset_should_return_404(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        other_asset = baker.make(
            Asset,
            publisher=self.publisher,
            category=CategoryChoice.RECITATION,
            reciter=self.asset.reciter,
            qiraah=self.asset.qiraah,
            riwayah=self.asset.riwayah,
            name="Other",
        )
        foreign_quality = RecitationQuality.objects.get(asset=other_asset, is_default=True)

        # Act
        response = self.client.delete(f"{URL}?asset_id={self.asset.id}&quality_id={foreign_quality.id}")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("quality_not_found", response.json()["error_name"])
        self.assertEqual(6, RecitationAyahTiming.objects.count())
