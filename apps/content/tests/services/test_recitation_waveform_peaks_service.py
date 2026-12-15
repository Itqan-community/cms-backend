from __future__ import annotations

from array import array
import hashlib
from io import BytesIO, StringIO
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.db.models.fields.files import FieldFile
from django.test import override_settings
from model_bakery import baker

from apps.content.management.commands import compute_waveform_peaks
from apps.content.models import Asset, CategoryChoice, RecitationQuality, RecitationSurahTrack, Reciter, Riwayah
from apps.content.services.admin import recitation_waveform_peaks_service
from apps.content.services.admin.recitation_waveform_peaks_service import (
    RecitationWaveformPeaksService,
    reduce_pcm_to_peaks,
)
from apps.content.tasks import compute_track_waveform_peaks_task, sync_recitations_json_task
from apps.content.tests.ffmpeg import ffmpeg_failing_with_non_utf8_stderr
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase

_PROBE_JSON = json.dumps(
    {"streams": [{"bit_rate": "128000", "sample_rate": "44100", "channels": 2, "duration": "5.0"}], "format": {}}
)


def _pcm(samples: list[int]) -> bytes:
    data = array("h", samples)
    return data.tobytes()


class _TrickleReader:
    """A reader that hands back a few bytes per call, splitting samples and buckets."""

    def __init__(self, data: bytes, step: int) -> None:
        self._data = data
        self._step = step

    def read(self, size: int = -1) -> bytes:
        chunk, self._data = self._data[: self._step], self._data[self._step :]
        return chunk


class TestReducePcmToPeaks(BaseTestCase):
    def test_reduce_pcm_to_peaks_where_full_and_short_buckets_should_return_int8_min_max_pairs(self):
        # Arrange
        pcm = BytesIO(_pcm([100, -200, 300, 0, 32767, -32768, 5, 5, 256]))

        # Act
        peaks = reduce_pcm_to_peaks(pcm, samples_per_bucket=4)

        # Assert
        self.assertEqual(array("b", [-1, 1, -128, 127, 0, 1]).tobytes(), peaks)

    def test_reduce_pcm_to_peaks_where_reads_split_samples_should_match_a_single_read(self):
        # Arrange
        samples = [((i * 7919) % 65536) - 32768 for i in range(1_001)]
        expected = reduce_pcm_to_peaks(BytesIO(_pcm(samples)), samples_per_bucket=10)

        # Act
        peaks = reduce_pcm_to_peaks(_TrickleReader(_pcm(samples), step=3), samples_per_bucket=10)

        # Assert
        self.assertEqual(expected, peaks)
        self.assertEqual(101 * 2, len(peaks))

    def test_reduce_pcm_to_peaks_where_input_empty_should_return_no_peaks(self):
        # Arrange
        pcm = BytesIO(b"")

        # Act
        peaks = reduce_pcm_to_peaks(pcm)

        # Assert
        self.assertEqual(b"", peaks)


