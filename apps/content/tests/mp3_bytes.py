"""Small hand-built MP3 files for the length-header tests (MPEG-1 Layer III, 128 kbps, 44.1 kHz, stereo)."""

from __future__ import annotations

# 0xFFFB: MPEG-1 Layer III, no CRC; 0x90: 128 kbps, 44.1 kHz, no padding; 0x00: stereo.
_FRAME_HEADER = bytes([0xFF, 0xFB, 0x90, 0x00])
FRAME_BYTES = 417  # 144 * 128000 // 44100
_SIDE_INFO_END = 36  # 4-byte header + 32 bytes of stereo side info


def _frame(tag: bytes = b"", at: int = _SIDE_INFO_END, frames: int = 0) -> bytes:
    """An audio frame, or with ``tag`` a length header counting ``frames`` (0: a marker with no count)."""
    frame = bytearray(FRAME_BYTES)
    frame[0:4] = _FRAME_HEADER
    frame[at : at + len(tag)] = tag
    if tag in (b"Xing", b"Info") and frames:
        frame[at + 4 : at + 12] = (1).to_bytes(4, "big") + frames.to_bytes(4, "big")  # flags: frame count
    if tag == b"VBRI" and frames:
        frame[at + 14 : at + 18] = frames.to_bytes(4, "big")
    return bytes(frame)


def id3_tag(payload_bytes: int) -> bytes:
    """An ID3v2.4 tag of ``payload_bytes`` (synchsafe size), filled with zeros."""
    size = bytes((payload_bytes >> shift) & 0x7F for shift in (21, 14, 7, 0))
    return b"ID3\x04\x00\x00" + size + bytes(payload_bytes)


def mp3(
    length_header: bytes | None = None,
    frames: int = 20,
    id3_payload_bytes: int = 0,
    vbri: bool = False,
    counts_frames: bool = True,
) -> bytes:
    """An MP3 whose first frame is a ``length_header`` (b"Xing"/b"Info") or VBRI frame, or plain audio if none.

    The header counts the frames unless ``counts_frames`` is False (a marker that says no length).
    A Sound Forge export, the case B44 refuses, is ``mp3()``: every frame is audio and none says the length.
    """
    count = frames if counts_frames else 0
    first = []
    if length_header:
        first = [_frame(length_header, frames=count)]
    elif vbri:
        first = [_frame(b"VBRI", at=36, frames=count)]
    tag = id3_tag(id3_payload_bytes) if id3_payload_bytes else b""
    return tag + b"".join(first + [_frame() for _ in range(frames)])
