from datetime import timedelta
import json
from unittest.mock import patch

from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from model_bakery import baker

from apps.content import tasks
from apps.content.api.portal import recitation_tracks_upload
from apps.content.api.portal.recitation_tracks_upload import (
    AssetRecitationAudioTracksDirectUploadService,
    sync_asset_recitations_json_file,
)
from apps.content.models import (
    Asset,
    CategoryChoice,
    Qiraah,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StatusChoice,
)
from apps.content.repositories.generation_state import GENERATION_STALE_AFTER
from apps.content.repositories.recitation_generated_track import RecitationGeneratedTrackRepository
from apps.content.repositories.recitation_quality import RecitationQualityRepository
from apps.content.tests.served_tracks import baker_served_track
from apps.core.permissions import PermissionChoice
from apps.core.tests.base import BaseTestCase
from apps.publishers.models import Publisher
from apps.users.models import User

_FINISH_RESULT = {
    "trackId": 55,
    "assetId": 0,
    "qualityId": 0,
    "surahNumber": 2,
    "sizeBytes": 777,
    "finishedAt": "2026-12-09T12:00:00+03:00",
    "key": "k",
    "generationStatus": "pending",
}


class GeneratedQualitiesFixtures(BaseTestCase):
    """A recitation whose default quality has one source track with a 64 kbps generated copy."""

    def setUp(self):
        super().setUp()
        self.staff_user = User.objects.create_user(email="genq-staff@example.com", name="Staff", is_staff=True)
        qiraah = baker.make(Qiraah, name="Q")
        self.asset = baker.make(
            Asset,
            publisher=baker.make(Publisher, name="GenQ Publisher"),
            status=StatusChoice.READY,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r-genq-api"),
            qiraah=qiraah,
            riwayah=baker.make(Riwayah, name="Rw", qiraah=qiraah),
            name="GenQ Recitation",
            slug="genq-recitation",
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.generated_quality = RecitationQuality.objects.create(
            asset=self.asset, name="64 kbps", name_en="64 kbps", generated_from=self.quality, generated_bitrate_kbps=64
        )
        self.source = baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.quality,
            surah_number=1,
            duration_ms=5_000,
            audio_file=f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/001.mp3",
            generation_status=RecitationSurahTrack.GenerationStatus.FAILED,
            generation_error="transcode_failed",
        )
        self.copy = baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.generated_quality,
            surah_number=1,
            duration_ms=5_000,
            audio_file=f"uploads/assets/{self.asset.id}/recitations/{self.generated_quality.id}/001.mp3",
            generated_from=self.source,
            bitrate_kbps=64,
        )
        self.upload_key = f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/002-0123456789ab.mp3"