class TestRecitationWaveformPeaksService(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter", slug="test-reciter"),
            riwayah=baker.make(Riwayah, name="Test Riwayah"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.track = RecitationSurahTrack.objects.create(
            asset=self.asset,
            quality=self.quality,
            surah_number=2,
            audio_file=SimpleUploadedFile("002.mp3", b"source-mp3"),
            duration_ms=5000,
        )
        self.service = RecitationWaveformPeaksService()

    @staticmethod
    def _fake_ffmpeg(samples: list[int], probe_ok: bool = True):
        def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
            if cmd[0] == "ffprobe":
                if not probe_ok:
                    return subprocess.CompletedProcess(args=cmd, returncode=1, stdout="", stderr="bad")
                return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=_PROBE_JSON, stderr="")
            Path(cmd[-1]).write_bytes(_pcm(samples))
            return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="", stderr="")

        return run

    def test_compute_for_track_should_store_the_audio_fields_of_the_upload(self):
        # Act
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)):
            self.service.compute_for_track(self.track.id)

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(128, self.track.bitrate_kbps)
        self.assertEqual(44_100, self.track.sample_rate_hz)
        self.assertEqual(2, self.track.channels)
        self.assertEqual(hashlib.sha256(b"source-mp3").hexdigest(), self.track.sha256)
        self.assertTrue(self.track.waveform_peaks.name)

    def test_compute_for_track_where_audio_fields_change_should_rebuild_the_quality_export(self):
        # Act
        with (
            self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)),
            patch.object(sync_recitations_json_task, "delay") as rebuild,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.compute_for_track(self.track.id, audio_fields_only=True)

        # Assert
        rebuild.assert_called_once_with(asset_id=self.asset.id, quality_id=self.quality.id)

    def test_compute_for_track_where_audio_fields_unchanged_should_not_rebuild_the_export(self):
        # Arrange
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)):
            self.service.compute_for_track(self.track.id, audio_fields_only=True)

        # Act
        with (
            self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)),
            patch.object(sync_recitations_json_task, "delay") as rebuild,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.compute_for_track(self.track.id, audio_fields_only=True)

        # Assert
        rebuild.assert_not_called()

    def test_compute_for_track_where_ffprobe_fails_should_still_store_the_peaks(self):
        # Act
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80, probe_ok=False)):
            result = self.service.compute_for_track(self.track.id)

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(1, result["peaks_bytes"] // 2)
        self.assertIsNone(self.track.bitrate_kbps)
        self.assertEqual("", self.track.sha256)

    def test_compute_for_track_where_audio_fields_only_and_ffprobe_fails_should_raise(self):
        # Act / Assert: measuring is all this job does, so a failed probe fails the job.
        with (
            self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80, probe_ok=False)),
            self.assertRaises(ItqanError),
        ):
            self.service.compute_for_track(self.track.id, audio_fields_only=True)

    def test_compute_for_track_where_audio_fields_only_should_skip_the_waveform(self):
        # Act
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)) as mock_run:
            result = self.service.compute_for_track(self.track.id, audio_fields_only=True)

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(["ffprobe"], [c.args[0][0] for c in mock_run.call_args_list])
        self.assertFalse(self.track.waveform_peaks)
        self.assertEqual(128, self.track.bitrate_kbps)
        self.assertEqual({"track_id": self.track.id, "asset_id": self.asset.id, "peaks_bytes": 0}, result)

    def test_compute_for_track_where_audio_fields_change_should_clear_the_cached_track_responses(self):
        # Arrange: a public response cached before the file was measured.
        from django.core.cache import cache

        from apps.content.cache import recitation_tracks_cache_key

        cache.set(recitation_tracks_cache_key(self.asset.id), "meta")

        # Act
        with (
            self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)),
            patch("apps.content.tasks.sync_recitations_json_task.delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.compute_for_track(self.track.id, audio_fields_only=True)

        # Assert
        self.assertIsNone(cache.get(recitation_tracks_cache_key(self.asset.id)))

    def _patch_ffmpeg(self, **kwargs):
        return patch.object(recitation_waveform_peaks_service.subprocess, subprocess.run.__name__, **kwargs)

    def test_compute_for_track_where_ffmpeg_succeeds_should_store_peaks_next_to_the_track(self):
        # Arrange
        samples = [256] * 80 + [-512] * 80 + [0] * 40

        # Act
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg(samples)) as mock_run:
            result = self.service.compute_for_track(self.track.id)

        # Assert
        self.track.refresh_from_db()
        expected_name = f"uploads/assets/{self.asset.id}/recitations/{self.quality.id}/002/waveform_peaks.bin"
        self.assertEqual(expected_name, self.track.waveform_peaks.name)
        with self.track.waveform_peaks.open("rb") as stored:
            self.assertEqual(array("b", [0, 1, -2, 0, 0, 0]).tobytes(), stored.read())
        self.assertEqual({"track_id": self.track.id, "asset_id": self.asset.id, "peaks_bytes": 6}, result)
        cmd = mock_run.call_args.args[0]
        self.assertEqual("ffmpeg", cmd[0])
        self.assertIn("-ac", cmd)
        self.assertEqual("1", cmd[cmd.index("-ac") + 1])
        self.assertEqual("8000", cmd[cmd.index("-ar") + 1])
        self.assertEqual("s16le", cmd[cmd.index("-f") + 1])

    def test_compute_for_track_where_peaks_exist_should_replace_the_stored_file(self):
        # Arrange
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg([256] * 80)):
            self.service.compute_for_track(self.track.id)
        self.track.refresh_from_db()
        first_name = self.track.waveform_peaks.name

        # Act
        with self._patch_ffmpeg(side_effect=self._fake_ffmpeg([-32768] * 80)):
            self.service.compute_for_track(self.track.id)

        # Assert
        self.track.refresh_from_db()
        with self.track.waveform_peaks.open("rb") as stored:
            self.assertEqual(array("b", [-128, 0]).tobytes(), stored.read())
        # Storage that overwrites keeps the name; storage that renames must not leave the old file behind.
        if self.track.waveform_peaks.name != first_name:
            self.assertFalse(self.track.waveform_peaks.storage.exists(first_name))

    def test_compute_for_track_where_track_missing_should_raise_track_not_found(self):
        # Arrange
        missing_id = self.track.id + 1_000

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self.service.compute_for_track(missing_id)

        # Assert
        self.assertEqual("track_not_found", ctx.exception.error_name)

    def test_compute_for_track_where_ffmpeg_missing_should_raise_ffmpeg_unavailable(self):
        # Arrange
        missing_binary = FileNotFoundError("ffmpeg")

        # Act
        with self._patch_ffmpeg(side_effect=missing_binary), self.assertRaises(ItqanError) as ctx:
            self.service.compute_for_track(self.track.id)

        # Assert
        self.assertEqual("ffmpeg_unavailable", ctx.exception.error_name)
        self.track.refresh_from_db()
        self.assertFalse(self.track.waveform_peaks)

    def test_compute_for_track_where_ffmpeg_fails_should_raise_waveform_failed(self):
        # Arrange
        failed = subprocess.CompletedProcess(args=["ffmpeg"], returncode=1, stdout="", stderr="Invalid data")

        # Act
        with self._patch_ffmpeg(return_value=failed), self.assertRaises(ItqanError) as ctx:
            self.service.compute_for_track(self.track.id)

        # Assert
        self.assertEqual("waveform_failed", ctx.exception.error_name)
        self.track.refresh_from_db()
        self.assertFalse(self.track.waveform_peaks)

    def test_compute_for_track_where_ffmpeg_stderr_is_not_utf8_should_raise_waveform_failed(self):
        # Arrange
        side_effect = ffmpeg_failing_with_non_utf8_stderr

        # Act
        with self._patch_ffmpeg(side_effect=side_effect), self.assertRaises(ItqanError) as ctx:
            self.service.compute_for_track(self.track.id)

        # Assert
        self.assertEqual("waveform_failed", ctx.exception.error_name)

    def test_compute_for_track_where_ffmpeg_times_out_should_raise_waveform_failed(self):
        # Arrange
        timeout = subprocess.TimeoutExpired(cmd="ffmpeg", timeout=1)

        # Act
        with self._patch_ffmpeg(side_effect=timeout), self.assertRaises(ItqanError) as ctx:
            self.service.compute_for_track(self.track.id)

        # Assert
        self.assertEqual("waveform_failed", ctx.exception.error_name)

    def test_compute_for_track_where_audio_unreadable_should_raise_storage_error(self):
        # Arrange
        read_error = OSError("storage down")

        # Act
        with (
            patch.object(FieldFile, FieldFile.open.__name__, side_effect=read_error),
            self._patch_ffmpeg() as mock_run,
            self.assertRaises(ItqanError) as ctx,
        ):
            self.service.compute_for_track(self.track.id)

        # Assert
        self.assertEqual("storage_error", ctx.exception.error_name)
        mock_run.assert_not_called()

    def test_compute_for_track_where_source_audio_missing_should_raise_source_audio_missing(self):
        # Arrange
        missing = FileNotFoundError("File does not exist: media/uploads/assets/13/recitations/003.mp3")

        # Act
        with (
            patch.object(FieldFile, FieldFile.open.__name__, side_effect=missing),
            self._patch_ffmpeg() as mock_run,
            self.assertRaises(ItqanError) as ctx,
        ):
            self.service.compute_for_track(self.track.id)

        # Assert
        self.assertEqual("source_audio_missing", ctx.exception.error_name)
        mock_run.assert_not_called()


