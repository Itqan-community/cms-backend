from __future__ import annotations

from apps.content.services.mp3_length_header import LengthHeader, id3v2_size, length_header
from apps.content.tests.mp3_bytes import FRAME_BYTES, id3_tag, mp3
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

    def test_length_header_where_crc_frame_has_the_tag_at_either_offset_should_be_present(self):
        # Arrange (CRC-protected stream: protection bit clear; the tag right after the CRC, or where it would be
        # without one)
        def protected(tag: bytes | None, at: int) -> bytes:
            frames = [bytearray(FRAME_BYTES) for _ in range(4)]
            for frame in frames:
                frame[0:4] = bytes([0xFF, 0xFA, 0x90, 0x00])
            if tag:
                frames[0][at : at + 12] = tag + (1).to_bytes(4, "big") + (3).to_bytes(4, "big")
            return b"".join(frames)

        # Act
        statuses = [length_header(protected(tag, at)) for tag, at in ((b"Info", 38), (b"Xing", 36), (None, 38))]

        # Assert
        self.assertEqual([LengthHeader.PRESENT, LengthHeader.PRESENT, LengthHeader.MISSING], statuses)

    def test_length_header_where_tag_holds_no_frame_count_should_be_missing(self):
        # Arrange (a marker alone: players still reckon the length from the bitrate)
        markers = [mp3(length_header=b"Info", counts_frames=False), mp3(vbri=True, counts_frames=False)]

        # Act
        statuses = [length_header(data) for data in markers]

        # Assert
        self.assertEqual([LengthHeader.MISSING, LengthHeader.MISSING], statuses)

    def test_length_header_where_vbri_would_lie_past_a_short_frame_should_not_count_it(self):
        # Arrange (low-bitrate MPEG-2.5 frames are too short to hold a VBRI tag and its frame count)
        short = bytes([0xFF, 0xE2, 0x10, 0xC0])  # MPEG-2.5, 8 kbps, 11.025 kHz, mono: 52-byte frames
        frame = bytearray(52)
        frame[0:4] = short
        data = bytearray(frame * 3)
        # Inside the first frame, but its frame count would be the next frame's header bytes (FF E2: non-zero).
        data[36:40] = b"VBRI"

        # Act
        status = length_header(bytes(data))

        # Assert
        self.assertEqual(LengthHeader.MISSING, status)

    def test_length_header_where_a_short_file_ends_inside_a_frame_candidate_should_not_be_mp3(self):
        # Arrange (sync-like bytes near the end of a small non-MP3 file)
        data = bytes(200) + bytes([0xFF, 0xFB, 0x90, 0x00]) + bytes(50)

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.NOT_MP3, status)

    def test_length_header_where_one_frame_is_followed_by_a_trailing_tag_should_judge_it(self):
        # Arrange (a one-frame file with an ID3v1, APE or Lyrics3 tag after it)
        files = [mp3(frames=1) + trailer + bytes(64) for trailer in (b"TAG", b"APETAGEX", b"LYRICSBEGIN")]

        # Act
        statuses = [length_header(data) for data in files]

        # Assert
        self.assertEqual([LengthHeader.MISSING] * 3, statuses)

    def test_length_header_where_a_file_is_one_whole_frame_should_judge_it(self):
        # Arrange
        data = mp3(frames=1)

        # Act
        status = length_header(data)

        # Assert
        self.assertEqual(LengthHeader.MISSING, status)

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
