"""Content-based media validation. Bytes are inspected, never converted."""
from __future__ import annotations

import struct
import zlib
from dataclasses import dataclass
from typing import Iterator, List, Optional, Tuple


class MediaError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class VideoProfile:
    """Sample-table metadata of a non-fragmented MP4 (display orientation applied)."""
    width: int
    height: int
    fps: float
    video_codec: str            # avc1/avc3/hvc1/hev1 sample entry
    audio_codec: Optional[str]  # "aac-lc" or None when there is no audio track

    def describe(self) -> str:
        audio = "AAC-LC" if self.audio_codec else "fără audio"
        return f"{self.width}x{self.height}, {self.fps:.2f} fps, {self.video_codec}, {audio}"


@dataclass(frozen=True)
class MediaInfo:
    mime: str
    width: Optional[int] = None
    height: Optional[int] = None
    components: Optional[int] = None
    duration_seconds: Optional[float] = None
    video: Optional[VideoProfile] = None

    def describe(self) -> str:
        if self.video is not None:
            return f"{self.mime}, {self.duration_seconds:.1f}s, {self.video.describe()}"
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


# -- bounded MP4 sample-table probe (Facebook Page Reel only) -----------------
# Pure offset arithmetic over bytes already in memory (size-capped by the draft
# loader): no decoding, no subprocess, no third-party parser. Every structure
# it cannot positively establish is rejected; it proves container metadata,
# not that Meta will accept the stream.
MAX_PROBE_BOXES = 4096
VIDEO_SAMPLE_ENTRIES = {b"avc1": b"avcC", b"avc3": b"avcC", b"hvc1": b"hvcC", b"hev1": b"hvcC"}
IGNORED_HANDLERS = {b"meta", b"tmcd"}   # metadata/timecode tracks carry no picture or sound
_FIXED_ONE = 0x10000
# tkhd matrix (a, b, c, d) in 16.16 -> clockwise rotation. Anything else is rejected.
_ROTATIONS = {(_FIXED_ONE, 0, 0, _FIXED_ONE): 0, (0, _FIXED_ONE, -_FIXED_ONE, 0): 90,
              (-_FIXED_ONE, 0, 0, -_FIXED_ONE): 180, (0, -_FIXED_ONE, _FIXED_ONE, 0): 270}


class _Budget:
    def __init__(self, limit: int = MAX_PROBE_BOXES):
        self.left = limit

    def children(self, data: bytes, start: int, end: int) -> List[Tuple[bytes, int, int]]:
        out = []
        for box in _boxes(data, start, end):
            self.left -= 1
            if self.left < 0:
                raise MediaError("mp4_too_complex")
            out.append(box)
        return out


def _only(boxes: List[Tuple[bytes, int, int]], kind: bytes, code: str) -> Tuple[int, int]:
    found = [(s, e) for t, s, e in boxes if t == kind]
    if len(found) != 1:
        raise MediaError(code)
    return found[0]


def _u(data: bytes, pos: int, size: int, end: int) -> int:
    if pos + size > end:
        raise MediaError("mp4_malformed")
    return int.from_bytes(data[pos:pos + size], "big")


def _full_box_times(data: bytes, s: int, e: int) -> Tuple[int, int]:
    """(timescale, duration) of an mdhd."""
    version = _u(data, s, 1, e)
    if version == 0:
        return _u(data, s + 12, 4, e), _u(data, s + 16, 4, e)
    if version == 1:
        return _u(data, s + 20, 4, e), _u(data, s + 24, 8, e)
    raise MediaError("mp4_malformed")


def _tkhd_display(data: bytes, s: int, e: int) -> Tuple[int, int, int]:
    """(width, height, rotation) from tkhd: presentation size and transform."""
    version = _u(data, s, 1, e)
    if version not in (0, 1):
        raise MediaError("mp4_malformed")
    matrix = s + (40 if version == 0 else 52)
    if matrix + 44 > e:  # 36-byte matrix, then 16.16 width and height
        raise MediaError("mp4_malformed")
    a, b, _, c, d = (int.from_bytes(data[matrix + 4 * i:matrix + 4 * i + 4], "big", signed=True)
                     for i in range(5))
    rotation = _ROTATIONS.get((a, b, c, d))
    if rotation is None:
        raise MediaError("reel_transform_unsupported")
    width = _u(data, matrix + 36, 4, e) >> 16
    height = _u(data, matrix + 40, 4, e) >> 16
    return width, height, rotation


def _descriptor(data: bytes, pos: int, end: int) -> Tuple[int, int, int]:
    """MPEG-4 descriptor at pos -> (tag, payload_start, payload_end)."""
    tag = _u(data, pos, 1, end)
    pos += 1
    size = 0
    for _ in range(4):
        byte = _u(data, pos, 1, end)
        pos += 1
        size = (size << 7) | (byte & 0x7F)
        if not byte & 0x80:
            break
    else:
        raise MediaError("mp4_malformed")
    if pos + size > end:
        raise MediaError("mp4_malformed")
    return tag, pos, pos + size