@override_settings(CELERY_TASK_EAGER_PROPAGATES=False)
class TestComputeTrackWaveformPeaksTask(BaseTestCase):
    def _patch_service(self, **kwargs):
        return patch.object(
            RecitationWaveformPeaksService, RecitationWaveformPeaksService.compute_for_track.__name__, **kwargs
        )

    def test_compute_track_waveform_peaks_task_where_service_succeeds_should_return_result(self):
        # Arrange
        payload = {"track_id": 1, "asset_id": 2, "peaks_bytes": 6}

        # Act
        with self._patch_service(return_value=payload):
            result = compute_track_waveform_peaks_task.apply(args=[1], throw=False)

        # Assert
        self.assertEqual(payload, result.result)

    def test_compute_track_waveform_peaks_task_where_storage_error_persists_should_retry_three_times(self):
        # Arrange
        error = ItqanError(error_name="storage_error", message="down", status_code=503)

        # Act
        with self._patch_service(side_effect=error) as mock_compute:
            result = compute_track_waveform_peaks_task.apply(args=[1], throw=False)

        # Assert
        self.assertEqual(4, mock_compute.call_count)
        self.assertIsNone(result.result)

    def test_compute_track_waveform_peaks_task_where_storage_error_is_transient_should_succeed_on_retry(self):
        # Arrange
        error = ItqanError(error_name="storage_error", message="down", status_code=503)
        payload = {"track_id": 1, "asset_id": 2, "peaks_bytes": 6}

        # Act
        with self._patch_service(side_effect=[error, payload]) as mock_compute:
            result = compute_track_waveform_peaks_task.apply(args=[1], throw=False)

        # Assert
        self.assertEqual(2, mock_compute.call_count)
        self.assertEqual(payload, result.result)

    def test_compute_track_waveform_peaks_task_where_source_audio_missing_should_skip_with_a_warning(self):
        # Arrange
        error = ItqanError(error_name="source_audio_missing", message="gone", status_code=404)

        # Act
        with (
            self._patch_service(side_effect=error) as mock_compute,
            self.assertLogs("apps.content.tasks", level="INFO") as logs,
        ):
            result = compute_track_waveform_peaks_task.apply(args=[1], throw=False)

        # Assert
        self.assertEqual(1, mock_compute.call_count)
        self.assertIsNone(result.result)
        self.assertNotIn("ERROR", [record.levelname for record in logs.records])

    def test_compute_track_waveform_peaks_task_where_permanent_failure_should_not_retry_or_raise(self):
        for error_name in ("track_not_found", "ffmpeg_unavailable", "waveform_failed"):
            with self.subTest(error_name=error_name):
                # Arrange
                error = ItqanError(error_name=error_name, message="x", status_code=500)

                # Act
                with self._patch_service(side_effect=error) as mock_compute:
                    result = compute_track_waveform_peaks_task.apply(args=[1], throw=False)

                # Assert
                self.assertTrue(result.successful())
                self.assertIsNone(result.result)
                mock_compute.assert_called_once_with(1, audio_fields_only=False)


