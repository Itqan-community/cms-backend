from __future__ import annotations

from pathlib import Path
import shutil
import subprocess
import tempfile
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import Mock, patch

import boto3
from botocore.exceptions import ClientError, EndpointConnectionError
from django.core.files.uploadedfile import SimpleUploadedFile
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
    StorageDeletion,
)
from apps.content.services.admin.recitation_audio_slicing_service import (
    END_PAST_TRACK_TOLERANCE_MS,
    FFMPEG_DECODE_TIMEOUT_SECONDS,
    FFMPEG_SLICE_TIMEOUT_SECONDS,
    FFMPEG_SLICES_PER_RUN,
    RecitationAudioSlicingService,
)
from apps.content.tests.ffmpeg import ffmpeg_failing_with_non_utf8_stderr, slice_outputs
from apps.content.tests.served_tracks import served_track
from apps.core import uploads
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase
from apps.core.uploads import recitation_ayah_slice_key

SOURCE_BODY = b"fake-source-mp3-bytes"


class TestRecitationAudioSlicingService(BaseTestCase):
    def setUp(self) -> None:
        self.asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter", slug="test-reciter"),
            riwayah=baker.make(Riwayah, name="Test Riwayah"),
        )
        self.default_quality = RecitationQuality.objects.get(asset=self.asset, is_default=True)
        self.track = served_track(
            asset=self.asset,
            quality=self.default_quality,
            surah_number=1,
            audio_file=SimpleUploadedFile("001.mp3", b"x"),
            duration_ms=5000,
        )
        self.service = RecitationAudioSlicingService()
        # The service builds a client against the R2 endpoint (localhost:5000 under the
        # test override), which moto does not intercept. Point it at a moto-intercepted
        # client so the S3 calls stay real (in-memory) rather than mocked.
        self.s3 = boto3.client("s3", region_name="us-east-1")
        client_patcher = patch.object(self.service, "_get_s3_client", return_value=self.s3)
        client_patcher.start()
        self.addCleanup(client_patcher.stop)
        self._clear_bucket()

    def _add_timing(self, ayah_key: str, start_ms: int, end_ms: int, track=None) -> RecitationAyahTiming:
        return RecitationAyahTiming.objects.create(
            track=track or self.track, ayah_key=ayah_key, start_ms=start_ms, end_ms=end_ms
        )

    def _upload_source_audio(self, track=None) -> str:
        """Put the track's source MP3 in the bucket under the key the service reads from."""
        track = track or self.track
        key = f"media/{track.audio_file.name}"
        self.s3.put_object(Bucket=self.bucket_name, Key=key, Body=SOURCE_BODY)
        return key

    def _bucket_keys(self) -> list[str]:
        response = self.s3.list_objects_v2(Bucket=self.bucket_name)
        return [obj["Key"] for obj in response.get("Contents", [])]

    def _clear_bucket(self) -> None:
        """The moto bucket is class-scoped; drop objects from previous tests so key assertions stay isolated."""
        while True:
            keys = self._bucket_keys()
            if not keys:
                break
            self.s3.delete_objects(Bucket=self.bucket_name, Delete={"Objects": [{"Key": key} for key in keys]})

    def _fake_ffmpeg(self, output_body: bytes):
        """Stand-in for the ffmpeg binary: writes bytes to every output path and exits 0."""

        def fake_run(cmd, **kwargs):
            for output in slice_outputs(cmd):
                Path(output).write_bytes(output_body)
            return subprocess.CompletedProcess(args=cmd, returncode=0)

        return fake_run

    def _assert_slicing_rejected(self, ctx, error_name: str, status_code: int) -> None:
        self.assertEqual(error_name, ctx.exception.error_name)
        self.assertEqual(status_code, ctx.exception.status_code)

    def _failing_storage_client(self, *, download_error=None, upload_error=None) -> Mock:
        """Mock S3 client whose download/upload can be made to fail with a given exception."""
        s3 = Mock()
        if download_error is not None:
            s3.get_object.side_effect = download_error
        else:
            s3.get_object.return_value = {"Body": Mock(read=Mock(side_effect=[b"source-bytes", b""]))}
        if upload_error is not None:
            s3.put_object.side_effect = upload_error
        return s3

    def test_slice_track_where_track_does_not_exist_should_raise_track_not_found(self):
        # Arrange / Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service.slice_track(track_id=999999)

        self._assert_slicing_rejected(ctx, "track_not_found", 404)

    def test_slice_track_where_track_has_no_timings_should_return_zero_sliced(self):
        # Arrange
        self._upload_source_audio()

        # Act
        result = self.service.slice_track(self.track.id)

        # Assert - no slicing attempted, no objects written
        self.assertEqual(self.track.id, result["track_id"])
        self.assertEqual(self.asset.id, result["asset_id"])
        self.assertEqual(0, result["sliced"])
        self.assertEqual([], result["keys"])
        self.assertEqual([f"media/{self.track.audio_file.name}"], self._bucket_keys())

    def test_slice_track_where_valid_timings_should_upload_one_object_per_ayah_with_deterministic_keys(self):
        # Arrange
        source_key = self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1234)
        self._add_timing("1:2", start_ms=1234, end_ms=3456)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"slice-bytes")):
            result = self.service.slice_track(self.track.id)

        audio = self.track.audio_file.name
        expected_keys = [
            recitation_ayah_slice_key(self.asset.id, self.default_quality.id, 1, 1, audio, 0, 1234),
            recitation_ayah_slice_key(self.asset.id, self.default_quality.id, 1, 2, audio, 1234, 3456),
        ]

        # Assert - deterministic keys, one object per ayah, mp3 content type
        self.assertEqual(2, result["sliced"])
        self.assertEqual(expected_keys, result["keys"])
        self.assertEqual([source_key] + [f"media/{key}" for key in expected_keys], sorted(self._bucket_keys()))

        s3 = self.s3
        head = s3.head_object(Bucket=self.bucket_name, Key=f"media/{expected_keys[0]}")
        self.assertEqual("audio/mpeg", head["ContentType"])
        body = s3.get_object(Bucket=self.bucket_name, Key=f"media/{expected_keys[0]}")["Body"].read()
        self.assertEqual(b"slice-bytes", body)

    def test_slice_track_where_ayah_had_a_slice_under_another_name_should_keep_it_for_15_days(self):
        # Arrange
        self._upload_source_audio()
        timing = self._add_timing("1:1", start_ms=0, end_ms=1234)
        RecitationAyahTiming.objects.filter(pk=timing.pk).update(audio_file="old/001_001.mp3")

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"slice-bytes")):
            self.service.slice_track(self.track.id)

        # Assert
        self.assertTrue(StorageDeletion.objects.filter(name="old/001_001.mp3").exists())

    def test_slice_track_where_ayah_keys_given_should_slice_only_those(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=1000, end_ms=2000)
        self._add_timing("1:3", start_ms=2000, end_ms=3000)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            result = self.service.slice_track(self.track.id, ayah_keys=["1:2"])

        # Assert - one decode and one cutting run, one object, only ayah 2 updated
        self.assertEqual(2, mock_run.call_count)
        self.assertEqual(1, result["sliced"])
        self.assertEqual(
            [
                recitation_ayah_slice_key(
                    self.asset.id, self.default_quality.id, 1, 2, self.track.audio_file.name, 1000, 2000
                )
            ],
            result["keys"],
        )
        sliced = set(
            RecitationAyahTiming.objects.filter(track=self.track)
            .exclude(audio_file="")
            .exclude(audio_file=None)
            .values_list("ayah_key", flat=True)
        )
        self.assertEqual({"1:2"}, sliced)

    def test_slice_track_where_a_save_moves_an_ayah_mid_job_should_not_upload_the_stale_slice(self):
        # Arrange (a newer save's own job slices the new times; this older one must not
        # overwrite them with audio cut from the times it read)
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        moved = self._add_timing("1:2", start_ms=1000, end_ms=2000)
        encode = self._fake_ffmpeg(b"x")

        def encode_while_a_save_lands(cmd, **kwargs):
            if any(output.endswith("001_002.mp3") for output in slice_outputs(cmd)):
                RecitationAyahTiming.objects.filter(pk=moved.pk).update(start_ms=1_100)
            return encode(cmd, **kwargs)

        # Act
        with patch("subprocess.run", side_effect=encode_while_a_save_lands):
            result = self.service.slice_track(self.track.id)

        # Assert
        stale_key = f"uploads/assets/{self.asset.id}/recitations/{self.default_quality.id}/001/ayah_002.mp3"
        self.assertEqual(1, result["sliced"])
        self.assertNotIn(stale_key, result["keys"])
        self.assertNotIn(f"media/{stale_key}", self._bucket_keys())
        moved.refresh_from_db()
        self.assertFalse(moved.audio_file)

    def test_slice_track_where_timings_have_millisecond_precision_should_pass_ss_and_t_in_seconds(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=1234, end_ms=3456)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            self.service.slice_track(self.track.id)

        # Assert - seconds with ms precision, as input options (before -i): the cut then starts at 0,
        # which is what the fades are timed on (after -i they ran on the surah's timeline: silence)
        cmd = mock_run.call_args.args[0]
        self.assertEqual("1.234", cmd[cmd.index("-ss") + 1])
        self.assertEqual("2.222", cmd[cmd.index("-t") + 1])
        self.assertLess(cmd.index("-ss"), cmd.index("-i"))
        self.assertNotIn("-to", cmd)

    def test_slice_track_where_sliced_should_decode_the_source_once_and_cut_from_the_wav(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=1000, end_ms=2000)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            self.service.slice_track(self.track.id)

        # Assert - one decode of the audio stream (not cover art), then the cut reads the WAV
        self.assertEqual(2, mock_run.call_count)
        decode, cut = (call.args[0] for call in mock_run.call_args_list)
        self.assertTrue(decode[decode.index("-i") + 1].endswith("source.mp3"))
        self.assertEqual("0:a:0", decode[decode.index("-map") + 1])
        self.assertEqual("pcm_s16le", decode[decode.index("-c:a") + 1])
        self.assertTrue(decode[-1].endswith("source.wav"))
        self.assertEqual(FFMPEG_DECODE_TIMEOUT_SECONDS, mock_run.call_args_list[0].kwargs["timeout"])
        inputs = [cut[i + 1] for i, arg in enumerate(cut) if arg == "-i"]
        self.assertEqual([decode[-1]] * 2, inputs)
        self.assertEqual(["0:a:0", "1:a:0"], [cut[i + 1] for i, arg in enumerate(cut) if arg == "-map"])

    def test_slice_track_where_ayah_is_sliced_should_apply_short_in_and_out_fades(self):
        # Arrange - 2.224s ayah => fade-out starts at 2.224 - 0.02 = 2.204
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=2224)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            self.service.slice_track(self.track.id)

        # Assert
        cmd = mock_run.call_args.args[0]
        fade = cmd[cmd.index("-af") + 1]
        self.assertEqual("afade=t=in:st=0:d=0.02,afade=t=out:st=2.204:d=0.02", fade)

    def test_slice_track_where_ayah_shorter_than_fade_should_clamp_both_fades_symmetrically(self):
        # Arrange - a 10ms ayah is shorter than the 20ms fade; both fades must be
        # clamped to half the slice (5ms) and stay fully inside it
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=10)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            self.service.slice_track(self.track.id)

        # Assert - fade-in 0..0.005, fade-out 0.005..0.010, nothing beyond the slice
        cmd = mock_run.call_args.args[0]
        fade = cmd[cmd.index("-af") + 1]
        self.assertEqual("afade=t=in:st=0:d=0.005,afade=t=out:st=0.005:d=0.005", fade)

    def test_slice_track_where_ayah_of_30ms_should_clamp_both_fades_to_half_the_slice(self):
        # Arrange - 30ms < 2 * 20ms fade; fades clamp to 15ms and stay fully inside
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=30)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            self.service.slice_track(self.track.id)

        # Assert - fade-in 0..0.015, fade-out 0.015..0.030, nothing beyond the slice
        cmd = mock_run.call_args.args[0]
        fade = cmd[cmd.index("-af") + 1]
        self.assertEqual("afade=t=in:st=0:d=0.015,afade=t=out:st=0.015:d=0.015", fade)

    def test_build_slice_key_where_two_qualities_should_produce_distinct_storage_keys(self):
        # Arrange
        echo_quality = RecitationQuality.objects.create(asset=self.asset, name="With echo", name_en="With echo")

        # Act
        default_key = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "a.mp3", 0, 1000)
        echo_key = self.service._build_slice_key(self.asset.id, echo_quality.id, 1, 1, "a.mp3", 0, 1000)

        # Assert
        self.assertNotEqual(default_key, echo_key)
        self.assertTrue(
            default_key.startswith(
                f"uploads/assets/{self.asset.id}/recitations/{self.default_quality.id}/001/ayah_001_"
            )
        )
        self.assertTrue(
            echo_key.startswith(f"uploads/assets/{self.asset.id}/recitations/{echo_quality.id}/001/ayah_001_")
        )

    def test_build_slice_key_where_audio_or_times_change_should_change_the_key(self):
        # Arrange / Act - B40: a served slice URL never changes content
        base = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "a.mp3", 0, 1000)
        same = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "a.mp3", 0, 1000)
        other_audio = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "b.mp3", 0, 1000)
        other_end = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "a.mp3", 0, 1001)

        # Assert
        self.assertEqual(base, same)
        self.assertEqual(3, len({base, other_audio, other_end}))

    def test_build_slice_key_where_slice_format_changes_should_change_the_key(self):
        # Arrange - a fixed slicer re-cuts under new names, so no cache serves the old (silent) file
        current = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "a.mp3", 0, 1000)

        # Act
        with patch.object(uploads, "AYAH_SLICE_FORMAT", uploads.AYAH_SLICE_FORMAT + 1):
            next_format = self.service._build_slice_key(self.asset.id, self.default_quality.id, 1, 1, "a.mp3", 0, 1000)

        # Assert
        self.assertNotEqual(current, next_format)

    def test_slice_track_where_track_is_a_draft_should_slice_nothing(self):
        # Arrange
        draft = RecitationSurahTrack.objects.create(
            asset=self.asset, quality=self.default_quality, surah_number=2, audio_file="d/002.mp3", duration_ms=5000
        )
        self._add_timing("2:1", start_ms=0, end_ms=1000, track=draft)

        # Act
        with patch("subprocess.run") as mock_run:
            result = self.service.slice_track(draft.id)

        # Assert
        mock_run.assert_not_called()
        self.assertEqual(0, result["sliced"])

    def test_slice_track_where_same_surah_exists_in_two_qualities_should_write_distinct_objects(self):
        # Arrange
        echo_quality = RecitationQuality.objects.create(asset=self.asset, name="With echo", name_en="With echo")
        echo_track = served_track(
            asset=self.asset,
            quality=echo_quality,
            surah_number=1,
            audio_file=SimpleUploadedFile("001-echo.mp3", b"x"),
            duration_ms=5000,
        )
        self._upload_source_audio(self.track)
        self._upload_source_audio(echo_track)
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:1", start_ms=100, end_ms=1100, track=echo_track)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")):
            default_result = self.service.slice_track(self.track.id)
            echo_result = self.service.slice_track(echo_track.id)

        # Assert - two separate ayah objects, none overwritten
        self.assertNotEqual(default_result["keys"], echo_result["keys"])
        slice_keys = [key for key in self._bucket_keys() if "/ayah_" in key]
        self.assertEqual(2, len(slice_keys))

    def test_slice_track_where_ayah_keys_given_and_other_row_invalid_should_slice_the_given_ones(self):
        # Arrange - an old invalid row elsewhere must not block re-slicing an edited ayah
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=1000, end_ms=6000)  # track duration_ms = 5000

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            result = self.service.slice_track(self.track.id, ayah_keys=["1:1"])

        # Assert
        self.assertEqual(1, result["sliced"])
        self.assertEqual(2, mock_run.call_count)  # the decode, then one cutting run

    def test_slice_track_where_ayah_keys_given_and_one_invalid_should_fail_before_io(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=1000, end_ms=6000)  # track duration_ms = 5000

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id, ayah_keys=["1:1", "1:2"])

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        mock_run.assert_not_called()

    def test_slice_track_where_end_ms_exceeds_track_duration_should_fail_whole_track_with_no_objects(self):
        # Arrange - one valid + one invalid timing: nothing may be written for the valid one
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=0, end_ms=6000)  # track duration_ms = 5000

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        self.assertIn("must not exceed the track duration", ctx.exception.message)
        mock_run.assert_not_called()
        self.assertEqual([f"media/{self.track.audio_file.name}"], self._bucket_keys())

    def test_slice_track_where_last_ayah_ends_inside_tolerance_past_track_should_cut_at_track_end(self):
        # Arrange - uploads keep an end a little past the measured length (Sentry: every surah's last ayah failed)
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=1000, end_ms=5000 + END_PAST_TRACK_TOLERANCE_MS)  # duration_ms = 5000

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            result = self.service.slice_track(self.track.id)

        # Assert - sliced, ffmpeg cut at the track end, key built from the stored times
        self.assertEqual(2, result["sliced"])
        cmd = mock_run.call_args.args[0]
        self.assertEqual("4.000", cmd[len(cmd) - 1 - cmd[::-1].index("-t") + 1])  # 1.000 to 5.000
        self.assertIn(
            recitation_ayah_slice_key(
                self.asset.id, self.default_quality.id, 1, 2, self.track.audio_file.name, 1000, 5500
            ),
            result["keys"],
        )

    def test_slice_track_where_ayah_starts_at_track_end_should_fail_whole_track(self):
        # Arrange - the tolerance covers an end only: an ayah starting at the track end has no audio
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=5000, end_ms=5400)  # duration_ms = 5000

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        self.assertIn("start_ms must be inside the track", ctx.exception.message)
        mock_run.assert_not_called()

    def test_slice_track_where_more_ayahs_than_one_run_should_cut_them_in_batches(self):
        # Arrange
        self.track.duration_ms = 600_000
        self.track.save(update_fields=["duration_ms"])
        self._upload_source_audio()
        count = FFMPEG_SLICES_PER_RUN + 3
        for n in range(1, count + 1):
            self._add_timing(f"1:{n}", start_ms=(n - 1) * 1000, end_ms=n * 1000)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            result = self.service.slice_track(self.track.id)

        # Assert - one decode, then two cutting runs, each ayah its own seeked input, a deadline per ayah
        self.assertEqual(3, mock_run.call_count)
        first, second = (call.args[0] for call in mock_run.call_args_list[1:])
        self.assertEqual(FFMPEG_SLICES_PER_RUN, len(slice_outputs(first)))
        self.assertEqual(3, len(slice_outputs(second)))
        self.assertEqual(FFMPEG_SLICES_PER_RUN, first.count("-i"))
        self.assertEqual(FFMPEG_SLICES_PER_RUN, first.count("-ss"))
        self.assertEqual(["1.000", "2.000"], [first[i + 1] for i, arg in enumerate(first) if arg == "-ss"][1:3])
        self.assertEqual(
            FFMPEG_SLICE_TIMEOUT_SECONDS * FFMPEG_SLICES_PER_RUN, mock_run.call_args_list[1].kwargs["timeout"]
        )
        self.assertEqual(count, result["sliced"])

    def test_slice_track_where_end_ms_equals_start_ms_should_fail_whole_track(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=1000, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        self.assertIn("greater than start_ms", ctx.exception.message)
        mock_run.assert_not_called()

    def test_slice_track_where_end_ms_before_start_ms_should_fail_whole_track(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=2000, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        self.assertIn("greater than start_ms", ctx.exception.message)
        mock_run.assert_not_called()

    def test_validate_timings_where_start_ms_negative_should_fail_whole_track(self):
        # Arrange - PositiveIntegerField rejects negative values at the DB level, so exercise
        # the service guard directly against a timing-like object
        negative_timing = Mock(start_ms=-1, end_ms=100, ayah_key="1:1")

        # Act / Assert
        with self.assertRaises(ItqanError) as ctx:
            self.service._validate_timings(self.track, [negative_timing])

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        self.assertIn("must not be negative", ctx.exception.message)

    def test_slice_track_where_ayah_key_mismatches_track_surah_should_fail_whole_track(self):
        # Arrange - a valid timing plus one from another surah: the whole track must be rejected
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("2:1", start_ms=0, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        mock_run.assert_not_called()
        self.assertEqual([f"media/{self.track.audio_file.name}"], self._bucket_keys())

    def test_slice_track_where_ayah_key_is_malformed_should_fail_whole_track(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1", start_ms=0, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        mock_run.assert_not_called()

    def test_slice_track_where_ffmpeg_fails_should_raise_slicing_failed_and_cleanup_temp_dir(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        temp_dir = Path(tempfile.mkdtemp(prefix="ayah-slicing-test-"))
        failed = subprocess.CompletedProcess(args=["ffmpeg"], returncode=1, stderr="error: boom\n")

        # Act / Assert
        with (
            patch(
                "apps.content.services.admin.recitation_audio_slicing_service.tempfile.mkdtemp",
                return_value=str(temp_dir),
            ),
            patch("subprocess.run", return_value=failed),
            self.assertLogs("apps.content.services.admin.recitation_audio_slicing_service", level="ERROR") as cm,
        ):
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "slicing_failed", 503)
        # The message must stay generic: raw stderr and temp paths go to the log only
        self.assertEqual("Failed to slice ayah audio with ffmpeg.", ctx.exception.message)
        self.assertNotIn("error: boom", ctx.exception.message)
        self.assertNotIn(str(temp_dir), ctx.exception.message)
        self.assertTrue(any("error: boom" in record.getMessage() for record in cm.records))
        self.assertFalse(temp_dir.exists())
        self.assertEqual([f"media/{self.track.audio_file.name}"], self._bucket_keys())

    def test_slice_track_where_ffmpeg_binary_missing_should_raise_slicing_failed(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "slicing_failed", 503)

    def test_slice_track_where_source_audio_missing_in_storage_should_raise_storage_error(self):
        # Arrange - nothing uploaded to the bucket for this track
        self._add_timing("1:1", start_ms=0, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "storage_error", 503)
        mock_run.assert_not_called()
        self.assertEqual([], self._bucket_keys())

    def test_slice_track_where_run_twice_should_overwrite_same_objects_and_stay_idempotent(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self._add_timing("1:2", start_ms=1000, end_ms=2000)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")):
            first = self.service.slice_track(self.track.id)
            second = self.service.slice_track(self.track.id)

        # Assert - deterministic keys overwrite the same objects; no duplicates accumulate
        self.assertEqual(first["keys"], second["keys"])
        slice_keys = [key for key in self._bucket_keys() if "/ayah_" in key]
        self.assertEqual(2, len(slice_keys))

    def test_slice_track_where_ffmpeg_times_out_should_raise_slicing_failed_with_generic_message(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)

        # Act / Assert
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=30)):
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "slicing_failed", 503)
        self.assertEqual("Slicing ayah audio timed out.", ctx.exception.message)

    def test_slice_track_where_timing_is_sliced_should_build_full_ffmpeg_command(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            self.service.slice_track(self.track.id)

        # Assert - every flag the slice depends on is present, in one argv list
        cmd = mock_run.call_args.args[0]
        self.assertEqual("ffmpeg", cmd[0])
        for flag in ("-y", "-ss", "-t", "-i", "-map", "-af", "-c:a", "libmp3lame"):
            self.assertIn(flag, cmd)
        self.assertTrue(cmd[-1].endswith("001_001.mp3"))

    def _capturing_ffmpeg(self, cmd, **kwargs):
        for output in slice_outputs(cmd):
            Path(output).write_bytes(b"slice")
        self.captured_cmds.append(cmd)
        return subprocess.CompletedProcess(args=cmd, returncode=0)

    def test_slice_track_where_source_params_valid_should_pass_preservation_flags(self):
        # Arrange - mutagen reports bps, Hz and channel count; all three must
        # reach ffmpeg verbatim as -b:a / -ar / -ac
        source = Mock()
        source.info.bitrate = 192000
        source.info.sample_rate = 44100
        source.info.channels = 2
        self.captured_cmds = []
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)

        # Act
        with (
            patch(
                "mutagen.mp3.MP3",
                return_value=source,
            ),
            patch("subprocess.run", side_effect=self._capturing_ffmpeg),
        ):
            self.service.slice_track(self.track.id)

        # Assert - exact flag/value pairs, output still ends at the slice file
        cmd = self.captured_cmds[-1]
        self.assertEqual("-b:a", cmd[cmd.index("-b:a")])
        self.assertEqual("192000", cmd[cmd.index("-b:a") + 1])
        self.assertEqual("44100", cmd[cmd.index("-ar") + 1])
        self.assertEqual("2", cmd[cmd.index("-ac") + 1])
        self.assertTrue(cmd[-1].endswith("001_001.mp3"))

    def test_slice_track_where_probe_fails_should_still_slice_without_preservation_flags(self):
        # Arrange - an unreadable/unparseable source must not abort slicing
        self.captured_cmds = []
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)

        # Act
        with (
            patch(
                "mutagen.mp3.MP3",
                side_effect=Exception("corrupt"),
            ),
            patch("subprocess.run", side_effect=self._capturing_ffmpeg),
        ):
            result = self.service.slice_track(self.track.id)

        # Assert - the slice completes and libmp3lame defaults are kept
        self.assertEqual(1, result["sliced"])
        cmd = self.captured_cmds[-1]
        for flag in ("-b:a", "-ar", "-ac"):
            self.assertNotIn(flag, cmd)

    def test_slice_track_where_metadata_partially_missing_should_omit_only_missing_flags(self):
        # Arrange - sub-sets of known metadata must add only their own flags
        self._upload_source_audio()
        cases = [
            (SimpleNamespace(bitrate=128000), ["-b:a"], ["-ar", "-ac"]),
            (SimpleNamespace(sample_rate=44100, channels=1), ["-ar", "-ac"], ["-b:a"]),
            (SimpleNamespace(), [], ["-b:a", "-ar", "-ac"]),
        ]
        for info, expected_flags, absent_flags in cases:
            with self.subTest(info=expected_flags):
                self._add_timing("1:1", start_ms=0, end_ms=1000)
                source = Mock()
                source.info = info
                self.captured_cmds = []

                # Act
                with (
                    patch(
                        "mutagen.mp3.MP3",
                        return_value=source,
                    ),
                    patch("subprocess.run", side_effect=self._capturing_ffmpeg),
                ):
                    self.service.slice_track(self.track.id)

                # Assert
                cmd = self.captured_cmds[-1]
                for flag in expected_flags:
                    self.assertIn(flag, cmd)
                for flag in absent_flags:
                    self.assertNotIn(flag, cmd)
                self.track.ayah_timings.all().delete()

    def test_slice_track_where_ayah_key_has_leading_zeros_should_fail_whole_track(self):
        # Arrange - "1:01" and "01:1" parse numerically but are non-canonical; accepting
        # them would let two distinct keys alias the same slice object silently
        for non_canonical in ("1:01", "01:1"):
            with self.subTest(ayah_key=non_canonical):
                self.track.ayah_timings.all().delete()
                self._upload_source_audio()
                self._add_timing(non_canonical, start_ms=0, end_ms=1000)

                # Act / Assert
                with patch("subprocess.run") as mock_run:
                    with self.assertRaises(ItqanError) as ctx:
                        self.service.slice_track(self.track.id)

                self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
                mock_run.assert_not_called()
                self.assertEqual([f"media/{self.track.audio_file.name}"], self._bucket_keys())

    def test_slice_track_where_track_duration_is_zero_should_fail_whole_track_before_io(self):
        # Arrange - a track whose duration was never computed cannot have valid
        # timings, so the whole track is rejected before any storage/ffmpeg work
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        self.track.duration_ms = 0
        self.track.save(update_fields=["duration_ms"])

        # Act / Assert
        with patch("subprocess.run") as mock_run:
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "invalid_ayah_timing", 400)
        mock_run.assert_not_called()
        self.assertEqual([f"media/{self.track.audio_file.name}"], self._bucket_keys())

    def test_slice_track_where_end_ms_equals_track_duration_should_slice(self):
        # Arrange - the last ayah legitimately ends exactly at the track boundary
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=5000)  # track duration_ms = 5000

        # Act
        with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")) as mock_run:
            result = self.service.slice_track(self.track.id)

        # Assert
        self.assertEqual(1, result["sliced"])
        self.assertEqual(2, mock_run.call_count)  # the decode, then one cutting run
        slice_keys = [key for key in self._bucket_keys() if "/ayah_" in key]
        self.assertEqual(1, len(slice_keys))

    def test_slice_track_where_slicing_succeeds_should_remove_temporary_directory(self):
        # Arrange
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        temp_dir = Path(tempfile.mkdtemp(prefix="ayah-slicing-test-"))

        # Act
        with (
            patch(
                "apps.content.services.admin.recitation_audio_slicing_service.tempfile.mkdtemp",
                return_value=str(temp_dir),
            ),
            patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")),
        ):
            self.service.slice_track(self.track.id)

        # Assert
        self.assertFalse(temp_dir.exists())

    def test_slice_track_where_source_download_fails_should_remove_temporary_directory(self):
        # Arrange - nothing uploaded to the bucket, so get_object raises NoSuchKey
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        temp_dir = Path(tempfile.mkdtemp(prefix="ayah-slicing-test-"))

        # Act / Assert
        with patch(
            "apps.content.services.admin.recitation_audio_slicing_service.tempfile.mkdtemp",
            return_value=str(temp_dir),
        ):
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "storage_error", 503)
        self.assertFalse(temp_dir.exists())

    def test_slice_track_where_upload_fails_should_raise_storage_error_with_generic_message(self):
        # Arrange - put_object raising ClientError (e.g. AccessDenied) must become a
        # generic storage_error, not leak the underlying detail
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        failing_s3 = self._failing_storage_client(
            upload_error=ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "secret denied detail"}}, "PutObject"
            )
        )

        # Act / Assert
        with patch.object(self.service, "_get_s3_client", return_value=failing_s3):
            with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")):
                with self.assertRaises(ItqanError) as ctx:
                    self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "storage_error", 503)
        self.assertNotIn("denied", ctx.exception.message)
        self.assertNotIn("AccessDenied", ctx.exception.message)

    def test_slice_track_where_download_connection_fails_should_raise_storage_error_with_generic_message(self):
        # Arrange - connection-level failures are BotoCoreError, not ClientError
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        failing_s3 = self._failing_storage_client(
            download_error=EndpointConnectionError(endpoint_url="http://internal-r2.local:5000")
        )

        # Act / Assert
        with patch.object(self.service, "_get_s3_client", return_value=failing_s3):
            with self.assertRaises(ItqanError) as ctx:
                self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "storage_error", 503)
        self.assertNotIn("internal-r2.local", ctx.exception.message)

    def test_slice_track_where_source_copy_raises_should_still_close_body(self):
        # Arrange - the streaming body must be closed even when copyfileobj raises
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        body = Mock()
        failing_s3 = Mock()
        failing_s3.get_object.return_value = {"Body": body}

        # Act / Assert
        with patch.object(self.service, "_get_s3_client", return_value=failing_s3):
            with patch(
                "apps.content.services.admin.recitation_audio_slicing_service.shutil.copyfileobj",
                side_effect=ClientError({"Error": {"Code": "500", "Message": "copy failed"}}, "GetObject"),
            ):
                with self.assertRaises(ItqanError) as ctx:
                    self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "storage_error", 503)
        body.close.assert_called_once()

    def test_slice_track_where_body_close_raises_after_successful_copy_should_still_slice(self):
        # Arrange - a cleanup failure must not fail an otherwise-successful download
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        body = Mock(
            read=Mock(side_effect=[b"source-bytes", b""]),
            close=Mock(side_effect=RuntimeError("close failed")),
        )
        s3 = Mock()
        s3.get_object.return_value = {"Body": body}

        # Act
        with (
            patch.object(self.service, "_get_s3_client", return_value=s3),
            patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")),
            self.assertLogs("apps.content.services.admin.recitation_audio_slicing_service", level="WARNING") as logs,
        ):
            result = self.service.slice_track(self.track.id)

        # Assert - slicing completes, body closed exactly once, cleanup failure logged
        self.assertEqual(1, result["sliced"])
        body.close.assert_called_once()
        self.assertTrue(any("Failed to close source audio stream" in m for m in logs.output))

    def test_slice_track_where_copy_and_close_both_raise_should_keep_storage_error(self):
        # Arrange - a close failure must not mask the primary copy failure
        self._upload_source_audio()
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        for exc in (
            ClientError({"Error": {"Code": "500", "Message": "copy failed"}}, "GetObject"),
            EndpointConnectionError(endpoint_url="http://internal-r2.local:5000"),
        ):
            with self.subTest(error=type(exc).__name__):
                body = Mock(close=Mock(side_effect=RuntimeError("close failed")))
                s3 = Mock()
                s3.get_object.return_value = {"Body": body}

                # Act / Assert - original storage failure stays mapped to storage_error 503
                with patch.object(self.service, "_get_s3_client", return_value=s3):
                    with patch(
                        "apps.content.services.admin.recitation_audio_slicing_service.shutil.copyfileobj",
                        side_effect=exc,
                    ):
                        with self.assertRaises(ItqanError) as ctx:
                            self.service.slice_track(self.track.id)

                self._assert_slicing_rejected(ctx, "storage_error", 503)
                body.close.assert_called_once()

    def test_slice_track_where_upload_connection_fails_should_raise_storage_error_with_generic_message(self):
        # Arrange
        self._add_timing("1:1", start_ms=0, end_ms=1000)
        failing_s3 = self._failing_storage_client(
            upload_error=EndpointConnectionError(endpoint_url="http://internal-r2.local:5000")
        )

        # Act / Assert
        with patch.object(self.service, "_get_s3_client", return_value=failing_s3):
            with patch("subprocess.run", side_effect=self._fake_ffmpeg(b"x")):
                with self.assertRaises(ItqanError) as ctx:
                    self.service.slice_track(self.track.id)

        self._assert_slicing_rejected(ctx, "storage_error", 503)
        self.assertNotIn("internal-r2.local", ctx.exception.message)

    def test_run_ffmpeg_where_stderr_is_not_utf8_should_raise_slicing_failed(self):
        # Arrange
        source, output = Path("in.mp3"), Path("out.mp3")

        # Act
        with (
            patch("subprocess.run", side_effect=ffmpeg_failing_with_non_utf8_stderr),
            self.assertRaises(ItqanError) as ctx,
        ):
            self.service._run_ffmpeg(source, [(output, 0, 1000)], {})

        # Assert
        self.assertEqual("slicing_failed", ctx.exception.error_name)


