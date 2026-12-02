"""Content-based media validation. Bytes are inspected, never converted."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Iterator, Optional, Tuple


class MediaError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class MediaInfo:
    mime: str
    width: Optional[int] = None
    height: Optional[int] = None
    components: Optional[int] = None
    duration_seconds: Optional[float] = None

    def describe(self) -> str:
        if self.duration_seconds is not None:
            return f"{self.mime}, {self.duration_seconds:.1f}s"
        return f"{self.mime}, {self.width}x{self.height}"


PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
MP4_BRANDS = {b"isom", b"iso2", b"iso4", b"iso5", b"iso6", b"mp41", b"mp42", b"avc1", b"M4V ", b"dash"}
_SOF_MARKERS = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def sniff_mime(data: bytes) -> Optional[str]:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(PNG_SIGNATURE):
        return "image/png"
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return "video/mp4" if data[8:12] in MP4_BRANDS else "video/unsupported-iso"
    return None


def jpeg_info(data: bytes) -> MediaInfo:
    if not data.startswith(b"\xff\xd8"):
        raise MediaError("jpeg_malformed")
    if not data.endswith(b"\xff\xd9"):
        raise MediaError("jpeg_truncated")
    i, n = 2, len(data)
    while i < n:
        if data[i] != 0xFF:
            raise MediaError("jpeg_malformed")
        while i < n and data[i] == 0xFF:
            i += 1
        if i >= n:
            break
        marker = data[i]
        i += 1
        if marker in (0xD9, 0xDA):
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if i + 2 > n:
            raise MediaError("jpeg_malformed")
        seglen = int.from_bytes(data[i:i + 2], "big")
        if seglen < 2 or i + seglen > n:
            raise MediaError("jpeg_malformed")
        if marker in _SOF_MARKERS:
            if seglen < 8:
                raise MediaError("jpeg_malformed")
            height = int.from_bytes(data[i + 3:i + 5], "big")
            width = int.from_bytes(data[i + 5:i + 7], "big")
            components = data[i + 7]
            if width == 0 or height == 0:
                raise MediaError("jpeg_zero_dimension")
            return MediaInfo("image/jpeg", width, height, components)
        i += seglen
    raise MediaError("jpeg_no_frame_header")


def png_info(data: bytes) -> MediaInfo:
    if not data.startswith(PNG_SIGNATURE) or len(data) < 33:
        raise MediaError("png_malformed")
    length, ctype = struct.unpack(">I4s", data[8:16])
    if ctype != b"IHDR" or length != 13:
        raise MediaError("png_malformed")
    (crc,) = struct.unpack(">I", data[29:33])
    if zlib.crc32(data[12:29]) & 0xFFFFFFFF != crc:
        raise MediaError("png_bad_crc")
    if not data.endswith(b"IEND\xaeB`\x82"):
        raise MediaError("png_truncated")
    width, height = struct.unpack(">II", data[16:24])
    if width == 0 or height == 0:
        raise MediaError("png_zero_dimension")
    return MediaInfo("image/png", width, height)


def _boxes(data: bytes, start: int, end: int) -> Iterator[Tuple[bytes, int, int]]:
    i = start
    while i < end:
        if i + 8 > end:
            raise MediaError("mp4_malformed")
        size = int.from_bytes(data[i:i + 4], "big")
        box_type = data[i + 4:i + 8]
        header = 8
        if size == 1:
            if i + 16 > end:
                raise MediaError("mp4_malformed")
            size = int.from_bytes(data[i + 8:i + 16], "big")
            header = 16
        elif size == 0:
            size = end - i
        if size < header or i + size > end:
            raise MediaError("mp4_malformed")
        yield box_type, i + header, i + size
        i += size


def mp4_info(data: bytes) -> MediaInfo:
    boxes = list(_boxes(data, 0, len(data)))
    if not boxes or boxes[0][0] != b"ftyp":
        raise MediaError("mp4_missing_ftyp")
    _, fstart, fend = boxes[0]
    if fend - fstart < 4 or data[fstart:fstart + 4] not in MP4_BRANDS:
        raise MediaError("media_not_mp4")
    for box_type, start, end in boxes:
        if box_type != b"moov":
            continue
        for inner, s, e in _boxes(data, start, end):
            if inner != b"mvhd":
                continue
            version = data[s] if s < e else -1
            if version == 0 and e - s >= 20:
                timescale, duration = struct.unpack(">II", data[s + 12:s + 20])
            elif version == 1 and e - s >= 32:
                (timescale,) = struct.unpack(">I", data[s + 20:s + 24])
                (duration,) = struct.unpack(">Q", data[s + 24:s + 32])
            else:
                raise MediaError("mp4_malformed")
            if timescale == 0:
                raise MediaError("mp4_malformed")
            return MediaInfo("video/mp4", duration_seconds=duration / timescale)
    raise MediaError("mp4_missing_moov")


def inspect(data: bytes) -> MediaInfo:
    mime = sniff_mime(data)
    if mime == "image/jpeg":
        return jpeg_info(data)
    if mime == "image/png":
        return png_info(data)
    if mime == "video/mp4":
        return mp4_info(data)
    if mime == "video/unsupported-iso":
        raise MediaError("media_not_mp4")
    raise MediaError("media_unrecognized")
