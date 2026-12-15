import json
import threading
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import connection, connections, transaction
from django.test.utils import CaptureQueriesContext
from model_bakery import baker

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
from apps.content.repositories import recitation_track as recitation_track_repository, storage_key_locks
from apps.content.repositories.recitation_track import RecitationTrackRepository
from apps.content.repositories.storage_key_locks import lock_storage_keys, storage_key_lock_id
from apps.content.services.admin import asset_recitation_audio_tracks_direct_upload_service as direct_upload_service
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.tasks import delete_recitation_track_files_task, sync_recitations_json_task
from apps.content.tests.served_tracks import served_track
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher, PublisherMember
from apps.users.models import User

URL = "/portal/recitation-tracks/"


class RecitationTracksBulkDeleteTest(BaseTestCase):
    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(email="bulk-staff@example.com", name="Staff", is_staff=True)
        self.member_user = User.objects.create_user(email="bulk-member@example.com", name="Member", is_staff=False)
        baker.make(
            PublisherMember,
            publisher=baker.make(Publisher, name="Member Publisher"),
            user=self.member_user,
            group=baker.make("auth.Group", name="Bulk track deleter"),
            status=PublisherMember.StatusChoice.ACTIVE,
        )

        qiraah = baker.make(Qiraah, name="Bulk Qiraah")
        self.asset = baker.make(
            Asset,
            publisher=baker.make(Publisher, name="Bulk Publisher"),
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Bulk Reciter", slug="bulk-reciter"),
            qiraah=qiraah,
            riwayah=baker.make(Riwayah, name="Bulk Riwayah", qiraah=qiraah),
            name="Bulk Recitation",
        )
        self.default_quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.echo_quality = RecitationQuality.objects.create(asset=self.asset, name="With echo", name_en="With echo")

        self.default_tracks = [self._make_track(self.default_quality, n) for n in (1, 2, 3)]
        self.echo_track = self._make_track(self.echo_quality, 1)

    def _make_track(self, quality: RecitationQuality, surah_number: int) -> RecitationSurahTrack:
        track = baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=quality,
            surah_number=surah_number,
            duration_ms=10_000,
        )
        for ayah in (1, 2):
            RecitationAyahTiming.objects.create(
                track=track, ayah_key=f"{surah_number}:{ayah}", start_ms=(ayah - 1) * 1000, end_ms=ayah * 1000
            )
        RecitationWordTiming.objects.create(track=track, ayah_key=f"{surah_number}:1", order=1, start_ms=0, end_ms=500)
        RecitationSentenceTiming.objects.create(track=track, index=1, start_ayah=1, end_ayah=1, start_ms=0, end_ms=1000)
        RecitationTimingSource.objects.create(track=track, format_version=2, audio_sha256="a" * 64)
        return track

    def test_delete_tracks_where_tracks_have_timings_should_delete_them_with_their_timings(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        doomed = [t.id for t in self.default_tracks[:2]]

        # Act
        response = self.client.delete(URL, {"track_ids": doomed}, format="json")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertFalse(RecitationSurahTrack.objects.filter(id__in=doomed).exists())
        for model in (RecitationAyahTiming, RecitationWordTiming, RecitationSentenceTiming, RecitationTimingSource):
            self.assertFalse(model.objects.filter(track_id__in=doomed).exists(), model.__name__)
        kept = [self.default_tracks[2].id, self.echo_track.id]
        self.assertEqual(2, RecitationSurahTrack.objects.filter(id__in=kept).count())
        self.assertEqual(4, RecitationAyahTiming.objects.filter(track_id__in=kept).count())
        self.assertEqual(2, RecitationTimingSource.objects.filter(track_id__in=kept).count())

    def test_delete_tracks_where_deleted_should_write_deletion_history(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        doomed = [t.id for t in self.default_tracks]

        # Act
        response = self.client.delete(URL, {"track_ids": doomed}, format="json")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        track_history = RecitationSurahTrack.history.filter(id__in=doomed, history_type="-")
        self.assertEqual(3, track_history.count())
        self.assertEqual({1, 2, 3}, set(track_history.values_list("surah_number", flat=True)))
        self.assertEqual(6, RecitationAyahTiming.history.filter(track_id__in=doomed, history_type="-").count())

    def test_delete_tracks_where_ids_repeat_should_delete_each_once(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        track_id = self.default_tracks[0].id

        # Act
        response = self.client.delete(URL, {"track_ids": [track_id, track_id]}, format="json")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        self.assertFalse(RecitationSurahTrack.objects.filter(id=track_id).exists())
        self.assertEqual(1, RecitationSurahTrack.history.filter(id=track_id, history_type="-").count())

    def test_delete_tracks_where_one_track_is_another_publishers_should_delete_nothing(self):
        # Arrange
        # The permission is global, but the user belongs only to the member publisher.
        self.authenticate_user(self.member_user)
        self.give_permission(self.member_user, PermissionChoice.PORTAL_DELETE_RECITATION)

        # Act
        response = self.client.delete(URL, {"track_ids": [self.default_tracks[0].id]}, format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])
        self.assertEqual(4, RecitationSurahTrack.objects.count())
        self.assertEqual(8, RecitationAyahTiming.objects.count())

    def test_delete_tracks_where_files_stored_should_remove_them_after_commit(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        track = self.default_tracks[0]
        track.audio_file.save("001.mp3", ContentFile(b"ID3 fake mp3"), save=False)
        track.waveform_peaks.save("peaks.bin", ContentFile(b"\x00\x01"), save=False)
        RecitationSurahTrack.objects.filter(pk=track.pk).update(
            audio_file=track.audio_file.name, waveform_peaks=track.waveform_peaks.name
        )
        timing = RecitationAyahTiming.objects.filter(track=track).first()
        timing.audio_file.save("1-1.mp3", ContentFile(b"ID3 fake ayah"), save=True)
        names = [track.audio_file.name, track.waveform_peaks.name, timing.audio_file.name]
        kept_track = self.default_tracks[1]
        kept_track.audio_file.save("002.mp3", ContentFile(b"ID3 kept"), save=False)
        RecitationSurahTrack.objects.filter(pk=kept_track.pk).update(audio_file=kept_track.audio_file.name)

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(URL, {"track_ids": [track.id]}, format="json")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        for name in names:
            self.assertFalse(default_storage.exists(name), name)
        self.assertTrue(default_storage.exists(kept_track.audio_file.name))

    def test_delete_recitation_track_files_task_where_a_row_stores_the_name_again_should_keep_that_file(self):
        # Arrange
        # A re-upload of the same surah reuses the deleted track's key before the task runs.
        reused = default_storage.save("uploads/bulk/001.mp3", ContentFile(b"ID3 re-uploaded"))
        orphan = default_storage.save("uploads/bulk/002.mp3", ContentFile(b"ID3 orphan"))
        RecitationSurahTrack.objects.filter(pk=self.default_tracks[0].pk).update(audio_file=reused)

        # Act
        delete_recitation_track_files_task([reused, orphan])

        # Assert
        self.assertTrue(default_storage.exists(reused))
        self.assertFalse(default_storage.exists(orphan))

    def test_delete_tracks_where_drafts_deleted_should_keep_the_published_version_served(self):
        # Arrange - surah 1 is also in the default quality's published version (B40)
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        published = served_track(
            asset=self.asset,
            quality=self.default_quality,
            surah_number=1,
            audio_file=self.default_tracks[0].audio_file.name,
            duration_ms=10_000,
        )

        # Act
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.delete(
                URL, {"track_ids": [self.default_tracks[0].id, self.echo_track.id]}, format="json"
            )

        # Assert - only drafts went; the export still lists the published surah
        self.assertEqual(204, response.status_code, response.content)
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=published.pk).exists())
        default_version = AssetVersion.objects.get(asset=self.asset, name=self.default_quality.slug)
        with default_version.file_url.open("rb") as f:
            payload = json.loads(f.read().decode("utf-8"))
        self.assertEqual([1], [t["surah_number"] for t in payload])
        # The echo quality was never published: apps don't get it, so its export is withdrawn.
        echo_version = AssetVersion.objects.get(asset=self.asset, name=self.echo_quality.slug)
        self.assertFalse(echo_version.file_url)

    def test_delete_tracks_where_a_published_track_is_named_should_delete_nothing(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        published = served_track(asset=self.asset, quality=self.default_quality, surah_number=1, audio_file="x/1.mp3")

        # Act
        response = self.client.delete(URL, {"track_ids": [self.default_tracks[1].id, published.id]}, format="json")

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])
        self.assertEqual(
            2, RecitationSurahTrack.objects.filter(id__in=[self.default_tracks[1].id, published.id]).count()
        )

    def test_delete_tracks_where_one_quality_affected_should_queue_one_json_sync(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)

        # Act
        with (
            patch.object(sync_recitations_json_task, sync_recitations_json_task.delay.__name__) as delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.delete(URL, {"track_ids": [t.id for t in self.default_tracks]}, format="json")

        # Assert
        self.assertEqual(204, response.status_code, response.content)
        delay.assert_called_once_with(asset_id=self.asset.id, quality_id=self.default_quality.id)

    def test_delete_tracks_where_more_tracks_should_not_run_more_queries(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_DELETE_RECITATION)
        extra = [self._make_track(self.default_quality, n) for n in range(4, 10)]

        # Act
        with CaptureQueriesContext(connection) as one:
            response_one = self.client.delete(URL, {"track_ids": [self.default_tracks[0].id]}, format="json")
        with CaptureQueriesContext(connection) as many:
            response_many = self.client.delete(
                URL, {"track_ids": [t.id for t in (*self.default_tracks[1:], *extra)]}, format="json"
            )

        # Assert
        self.assertEqual(204, response_one.status_code, response_one.content)
        self.assertEqual(204, response_many.status_code, response_many.content)
        self.assertEqual(len(one.captured_queries), len(many.captured_queries))


class StorageKeyLockTest(BaseTestCase):
    databases = {"default", "audit"}

    def _other_session_can_lock(self, name: str) -> bool:
        result: list[bool] = []

        def probe() -> None:
            # A new thread gets its own database connection, i.e. another Postgres session.
            try:
                with connections["default"].cursor() as cursor:
                    cursor.execute("SELECT pg_try_advisory_xact_lock(%s)", [storage_key_lock_id(name)])
                    result.append(cursor.fetchone()[0])
            finally:
                connections["default"].close()

        thread = threading.Thread(target=probe)
        thread.start()
        thread.join()
        return result[0]

    def test_lock_storage_keys_where_held_should_block_another_session_on_that_key_only(self):
        # Arrange
        locked = "uploads/assets/1/recitations/001.mp3"
        other = "uploads/assets/1/recitations/002.mp3"

        # Act
        with transaction.atomic():
            lock_storage_keys([locked])

            # Assert
            self.assertFalse(self._other_session_can_lock(locked))
            self.assertTrue(self._other_session_can_lock(other))


class RecitationTrackFileCleanupLockTest(RecitationTracksBulkDeleteTest):
    def test_delete_recitation_track_files_task_where_re_upload_lands_while_waiting_for_lock_should_keep_file(self):
        # Arrange
        # The re-upload's row is saved while the cleanup waits for the key's lock, i.e. after
        # any check made before locking: the check under the lock must still see it.
        reused = default_storage.save("uploads/bulk/001.mp3", ContentFile(b"ID3 re-uploaded"))
        track_pk = self.default_tracks[0].pk

        def writer_finishes_first(names) -> None:
            RecitationSurahTrack.objects.filter(pk=track_pk).update(audio_file=reused)

        # Act
        with patch.object(storage_key_locks, lock_storage_keys.__name__, side_effect=writer_finishes_first) as lock:
            delete_recitation_track_files_task([reused])

        # Assert
        lock.assert_called_once_with([reused])
        self.assertTrue(default_storage.exists(reused))

    def test_finish_upload_where_called_should_hold_the_keys_lock(self):
        # Arrange
        key = f"uploads/assets/{self.asset.id}/recitations/{self.default_quality.id}/001.mp3"
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(direct_upload_service, lock_storage_keys.__name__) as lock,
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService._finish_upload_locked.__name__,
                return_value={"trackId": 1},
            ) as finish,
        ):
            result = service.finish_upload(key, "upload-1", [], self.asset.id, "001.mp3", 1000, 10)

        # Assert
        lock.assert_called_once_with([key])
        finish.assert_called_once()
        self.assertEqual({"trackId": 1}, result)

    def test_save_waveform_peaks_where_called_should_hold_the_keys_lock(self):
        # Arrange
        track = self.default_tracks[0]
        expected = track.waveform_peaks.field.generate_filename(track, "waveform_peaks.bin")

        # Act
        with patch.object(recitation_track_repository, lock_storage_keys.__name__) as lock:
            RecitationTrackRepository().save_waveform_peaks(track, b"\x00\x01")

        # Assert
        lock.assert_called_once_with([expected])
        track.refresh_from_db()
        self.assertEqual(expected, track.waveform_peaks.name)
