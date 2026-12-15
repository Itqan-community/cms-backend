from __future__ import annotations

from array import array
import contextlib
from datetime import timedelta
from io import StringIO
import json
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
from unittest import skipUnless
from unittest.mock import call, patch

from django.core.files.base import ContentFile
from django.core.management import call_command
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone, translation
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSentenceTiming,
    RecitationSurahTrack,
    RecitationTimingSource,
    RecitationWordTiming,
    Reciter,
    Riwayah,
)
from apps.content.repositories.generation_state import GENERATION_STALE_AFTER
from apps.content.services.admin import (
    audio_probe as audio_probe_module,
    recitation_quality_generation_service as generation_module,
)
from apps.content.services.admin.recitation_quality_generation_service import (
    DEFAULT_GENERATED_BITRATES_KBPS,
    RecitationQualityGenerationService,
    best_envelope_shift,
    file_sha256,
    generated_quality_names,
    generation_error_message,
    measure_offset_ms,
    probe_audio,
    resolve_generation_bitrates,
    transcode_mp3,
)
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_quality_resolution import resolve_quality_for_asset
from apps.content.tasks import generate_track_qualities_task, sync_recitations_json_task
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase

_SOURCE_KBPS = 128


def _fake_ffmpeg(source_kbps: int = _SOURCE_KBPS, fail_transcode: bool = False):
    """Stand-in for subprocess.run covering ffprobe, transcoding and envelope decoding."""

    def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
        if cmd[0] == "ffprobe":
            target = Path(cmd[-1])
            kbps = source_kbps if target.name == "source.mp3" else int(target.stem)
            payload = {
                "streams": [{"bit_rate": str(kbps * 1000), "sample_rate": "44100", "channels": 2, "duration": "9.5"}],
                "format": {"bit_rate": str(kbps * 1000), "duration": "9.5"},
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")
        if "libmp3lame" in cmd:
            if fail_transcode:
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Invalid data found")
            Path(cmd[-1]).write_bytes(b"mp3-" + cmd[cmd.index("-b:a") + 1].encode())
            return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
        # Envelope decode: the same tone for source and copy, so no shift.
        Path(cmd[-1]).write_bytes(array("h", [1000] * 8000).tobytes())
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")

    return run


class TestResolveGenerationBitrates(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r-genq"),
            riwayah=baker.make(Riwayah, name="Rw"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)

    def test_resolve_generation_bitrates_where_default_off_and_not_requested_should_return_empty(self):
        # Arrange
        self.asset.generate_lower_qualities = False

        # Act
        result = resolve_generation_bitrates(self.asset, self.quality)

        # Assert
        self.assertEqual([], result)

    def test_resolve_generation_bitrates_where_default_on_without_bitrates_should_use_builtin_default(self):
        # Arrange
        self.asset.generate_lower_qualities = True

        # Act
        result = resolve_generation_bitrates(self.asset, self.quality)

        # Assert
        self.assertEqual(sorted(DEFAULT_GENERATED_BITRATES_KBPS, reverse=True), result)

    def test_resolve_generation_bitrates_where_request_overrides_default_should_use_request(self):
        # Arrange
        self.asset.generate_lower_qualities = False
        self.asset.generated_bitrates_kbps = [128]

        # Act
        result = resolve_generation_bitrates(self.asset, self.quality, enabled=True, bitrates_kbps=[32, 64, 64])

        # Assert
        self.assertEqual([64, 32], result)

    def test_resolve_generation_bitrates_where_bitrate_unsupported_should_raise_invalid_bitrate(self):
        # Arrange
        bitrates = [64, 320]

        # Act
        with self.assertRaises(ItqanError) as ctx:
            resolve_generation_bitrates(self.asset, self.quality, enabled=True, bitrates_kbps=bitrates)

        # Assert
        self.assertEqual("invalid_bitrate", ctx.exception.error_name)

    def test_resolve_generation_bitrates_where_quality_generated_should_return_empty(self):
        # Arrange
        generated = RecitationQuality.objects.create(
            asset=self.asset, name="64", generated_from=self.quality, generated_bitrate_kbps=64
        )

        # Act
        result = resolve_generation_bitrates(self.asset, generated, enabled=True, bitrates_kbps=[32])

        # Assert
        self.assertEqual([], result)


class TestGenerationErrorMessage(BaseTestCase):
    def test_generation_error_message_where_language_english_should_name_the_surah(self):
        # Arrange
        error_name = "source_audio_missing"

        # Act
        with translation.override("en"):
            message = generation_error_message(error_name, 67)

        # Assert
        self.assertEqual("The audio file of Al-Mulk is missing from storage, so no copies were made.", message)

    def test_generation_error_message_where_language_arabic_should_use_the_arabic_name(self):
        # Arrange
        error_name = "unknown_code"

        # Act
        with translation.override("ar"):
            message = generation_error_message(error_name, 67)

        # Assert
        self.assertIn("الملك", message)
        self.assertNotIn("67", message)

    def test_generation_error_message_where_no_error_should_return_empty(self):
        # Arrange
        error_name = ""

        # Act
        message = generation_error_message(error_name, 67)

        # Assert
        self.assertEqual("", message)


class TestGeneratedQualityNames(BaseTestCase):
    def test_generated_quality_names_where_source_name_at_max_length_should_fit_the_column(self):
        # Arrange
        limit = RecitationQuality._meta.get_field("name").max_length
        source = RecitationQuality(name="x" * limit, name_ar="ص" * limit, name_en="E" * limit, is_default=False)

        # Act
        name_ar, name_en = generated_quality_names(source, 64)

        # Assert
        self.assertEqual(limit, len(name_ar))
        self.assertEqual(limit, len(name_en))
        self.assertTrue(name_ar.endswith("ص · 64 كيلوبت/ث"))
        self.assertTrue(name_en.endswith("E · 64 kbps"))

    def test_generated_quality_names_where_source_name_short_should_keep_it_whole(self):
        # Arrange
        source = RecitationQuality(name="Echo", name_ar="صدى", name_en="Echo", is_default=False)

        # Act
        names = generated_quality_names(source, 32)

        # Assert
        self.assertEqual(("صدى · 32 كيلوبت/ث", "Echo · 32 kbps"), names)


class TestBestEnvelopeShift(BaseTestCase):
    @staticmethod
    def _signal(n: int) -> list[float]:
        return [abs(math.sin(i / 7.0)) * 100 + (i % 13) * 3 for i in range(n)]

    def test_best_envelope_shift_where_copy_lags_should_return_positive_shift(self):
        # Arrange
        reference = self._signal(2_000)
        delayed = [0.0] * 7 + reference[:-7]

        # Act
        shift, score = best_envelope_shift(reference, delayed, max_shift=50)

        # Assert
        self.assertEqual(7, shift)
        self.assertGreater(score, 0.9)

    def test_best_envelope_shift_where_copy_leads_should_return_negative_shift(self):
        # Arrange
        reference = self._signal(2_000)
        early = reference[3:] + [0.0] * 3

        # Act
        shift, _score = best_envelope_shift(reference, early, max_shift=50)

        # Assert
        self.assertEqual(-3, shift)

    def test_best_envelope_shift_where_silent_should_return_zero(self):
        # Arrange
        silent = [0.0] * 1_000

        # Act
        result = best_envelope_shift(silent, silent, max_shift=50)

        # Assert
        self.assertEqual((0, 0.0), result)


class TestRecitationQualityGenerationService(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r-genq-svc"),
            riwayah=baker.make(Riwayah, name="Rw"),
        )
        self.quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.track = RecitationSurahTrack.objects.create(
            asset=self.asset,
            quality=self.quality,
            surah_number=112,
            audio_file=ContentFile(b"source-mp3", name="112.mp3"),
            original_filename="QR_reciter_112.mp3",
            duration_ms=9_500,
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING,
            generation_bitrates_kbps=[192, 64],
        )
        for ayah, (start, end) in enumerate([(0, 3_000), (3_000, 9_490)], start=1):
            RecitationAyahTiming.objects.create(track=self.track, ayah_key=f"112:{ayah}", start_ms=start, end_ms=end)
        RecitationWordTiming.objects.create(track=self.track, ayah_key="112:1", order=1, start_ms=100, end_ms=900)
        RecitationSentenceTiming.objects.create(
            track=self.track, index=1, start_ayah=1, end_ayah=2, start_ms=0, end_ms=9_490
        )
        RecitationTimingSource.objects.create(track=self.track, format_version=2, audio_sha256="b" * 64)
        self.service = RecitationQualityGenerationService()

    def _patch_run(self, **kwargs):
        return patch.object(audio_probe_module.subprocess, subprocess.run.__name__, **kwargs)

    def _generate(self, offset_ms: int | None = None, **fake_kwargs) -> dict:
        with self._patch_run(side_effect=_fake_ffmpeg(**fake_kwargs)), self.captureOnCommitCallbacks(execute=False):
            if offset_ms is None:
                return self.service.generate_for_track(self.track.id)
            with patch.object(generation_module, measure_offset_ms.__name__, return_value=offset_ms):
                return self.service.generate_for_track(self.track.id)

    def test_generate_for_track_where_source_is_128kbps_should_make_64_and_skip_upscale(self):
        # Arrange
        requested = self.track.generation_bitrates_kbps

        # Act
        result = self._generate()

        # Assert
        self.assertEqual([192], result["skipped"])
        self.assertEqual([64], [g["bitrate_kbps"] for g in result["generated"]])
        generated_quality = RecitationQuality.objects.get(generated_from=self.quality)
        self.assertEqual(64, generated_quality.generated_bitrate_kbps)
        self.assertEqual("64 kbps", generated_quality.name_en)
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)
        self.assertEqual(generated_quality.id, copy.quality_id)
        self.assertEqual(64, copy.bitrate_kbps)
        self.assertEqual(44_100, copy.sample_rate_hz)
        self.assertEqual(2, copy.channels)
        self.assertEqual(64, len(copy.sha256))
        self.assertEqual(9_500, copy.duration_ms)
        self.assertEqual("QR_reciter_112_64kbps.mp3", copy.original_filename)
        with copy.audio_file.open("rb") as fh:
            self.assertEqual(b"mp3-64k", fh.read())
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.DONE, self.track.generation_status)
        self.assertEqual(_SOURCE_KBPS, self.track.bitrate_kbps)
        self.assertEqual(requested, self.track.generation_bitrates_kbps)

    def test_generate_for_track_where_source_filename_at_max_length_should_shorten_the_copy_stem(self):
        # Arrange
        limit = RecitationSurahTrack._meta.get_field("original_filename").max_length
        long_name = "a" * (limit - len("_112.mp3")) + "_112.mp3"
        RecitationSurahTrack.objects.filter(pk=self.track.pk).update(original_filename=long_name)

        # Act
        result = self._generate()

        # Assert
        self.assertEqual([64], [g["bitrate_kbps"] for g in result["generated"]])
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)
        self.assertEqual(limit, len(copy.original_filename))
        self.assertTrue(copy.original_filename.endswith("a_64kbps.mp3"))

    def test_generate_for_track_where_edge_ayah_shorter_than_offset_should_keep_its_length(self):
        # Arrange: the last ayah (9_400..9_490) would be shifted past the 9_500 ms copy's end.
        RecitationAyahTiming.objects.filter(track=self.track, ayah_key="112:2").update(start_ms=9_400, end_ms=9_490)

        # Act
        self._generate(offset_ms=150)

        # Assert
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)
        last = RecitationAyahTiming.objects.get(track=copy, ayah_key="112:2")
        self.assertEqual((9_410, 9_500), (last.start_ms, last.end_ms))

    def test_generate_for_track_where_first_ayah_shorter_than_negative_offset_should_keep_its_length(self):
        # Arrange
        RecitationAyahTiming.objects.filter(track=self.track, ayah_key="112:1").update(start_ms=0, end_ms=80)

        # Act
        self._generate(offset_ms=-150)

        # Assert
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)
        first = RecitationAyahTiming.objects.get(track=copy, ayah_key="112:1")
        self.assertEqual((0, 80), (first.start_ms, first.end_ms))

    def test_generate_for_track_where_temp_dir_cannot_be_made_should_mark_failed(self):
        # Arrange
        disk_full = OSError(28, "No space left on device")

        # Act
        with (
            patch.object(generation_module.tempfile, tempfile.mkdtemp.__name__, side_effect=disk_full),
            self.assertRaises(OSError),
        ):
            self._generate()

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.track.generation_status)
        self.assertEqual("unexpected_error", self.track.generation_error)

    def test_generate_for_track_where_hashing_fails_unexpectedly_should_mark_failed(self):
        # Act
        with (
            patch.object(generation_module, file_sha256.__name__, side_effect=ValueError("bad read")),
            self.assertRaises(ValueError),
        ):
            self._generate()

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.track.generation_status)
        self.assertEqual("unexpected_error", self.track.generation_error)

    def test_generate_for_track_where_source_fields_measured_should_rebuild_the_source_export(self):
        # Act
        with (
            self._patch_run(side_effect=_fake_ffmpeg()),
            patch.object(sync_recitations_json_task, "delay") as rebuild,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.generate_for_track(self.track.id)

        # Assert
        self.assertIn(call(asset_id=self.asset.id, quality_id=self.quality.id), rebuild.call_args_list)

    def test_generate_for_track_where_offset_measured_should_shift_and_clamp_copied_timings(self):
        # Arrange
        offset_ms = 30

        # Act
        self._generate(offset_ms=offset_ms)

        # Assert
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)
        self.assertEqual(offset_ms, copy.timing_offset_ms)
        ayahs = list(
            RecitationAyahTiming.objects.filter(track=copy).order_by("ayah_key").values_list("start_ms", "end_ms")
        )
        self.assertEqual([(30, 3_030), (3_030, 9_500)], ayahs)  # 9_490 + 30 clamped to the 9_500 ms copy
        word = RecitationWordTiming.objects.get(track=copy)
        self.assertEqual((130, 930), (word.start_ms, word.end_ms))
        self.assertEqual(1, RecitationSentenceTiming.objects.filter(track=copy).count())
        self.assertEqual("b" * 64, RecitationTimingSource.objects.get(track=copy).audio_sha256)

    def test_generate_for_track_where_all_targets_at_or_above_source_should_mark_skipped(self):
        # Arrange
        self.track.generation_bitrates_kbps = [128, 192]
        self.track.save()

        # Act
        result = self._generate()

        # Assert
        self.assertEqual([], result["generated"])
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.SKIPPED, self.track.generation_status)
        self.assertFalse(RecitationQuality.objects.filter(generated_from=self.quality).exists())

    def test_generate_for_track_where_ffmpeg_fails_should_mark_failed_with_reason(self):
        # Arrange
        fake = {"fail_transcode": True}

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._generate(**fake)

        # Assert
        self.assertEqual("transcode_failed", ctx.exception.error_name)
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.track.generation_status)
        self.assertEqual("transcode_failed", self.track.generation_error)
        self.assertFalse(RecitationSurahTrack.objects.filter(generated_from=self.track).exists())

    def test_generate_for_track_where_run_twice_should_replace_the_copy(self):
        # Arrange
        self._generate()
        first = RecitationSurahTrack.objects.get(generated_from=self.track)
        self.service.repository.request_generation([self.track.id], [64])

        # Act
        self._generate(offset_ms=5)

        # Assert
        copies = RecitationSurahTrack.objects.filter(generated_from=self.track)
        self.assertEqual([first.id], [c.id for c in copies])
        self.assertEqual(5, copies[0].timing_offset_ms)
        self.assertEqual(2, RecitationAyahTiming.objects.filter(track=first).count())

    def test_generate_for_track_where_job_already_taken_should_do_nothing(self):
        # Arrange: a duplicate message for a job that already ran (or is running).
        self._generate()
        status = RecitationSurahTrack.objects.get(pk=self.track.pk).generation_status

        # Act
        with self._patch_run(side_effect=_fake_ffmpeg()) as run:
            result = self.service.generate_for_track(self.track.id)

        # Assert
        self.assertEqual([], result["generated"])
        run.assert_not_called()
        self.assertEqual(status, RecitationSurahTrack.objects.get(pk=self.track.pk).generation_status)

    def test_generate_for_track_where_audio_replaced_while_transcoding_should_store_nothing(self):
        # Arrange: a restore points the draft at other audio (and queues a new job) mid-transcode.
        def replace_audio_then_transcode(cmd, **kwargs):
            if "libmp3lame" in cmd:
                RecitationSurahTrack.objects.filter(pk=self.track.pk).update(
                    audio_file="uploads/restored.mp3",
                    generation_status=RecitationSurahTrack.GenerationStatus.PENDING,
                )
            return fake(cmd, **kwargs)

        fake = _fake_ffmpeg()

        # Act
        with self._patch_run(side_effect=replace_audio_then_transcode), self.captureOnCommitCallbacks(execute=False):
            result = self.service.generate_for_track(self.track.id)

        # Assert: no copy of the old audio, and the new job is still pending.
        self.assertEqual([], result["generated"])
        self.assertFalse(RecitationSurahTrack.objects.filter(generated_from=self.track).exists())
        self.assertEqual(
            RecitationSurahTrack.GenerationStatus.PENDING,
            RecitationSurahTrack.objects.get(pk=self.track.pk).generation_status,
        )

    def test_generate_for_track_where_storage_fails_should_name_the_claimed_file_for_the_retry(self):
        # Arrange
        from apps.content.repositories.recitation_generated_track import RecitationGeneratedTrackRepository

        claimed = self.track.audio_file.name

        # Act
        with (
            self._patch_run(side_effect=_fake_ffmpeg()),
            patch.object(
                RecitationGeneratedTrackRepository, "store_generated_track", side_effect=OSError(5, "I/O error")
            ),
            self.assertRaises(ItqanError) as ctx,
        ):
            self.service.generate_for_track(self.track.id)

        # Assert
        self.assertEqual("storage_error", ctx.exception.error_name)
        self.assertEqual({"audio_name": claimed}, ctx.exception.extra)

    def test_generate_for_track_where_copy_transaction_fails_after_storing_should_clean_up_the_file(self):
        # Arrange
        from apps.content import tasks
        from apps.content.repositories.recitation_generated_track import RecitationGeneratedTrackRepository

        # Act
        with (
            self._patch_run(side_effect=_fake_ffmpeg()),
            patch.object(RecitationGeneratedTrackRepository, "copy_timings", side_effect=RuntimeError("db down")),
            patch.object(tasks.delete_recitation_track_files_task, "delay") as cleanup,
            self.assertRaises(RuntimeError),
        ):
            self.service.generate_for_track(self.track.id)

        # Assert: the stored file is handed to the reference-checked cleanup; no row names it.
        cleanup.assert_called_once()
        (names,) = cleanup.call_args.args
        self.assertEqual(1, len(names))
        self.assertFalse(RecitationSurahTrack.objects.filter(audio_file=names[0]).exists())

    def test_generate_for_track_where_track_is_a_copy_should_do_nothing(self):
        # Arrange
        self._generate()
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)

        # Act
        with self._patch_run(side_effect=_fake_ffmpeg()) as run:
            result = self.service.generate_for_track(copy.id)

        # Assert
        self.assertEqual([], result["generated"])
        run.assert_not_called()

    def test_generate_for_track_where_copy_stored_should_queue_source_json_rebuild_and_copy_peaks_after_commit(self):
        # Arrange
        from apps.content import tasks

        # Act
        with (
            self._patch_run(side_effect=_fake_ffmpeg()),
            patch.object(tasks.sync_recitations_json_task, "delay") as sync_json,
            patch.object(tasks.compute_track_waveform_peaks_task, "delay") as peaks,
            self.captureOnCommitCallbacks(execute=True),
        ):
            self.service.generate_for_track(self.track.id)

        # Assert
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)
        # Only the source's export: the job measured the source's audio fields, which its published
        # rows share. The copy is a draft (B40): nothing served changes until it is published.
        self.assertEqual([call(asset_id=self.asset.id, quality_id=self.quality.id)], sync_json.call_args_list)
        peaks.assert_called_once_with(copy.id)

    def test_sync_timings_where_source_timings_changed_should_update_the_copy(self):
        # Arrange
        self._generate(offset_ms=10)
        RecitationAyahTiming.objects.filter(track=self.track, ayah_key="112:1").update(start_ms=500)
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            updated = self.service.sync_timings([self.track.id])

        # Assert
        self.assertEqual(1, updated)
        self.assertEqual(510, RecitationAyahTiming.objects.get(track=copy, ayah_key="112:1").start_ms)

    def test_delete_tracks_where_source_has_copies_should_delete_the_copies_too(self):
        # Arrange
        self._generate()
        copy = RecitationSurahTrack.objects.get(generated_from=self.track)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            qualities = RecitationService().delete_tracks([self.track.id])

        # Assert
        self.assertFalse(RecitationSurahTrack.objects.filter(id__in=[self.track.id, copy.id]).exists())
        self.assertFalse(RecitationAyahTiming.objects.filter(track_id=copy.id).exists())
        self.assertEqual({self.quality.id, copy.quality_id}, {q.id for q in qualities})

    def test_resolve_quality_for_asset_where_quality_generated_should_raise_read_only(self):
        # Arrange
        self._generate()
        generated_quality = RecitationQuality.objects.get(generated_from=self.quality)

        # Act
        with self.assertRaises(ItqanError) as ctx:
            resolve_quality_for_asset(self.asset.id, generated_quality.id)

        # Assert
        self.assertEqual("generated_quality_read_only", ctx.exception.error_name)

    def test_generate_track_qualities_task_where_storage_retries_exhausted_should_mark_failed(self):
        # Arrange
        storage_error = ItqanError(error_name="storage_error", message="down", status_code=503)

        # Act
        with (
            patch.object(
                RecitationQualityGenerationService,
                RecitationQualityGenerationService.generate_for_track.__name__,
                side_effect=storage_error,
            ),
            patch.object(generate_track_qualities_task, "max_retries", 0),
        ):
            result = generate_track_qualities_task.apply(args=[self.track.id]).get()

        # Assert
        self.assertIsNone(result)
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.track.generation_status)
        self.assertEqual("storage_error", self.track.generation_error)

    def _storage_failure_while_running(self, *, replaced_by_status=None):
        """The job claims the track's file, then hits a storage error. With ``replaced_by_status``,
        a restore meanwhile gave the track other audio and its own job is in that state."""

        def fail(track_id):
            claimed = RecitationSurahTrack.objects.get(pk=track_id).audio_file.name
            RecitationSurahTrack.objects.filter(pk=track_id).update(
                generation_status=RecitationSurahTrack.GenerationStatus.RUNNING
            )
            if replaced_by_status is not None:
                RecitationSurahTrack.objects.filter(pk=track_id).update(
                    audio_file="uploads/restored.mp3", generation_status=replaced_by_status
                )
            raise ItqanError(error_name="storage_error", message="down", status_code=503, extra={"audio_name": claimed})

        return patch.object(
            RecitationQualityGenerationService,
            RecitationQualityGenerationService.generate_for_track.__name__,
            side_effect=fail,
        )

    def test_generate_track_qualities_task_where_storage_retry_queued_should_put_the_job_back_to_pending(self):
        # Arrange
        from celery.exceptions import Retry

        # Act
        with (
            self._storage_failure_while_running(),
            patch.object(generate_track_qualities_task, "retry", side_effect=Retry()) as retry,
            contextlib.suppress(Retry),  # eager runs re-raise it
        ):
            generate_track_qualities_task.apply(args=[self.track.id])

        # Assert: pending (never "interrupted" while it waits in the queue) until the retry claims it.
        retry.assert_called_once()
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, self.track.generation_status)

    def test_generate_track_qualities_task_where_retry_cannot_be_queued_should_mark_failed(self):
        # Act
        with (
            self._storage_failure_while_running(),
            patch.object(generate_track_qualities_task, "retry", side_effect=ConnectionError("broker down")),
        ):
            result = generate_track_qualities_task.apply(args=[self.track.id]).get()

        # Assert
        self.assertIsNone(result)
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.track.generation_status)
        self.assertEqual("queue_unavailable", self.track.generation_error)

    def test_generate_track_qualities_task_where_audio_replaced_and_retry_queued_should_leave_the_new_job_running(
        self,
    ):
        # Arrange
        from celery.exceptions import Retry

        # Act
        with (
            self._storage_failure_while_running(replaced_by_status=RecitationSurahTrack.GenerationStatus.RUNNING),
            patch.object(generate_track_qualities_task, "retry", side_effect=Retry()),
            contextlib.suppress(Retry),
        ):
            generate_track_qualities_task.apply(args=[self.track.id])

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.RUNNING, self.track.generation_status)

    def test_generate_track_qualities_task_where_audio_replaced_and_retry_cannot_be_queued_should_leave_the_new_job_pending(
        self,
    ):
        # Act
        with (
            self._storage_failure_while_running(replaced_by_status=RecitationSurahTrack.GenerationStatus.PENDING),
            patch.object(generate_track_qualities_task, "retry", side_effect=ConnectionError("broker down")),
        ):
            generate_track_qualities_task.apply(args=[self.track.id]).get()

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, self.track.generation_status)

    def test_generate_track_qualities_task_where_audio_replaced_and_retries_exhausted_should_leave_the_new_job_running(
        self,
    ):
        # Act
        with (
            self._storage_failure_while_running(replaced_by_status=RecitationSurahTrack.GenerationStatus.RUNNING),
            patch.object(generate_track_qualities_task, "max_retries", 0),
        ):
            generate_track_qualities_task.apply(args=[self.track.id]).get()

        # Assert
        self.track.refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.RUNNING, self.track.generation_status)

    def _age_request(self, minutes: int) -> None:
        RecitationSurahTrack.objects.filter(pk=self.track.pk).update(
            updated_at=timezone.now() - timedelta(minutes=minutes)
        )

    def test_requeue_lost_generation_jobs_where_queue_empty_should_requeue_old_pending_jobs_once(self):
        # Arrange: the request committed but its message never reached the queue.
        self._age_request(30)

        # Act
        with (
            patch.object(generation_module, "transcode_queue_waiting", return_value=0),
            patch.object(generate_track_qualities_task, "delay") as delay,
        ):
            first = generation_module.requeue_lost_generation_jobs()
            second = generation_module.requeue_lost_generation_jobs()

        # Assert
        self.assertEqual((1, 0), (first, second))
        delay.assert_called_once_with(self.track.id)

    def test_requeue_lost_generation_jobs_where_jobs_wait_in_queue_or_request_is_recent_should_do_nothing(self):
        # Act
        with patch.object(generate_track_qualities_task, "delay") as delay:
            self._age_request(30)
            with patch.object(generation_module, "transcode_queue_waiting", return_value=3):
                queued = generation_module.requeue_lost_generation_jobs()
            with patch.object(generation_module, "transcode_queue_waiting", return_value=None):
                unknown = generation_module.requeue_lost_generation_jobs()
            self._age_request(2)
            with patch.object(generation_module, "transcode_queue_waiting", return_value=0):
                recent = generation_module.requeue_lost_generation_jobs()

        # Assert
        self.assertEqual((0, 0, 0), (queued, unknown, recent))
        delay.assert_not_called()


