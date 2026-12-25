from __future__ import annotations

from contextlib import nullcontext
from datetime import timedelta
from typing import BinaryIO
from unittest.mock import Mock, patch
from urllib.parse import unquote

from botocore.exceptions import ClientError
from celery.exceptions import SoftTimeLimitExceeded
from django.conf import settings
from django.db import IntegrityError
from django.utils import timezone, translation
from model_bakery import baker

from apps.content.models import (
    Asset,
    CategoryChoice,
    RecitationAyahTiming,
    RecitationQuality,
    RecitationSurahTrack,
    Reciter,
    Riwayah,
)
from apps.content.repositories.recitation_version import RecitationVersionRepository
from apps.content.services.admin import asset_recitation_audio_tracks_direct_upload_service
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    CLEANUP_STORAGE_CONFIG,
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.services.mp3_length_header import AUDIO_HEAD_BYTES
from apps.content.tasks import (
    CLEANUP_CONTINUE_AFTER_SECONDS,
    cleanup_stuck_multipart_uploads_task,
    generate_track_qualities_task,
)
from apps.content.tests.mp3_bytes import mp3
from apps.core.ninja_utils.errors import ItqanError
from apps.core.tests.base import BaseTestCase
from apps.core.uploads import draft_state_digest


class TestAssetRecitationAudioTracksDirectUploadService(BaseTestCase):

    def _make_asset_with_default_quality(self) -> tuple[Asset, RecitationQuality]:
        """Build a recitation asset plus the default quality every recitation now has."""
        asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter, name="Test Reciter"),
            riwayah=baker.make(Riwayah, name="Test Riwayah"),
        )
        quality = RecitationQuality.objects.get(asset=asset, is_default=True)
        return asset, quality

    def test_parse_key_where_key_was_built_by_service_should_return_parts(self):
        # Arrange
        service = AssetRecitationAudioTracksDirectUploadService()
        key = service._build_key(asset_id=12, quality_id=34, surah_number=5, token="0123456789ab")

        # Act
        parts = service.parse_key(key)

        # Assert
        self.assertIsNotNone(parts)
        self.assertEqual(12, parts.asset_id)
        self.assertEqual(34, parts.quality_id)
        self.assertEqual(5, parts.surah_number)
        self.assertEqual("0123456789ab", parts.token)

    def test_parse_key_where_key_names_a_replaced_track_should_return_it(self):
        # Arrange
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        parts = service.parse_key("uploads/assets/12/recitations/34/005-0123456789ab-r41-abcdef012345.mp3")

        # Assert
        self.assertEqual(
            (12, 34, 5, "0123456789ab", 41, "abcdef012345"),
            (
                parts.asset_id,
                parts.quality_id,
                parts.surah_number,
                parts.token,
                parts.replaces_track_id,
                parts.replaces_state,
            ),
        )

    def test_parse_key_where_key_is_not_canonical_should_return_none(self):
        # Arrange
        service = AssetRecitationAudioTracksDirectUploadService()
        invalid_keys = [
            "media/uploads/assets/12/recitations/34/005-0123456789ab.mp3",
            "uploads/assets/012/recitations/34/005-0123456789ab.mp3",
            "uploads/assets/12/recitations/034/005-0123456789ab.mp3",
            "uploads/assets/12/recitations/34/5-0123456789ab.mp3",
            "uploads/assets/12/recitations/005-0123456789ab.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab.wav",
            "uploads/assets/12/recitations/34/005-0123456789ab.mp3/extra",
            # the old fixed key: nothing uploads to it any more
            "uploads/assets/12/recitations/34/005.mp3",
            "uploads/assets/12/recitations/34/005-0123456789AB.mp3",
            "uploads/assets/12/recitations/34/005-0123.mp3",
            # a replacement key names one track, as a canonical id
            "uploads/assets/12/recitations/34/005-0123456789ab-r0-abcdef012345.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r07-abcdef012345.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r41.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r41-ABCDEF012345.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r41-abcdef01234.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r1-r2.mp3",
            "uploads/assets/12/recitations/34/005-0123456789ab-r99999999999999999999.mp3",
        ]

        # Act & Assert
        for key in invalid_keys:
            with self.subTest(key=key):
                self.assertIsNone(service.parse_key(key))

    def test_parse_key_where_key_is_canonical_should_round_trip_through_build_key(self):
        # Arrange
        service = AssetRecitationAudioTracksDirectUploadService()
        key = service._build_key(asset_id=987, quality_id=654, surah_number=114, token="ba9876543210")

        # Act
        parts = service.parse_key(key)
        rebuilt_key = service._build_key(parts.asset_id, parts.quality_id, parts.surah_number, parts.token)

        # Assert
        self.assertEqual(key, rebuilt_key)

    def test_start_upload_where_valid_input_should_create_multipart_and_return_payload(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        service = AssetRecitationAudioTracksDirectUploadService()
        filename = "anything_001.mp3"

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.start_upload(asset_id=asset.id, filename=filename)

        # Assert
        self.assertRegex(
            result["key"], rf"^uploads/assets/{asset.id}/recitations/{quality.id}/001-[0-9a-f]{{12}}\.mp3$"
        )
        self.assertIsNotNone(service.parse_key(result["key"]))
        self.assertEqual("upload-1", result["uploadId"])
        self.assertEqual("audio/mpeg", result["contentType"])
        self.assertEqual(1, result["surahNumber"])
        self.assertEqual(asset.id, result["assetId"])
        self.assertEqual(filename, result["filename"])

        # No DB row created
        self.assertEqual(0, RecitationSurahTrack.objects.filter(asset_id=asset.id).count())

    def test_start_upload_where_valid_filename_should_return_key_and_filename(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        service = AssetRecitationAudioTracksDirectUploadService()
        filename = "anything_001.mp3"

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.start_upload(asset_id=asset.id, filename=filename)

        # Assert
        self.assertTrue(result["key"].startswith(f"uploads/assets/{asset.id}/recitations/{quality.id}/001-"))
        self.assertEqual(result["filename"], filename)

        # No DB row created
        self.assertEqual(0, RecitationSurahTrack.objects.filter(asset_id=asset.id).count())

    def test_start_upload_where_valid_input_should_create_multipart_and_return_payload_with_asset_and_filename(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "upload-2"}
        service = AssetRecitationAudioTracksDirectUploadService()
        filename = "anything_002.mp3"

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.start_upload(asset_id=asset.id, filename=filename)

        # Assert — assetId and filename returned for use in finish_upload
        self.assertEqual(asset.id, result["assetId"])
        self.assertEqual(filename, result["filename"])
        self.assertEqual(2, result["surahNumber"])
        s3.create_multipart_upload.assert_called_once()

    def test_start_upload_where_filename_is_arabic_should_store_ascii_encoded_original_filename_metadata(self):
        # Arrange
        asset, _quality = self._make_asset_with_default_quality()
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        service = AssetRecitationAudioTracksDirectUploadService()
        filename = "مشاري (الفاتحة) 001.mp3"

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            service.start_upload(asset_id=asset.id, filename=filename)

        # Assert
        metadata = s3.create_multipart_upload.call_args.kwargs["Metadata"]
        encoded = metadata["original-filename"]
        self.assertTrue(encoded.isascii())
        self.assertEqual(filename, unquote(encoded))
        self.assertRegex(s3.create_multipart_upload.call_args.kwargs["Key"], r"/001-[0-9a-f]{12}\.mp3$")

    def test_start_upload_where_encoded_filename_is_too_long_should_skip_metadata(self):
        # Arrange
        asset, _quality = self._make_asset_with_default_quality()
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "upload-1"}
        service = AssetRecitationAudioTracksDirectUploadService()
        filename = "ا" * 300 + "_001.mp3"

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            service.start_upload(asset_id=asset.id, filename=filename)

        # Assert
        self.assertEqual({}, s3.create_multipart_upload.call_args.kwargs["Metadata"])

    def test_finish_upload_where_frontend_provides_size_and_duration_should_create_track_without_fallbacks(self):
        # Frontend sends size_bytes and duration_ms — server must use them directly,
        # not compute them from the filesystem or R2.
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001.mp3"
        filename = "anything_001.mp3"
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}
        mock_get_duration = Mock(return_value=9999)

        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service,
                asset_recitation_audio_tracks_direct_upload_service.get_mp3_duration_ms.__name__,
                mock_get_duration,
            ),
        ):
            result = service.finish_upload(
                key=key,
                upload_id="upload-1",
                parts=[{"ETag": "etag-1", "PartNumber": 1}],
                asset_id=asset.id,
                filename=filename,
                size_bytes=5242880,
                duration_ms=1559230,
            )

        # Assert — frontend-provided values stored; R2 is read only for the start of the file (length header)
        track = RecitationSurahTrack.objects.get(audio_file=key)
        self.assertEqual(5242880, track.size_bytes)
        self.assertEqual(1559230, track.duration_ms)
        self.assertIsNotNone(track.upload_finished_at)

        self.assertEqual(track.id, result["trackId"])
        self.assertEqual(asset.id, result["assetId"])
        self.assertEqual(1, result["surahNumber"])
        self.assertEqual(5242880, result["sizeBytes"])
        self.assertEqual(key, result["key"])

        s3.head_object.assert_not_called()
        self.assertTrue(all("Range" in call.kwargs for call in s3.get_object.call_args_list))
        mock_get_duration.assert_not_called()

    def test_finish_upload_where_track_created_should_queue_waveform_peaks_after_commit(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/002.mp3"
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service.compute_track_waveform_peaks_task,
                asset_recitation_audio_tracks_direct_upload_service.compute_track_waveform_peaks_task.delay.__name__,
            ) as mock_delay,
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = service.finish_upload(
                key=key,
                upload_id="upload-1",
                parts=[{"ETag": "etag-1", "PartNumber": 1}],
                asset_id=asset.id,
                filename="002.mp3",
                size_bytes=1024,
                duration_ms=1000,
            )

        # Assert
        mock_delay.assert_called_once_with(result["trackId"])

    def test_finish_upload_where_generation_queue_unavailable_should_keep_the_upload_and_mark_failed(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/002.mp3"
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service.compute_track_waveform_peaks_task, "delay"
            ),
            patch.object(generate_track_qualities_task, "delay", side_effect=ConnectionError("broker down")),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = service.finish_upload(
                key=key,
                upload_id="upload-1",
                parts=[{"ETag": "etag-1", "PartNumber": 1}],
                asset_id=asset.id,
                filename="002.mp3",
                size_bytes=1024,
                duration_ms=1000,
                generation_bitrates_kbps=[64],
            )

        # Assert
        track = RecitationSurahTrack.objects.get(pk=result["trackId"])
        self.assertEqual(RecitationSurahTrack.GenerationStatus.FAILED, track.generation_status)
        self.assertEqual("queue_unavailable", track.generation_error)

    def _finish_with_generation_choice(self, asset, quality, **choice) -> RecitationSurahTrack:
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}
        service = AssetRecitationAudioTracksDirectUploadService()
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service.compute_track_waveform_peaks_task, "delay"
            ),
            patch.object(generate_track_qualities_task, "delay"),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = service.finish_upload(
                key=f"uploads/assets/{asset.id}/recitations/{quality.id}/002-0123456789ab.mp3",
                upload_id="upload-1",
                parts=[{"ETag": "etag-1", "PartNumber": 1}],
                asset_id=asset.id,
                filename="002.mp3",
                size_bytes=1024,
                duration_ms=1000,
                **choice,
            )
        return RecitationSurahTrack.objects.get(pk=result["trackId"])

    def test_finish_upload_where_caller_has_no_generation_choice_should_use_the_recitation_default(self):
        # Arrange: the Django admin upload passes no choice.
        asset, quality = self._make_asset_with_default_quality()
        Asset.objects.filter(pk=asset.pk).update(generate_lower_qualities=True, generated_bitrates_kbps=[64])

        # Act
        track = self._finish_with_generation_choice(asset, quality)

        # Assert
        self.assertEqual(RecitationSurahTrack.GenerationStatus.PENDING, track.generation_status)
        self.assertEqual([64], track.generation_bitrates_kbps)

    def test_finish_upload_where_caller_opts_out_should_not_generate_despite_the_default(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        Asset.objects.filter(pk=asset.pk).update(generate_lower_qualities=True, generated_bitrates_kbps=[64])

        # Act
        track = self._finish_with_generation_choice(asset, quality, generation_bitrates_kbps=[])

        # Assert
        self.assertEqual(RecitationSurahTrack.GenerationStatus.NONE, track.generation_status)

    def test_finish_upload_where_size_and_duration_not_provided_should_compute_via_server_fallback(self):
        # Frontend omits size_bytes and duration_ms — server falls back to head_object for
        # size and mutagen (via get_object) for duration.
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001.mp3"
        filename = "anything_001.mp3"
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}
        s3.head_object.return_value = {"ContentLength": 123}
        body = Mock()
        body.iter_chunks.return_value = iter([b"mp3-", b"bytes"])
        head_body = Mock()
        head_body.read.return_value = mp3(length_header=b"Info")
        s3.get_object.side_effect = lambda **kwargs: {"Body": head_body if "Range" in kwargs else body}

        def get_duration(audio_file: BinaryIO) -> int:
            self.assertEqual(b"mp3-bytes", audio_file.read())
            return 9876

        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service,
                asset_recitation_audio_tracks_direct_upload_service.get_mp3_duration_ms.__name__,
                side_effect=get_duration,
            ),
        ):
            result = service.finish_upload(
                key=key,
                upload_id="upload-1",
                parts=[{"ETag": "etag-1", "PartNumber": 1}],
                asset_id=asset.id,
                filename=filename,
                # size_bytes and duration_ms intentionally omitted
            )

        # Assert — server-computed values stored
        track = RecitationSurahTrack.objects.get(audio_file=key)
        self.assertEqual(123, track.size_bytes)
        self.assertEqual(9876, track.duration_ms)
        self.assertIsNotNone(track.upload_finished_at)

        self.assertEqual(123, result["sizeBytes"])
        s3.head_object.assert_called_once()
        self.assertEqual(2, s3.get_object.call_count)  # the length-header check's range read, then the whole file
        body.iter_chunks.assert_called_once_with(chunk_size=service._DOWNLOAD_CHUNK_SIZE)
        body.close.assert_called_once_with()

    def _finish_duplicate(self, asset, quality, key: str) -> tuple[Mock, ItqanError]:
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}
        service = AssetRecitationAudioTracksDirectUploadService()
        with patch.object(service, "_get_s3_client", return_value=s3), self.assertRaises(ItqanError) as ctx:
            service.finish_upload(
                key=key,
                upload_id="upload-1",
                parts=[{"ETag": "etag-1", "PartNumber": 1}],
                asset_id=asset.id,
                filename="anything_001.mp3",
                size_bytes=1024,
                duration_ms=5000,
                quality_id=quality.id,
            )
        return s3, ctx.exception

    def test_finish_upload_where_draft_track_already_exists_should_delete_the_orphan_object(self):
        # Arrange (every upload has its own key, so the losing upload's object is named by no row)
        asset, quality = self._make_asset_with_default_quality()
        existing_key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-aaaaaaaaaaaa.mp3"
        baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file=existing_key)
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-bbbbbbbbbbbb.mp3"

        # Act
        s3, error = self._finish_duplicate(asset, quality, key)

        # Assert
        self.assertEqual(("duplicate_track", 409), (error.error_name, error.status_code))
        s3.delete_object.assert_called_once_with(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=f"media/{key}")
        self.assertEqual(1, RecitationSurahTrack.objects.filter(asset_id=asset.id, surah_number=1).count())

    def test_finish_upload_where_surah_is_only_published_should_create_the_draft_track(self):
        # Arrange (B40: the published row of a surah never blocks a new draft upload)
        asset, quality = self._make_asset_with_default_quality()
        RecitationSurahTrack.objects.create(
            asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3", is_published=True
        )
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-cccccccccccc.mp3"
        s3 = Mock()
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.finish_upload(
                key=key,
                upload_id="u",
                parts=[{"ETag": "e", "PartNumber": 1}],
                asset_id=asset.id,
                filename="001.mp3",
                duration_ms=1000,
                size_bytes=10,
            )

        # Assert
        draft = RecitationSurahTrack.objects.get(pk=result["trackId"])
        self.assertFalse(draft.is_published)
        self.assertEqual(key, draft.audio_file.name)
        self.assertEqual(2, RecitationSurahTrack.objects.filter(quality=quality, surah_number=1).count())

    def test_start_upload_where_surah_already_has_a_track_should_raise_duplicate_track_before_writing(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=quality,
            surah_number=1,
            audio_file=f"uploads/assets/{asset.id}/recitations/{quality.id}/001.mp3",
        )
        s3 = Mock()
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3), self.assertRaises(ItqanError) as ctx:
            service.start_upload(asset_id=asset.id, filename="001.mp3", quality_id=quality.id)

        # Assert
        self.assertEqual(("duplicate_track", 409), (ctx.exception.error_name, ctx.exception.status_code))
        s3.create_multipart_upload.assert_not_called()

    def test_start_upload_where_replacing_a_draft_track_should_name_it_in_the_key_without_deleting_it(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "u-1"}
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.start_upload(asset_id=asset.id, filename="001.mp3", quality_id=quality.id, replace=True)

        # Assert
        self.assertEqual(("u-1", old.pk), (result["uploadId"], result["replacesTrackId"]))
        self.assertTrue(result["key"].endswith(f"-r{old.pk}-{draft_state_digest('old/001.mp3', None)}.mp3"))
        self.assertEqual(old.pk, service.parse_key(result["key"]).replaces_track_id)
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=old.pk).exists())

    def test_start_upload_where_replacing_but_no_draft_track_exists_should_start_a_plain_upload(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        s3 = Mock()
        s3.create_multipart_upload.return_value = {"UploadId": "u-1"}
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.start_upload(asset_id=asset.id, filename="001.mp3", quality_id=quality.id, replace=True)

        # Assert
        self.assertIsNone(result["replacesTrackId"])
        self.assertIsNone(service.parse_key(result["key"]).replaces_track_id)

    def _replacing_key(
        self, asset: Asset, quality: RecitationQuality, token: str, track_id: int, audio_name: str = "old/001.mp3"
    ) -> str:
        """A replacement key naming ``track_id`` as it was with ``audio_name`` and the timings it has now."""
        digest = draft_state_digest(
            audio_name, RecitationVersionRepository().timing_fingerprints([track_id]).get(track_id)
        )
        return f"uploads/assets/{asset.id}/recitations/{quality.id}/001-{token}-r{track_id}-{digest}.mp3"

    def _finish_replacing(
        self, asset: Asset, quality: RecitationQuality, key: str, s3: Mock | None = None, allow_replace: bool = True
    ) -> dict:
        s3 = s3 or Mock()
        service = AssetRecitationAudioTracksDirectUploadService()
        with patch.object(service, "_get_s3_client", return_value=s3):
            return service.finish_upload(
                key=key,
                upload_id="u",
                parts=[{"ETag": "e", "PartNumber": 1}],
                asset_id=asset.id,
                filename="001.mp3",
                duration_ms=1000,
                size_bytes=10,
                quality_id=quality.id,
                allow_replace=allow_replace,
            )

    def test_finish_upload_where_caller_may_not_replace_should_refuse_a_replacement_key_before_completing(self):
        # Arrange: the Django admin finish doesn't check delete permission, so it can't finish a replacement.
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        key = self._replacing_key(asset, quality, "a2a2a2a2a2a2", old.pk)
        s3 = Mock()

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key, s3, allow_replace=False)

        # Assert
        self.assertEqual(("replace_not_allowed", 403), (ctx.exception.error_name, ctx.exception.status_code))
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=old.pk).exists())
        s3.complete_multipart_upload.assert_not_called()

    def test_finish_upload_where_replacing_should_lock_the_quality_before_the_track(self):
        # Arrange: lower-bitrate generation locks the quality, then the track; the swap must do the same.
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        key = self._replacing_key(asset, quality, "a3a3a3a3a3a3", old.pk)
        calls = Mock()
        module = "apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service"

        def delete_tracks(_service, track_ids):
            RecitationSurahTrack.objects.filter(pk__in=track_ids).delete()
            return [quality]

        # Act
        with (
            patch(f"{module}.RecitationQualityRepository.lock_quality", autospec=True) as lock_quality,
            patch(f"{module}.RecitationService.delete_tracks", autospec=True, side_effect=delete_tracks) as delete,
        ):
            calls.attach_mock(lock_quality, "lock_quality")
            calls.attach_mock(delete, "delete_tracks")
            self._finish_replacing(asset, quality, key)

        # Assert
        self.assertEqual(["lock_quality", "delete_tracks"], [c[0] for c in calls.mock_calls])
        self.assertEqual(quality.id, lock_quality.call_args.args[1])

    def test_finish_upload_where_key_names_the_draft_track_should_swap_it_and_drop_its_timings(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        baker.make(RecitationAyahTiming, track=old)
        key = self._replacing_key(asset, quality, "dddddddddddd", old.pk)

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            result = self._finish_replacing(asset, quality, key)

        # Assert
        self.assertEqual(([old.pk], [quality.id]), (result["replacedTrackIds"], result["replacedQualityIds"]))
        self.assertFalse(RecitationSurahTrack.objects.filter(pk=old.pk).exists())
        self.assertFalse(RecitationAyahTiming.objects.filter(track_id=old.pk).exists())
        new = RecitationSurahTrack.objects.get(asset=asset, quality=quality, surah_number=1, is_published=False)
        self.assertEqual((result["trackId"], key), (new.pk, new.audio_file.name))

    def test_finish_upload_where_key_names_no_track_should_not_delete_the_draft_track(self):
        # Arrange: an ordinary upload can't turn into a replacement at finish.
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-cccccccccccc.mp3"

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key)

        # Assert
        self.assertEqual("duplicate_track", ctx.exception.error_name)
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=old.pk).exists())

    def test_finish_upload_where_another_draft_replaced_the_named_one_should_keep_it(self):
        # Arrange: the track named at start was replaced by someone else before this finish.
        asset, quality = self._make_asset_with_default_quality()
        named = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="a/001.mp3")
        key = self._replacing_key(asset, quality, "bcbcbcbcbcbc", named.pk)
        named.delete()
        successor = baker.make(
            RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="b/001.mp3"
        )
        baker.make(RecitationAyahTiming, track=successor)
        s3 = Mock()

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key, s3)

        # Assert
        self.assertEqual("duplicate_track", ctx.exception.error_name)
        self.assertTrue(RecitationAyahTiming.objects.filter(track=successor).exists())
        s3.delete_object.assert_called_once_with(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=f"media/{key}")

    def test_finish_upload_where_replacing_and_the_new_track_cannot_be_saved_should_keep_the_old_one(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        baker.make(RecitationAyahTiming, track=old)
        key = self._replacing_key(asset, quality, "eeeeeeeeeeee", old.pk)

        # Act
        with (
            patch(
                "apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service."
                "RecitationTrackRepository.create_recitation_track",
                side_effect=IntegrityError("race"),
            ),
            self.assertRaises(ItqanError) as ctx,
        ):
            self._finish_replacing(asset, quality, key)

        # Assert
        self.assertEqual("duplicate_track", ctx.exception.error_name)
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=old.pk).exists())
        self.assertTrue(RecitationAyahTiming.objects.filter(track_id=old.pk).exists())

    def test_finish_upload_where_a_restore_pointed_the_named_track_at_other_audio_should_keep_it(self):
        # Arrange: same track id, but a version restore replaced its audio and timings after start.
        asset, quality = self._make_asset_with_default_quality()
        named = baker.make(
            RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="restored/001.mp3"
        )
        baker.make(RecitationAyahTiming, track=named)
        key = self._replacing_key(asset, quality, "abababababab", named.pk, audio_name="old/001.mp3")
        s3 = Mock()

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key, s3)

        # Assert
        self.assertEqual("duplicate_track", ctx.exception.error_name)
        self.assertTrue(RecitationAyahTiming.objects.filter(track=named).exists())
        s3.delete_object.assert_called_once_with(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=f"media/{key}")

    def test_finish_upload_where_the_named_tracks_timings_changed_since_start_should_keep_it(self):
        # Arrange: same track and audio, but a restore (or an upload) changed its timings after start.
        asset, quality = self._make_asset_with_default_quality()
        named = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        key = self._replacing_key(asset, quality, "acacacacacac", named.pk)
        baker.make(RecitationAyahTiming, track=named, ayah_key="1:1", start_ms=0, end_ms=1000)

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key)

        # Assert
        self.assertEqual("duplicate_track", ctx.exception.error_name)
        self.assertTrue(RecitationAyahTiming.objects.filter(track=named).exists())

    def _finish(self, asset: Asset, quality: RecitationQuality, key: str, s3: Mock, **kwargs) -> dict:
        service = AssetRecitationAudioTracksDirectUploadService()
        with patch.object(service, "_get_s3_client", return_value=s3):
            return service.finish_upload(
                key=key,
                upload_id="u",
                parts=[{"ETag": "e", "PartNumber": 1}],
                asset_id=asset.id,
                filename="001.mp3",
                duration_ms=1000,
                quality_id=quality.id,
                **kwargs,
            )

    def test_finish_upload_where_size_cannot_be_read_should_keep_the_upload(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-cdcdcdcdcdcd.mp3"
        s3 = Mock()
        s3.head_object.side_effect = RuntimeError("R2 down")

        # Act: a read failure is not worth losing a completed upload over.
        result = self._finish(asset, quality, key, s3)

        # Assert
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=result["trackId"]).exists())
        s3.delete_object.assert_not_called()

    def test_finish_upload_where_the_transaction_fails_after_the_row_is_saved_should_delete_the_object(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-efefefefefef.mp3"
        s3 = Mock()

        # Act
        with (
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service.transaction,
                "on_commit",
                side_effect=RuntimeError("late failure"),
            ),
            self.assertRaises(RuntimeError),
        ):
            self._finish(asset, quality, key, s3, size_bytes=10)

        # Assert
        self.assertFalse(RecitationSurahTrack.objects.filter(asset=asset).exists())
        s3.delete_object.assert_called_once_with(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=f"media/{key}")

    def test_finish_upload_where_the_commit_happened_but_raised_should_keep_the_object_a_track_names(self):
        # Arrange: the commit's acknowledgment was lost; the track row (stood in for here) names the object.
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-b1b1b1b1b1b1.mp3"
        s3 = Mock()
        module = "apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service"

        # Act
        with (
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service.transaction,
                "on_commit",
                side_effect=RuntimeError("lost acknowledgment"),
            ),
            patch(f"{module}.RecitationTrackRepository.get_file_names_in_use", return_value={key}),
            self.assertRaises(RuntimeError),
        ):
            self._finish(asset, quality, key, s3, size_bytes=10)

        # Assert
        s3.delete_object.assert_not_called()

    def test_finish_upload_where_the_reference_check_fails_should_keep_the_object(self):
        # Arrange: the database can't be asked whether a track names the object.
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-c1c1c1c1c1c1.mp3"
        s3 = Mock()
        module = "apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service"

        # Act
        with (
            patch.object(
                asset_recitation_audio_tracks_direct_upload_service.transaction,
                "on_commit",
                side_effect=RuntimeError("late failure"),
            ),
            patch(f"{module}.RecitationTrackRepository.get_file_names_in_use", side_effect=RuntimeError("db down")),
            self.assertRaises(RuntimeError) as ctx,
        ):
            self._finish(asset, quality, key, s3, size_bytes=10)

        # Assert
        self.assertEqual("late failure", str(ctx.exception))
        s3.delete_object.assert_not_called()

    def test_finish_upload_where_completing_fails_should_not_delete_the_object(self):
        # Arrange: a repeated finish; the object may belong to a track an earlier finish saved.
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-a1a1a1a1a1a1.mp3"
        s3 = Mock()
        s3.complete_multipart_upload.side_effect = RuntimeError("NoSuchUpload")

        # Act
        with self.assertRaises(RuntimeError):
            self._finish(asset, quality, key, s3, size_bytes=10)

        # Assert
        s3.delete_object.assert_not_called()

    def test_finish_upload_where_the_named_draft_is_already_gone_should_just_create_the_track(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = self._replacing_key(asset, quality, "ffffffffffff", 987654)

        # Act
        result = self._finish_replacing(asset, quality, key)

        # Assert
        self.assertEqual([], result["replacedTrackIds"])
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=result["trackId"]).exists())

    def test_abort_upload_should_abort_r2_multipart(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        r2_key = f"media/uploads/assets/{asset.id}/recitations/{quality.id}/001.mp3"

        s3 = Mock()
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.abort_upload(key=r2_key, upload_id="upload-1")

        # Assert
        s3.abort_multipart_upload.assert_called_once()
        call_kwargs = s3.abort_multipart_upload.call_args[1]
        self.assertEqual(r2_key, call_kwargs["Key"])
        self.assertEqual("upload-1", call_kwargs["UploadId"])
        self.assertTrue(result["aborted"])

    def test_cleanup_stuck_uploads_where_initiated_is_older_than_cutoff_should_abort_upload(self):
        # Arrange
        s3 = Mock()
        now = timezone.now()
        old_initiated = now - timedelta(hours=3)  # older than 2 hours (cutoff)
        new_initiated = now - timedelta(minutes=5)
        s3.list_multipart_uploads.return_value = {
            "Uploads": [
                {"Key": "media/uploads/assets/1/recitations/001.mp3", "UploadId": "old-1", "Initiated": old_initiated},
                {"Key": "media/uploads/assets/1/recitations/002.mp3", "UploadId": "new-1", "Initiated": new_initiated},
            ]
        }

        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            patch.object(service, "_abort", return_value=True) as abort,
        ):
            result = service.cleanup_stuck_uploads(older_than_hours=2)

        # Assert
        abort.assert_called_once_with(s3, "media/uploads/assets/1/recitations/001.mp3", "old-1")
        self.assertEqual(1, result["abortedUploads"])
        self.assertTrue(result["complete"])

    def test_cleanup_stuck_uploads_where_budget_runs_out_should_stop_and_report_incomplete(self):
        # Arrange - a long list must end inside the task's soft time limit; the next run takes the rest
        s3 = Mock()
        old_initiated = timezone.now() - timedelta(hours=3)
        s3.list_multipart_uploads.return_value = {
            "Uploads": [
                {
                    "Key": f"media/uploads/assets/1/recitations/{n:03}.mp3",
                    "UploadId": f"u-{n}",
                    "Initiated": old_initiated,
                }
                for n in range(5)
            ]
        }
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            self.assertLogs(
                "apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service", "WARNING"
            ),
        ):
            result = service.cleanup_stuck_uploads(older_than_hours=2, budget_seconds=0)

        # Assert
        s3.abort_multipart_upload.assert_not_called()
        self.assertEqual(0, result["abortedUploads"])
        self.assertFalse(result["complete"])

    def test_cleanup_stuck_uploads_where_listing_fails_or_is_truncated_should_report_incomplete(self):
        # Arrange - R2 lists at most 1000 uploads; a failed or partial listing did not cover everything
        old_initiated = timezone.now() - timedelta(hours=3)
        failing = Mock()
        failing.list_multipart_uploads.side_effect = ConnectionError("r2 down")
        truncated = Mock()
        truncated.list_multipart_uploads.return_value = {
            "IsTruncated": True,
            "Uploads": [
                {"Key": "media/uploads/assets/1/recitations/001.mp3", "UploadId": "u-1", "Initiated": old_initiated}
            ],
        }
        service = AssetRecitationAudioTracksDirectUploadService()

        for s3, aborted in ((failing, 0), (truncated, 1)):
            with self.subTest(truncated=s3 is truncated):
                # Act
                with (
                    patch.object(service, "_get_s3_client", return_value=s3),
                    (
                        self.assertLogs(asset_recitation_audio_tracks_direct_upload_service.logger.name, "ERROR")
                        if s3 is failing
                        else nullcontext()
                    ),
                ):
                    result = service.cleanup_stuck_uploads(older_than_hours=2)

                # Assert
                self.assertFalse(result["complete"])
                self.assertEqual(aborted, result["abortedUploads"])

    def test_cleanup_task_where_run_left_uploads_after_progress_should_continue_soon(self):
        # Arrange - (result, whether the task queues itself again)
        cases = [
            ({"abortedUploads": 3, "complete": False}, True),
            ({"abortedUploads": 0, "complete": False}, False),
            ({"abortedUploads": 3, "complete": True}, False),
        ]
        for result, continues in cases:
            with self.subTest(result=result):
                # Act
                with (
                    patch.object(
                        AssetRecitationAudioTracksDirectUploadService,
                        AssetRecitationAudioTracksDirectUploadService.cleanup_stuck_uploads.__name__,
                        return_value=result,
                    ),
                    patch.object(cleanup_stuck_multipart_uploads_task, "apply_async") as apply_async,
                ):
                    cleanup_stuck_multipart_uploads_task(older_than_hours=2)

                # Assert
                self.assertEqual(continues, apply_async.called)
                if continues:
                    apply_async.assert_called_once_with(
                        kwargs={"older_than_hours": 2}, countdown=CLEANUP_CONTINUE_AFTER_SECONDS
                    )

    def test_cleanup_stuck_uploads_where_upload_already_gone_should_not_count_it(self):
        # Arrange - completed or aborted between the listing and the abort
        s3 = Mock()
        s3.list_multipart_uploads.return_value = {
            "Uploads": [
                {
                    "Key": "media/uploads/assets/1/recitations/001.mp3",
                    "UploadId": "u-1",
                    "Initiated": timezone.now() - timedelta(hours=3),
                }
            ]
        }
        s3.abort_multipart_upload.side_effect = ClientError({"Error": {"Code": "NoSuchUpload"}}, "AbortMultipartUpload")
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3):
            result = service.cleanup_stuck_uploads(older_than_hours=2)

        # Assert
        self.assertEqual(0, result["abortedUploads"])
        self.assertTrue(result["complete"])

    def test_cleanup_task_where_continuation_cannot_be_queued_should_keep_the_run_result(self):
        # Arrange
        result = {"abortedUploads": 3, "complete": False}

        # Act
        with (
            patch.object(
                AssetRecitationAudioTracksDirectUploadService,
                AssetRecitationAudioTracksDirectUploadService.cleanup_stuck_uploads.__name__,
                return_value=result,
            ),
            patch.object(cleanup_stuck_multipart_uploads_task, "apply_async", side_effect=OSError("broker down")),
            self.assertLogs("apps.content.tasks", "ERROR"),
        ):
            returned = cleanup_stuck_multipart_uploads_task(older_than_hours=2)

        # Assert
        self.assertEqual(result, returned)

    def test_cleanup_stuck_uploads_where_soft_time_limit_hits_should_propagate(self):
        # Arrange - the broad except used to swallow it, so the worker killed the task instead
        s3 = Mock()
        s3.list_multipart_uploads.return_value = {
            "Uploads": [
                {
                    "Key": "media/uploads/assets/1/recitations/001.mp3",
                    "UploadId": "u-1",
                    "Initiated": timezone.now() - timedelta(hours=3),
                }
            ]
        }
        s3.abort_multipart_upload.side_effect = SoftTimeLimitExceeded()
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act / Assert
        with patch.object(service, "_get_s3_client", return_value=s3), self.assertRaises(SoftTimeLimitExceeded):
            service.cleanup_stuck_uploads(older_than_hours=2)

    def test_cleanup_stuck_uploads_where_several_uploads_should_build_one_storage_client(self):
        # Arrange
        s3 = Mock()
        old_initiated = timezone.now() - timedelta(hours=3)
        s3.list_multipart_uploads.return_value = {
            "Uploads": [
                {
                    "Key": f"media/uploads/assets/1/recitations/{n:03}.mp3",
                    "UploadId": f"u-{n}",
                    "Initiated": old_initiated,
                }
                for n in range(3)
            ]
        }
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with patch.object(service, "_get_s3_client", return_value=s3) as get_client:
            result = service.cleanup_stuck_uploads(older_than_hours=2)

        # Assert - one client, with the cleanup's bounded timeouts and retries
        get_client.assert_called_once_with(**CLEANUP_STORAGE_CONFIG)
        self.assertEqual(3, s3.abort_multipart_upload.call_count)
        self.assertEqual(3, result["abortedUploads"])

    # B44: MP3s with no Xing/Info length header are refused at finish.

    def _s3_serving(self, data: bytes) -> Mock:
        """An R2 client whose object is ``data``, answering range reads the way R2 does."""
        s3 = Mock()
        s3.complete_multipart_upload.return_value = {}

        def get_object(Bucket: str, Key: str, Range: str) -> dict:
            start, end = (int(n) for n in Range.removeprefix("bytes=").split("-"))
            body = Mock()
            body.read.return_value = data[start : end + 1]
            return {"Body": body}

        s3.get_object.side_effect = get_object
        return s3

    def test_finish_upload_where_mp3_has_no_length_header_should_refuse_it_and_delete_the_object(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/067-aaaaaaaaaaaa.mp3"
        s3 = self._s3_serving(mp3())
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=s3),
            translation.override("en"),
            self.assertRaises(ItqanError) as ctx,
        ):
            service.finish_upload(
                key=key,
                upload_id="u",
                parts=[{"ETag": "e", "PartNumber": 1}],
                asset_id=asset.id,
                filename="067.mp3",
                duration_ms=1000,
                size_bytes=10,
                generation_bitrates_kbps=[],
            )

        # Assert
        error = ctx.exception
        self.assertEqual(("mp3_length_header_missing", 400), (error.error_name, error.status_code))
        self.assertTrue(error.message.startswith("Al-Mulk: "))
        self.assertEqual(67, error.extra["surah_number"])
        self.assertTrue(error.extra["fix_url"].startswith("https://"))
        s3.delete_object.assert_called_once_with(Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=f"media/{key}")
        self.assertFalse(RecitationSurahTrack.objects.filter(asset=asset).exists())

    def test_finish_upload_where_mp3_has_no_length_header_should_name_the_surah_in_arabic(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/067-aaaaaaaaaaaa.mp3"
        service = AssetRecitationAudioTracksDirectUploadService()

        # Act
        with (
            patch.object(service, "_get_s3_client", return_value=self._s3_serving(mp3())),
            translation.override("ar"),
            self.assertRaises(ItqanError) as ctx,
        ):
            service.finish_upload(
                key=key,
                upload_id="u",
                parts=[{"ETag": "e", "PartNumber": 1}],
                asset_id=asset.id,
                filename="067.mp3",
                duration_ms=1000,
                size_bytes=10,
                generation_bitrates_kbps=[],
            )

        # Assert
        self.assertTrue(ctx.exception.message.startswith("الملك"))
        self.assertIn("ترويسة", ctx.exception.message)

    def test_finish_upload_where_replacement_has_no_length_header_should_keep_the_draft_track(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        old = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="old/001.mp3")
        baker.make(RecitationAyahTiming, track=old)
        key = self._replacing_key(asset, quality, "e1e1e1e1e1e1", old.pk)

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key, self._s3_serving(mp3()))

        # Assert
        self.assertEqual("mp3_length_header_missing", ctx.exception.error_name)
        self.assertTrue(RecitationSurahTrack.objects.filter(pk=old.pk).exists())
        self.assertTrue(RecitationAyahTiming.objects.filter(track_id=old.pk).exists())

    def test_finish_upload_where_mp3_has_a_length_header_should_create_the_track_from_one_range_read(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-aaaaaaaaaaaa.mp3"
        s3 = self._s3_serving(mp3(length_header=b"Info", id3_payload_bytes=2000, frames=400))  # past the read

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self._finish_replacing(asset, quality, key, s3, allow_replace=False)

        # Assert
        self.assertTrue(RecitationSurahTrack.objects.filter(audio_file=key).exists())
        s3.get_object.assert_called_once_with(
            Bucket=settings.CLOUDFLARE_R2_BUCKET, Key=f"media/{key}", Range=f"bytes=0-{AUDIO_HEAD_BYTES - 1}"
        )
        s3.delete_object.assert_not_called()

    def test_finish_upload_where_a_large_cover_precedes_the_audio_should_read_from_where_the_audio_starts(self):
        # Arrange (a 600 KB cover picture in the ID3 tag; the audio has no length header)
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-aaaaaaaaaaaa.mp3"
        data = mp3(id3_payload_bytes=600_000, frames=400)
        s3 = self._s3_serving(data)

        # Act
        with self.assertRaises(ItqanError) as ctx:
            self._finish_replacing(asset, quality, key, s3, allow_replace=False)

        # Assert
        self.assertEqual("mp3_length_header_missing", ctx.exception.error_name)
        self.assertEqual(
            ["bytes=0-" + str(AUDIO_HEAD_BYTES - 1), f"bytes=600010-{600010 + AUDIO_HEAD_BYTES - 1}"],
            [call.kwargs["Range"] for call in s3.get_object.call_args_list],
        )

    def test_finish_upload_where_the_start_of_the_file_cannot_be_read_should_keep_the_upload(self):
        # Arrange
        asset, quality = self._make_asset_with_default_quality()
        key = f"uploads/assets/{asset.id}/recitations/{quality.id}/001-aaaaaaaaaaaa.mp3"
        s3 = Mock()
        s3.get_object.side_effect = RuntimeError("R2 is down")

        # Act
        with self.captureOnCommitCallbacks(execute=False):
            self._finish_replacing(asset, quality, key, s3, allow_replace=False)

        # Assert
        self.assertTrue(RecitationSurahTrack.objects.filter(audio_file=key).exists())
        s3.delete_object.assert_not_called()
