from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest

from apps.content.models import RecitationAyahTiming, RecitationSurahTrack
from apps.content.repositories.recitation import RecitationRepository
from apps.content.services.recitation import RecitationService
from apps.content.services.recitation_range import RecitationRangeService
from apps.core.uploads import recitation_ayah_slice_key, recitation_draft_audio_key
from apps.usage_tracking.models import AssetDownloadFileKind
from apps.usage_tracking.services.download_paths import (
    DownloadFile,
    RangeClip,
    normalize_country,
    parse_download_path,
    parse_range_clip_path,
)


class TestParseDownloadPath:
    def test_parse_download_path_where_surah_mp3_should_return_surah_file(self):
        # Act
        parsed = parse_download_path("/media/uploads/assets/13/recitations/091.mp3")

        # Assert
        assert parsed == DownloadFile(13, AssetDownloadFileKind.SURAH, 91, None)

    def test_parse_download_path_where_surah_has_other_extension_should_return_surah_file(self):
        # Act
        parsed = parse_download_path("/media/uploads/assets/7/recitations/002.m4a")

        # Assert
        assert parsed == DownloadFile(7, AssetDownloadFileKind.SURAH, 2, None)

    def test_parse_download_path_where_ayah_audio_should_collapse_to_surah(self):
        # Act
        parsed = parse_download_path("/media/uploads/assets/5/recitations/12/002/ayah_255.mp3")

        # Assert
        assert parsed == DownloadFile(5, AssetDownloadFileKind.AYAH, 2, None)

    def test_parse_download_path_where_version_file_should_return_version_id(self):
        # Act
        parsed = parse_download_path("/media/uploads/assets/9/versions/44/mushaf-hafs.zip")

        # Assert
        assert parsed == DownloadFile(9, AssetDownloadFileKind.VERSION, None, 44)

    def test_parse_download_path_where_tmp_version_folder_should_return_null_version(self):
        # Act
        parsed = parse_download_path("/media/uploads/assets/9/versions/tmp-1a2b3c4d/file.json")

        # Assert
        assert parsed == DownloadFile(9, AssetDownloadFileKind.VERSION, None, None)

    def test_parse_download_path_where_thumbnail_or_preview_should_return_none(self):
        # Act / Assert
        assert parse_download_path("/media/uploads/assets/9/cover.png") is None
        assert parse_download_path("/media/uploads/assets/9/preview/shot.png") is None
        assert parse_download_path("/media/uploads/reciters/3/icon.png") is None

    def test_parse_download_path_where_no_media_prefix_should_return_none(self):
        # Act / Assert
        assert parse_download_path("/uploads/assets/13/recitations/091.mp3") is None


_RECITATIONS = "/media/uploads/assets/11/recitations/"


def _built_range_key() -> str:
    """A range key as `RecitationRangeService` names it, its version token included."""
    service = RecitationRangeService()
    track = RecitationSurahTrack(audio_file="uploads/assets/11/recitations/106/013.mp3")
    timings = [RecitationAyahTiming(ayah_key="13:1", start_ms=0, end_ms=1000)]
    return service.build_range_key(11, 106, 13, 1, 7, service._source_version(track, timings))