def _aac_lc(data: bytes, s: int, e: int) -> bool:
    """True only for an esds proving MPEG-4 Audio (0x40) object type 2 (AAC LC)."""
    tag, p, pe = _descriptor(data, s + 4, e)       # skip FullBox version/flags
    if tag != 0x03:
        return False
    flags = _u(data, p + 2, 1, pe)
    p += 3
    if flags & 0x80:
        p += 2
    if flags & 0x40:
        p += 1 + _u(data, p, 1, pe)
    if flags & 0x20:
        p += 2
    tag, d, de = _descriptor(data, p, pe)
    if tag != 0x04 or _u(data, d, 1, de) != 0x40:
        return False
    tag, i, ie = _descriptor(data, d + 13, de)
    if tag != 0x05 or ie <= i:
        return False
    return data[i] >> 3 == 2   # 31 = escape (not LC); 5/29 = HE-AAC


def _sample_entry(data: bytes, budget: _Budget, stbl: List[Tuple[bytes, int, int]]) -> Tuple[bytes, int, int]:
    s, e = _only(stbl, b"stsd", "reel_sample_description_invalid")
    if _u(data, s + 4, 4, e) != 1:
        raise MediaError("reel_sample_description_invalid")
    entries = budget.children(data, s + 8, e)
    if len(entries) != 1:
        raise MediaError("reel_sample_description_invalid")
    return entries[0]


def _frame_count(data: bytes, stbl: List[Tuple[bytes, int, int]]) -> int:
    s, e = _only(stbl, b"stts", "reel_sample_table_invalid")
    count = _u(data, s + 4, 4, e)
    if e - s != 8 + 8 * count:
        raise MediaError("reel_sample_table_invalid")
    return sum(int.from_bytes(data[p:p + 4], "big") for p in range(s + 8, e, 8))


def video_profile(data: bytes) -> VideoProfile:
    """Probe the one video track (and optional audio track) of an MP4."""
    budget = _Budget()
    top = budget.children(data, 0, len(data))
    ms, me = _only(top, b"moov", "mp4_missing_moov")
    if any(t == b"moof" for t, _, _ in top):
        raise MediaError("reel_fragmented_unsupported")
    moov = budget.children(data, ms, me)
    if any(t == b"mvex" for t, _, _ in moov):
        raise MediaError("reel_fragmented_unsupported")
    video = audio = None
    for kind, ts, te in moov:
        if kind != b"trak":
            continue
        trak = budget.children(data, ts, te)
        mdia = budget.children(data, *_only(trak, b"mdia", "mp4_malformed"))
        hs, he = _only(mdia, b"hdlr", "mp4_malformed")
        handler = data[hs + 8:hs + 12] if hs + 12 <= he else b""
        if handler in IGNORED_HANDLERS:
            continue
        if handler not in (b"vide", b"soun"):
            raise MediaError("reel_unexpected_track")
        if (video if handler == b"vide" else audio) is not None:
            raise MediaError("reel_multiple_video_tracks" if handler == b"vide" else "reel_multiple_audio_tracks")
        minf = budget.children(data, *_only(mdia, b"minf", "mp4_malformed"))
        stbl = budget.children(data, *_only(minf, b"stbl", "mp4_malformed"))
        entry, es, ee = _sample_entry(data, budget, stbl)
        if handler == b"vide":
            config = VIDEO_SAMPLE_ENTRIES.get(entry)
            if config is None:
                raise MediaError("reel_video_codec_unsupported")
            children = budget.children(data, es + 78, ee)
            if not any(t == config for t, _, _ in children):
                raise MediaError("reel_video_codec_unsupported")
            for t, ps, pe in children:
                if t == b"pasp" and (pe - ps < 8 or data[ps:ps + 4] != data[ps + 4:ps + 8]
                                    or data[ps:ps + 4] == b"\x00\x00\x00\x00"):
                    raise MediaError("reel_pixel_aspect_unsupported")   # only square pixels
            coded_w, coded_h = _u(data, es + 24, 2, ee), _u(data, es + 26, 2, ee)
            width, height, rotation = _tkhd_display(data, *_only(trak, b"tkhd", "mp4_malformed"))
            # Decoders orient by the coded size: the tkhd presentation size (pre-rotation) must agree.
            if 0 not in (coded_h, height) and abs(coded_w / coded_h - width / height) > 0.02 * (width / height):
                raise MediaError("reel_display_size_mismatch")
            timescale, duration = _full_box_times(data, *_only(mdia, b"mdhd", "mp4_malformed"))
            frames = _frame_count(data, stbl)
            if 0 in (coded_w, coded_h, width, height, timescale, duration, frames):
                raise MediaError("reel_video_metadata_invalid")
            if rotation in (90, 270):
                width, height = height, width
            video = (width, height, frames * timescale / duration, entry.decode("ascii"))
        else:
            if entry != b"mp4a" or _u(data, es + 8, 2, ee) != 0:   # QuickTime v1/v2 sound entries rejected
                raise MediaError("reel_audio_codec_unsupported")
            esds = [(s, e) for t, s, e in budget.children(data, es + 28, ee) if t == b"esds"]
            if len(esds) != 1 or not _aac_lc(data, *esds[0]):
                raise MediaError("reel_audio_codec_unsupported")
            audio = "aac-lc"
    if video is None:
        raise MediaError("reel_no_video_track")
    width, height, fps, codec = video
    return VideoProfile(width, height, fps, codec, audio)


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
