import hashlib
import unittest

from marketing_poster.canonical import HASH_DOMAIN, content_hash, git_blob_id
from marketing_poster.fixtures import make_jpeg, make_mp4, make_png
from marketing_poster.media import MediaError, inspect, jpeg_info, mp4_info, png_info, sniff_mime


def reference_hash(*fields: bytes) -> str:
    """Independent re-implementation of the documented v1 framing."""
    out = b""
    for f in (HASH_DOMAIN,) + fields:
        out += len(f).to_bytes(8, "big") + f
    return hashlib.sha256(out).hexdigest()


class CanonicalHashTest(unittest.TestCase):
    base = ("d1", "instagram", "feed_post", "media.jpg", b"caption\n", b"\xff\xd8bytes")

    def test_matches_documented_framing(self):
        d, p, f, m, t, b = self.base
        self.assertEqual(content_hash(*self.base), reference_hash(d.encode(), p.encode(), f.encode(), m.encode(), t, b))

    def test_every_field_is_bound(self):
        h = content_hash(*self.base)
        for i, alt in enumerate(["d2", "facebook", "reel", "media.jpeg", b"caption", b"\xff\xd8bytez"]):
            fields = list(self.base)
            fields[i] = alt
            self.assertNotEqual(content_hash(*fields), h, f"field {i} not bound")

    def test_length_prefix_prevents_boundary_shifts(self):
        self.assertNotEqual(content_hash("ab", "c", "f", "m", b"t", b"m"), content_hash("a", "bc", "f", "m", b"t", b"m"))
        self.assertNotEqual(content_hash("d", "p", "f", "m", b"tx", b"y"), content_hash("d", "p", "f", "m", b"t", b"xy"))

    def test_no_normalisation(self):
        nfc, nfd = "ă".encode("utf-8"), "ă".encode("utf-8")
        self.assertNotEqual(content_hash("d", "p", "f", "m", nfc, b""), content_hash("d", "p", "f", "m", nfd, b""))
        self.assertNotEqual(content_hash("d", "p", "f", "m", b"a\n", b""), content_hash("d", "p", "f", "m", b"a\r\n", b""))

    def test_requires_bytes(self):
        with self.assertRaises(TypeError):
            content_hash("d", "p", "f", "m", "text", b"")

    def test_git_blob_id(self):
        self.assertEqual(git_blob_id(b""), "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391")


class MediaTest(unittest.TestCase):
    def test_jpeg(self):
        info = jpeg_info(make_jpeg(1080, 1350))
        self.assertEqual((info.width, info.height, info.components), (1080, 1350, 3))

    def test_jpeg_truncated(self):
        with self.assertRaises(MediaError) as ctx:
            jpeg_info(make_jpeg()[:-2])
        self.assertEqual(ctx.exception.code, "jpeg_truncated")

    def test_png(self):
        info = png_info(make_png(4, 5))
        self.assertEqual((info.mime, info.width, info.height), ("image/png", 4, 5))

    def test_png_bad_crc(self):
        data = bytearray(make_png())
        data[20] ^= 1
        with self.assertRaises(MediaError):
            png_info(bytes(data))

    def test_mp4_duration(self):
        self.assertAlmostEqual(mp4_info(make_mp4(12.5)).duration_seconds, 12.5)

    def test_mp4_malformed_box(self):
        data = bytearray(make_mp4())
        data[0:4] = (10_000).to_bytes(4, "big")
        with self.assertRaises(MediaError):
            mp4_info(bytes(data))

    def test_unknown_and_mov(self):
        with self.assertRaises(MediaError):
            inspect(b"GIF89a....")
        mov = b"\x00\x00\x00\x14ftypqt  \x00\x00\x00\x00qt  "
        self.assertEqual(sniff_mime(mov), "video/unsupported-iso")
        with self.assertRaises(MediaError):
            inspect(mov)


if __name__ == "__main__":
    unittest.main()