class TestComputeWaveformPeaksCommand(BaseTestCase):
    def setUp(self) -> None:
        asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter", slug="test-reciter"),
            riwayah=baker.make(Riwayah, name="Test Riwayah"),
        )
        quality = RecitationQuality.objects.get(asset=asset, is_default=True)
        self.without_peaks = baker.make(
            RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="a/001.mp3"
        )
        self.with_peaks = baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=quality,
            surah_number=2,
            audio_file="a/002.mp3",
            waveform_peaks="a/002/waveform_peaks.bin",
        )

    def _patch_delay(self):
        return patch.object(
            compute_waveform_peaks.compute_track_waveform_peaks_task,
            compute_track_waveform_peaks_task.delay.__name__,
        )

    def test_compute_waveform_peaks_where_no_options_should_queue_only_tracks_without_peaks(self):
        # Arrange
        out = StringIO()

        # Act
        with self._patch_delay() as mock_delay:
            call_command("compute_waveform_peaks", stdout=out)

        # Assert
        mock_delay.assert_called_once_with(self.without_peaks.id)

    def test_compute_waveform_peaks_where_all_should_queue_every_track(self):
        # Arrange
        out = StringIO()

        # Act
        with self._patch_delay() as mock_delay:
            call_command("compute_waveform_peaks", "--all", stdout=out)

        # Assert
        queued = sorted(c.args[0] for c in mock_delay.call_args_list)
        self.assertEqual(sorted([self.without_peaks.id, self.with_peaks.id]), queued)

    def test_compute_waveform_peaks_where_track_given_should_queue_only_that_track(self):
        # Arrange
        out = StringIO()

        # Act
        with self._patch_delay() as mock_delay:
            call_command("compute_waveform_peaks", "--track", str(self.with_peaks.id), stdout=out)

        # Assert
        mock_delay.assert_called_once_with(self.with_peaks.id)

    def test_compute_waveform_peaks_where_audio_fields_should_queue_tracks_missing_them_without_waveforms(self):
        # Arrange
        RecitationSurahTrack.objects.filter(pk=self.with_peaks.pk).update(sha256="ab" * 32)

        # Act
        with self._patch_delay() as mock_delay:
            call_command("compute_waveform_peaks", "--audio-fields", stdout=StringIO())

        # Assert
        mock_delay.assert_called_once_with(self.without_peaks.id, audio_fields_only=True)