def _max_volume_db(path: Path) -> float:
    """The loudest sample of an audio file in dBFS (-91 is digital silence)."""
    stderr = subprocess.run(
        ["ffmpeg", "-hide_banner", "-i", str(path), "-af", "volumedetect", "-f", "null", "-"],
        capture_output=True,
        text=True,
        check=True,
    ).stderr
    line = next(line for line in stderr.splitlines() if "max_volume:" in line)
    return float(line.split("max_volume:")[1].split()[0])


def _duration_s(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    return float(out)


@skipUnless(shutil.which("ffmpeg") and shutil.which("ffprobe"), "needs ffmpeg (in the backend image and CI)")
class TestRecitationAudioSlicingWithFfmpeg(BaseTestCase):
    """Real ffmpeg: the cut must carry the source's sound, not just pass the right flags."""

    def setUp(self) -> None:
        self.temp_dir = Path(tempfile.mkdtemp(prefix="ayah-slicing-ffmpeg-test-"))
        self.addCleanup(shutil.rmtree, self.temp_dir, ignore_errors=True)
        self.source = self.temp_dir / "source.mp3"
        subprocess.run(
            [
                "ffmpeg",
                "-v",
                "error",
                "-f",
                "lavfi",
                "-i",
                "sine=frequency=440:duration=12",
                "-ac",
                "2",
                str(self.source),
            ],
            check=True,
        )
        self.service = RecitationAudioSlicingService()

    def test_slice_where_ayah_is_seconds_into_the_surah_should_keep_its_sound(self):
        # Arrange - fades timed on the surah's timeline silenced every ayah past its first seconds
        wav = self.temp_dir / "source.wav"
        first, middle = self.temp_dir / "first.mp3", self.temp_dir / "middle.mp3"

        # Act
        self.service._decode_to_wav(self.source, wav)
        self.service._run_ffmpeg(wav, [(first, 0, 2000), (middle, 6000, 8500)], {})

        # Assert - both slices carry the tone (about -22 dBFS after encoding; silence is -91) and are as
        # long as their ayah (the MP3 encoder adds a few tens of milliseconds)
        for path, expected_s in ((first, 2.0), (middle, 2.5)):
            self.assertGreater(_max_volume_db(path), -40, path.name)
            self.assertAlmostEqual(expected_s, _duration_s(path), delta=0.06)
