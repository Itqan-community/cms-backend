from __future__ import annotations

import io
from unittest.mock import Mock, patch

from django.core.management import call_command
from model_bakery import baker

from apps.content.models import Asset, CategoryChoice, RecitationQuality, RecitationSurahTrack, Reciter, Riwayah
from apps.content.services.admin.asset_recitation_audio_tracks_direct_upload_service import (
    AssetRecitationAudioTracksDirectUploadService,
)
from apps.content.tests.mp3_bytes import mp3
from apps.core.tests.base import BaseTestCase


class ReportMp3LengthHeadersCommandTest(BaseTestCase):
    def _recitation(self) -> tuple[Asset, RecitationQuality]:
        asset = baker.make(
            Asset,
            name="test",
            category=CategoryChoice.RECITATION,
            reciter=baker.make(Reciter),
            riwayah=baker.make(Riwayah, name="Test Riwayah"),
        )
        return asset, RecitationQuality.objects.get(asset=asset, is_default=True)

    def _s3_serving(self, files: dict[str, bytes]) -> Mock:
        s3 = Mock()

        def get_object(Bucket: str, Key: str, Range: str) -> dict:
            if Key not in files:
                raise RuntimeError("NoSuchKey")
            start, end = (int(n) for n in Range.removeprefix("bytes=").split("-"))
            body = Mock()
            body.read.return_value = files[Key][start : end + 1]
            return {"Body": body}

        s3.get_object.side_effect = get_object
        return s3

    def _run(self, s3: Mock, *args: str) -> tuple[list[str], str]:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(
            AssetRecitationAudioTracksDirectUploadService,
            AssetRecitationAudioTracksDirectUploadService._get_s3_client.__name__,
            return_value=s3,
        ):
            call_command("report_mp3_length_headers", *args, "--workers", "2", stdout=out, stderr=err)
        return out.getvalue().splitlines(), err.getvalue()

    def test_handle_where_some_tracks_lack_the_header_should_list_only_those(self):
        # Arrange
        asset, quality = self._recitation()
        good = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="a/001.mp3")
        bad = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=2, audio_file="a/002.mp3")
        gone = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=3, audio_file="a/003.mp3")
        s3 = self._s3_serving({"media/a/001.mp3": mp3(length_header=b"Info"), "media/a/002.mp3": mp3()})

        # Act
        rows, summary = self._run(s3)

        # Assert
        self.assertEqual("track_id,asset_id,quality_id,surah_number,audio_file,status", rows[0])
        self.assertEqual(
            [
                f"{bad.id},{asset.id},{quality.id},2,a/002.mp3,missing",
                f"{gone.id},{asset.id},{quality.id},3,a/003.mp3,read_failed",
            ],
            rows[1:],
        )
        self.assertNotIn(f"{good.id},", "\n".join(rows[1:]))
        self.assertIn("3 uploaded track(s): 1 missing, 1 present, 1 read_failed.", summary)

    def test_handle_where_asset_given_should_skip_other_recitations_and_generated_copies(self):
        # Arrange
        asset, quality = self._recitation()
        other, other_quality = self._recitation()
        source = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="a/001.mp3")
        baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=baker.make(RecitationQuality, asset=asset, is_default=False),
            surah_number=1,
            audio_file="a/64/001.mp3",
            generated_from=source,
        )
        published_copy_quality = baker.make(RecitationQuality, asset=asset, is_default=False, generated_from=quality)
        baker.make(  # a published generated copy: no link to its source track, only its quality's
            RecitationSurahTrack,
            asset=asset,
            quality=published_copy_quality,
            surah_number=1,
            audio_file="a/32/001.mp3",
            is_published=True,
        )
        baker.make(RecitationSurahTrack, asset=other, quality=other_quality, surah_number=1, audio_file="b/001.mp3")
        s3 = self._s3_serving({"media/a/001.mp3": mp3()})

        # Act
        rows, summary = self._run(s3, "--asset", str(asset.id), "--all-rows")

        # Assert
        self.assertEqual([f"{source.id},{asset.id},{quality.id},1,a/001.mp3,missing"], rows[1:])
        self.assertEqual(1, s3.get_object.call_count)

    def test_handle_where_draft_and_published_rows_share_a_file_should_read_it_once(self):
        # Arrange
        asset, quality = self._recitation()
        draft = baker.make(RecitationSurahTrack, asset=asset, quality=quality, surah_number=1, audio_file="a/001.mp3")
        published = baker.make(
            RecitationSurahTrack,
            asset=asset,
            quality=quality,
            surah_number=1,
            audio_file="a/001.mp3",
            is_published=True,
        )
        s3 = self._s3_serving({"media/a/001.mp3": mp3()})

        # Act
        rows, _summary = self._run(s3)

        # Assert
        self.assertEqual(
            sorted(
                [
                    f"{draft.id},{asset.id},{quality.id},1,a/001.mp3,missing",
                    f"{published.id},{asset.id},{quality.id},1,a/001.mp3,missing",
                ]
            ),
            sorted(rows[1:]),
        )
        self.assertEqual(1, s3.get_object.call_count)