class TestParseDownloadPathStoredAudioNames:
    @pytest.mark.parametrize(
        "name",
        [
            "106/001.mp3",
            "106/001-b84a69a2213b.mp3",
            "106/001-b84a69a2213b-r1170-8fced12b6331.mp3",
        ],
    )
    def test_parse_download_path_where_per_quality_surah_track_should_return_surah_file(self, name):
        # Act
        parsed = parse_download_path(_RECITATIONS + name)

        # Assert
        assert parsed == DownloadFile(11, AssetDownloadFileKind.SURAH, 1, None)

    @pytest.mark.parametrize(
        ("name", "surah"),
        [
            ("106/013/ayah_027_f4be841c9cf4.mp3", 13),
            ("106/001/range_001_007_b1_abc123.mp3", 1),
        ],
    )
    def test_parse_download_path_where_content_addressed_ayah_audio_should_return_ayah_file(self, name, surah):
        # Act
        parsed = parse_download_path(_RECITATIONS + name)

        # Assert
        assert parsed == DownloadFile(11, AssetDownloadFileKind.AYAH, surah, None)

    @pytest.mark.parametrize(
        "name",
        [
            "106/001/waveform_peaks.bin",
            "106/115.mp3",
            "106/001-b84a69a2213b.mp3/x",
            "106/001-nothex.mp3",
            "106/115/range_001_007_b1_abc123.mp3",
        ],
    )
    def test_parse_download_path_where_not_a_stored_audio_name_should_return_none(self, name):
        # Act
        parsed = parse_download_path(_RECITATIONS + name)

        # Assert
        assert parsed is None

    @pytest.mark.parametrize(
        ("key", "file_kind"),
        [
            (recitation_draft_audio_key(11, 106, 13), AssetDownloadFileKind.SURAH),
            (
                recitation_draft_audio_key(11, 106, 13, replaces_track_id=1170, replaces_state="8fced12b6331"),
                AssetDownloadFileKind.SURAH,
            ),
            (recitation_ayah_slice_key(11, 106, 13, 27, "track.mp3", 0, 1000), AssetDownloadFileKind.AYAH),
            (_built_range_key(), AssetDownloadFileKind.AYAH),
        ],
        ids=["surah_track", "replacement_track", "ayah_slice", "range_clip"],
    )
    def test_parse_download_path_where_key_comes_from_our_builders_should_be_recognized(self, key, file_kind):
        # Act
        parsed = parse_download_path(f"/media/{key}")

        # Assert
        assert parsed == DownloadFile(11, file_kind, 13, None)

    def test_parse_download_path_where_ayah_is_not_sliced_yet_should_recognize_the_url_we_return(self):
        # Arrange (the service names the file itself while the timing row has none)
        repo = MagicMock(spec=RecitationRepository)
        repo.get_asset_object.return_value.recitation_qualities.filter.return_value.first.return_value.id = 106
        repo.get_ayah_timing_for_asset.return_value = RecitationAyahTiming(size_bytes=1000)

        # Act
        audio_url = RecitationService(repo).get_ayah_audio_data(11, "13:27")["audio_url"]
        parsed = parse_download_path(urlsplit(audio_url).path)

        # Assert
        assert parsed == DownloadFile(11, AssetDownloadFileKind.AYAH, 13, None)


class TestNormalizeCountry:
    def test_normalize_country_where_value_missing_or_odd_should_return_two_upper_chars(self):
        # Act / Assert
        assert normalize_country("SA") == "SA"
        assert normalize_country("sa") == "SA"
        assert normalize_country("") == "XX"
        assert normalize_country(None) == "XX"
        assert normalize_country("T1") == "T1"
        assert normalize_country("XYZ") == "XY"


class TestParseDownloadPathBounds:
    def test_parse_download_path_where_asset_id_exceeds_db_integer_should_return_none(self):
        # Act / Assert
        assert parse_download_path("/media/uploads/assets/99999999999/recitations/001.mp3") is None
        assert parse_download_path("/media/uploads/assets/2147483648/versions/1/file.zip") is None

    def test_parse_download_path_where_version_id_exceeds_db_integer_should_return_null_version(self):
        # Act
        parsed = parse_download_path("/media/uploads/assets/9/versions/99999999999/file.zip")

        # Assert
        assert parsed == DownloadFile(9, AssetDownloadFileKind.VERSION, None, None)

    def test_parse_download_path_where_surah_outside_1_to_114_should_return_none(self):
        # Act / Assert
        assert parse_download_path("/media/uploads/assets/13/recitations/000.mp3") is None
        assert parse_download_path("/media/uploads/assets/13/recitations/999.mp3") is None
        assert parse_download_path("/media/uploads/assets/13/recitations/1/115/ayah_001.mp3") is None
        assert parse_download_path("/media/uploads/assets/13/recitations/114.mp3") is not None


class TestParseRangeClipPath:
    def test_parse_range_clip_path_where_built_key_should_return_asset_quality_and_surah(self):
        # Arrange
        key = RecitationRangeService().build_range_key(5, 12, 67, 1, 4, "0a1b2c3d4e5f")

        # Act
        parsed = parse_range_clip_path(f"/media/{key}")

        # Assert
        assert parsed == RangeClip(asset_id=5, quality_id=12, surah=67)

    @pytest.mark.parametrize(
        "path",
        [
            "/media/uploads/assets/5/recitations/12/002/ayah_255.mp3",
            "/media/uploads/assets/99999999999/recitations/12/002/range_001_004_b2_ab.mp3",
            "/media/uploads/assets/5/recitations/99999999999/002/range_001_004_b2_ab.mp3",
            "/media/uploads/assets/5/recitations/12/115/range_001_004_b2_ab.mp3",
            "/media/uploads/assets/5/recitations/12/000/range_001_004_b2_ab.mp3",
        ],
    )
    def test_parse_range_clip_path_where_path_is_not_a_storable_clip_should_return_none(self, path):
        # Act
        parsed = parse_range_clip_path(path)

        # Assert
        assert parsed is None