class TestGenerateLowerQualitiesCommand(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="R", slug="r-genq-cmd"),
            riwayah=baker.make(Riwayah, name="Rw"),
            generate_lower_qualities=True,
            generated_bitrates_kbps=[64],
        )
        quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.tracks = [
            baker.make(
                RecitationSurahTrack,
                asset=self.asset,
                quality=quality,
                surah_number=n,
                duration_ms=1,
                audio_file=f"uploads/assets/{self.asset.id}/recitations/{quality.id}/{n:03}.mp3",
            )
            for n in (1, 2)
        ]
        RecitationSurahTrack.objects.filter(pk=self.tracks[1].pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.DONE
        )

    def test_generate_lower_qualities_where_default_run_should_queue_unprocessed_tracks_only(self):
        # Arrange
        out = StringIO()

        # Act
        with patch.object(generate_track_qualities_task, "delay") as delay:
            call_command("generate_lower_qualities", stdout=out)

        # Assert
        delay.assert_called_once_with(self.tracks[0].id)
        self.tracks[0].refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, self.tracks[0].generation_status)
        self.assertEqual([64], self.tracks[0].generation_bitrates_kbps)

    def test_generate_lower_qualities_where_all_and_bitrates_given_should_queue_every_track(self):
        # Arrange
        out = StringIO()

        # Act
        with patch.object(generate_track_qualities_task, "delay") as delay:
            call_command(
                "generate_lower_qualities", "--asset", str(self.asset.id), "--all", "--bitrates", "48,32", stdout=out
            )

        # Assert
        self.assertEqual(2, delay.call_count)
        self.assertEqual(
            {(48, 32)},
            {tuple(t.generation_bitrates_kbps) for t in RecitationSurahTrack.objects.filter(asset=self.asset)},
        )

    def test_generate_lower_qualities_where_queue_unavailable_should_mark_failed_for_a_retry(self):
        # Arrange
        out = StringIO()

        # Act
        with patch.object(generate_track_qualities_task, "delay", side_effect=ConnectionError("broker down")):
            call_command("generate_lower_qualities", stdout=out)

        # Assert
        self.tracks[0].refresh_from_db()
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, self.tracks[0].generation_status)
        self.assertEqual("queue_unavailable", self.tracks[0].generation_error)

    def test_generate_lower_qualities_where_running_job_interrupted_should_queue_it_with_all(self):
        # Arrange
        out = StringIO()
        RecitationSurahTrack.objects.filter(pk=self.tracks[1].pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.RUNNING,
            updated_at=timezone.now() - GENERATION_STALE_AFTER - timedelta(minutes=1),
        )
        RecitationSurahTrack.objects.filter(pk=self.tracks[0].pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.RUNNING
        )

        # Act
        with patch.object(generate_track_qualities_task, "delay") as delay:
            call_command("generate_lower_qualities", "--asset", str(self.asset.id), "--all", stdout=out)

        # Assert
        delay.assert_called_once_with(self.tracks[1].id)

    def test_generate_lower_qualities_should_claim_the_tracks_under_a_row_lock(self):
        # Arrange: a portal request queuing the same track meanwhile must not be overwritten.
        out = StringIO()
        track_table = RecitationSurahTrack._meta.db_table

        # Act
        with (
            patch.object(generate_track_qualities_task, "delay"),
            CaptureQueriesContext(connection) as ctx,
        ):
            call_command("generate_lower_qualities", stdout=out)

        # Assert
        sqls = [q["sql"] for q in ctx.captured_queries]
        lock_at = next((i for i, sql in enumerate(sqls) if "FOR UPDATE" in sql and track_table in sql), None)
        update_at = next(i for i, sql in enumerate(sqls) if sql.startswith("UPDATE") and track_table in sql)
        self.assertIsNotNone(lock_at, "the tracks were not locked")
        self.assertLess(lock_at, update_at)

    def test_generate_lower_qualities_where_pending_given_should_requeue_tracks_left_pending(self):
        # Arrange: a run stopped after marking track 1 pending, before queuing its job.
        out = StringIO()
        RecitationSurahTrack.objects.filter(pk=self.tracks[0].pk).update(
            generation_status=RecitationSurahTrack.GenerationStatus.PENDING
        )

        # Act
        with patch.object(generate_track_qualities_task, "delay") as without_flag:
            call_command("generate_lower_qualities", stdout=out)
        with patch.object(generate_track_qualities_task, "delay") as with_flag:
            call_command("generate_lower_qualities", "--pending", stdout=out)

        # Assert
        without_flag.assert_not_called()
        with_flag.assert_called_once_with(self.tracks[0].id)

    def test_generate_lower_qualities_where_dry_run_should_queue_nothing(self):
        # Arrange
        out = StringIO()

        # Act
        with patch.object(generate_track_qualities_task, "delay") as delay:
            call_command("generate_lower_qualities", "--dry-run", stdout=out)

        # Assert
        delay.assert_not_called()
        self.assertIn("Would queue 1 track(s).", out.getvalue())


@skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "ffmpeg/ffprobe not installed")
class TestRealFfmpegTranscode(BaseTestCase):
    def test_transcode_mp3_where_real_ffmpeg_should_make_a_lower_bitrate_copy_with_small_offset(self):
        # Arrange
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        source = tmp / "source.mp3"
        subprocess.run(
            [
                "ffmpeg", "-nostdin", "-loglevel", "error", "-f", "lavfi",
                "-i", "sine=frequency=440:duration=3,apad=pad_dur=1", "-f", "lavfi",
                "-i", "anoisesrc=d=4:a=0.3", "-filter_complex", "[0][1]amix=inputs=2,volume=2",
                "-c:a", "libmp3lame", "-b:a", "128k", "-y", str(source),
            ],
            check=True,
        )  # fmt: skip
        copy = tmp / "32.mp3"

        # Act
        transcode_mp3(source, copy, 32)
        probe = probe_audio(copy)
        offset = measure_offset_ms(source, copy)

        # Assert
        self.assertEqual(32, probe.bitrate_kbps)
        self.assertLess(copy.stat().st_size, source.stat().st_size)
        self.assertAlmostEqual(4_000, probe.duration_ms, delta=100)
        self.assertLessEqual(abs(offset), 60)