class GeneratedQualitiesAPITest(GeneratedQualitiesFixtures):
    def _finish(self, **extra):
        body = {
            "asset_id": self.asset.id,
            "filename": "002.mp3",
            "key": self.upload_key,
            "upload_id": "u",
            "parts": [{"ETag": '"e"', "PartNumber": 1}],
            **extra,
        }
        with (
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.finish_upload.__name__,
                return_value={**_FINISH_RESULT, "assetId": self.asset.id, "qualityId": self.quality.id},
            ) as finish_upload,
            patch.object(recitation_tracks_upload, sync_asset_recitations_json_file.__name__),
        ):
            response = self.client.post("/portal/recitation-tracks/uploads/finish/", body, format="json")
        return response, finish_upload

    def test_finish_upload_where_generation_requested_should_pass_resolved_bitrates(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response, finish_upload = self._finish(generate_lower_qualities=True, generated_bitrates_kbps=[32, 64])

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("pending", response.json()["generation_status"])
        self.assertEqual([64, 32], finish_upload.call_args.kwargs["generation_bitrates_kbps"])

    def test_finish_upload_where_recitation_default_on_should_use_its_bitrates(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        Asset.objects.filter(pk=self.asset.pk).update(generate_lower_qualities=True, generated_bitrates_kbps=[96])

        # Act
        response, finish_upload = self._finish()

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual([96], finish_upload.call_args.kwargs["generation_bitrates_kbps"])

    def test_finish_upload_where_bitrate_unsupported_should_return_invalid_bitrate_before_completing(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response, finish_upload = self._finish(generate_lower_qualities=True, generated_bitrates_kbps=[320])

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_bitrate", response.json()["error_name"])
        finish_upload.assert_not_called()

    def test_start_upload_where_quality_generated_should_return_generated_quality_read_only(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/uploads/start/",
            {"asset_id": self.asset.id, "filename": "002.mp3", "quality_id": self.generated_quality.id},
            format="json",
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("generated_quality_read_only", response.json()["error_name"])

    def test_save_track_timings_where_track_generated_should_return_generated_quality_read_only(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.put(
            f"/portal/recitation-tracks/{self.copy.id}/timings/",
            {"revision": "x", "ayahs": [{"ayah_key": "1:1", "start_ms": 0, "end_ms": 1000}]},
            format="json",
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("generated_quality_read_only", response.json()["error_name"])

    def test_delete_timing_where_quality_generated_should_return_generated_quality_read_only(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)

        # Act
        response = self.client.delete(
            f"/portal/timing/?asset_id={self.asset.id}&quality_id={self.generated_quality.id}"
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("generated_quality_read_only", response.json()["error_name"])

    def test_delete_timing_where_source_quality_has_copies_should_queue_their_timings_sync(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        RecitationAyahTiming.objects.create(track=self.source, ayah_key="1:1", start_ms=0, end_ms=1000)

        # Act
        with (
            patch.object(tasks.sync_generated_timings_task, "delay") as sync_copies,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.delete(f"/portal/timing/?asset_id={self.asset.id}&quality_id={self.quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sync_copies.assert_called_once_with([self.source.id])

    def test_delete_timing_should_lock_the_quality_tracks_before_deleting(self):
        # Arrange: a generation job copying these timings locks its source track, so the
        # delete must take the same lock before it deletes and picks the copies to re-sync.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPLOAD_TIMING)
        RecitationAyahTiming.objects.create(track=self.source, ayah_key="1:1", start_ms=0, end_ms=1000)
        track_table = RecitationSurahTrack._meta.db_table
        timing_table = RecitationAyahTiming._meta.db_table

        # Act
        with CaptureQueriesContext(connection) as ctx:
            response = self.client.delete(f"/portal/timing/?asset_id={self.asset.id}&quality_id={self.quality.id}")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sqls = [q["sql"] for q in ctx.captured_queries]
        lock_at = next((i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql and f'"{track_table}"' in sql), None)
        delete_at = next(i for i, sql in enumerate(sqls) if sql.startswith("DELETE") and timing_table in sql)
        self.assertIsNotNone(lock_at, "the quality's tracks were not locked")
        self.assertLess(lock_at, delete_at)

    def test_generate_qualities_where_failed_track_should_requeue_it(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        with (
            patch.object(tasks.generate_track_qualities_task, "delay") as generate,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                "/portal/recitation-tracks/generate-qualities/",
                {"track_ids": [self.source.id], "bitrates_kbps": [64]},
                format="json",
            )

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual({"queued": 1, "skipped_in_progress": 0}, response.json())
        generate.assert_called_once_with(self.source.id)
        self.source.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, self.source.generation_status)
        self.assertEqual("", self.source.generation_error)

    def test_generate_qualities_where_queue_unavailable_should_mark_failed_for_a_retry(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        with (
            patch.object(tasks.generate_track_qualities_task, "delay", side_effect=ConnectionError("broker down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                "/portal/recitation-tracks/generate-qualities/",
                {"track_ids": [self.source.id], "bitrates_kbps": [64]},
                format="json",
            )

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.source.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.source.generation_status)
        self.assertEqual("queue_unavailable", self.source.generation_error)

    def test_generate_qualities_where_track_is_a_copy_should_return_track_not_found(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.post(
            "/portal/recitation-tracks/generate-qualities/", {"track_ids": [self.copy.id]}, format="json"
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("track_not_found", response.json()["error_name"])

    def test_generate_qualities_where_job_in_progress_should_skip_it(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        RecitationSurahTrack.objects.filter(pk=self.source.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.RUNNING
        )

        # Act
        with patch.object(tasks.generate_track_qualities_task, "delay") as generate:
            response = self.client.post(
                "/portal/recitation-tracks/generate-qualities/", {"track_ids": [self.source.id]}, format="json"
            )

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual({"queued": 0, "skipped_in_progress": 1}, response.json())
        generate.assert_not_called()

    def _interrupt_source_job(self):
        """The source's job has been "running" since before the stale limit: its worker was stopped."""
        RecitationSurahTrack.objects.filter(pk=self.source.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.RUNNING,
            generation_error="",
            updated_at=timezone.now() - GENERATION_STALE_AFTER - timedelta(minutes=1),
        )

    def test_generate_qualities_where_running_job_interrupted_should_requeue_it(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self._interrupt_source_job()

        # Act
        with (
            patch.object(tasks.generate_track_qualities_task, "delay") as generate,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(
                "/portal/recitation-tracks/generate-qualities/", {"track_ids": [self.source.id]}, format="json"
            )

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual({"queued": 1, "skipped_in_progress": 0}, response.json())
        generate.assert_called_once_with(self.source.id)

    def test_list_tracks_and_qualities_where_running_job_interrupted_should_report_it_failed(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        self._interrupt_source_job()

        # Act
        tracks = self.client.get(f"/portal/recitations/{self.asset.slug}/recitation-tracks/")
        qualities = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/")

        # Assert
        self.assertEqual(200, tracks.status_code, tracks.content)
        row = tracks.json()["results"][0]
        self.assertEqual("failed", row["generation_status"])
        self.assertEqual("Making the copies of Al-Fatihah was interrupted. Try again.", row["generation_error"])
        quality_row = next(q for q in qualities.json() if q["id"] == self.quality.id)
        self.assertEqual(1, quality_row["failed_generation_tracks_count"])
        self.assertEqual(0, quality_row["generating_tracks_count"])

    def test_list_tracks_where_quality_generated_should_return_generation_fields(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        source_resp = self.client.get(f"/portal/recitations/{self.asset.slug}/recitation-tracks/")
        copy_resp = self.client.get(
            f"/portal/recitations/{self.asset.slug}/recitation-tracks/?quality={self.generated_quality.slug}"
        )

        # Assert
        self.assertEqual(200, source_resp.status_code, source_resp.content)
        source_row = source_resp.json()["results"][0]
        self.assertEqual("failed", source_row["generation_status"])
        self.assertEqual("ffmpeg could not process the audio file of Al-Fatihah.", source_row["generation_error"])
        copy_row = copy_resp.json()["results"][0]
        self.assertEqual(self.source.id, copy_row["generated_from_id"])
        self.assertEqual(64, copy_row["bitrate_kbps"])

    def test_list_tracks_where_reader_arabic_should_name_the_surah_in_arabic(self):
        # Arrange
        self.authenticate_user(self.staff_user, language="ar")
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/recitation-tracks/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        message = response.json()["results"][0]["generation_error"]
        self.assertIn("الفاتحة", message)
        self.assertNotIn("Al-Fatihah", message)

    def test_list_qualities_where_generated_should_label_it_and_count_failures(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)

        # Act
        with CaptureQueriesContext(connection) as queries:
            response = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        rows = {row["id"]: row for row in response.json()}
        self.assertEqual(self.quality.id, rows[self.generated_quality.id]["generated_from_id"])
        self.assertEqual(64, rows[self.generated_quality.id]["generated_bitrate_kbps"])
        self.assertIsNone(rows[self.quality.id]["generated_from_id"])
        self.assertEqual(1, rows[self.quality.id]["failed_generation_tracks_count"])
        self.assertLessEqual(len(queries), 12)

    def test_list_qualities_should_return_the_highest_uploaded_bitrate_of_a_source_quality(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        RecitationSurahTrack.objects.filter(pk=self.source.pk).update(bitrate_kbps=64)
        for surah_number, bitrate in ((2, 128), (3, 96)):
            baker.make(
                RecitationSurahTrack,
                asset=self.asset,
                quality=self.quality,
                surah_number=surah_number,
                audio_file=f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/{surah_number:03}.mp3",
                bitrate_kbps=bitrate,
            )
        # A published row of a version does not count: only the draft being edited does.
        baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.quality,
            surah_number=4,
            audio_file="uploads/old/004.mp3",
            bitrate_kbps=320,
            is_published=True,
        )

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        rows = {row["id"]: row for row in response.json()}
        self.assertEqual(128, rows[self.quality.id]["source_bitrate_kbps"])
        self.assertIsNone(rows[self.generated_quality.id]["source_bitrate_kbps"])

    def test_list_qualities_where_an_upload_is_unmeasured_should_return_no_source_bitrate(self):
        # Arrange: one uploaded track not measured yet might be above the measured ones.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.quality,
            surah_number=5,
            audio_file=f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/005.mp3",
            bitrate_kbps=None,
        )

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        rows = {row["id"]: row for row in response.json()}
        self.assertIsNone(rows[self.quality.id]["source_bitrate_kbps"])

    def test_list_qualities_where_an_upload_stored_zero_kbps_should_return_no_source_bitrate(self):
        # Arrange: an older probe stored 0 for a file it could not measure.
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_READ_RECITATION)
        RecitationSurahTrack.objects.filter(pk=self.source.pk).update(bitrate_kbps=0)

        # Act
        response = self.client.get(f"/portal/recitations/{self.asset.slug}/qualities/")

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        rows = {row["id"]: row for row in response.json()}
        self.assertIsNone(rows[self.quality.id]["source_bitrate_kbps"])

    def test_patch_quality_should_return_its_source_bitrate_and_timing_levels(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        RecitationSurahTrack.objects.filter(quality=self.quality, is_published=False).exclude(audio_file="").update(
            bitrate_kbps=128
        )

        # Act
        response = self.client.patch(
            f"/portal/recitations/{self.asset.slug}/qualities/{self.quality.slug}/",
            {"name_en": "Renamed"},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("Renamed", response.json()["name_en"])
        self.assertEqual(128, response.json()["source_bitrate_kbps"])

    def test_patch_recitation_where_generation_defaults_given_should_store_them(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.patch(
            f"/portal/recitations/{self.asset.slug}/",
            {"generate_lower_qualities": True, "generated_bitrates_kbps": [32, 128]},
            format="json",
        )

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertTrue(response.json()["generate_lower_qualities"])
        self.assertEqual([128, 32], response.json()["generated_bitrates_kbps"])
        nested = {q["id"]: q for q in response.json()["qualities"]}
        self.assertEqual(64, nested[self.generated_quality.id]["generated_bitrate_kbps"])

    def test_patch_recitation_where_bitrate_unsupported_should_return_invalid_bitrate(self):
        # Arrange
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response = self.client.patch(
            f"/portal/recitations/{self.asset.slug}/", {"generated_bitrates_kbps": [100]}, format="json"
        )

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_bitrate", response.json()["error_name"])


class GeneratedQualityExportTest(GeneratedQualitiesFixtures):
    def test_sync_json_where_quality_generated_should_export_the_tracks_audio_fields(self):
        # Arrange: the export holds the published rows (B40), which carry no link to the source track.
        baker_served_track(
            asset=self.asset,
            quality=self.generated_quality,
            surah_number=1,
            duration_ms=5_000,
            audio_file=self.copy.audio_file.name,
            bitrate_kbps=64,
            sha256="c" * 64,
            sample_rate_hz=44_100,
            channels=2,
        )

        # Act
        version, _filename = sync_asset_recitations_json_file(
            asset_id=self.asset.id, quality_id=self.generated_quality.id
        )
        with version.file_url.open("rb") as fh:
            payload = json.loads(fh.read().decode())

        # Assert
        self.assertEqual(1, len(payload))
        row = payload[0]
        self.assertTrue(row["generated"])
        self.assertEqual(64, row["bitrate_kbps"])
        self.assertEqual("c" * 64, row["sha256"])
        self.assertEqual(44_100, row["sample_rate_hz"])
        self.assertEqual(2, row["channels"])


class GenerateForQualityAPITest(GeneratedQualitiesFixtures):
    """POST recitations/{slug}/qualities/{quality_slug}/generate-lower-qualities/ (inherits the fixtures)."""

    def setUp(self):
        super().setUp()
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        # self.source (surah 1) already has a 64 kbps copy.
        self.no_copies = self._source(2, bitrate_kbps=128)
        self.low_bitrate = self._source(3, bitrate_kbps=48)

    def _source(self, surah_number, **fields):
        fields.setdefault(
            "audio_file", f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/{surah_number:03}.mp3"
        )
        return baker.make(
            RecitationSurahTrack,
            asset=self.asset,
            quality=self.quality,
            surah_number=surah_number,
            duration_ms=5_000,
            **fields,
        )

    def _url(self, quality_slug=None):
        return (
            f"/portal/recitations/{self.asset.slug}/qualities/{quality_slug or self.quality.slug}"
            "/generate-lower-qualities/"
        )

    def _post(self, body, quality_slug=None):
        with (
            patch.object(tasks.generate_track_qualities_task, "delay") as generate,
            self.captureOnCommitCallbacks(execute=True),
        ):
            response = self.client.post(self._url(quality_slug), body, format="json")
        return response, generate

    def test_generate_for_quality_should_queue_only_tracks_missing_a_copy_and_skip_upscales(self):
        # Act
        response, generate = self._post({"bitrates_kbps": [64]})

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual(
            {"queued": 1, "skipped_in_progress": 0, "skipped_existing": 1, "skipped_upscale": 1, "dry_run": False},
            response.json(),
        )
        generate.assert_called_once_with(self.no_copies.id)
        self.no_copies.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, self.no_copies.generation_status)
        self.assertEqual([64], self.no_copies.generation_bitrates_kbps)

    def test_generate_for_quality_should_request_only_the_missing_bitrates_of_each_track(self):
        # Act
        response, generate = self._post({"bitrates_kbps": [64, 32]})

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual(3, response.json()["queued"])
        self.assertCountEqual(
            [self.source.id, self.no_copies.id, self.low_bitrate.id], [c.args[0] for c in generate.call_args_list]
        )
        expected = {self.source.id: [32], self.no_copies.id: [64, 32], self.low_bitrate.id: [32]}
        for track_id, bitrates in expected.items():
            self.assertEqual(bitrates, RecitationSurahTrack.objects.get(pk=track_id).generation_bitrates_kbps)

    def test_generate_for_quality_where_run_twice_should_not_queue_duplicates(self):
        # Arrange
        self._post({"bitrates_kbps": [64]})

        # Act
        response, generate = self._post({"bitrates_kbps": [64]})

        # Assert
        self.assertEqual(202, response.status_code, response.content)
        self.assertEqual(0, response.json()["queued"])
        self.assertEqual(1, response.json()["skipped_in_progress"])
        generate.assert_not_called()

    def test_generate_for_quality_where_dry_run_should_count_without_queuing(self):
        # Act
        response, generate = self._post({"bitrates_kbps": [64], "dry_run": True})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(
            {"queued": 1, "skipped_in_progress": 0, "skipped_existing": 1, "skipped_upscale": 1, "dry_run": True},
            response.json(),
        )
        generate.assert_not_called()
        self.no_copies.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.NONE, self.no_copies.generation_status)

    def test_generate_for_quality_should_ignore_tracks_without_audio_and_skip_jobs_in_progress(self):
        # Arrange
        self._source(4, audio_file="")
        RecitationSurahTrack.objects.filter(pk=self.no_copies.pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.RUNNING
        )

        # Act
        response, generate = self._post({"bitrates_kbps": [64]})

        # Assert
        self.assertEqual(
            {"queued": 0, "skipped_in_progress": 1, "skipped_existing": 1, "skipped_upscale": 1, "dry_run": False},
            response.json(),
        )
        generate.assert_not_called()

    def test_generate_for_quality_where_quality_generated_should_return_generated_quality_read_only(self):
        # Act
        response, _ = self._post({"bitrates_kbps": [32]}, quality_slug=self.generated_quality.slug)

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("generated_quality_read_only", response.json()["error_name"])

    def test_generate_for_quality_where_bitrate_unsupported_should_return_invalid_bitrate(self):
        # Act
        response, _ = self._post({"bitrates_kbps": [100]})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_bitrate", response.json()["error_name"])

    def test_generate_for_quality_where_bitrate_not_below_any_track_should_return_invalid_bitrate(self):
        # Arrange: every uploaded track is measured, the highest at 128 kbps.
        RecitationSurahTrack.objects.filter(pk=self.source.pk).update(bitrate_kbps=96)

        # Act
        response, generate = self._post({"bitrates_kbps": [64, 128]})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("invalid_bitrate", response.json()["error_name"])
        generate.assert_not_called()
        self.no_copies.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.NONE, self.no_copies.generation_status)

    def test_generate_for_quality_where_no_track_measured_should_allow_any_bitrate(self):
        # Arrange
        RecitationSurahTrack.objects.filter(quality=self.quality).update(bitrate_kbps=None)

        # Act
        response, _ = self._post({"bitrates_kbps": [192], "dry_run": True})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual(3, response.json()["queued"])

    def test_generate_for_quality_where_a_track_is_unmeasured_should_allow_any_bitrate(self):
        # Arrange: the measured tracks top out at 128 kbps, but one file is not measured yet.
        RecitationSurahTrack.objects.filter(pk=self.no_copies.pk).update(bitrate_kbps=None)

        # Act
        response, _ = self._post({"bitrates_kbps": [192], "dry_run": True})

        # Assert
        self.assertEqual(200, response.status_code, response.content)

    def test_generate_for_quality_where_quality_unknown_should_return_quality_not_found(self):
        # Act
        response, _ = self._post({"bitrates_kbps": [64]}, quality_slug="no-such-quality")

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        self.assertEqual("quality_not_found", response.json()["error_name"])

    def test_generate_for_quality_where_recitation_of_another_publisher_should_return_recitation_not_found(self):
        # Arrange
        member = User.objects.create_user(email="genq-member@example.com", name="Member", is_staff=False)
        self.authenticate_user(member)
        self.give_permission(member, PermissionChoice.PORTAL_UPDATE_RECITATION)

        # Act
        response, generate = self._post({"bitrates_kbps": [64]})

        # Assert
        self.assertEqual(404, response.status_code, response.content)
        generate.assert_not_called()

    def test_generate_for_quality_query_count_should_not_grow_with_tracks(self):
        # Arrange
        with CaptureQueriesContext(connection) as small:
            self._post({"bitrates_kbps": [32], "dry_run": True})
        for surah_number in range(5, 15):
            self._source(surah_number, bitrate_kbps=128)

        # Act
        with CaptureQueriesContext(connection) as large:
            response, _ = self._post({"bitrates_kbps": [32], "dry_run": True})

        # Assert
        self.assertEqual(13, response.json()["queued"])
        self.assertEqual(len(small), len(large))


class GeneratedQualityStateAPITest(GeneratedQualitiesFixtures):
    """A generated quality follows its source quality's visibility (QUESTIONS 222)."""

    def setUp(self):
        super().setUp()
        self.authenticate_user(self.staff_user)
        self.give_permission(self.staff_user, PermissionChoice.PORTAL_UPDATE_RECITATION)
        self.echo = RecitationQuality.objects.create(asset=self.asset, name="Echo", name_en="Echo")
        self.echo_64 = RecitationQuality.objects.create(
            asset=self.asset, name="Echo 64", name_en="Echo 64", generated_from=self.echo, generated_bitrate_kbps=64
        )

    def _patch(self, quality, body):
        return self.client.patch(
            f"/portal/recitations/{self.asset.slug}/qualities/{quality.slug}/", body, format="json"
        )

    def test_patch_source_visibility_should_hide_and_show_its_generated_qualities(self):
        # Act
        hidden = self._patch(self.echo, {"is_visible": False})
        self.echo_64.refresh_from_db()
        hidden_copy = self.echo_64.is_visible
        shown = self._patch(self.echo, {"is_visible": True})
        self.echo_64.refresh_from_db()

        # Assert
        self.assertEqual(200, hidden.status_code, hidden.content)
        self.assertEqual(200, shown.status_code, shown.content)
        self.assertFalse(hidden_copy)
        self.assertTrue(self.echo_64.is_visible)

    def test_patch_generated_quality_visibility_should_return_generated_quality_read_only(self):
        # Act
        response = self._patch(self.echo_64, {"is_visible": False})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("generated_quality_read_only", response.json()["error_name"])
        self.echo_64.refresh_from_db()
        self.assertTrue(self.echo_64.is_visible)

    def test_patch_generated_quality_as_default_should_return_generated_quality_read_only(self):
        # Act
        response = self._patch(self.echo_64, {"is_default": True})

        # Assert
        self.assertEqual(400, response.status_code, response.content)
        self.assertEqual("generated_quality_read_only", response.json()["error_name"])

    def test_patch_generated_quality_name_should_still_be_allowed(self):
        # Act
        response = self._patch(self.echo_64, {"name_en": "Echo, small"})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.assertEqual("Echo, small", response.json()["name_en"])

    def test_rename_where_copy_hidden_meanwhile_should_not_make_it_visible_again(self):
        # Arrange: the copy was read while visible, then its source was hidden.
        loaded = RecitationQuality.objects.get(pk=self.echo_64.pk)
        RecitationQuality.objects.filter(pk=self.echo_64.pk).update(is_visible=False)

        # Act
        RecitationQualityRepository().update_quality(loaded, {"name": "Echo, small", "name_en": "Echo, small"})

        # Assert
        self.echo_64.refresh_from_db()
        self.assertFalse(self.echo_64.is_visible)
        self.assertEqual("Echo, small", self.echo_64.name_en)

    def test_patch_source_name_and_visibility_together_should_save_and_propagate_both(self):
        # Act
        response = self._patch(self.echo, {"name_en": "Echo, renamed", "is_visible": False})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        self.echo.refresh_from_db()
        self.echo_64.refresh_from_db()
        self.assertEqual("Echo, renamed", self.echo.name_en)
        self.assertFalse(self.echo.is_visible)
        self.assertFalse(self.echo_64.is_visible)

    def test_generated_quality_created_from_hidden_source_should_start_hidden(self):
        # Arrange
        RecitationQuality.objects.filter(pk=self.echo.pk).update(is_visible=False)
        self.echo.refresh_from_db()

        # Act
        created = RecitationGeneratedTrackRepository().get_or_create_generated_quality(
            self.echo, 32, ("صدى 32", "Echo 32")
        )

        # Assert
        self.assertFalse(created.is_visible)

    def test_generated_quality_created_should_lock_its_source_quality(self):
        # Arrange: a source visibility change takes the same lock, so neither can miss the other.
        quality_table = RecitationQuality._meta.db_table

        # Act
        with CaptureQueriesContext(connection) as ctx:
            RecitationGeneratedTrackRepository().get_or_create_generated_quality(self.echo, 32, ("صدى 32", "Echo 32"))

        # Assert
        locks = [q["sql"] for q in ctx.captured_queries if "FOR UPDATE" in q["sql"] and quality_table in q["sql"]]
        self.assertEqual(1, len(locks), locks)

    def test_patch_source_visibility_should_lock_the_source_before_updating_its_copies(self):
        # Arrange
        quality_table = RecitationQuality._meta.db_table

        # Act
        with CaptureQueriesContext(connection) as ctx:
            response = self._patch(self.echo, {"is_visible": False})

        # Assert
        self.assertEqual(200, response.status_code, response.content)
        sqls = [q["sql"] for q in ctx.captured_queries]
        lock_at = next((i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql and quality_table in sql), None)
        update_at = next(i for i, sql in enumerate(sqls) if sql.startswith("UPDATE") and quality_table in sql)
        self.assertIsNotNone(lock_at, "the source quality was not locked")
        self.assertLess(lock_at, update_at)
