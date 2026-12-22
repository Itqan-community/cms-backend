from __future__ import annotations

from apps.content.services.mp3_length_header import LengthHeader, id3v2_size, length_header
from apps.content.tests.mp3_bytes import id3_tag, mp3
from apps.core.tests.base import BaseTestCase


class TestMp3LengthHeader(BaseTestCase):
    def test_length_header_where_first_frame_is_info_should_be_present(self):
        # Arrange
        data = mp3(length_header=b"Info")

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.PRESENT, status)

    def test_length_header_where_first_frame_is_xing_should_be_present(self):
        # Arrange
        data = mp3(length_header=b"Xing")

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.PRESENT, status)

    def test_length_header_where_first_frame_is_vbri_should_be_present(self):
        # Arrange
        data = mp3(vbri=True)

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.PRESENT, status)

    def test_length_header_where_every_frame_is_audio_should_be_missing(self):
        # Arrange (a Sound Forge export)
        data = mp3()

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.MISSING, status)

    def test_length_header_where_bytes_are_not_mp3_should_say_so(self):
        # Arrange
        data = b"RIFF" + bytes(4096)

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.NOT_MP3, status)

    def test_length_header_where_stray_sync_bytes_precede_the_audio_should_skip_them(self):
        # Arrange (leftover tag bytes that look like a frame header but are not followed by another frame)
        data = bytes([0xFF, 0xFB, 0x90, 0x00]) + bytes(100) + mp3(length_header=b"Info")

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.PRESENT, status)

    def test_length_header_where_only_the_start_of_the_file_was_read_should_decide_from_it(self):
        # Arrange (a range read cuts the file mid-frame)
        data = mp3(frames=3)[:-200]

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.MISSING, status)

    def test_id3v2_size_where_file_starts_with_a_tag_should_count_its_header_and_payload(self):
        # Arrange
        data = id3_tag(300_000) + mp3()

        # Act
        size = id3v2_size(data[:10])

        # Assert
        self.assertEqual(300_010, size)
        self.assertEqual(LengthHeader.MISSING, length_header(data[size:]))

    def test_id3v2_size_where_there_is_no_tag_should_be_zero(self):
        # Arrange
        data = mp3()

        # Act
        size = id3v2_size(data)

        # Assert
        self.assertEqual(0, size)
