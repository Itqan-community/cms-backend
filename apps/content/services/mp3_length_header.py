"""Whether an MP3 carries a length header (Xing/Info or VBRI) in its first audio frame.

Without one, players reckon the length from the file size and the first frame's bitrate. Files exported by
Sound Forge have no header and every frame lacks the padding byte (127.7 kbps, not 128), so their length comes out
0.23% short and seeking lands late: about 16 s at the end of Al-Baqarah, so the ayah highlight trails the reciter.

The frame parsing follows the fix tool the recitations on R2 were repaired with (``fix_mp3_length_headers.py``,
the same change Raqim 1.2.0 makes); only the reading half is here. Only the start of the file is needed: the
header, when there is one, is in the first audio frame, right after any ID3v2 tag.
"""

from __future__ import annotations

from enum import StrEnum

# How far past the ID3 tag to look for the first audio frame, plus room to check the frame after it.
FIRST_FRAME_SCAN_BYTES = 128 * 1024
AUDIO_HEAD_BYTES = FIRST_FRAME_SCAN_BYTES + 8 * 1024
# Audio after the ID3 tag that is enough to decide: the scan window plus the longest frame and the header after it.
MIN_AUDIO_BYTES = FIRST_FRAME_SCAN_BYTES + 4 * 1024

_BITRATES_V1 = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320)
_BITRATES_V2 = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160)
_SAMPLE_RATES = (44100, 48000, 32000)
# Tags that may follow the last audio frame (ID3v1, APEv2, Lyrics3): a one-frame file ends in one of these.
_TRAILER_TAGS = (b"TAG", b"APETAGEX", b"LYRICSBEGIN")


class LengthHeader(StrEnum):
    PRESENT = "present"
    MISSING = "missing"
    NOT_MP3 = "not_mp3"  # no MPEG Layer III frame where one should be: some other check's business


def id3v2_size(head: bytes) -> int:
    """The bytes an ID3v2 tag at the start takes (0 if there is none): the audio starts after them."""
    if len(head) < 10 or head[:3] != b"ID3":
        return 0
    size = (head[6] & 127) << 21 | (head[7] & 127) << 14 | (head[8] & 127) << 7 | (head[9] & 127)
    footer = 10 if head[5] & 0x10 else 0
    return 10 + size + footer


def _frame_at(data: bytes, offset: int) -> tuple[int, int, int] | None:
    """(frame length, side-info end, CRC bytes) of the MPEG Layer III frame header at ``offset``, or None."""
    if offset + 4 > len(data) or data[offset] != 0xFF or (data[offset + 1] & 0xE0) != 0xE0:
        return None
    version = (data[offset + 1] >> 3) & 3
    layer = (data[offset + 1] >> 1) & 3
    bitrate_index = (data[offset + 2] >> 4) & 15
    rate_index = (data[offset + 2] >> 2) & 3
    if version == 1 or layer != 1 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    mpeg1 = version == 3
    kbps = (_BITRATES_V1 if mpeg1 else _BITRATES_V2)[bitrate_index]
    rate = _SAMPLE_RATES[rate_index] // (1 if mpeg1 else 2 if version == 2 else 4)
    mono = ((data[offset + 3] >> 6) & 3) == 3
    crc = 0 if data[offset + 1] & 1 else 2
    side_end = 4 + crc + ((17 if mono else 32) if mpeg1 else (9 if mono else 17))
    padding = (data[offset + 2] >> 1) & 1
    length = (144 if mpeg1 else 72) * kbps * 1000 // rate + padding
    return length, side_end, crc


def _counts_frames(data: bytes, tag_at: int, frame_end: int) -> bool:
    """Whether the Xing/Info or VBRI tag at ``tag_at`` holds a frame count (a marker alone says no length)."""
    tag = bytes(data[tag_at : tag_at + 4])
    if tag in (b"Xing", b"Info"):
        # Flags, then the fields they announce in order; bit 0 is the frame count.
        if tag_at + 12 > frame_end:
            return False
        flags = int.from_bytes(data[tag_at + 4 : tag_at + 8], "big")
        return bool(flags & 1) and int.from_bytes(data[tag_at + 8 : tag_at + 12], "big") > 0
    if tag == b"VBRI":
        # Version, delay, quality (2 bytes each), byte count, then the frame count.
        return tag_at + 18 <= frame_end and int.from_bytes(data[tag_at + 14 : tag_at + 18], "big") > 0
    return False


def length_header(audio_head: bytes) -> LengthHeader:
    """Whether the first audio frame of ``audio_head`` (the file from the end of its ID3 tag) is a length header.

    The first frame is the first whole frame followed by another frame header (or by the last few bytes read),
    so stray sync bytes in leftover tag data, or a cut-off candidate at the end of a short file, are not taken
    for audio. A length header is a Xing/Info or VBRI tag that holds a frame count.
    """
    scan = audio_head[: FIRST_FRAME_SCAN_BYTES + 4]
    for offset in range(max(0, len(scan) - 3)):
        frame = _frame_at(audio_head, offset)
        if frame is None:
            continue
        length, side_end, crc = frame
        frame_end = offset + length
        if frame_end > len(audio_head):
            continue
        after = bytes(audio_head[frame_end : frame_end + 11])
        if frame_end + 4 <= len(audio_head) and _frame_at(audio_head, frame_end) is None:
            if not after.startswith(_TRAILER_TAGS):
                continue
        # Writers disagree on whether a CRC moves the tag (ffmpeg's reader ignores the CRC): accept either place.
        tag_offsets = (side_end, side_end - crc, 36)  # 36: VBRI's fixed place
        if any(_counts_frames(audio_head, offset + at, frame_end) for at in tag_offsets):
            return LengthHeader.PRESENT
        return LengthHeader.MISSING
    return LengthHeader.NOT_MP3
