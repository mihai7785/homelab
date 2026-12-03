import json
import shutil
import tempfile
import unittest
from pathlib import Path

from marketing_poster.canonical import content_hash, content_hash_v2
from marketing_poster.drafts import DraftRejected, load_draft, scan_drafts
from marketing_poster.fixtures import FixtureRepo, make_jpeg, make_mp4, make_png
from marketing_poster.gitrepo import SubprocessGit


class DraftContractTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-drafts-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = FixtureRepo(self.tmp / "fx")
        self.git = SubprocessGit(self.tmp / "mirror.git", str(self.repo.remote))
        self.git.ensure_mirror()

    def head(self):
        commit = self.repo.commit_and_push("agent")
        self.git.fetch()
        self.assertEqual(self.git.head("main"), commit)
        return commit

    def rejected_code(self, draft_id):
        commit = self.head()
        with self.assertRaises(DraftRejected) as ctx:
            load_draft(self.git, commit, draft_id)
        return ctx.exception.code

    def test_valid_formats_and_exact_hash(self):
        text = "Salut ✨\r\nlinia 2 \n".encode("utf-8")
        self.repo.write_draft("ig1", "instagram", "feed_post", text, "media.jpg", make_jpeg())
        self.repo.write_draft("fb1", "facebook", "feed_post", text, "media.png", make_png())
        self.repo.write_draft("reel1", "instagram", "reel", text, "media.mp4", make_mp4(5))
        commit = self.head()
        scan = scan_drafts(self.git, commit)
        self.assertEqual(sorted(p.draft_id for p in scan.eligible), ["fb1", "ig1", "reel1"])
        self.assertEqual(scan.rejected, [])
        ig = load_draft(self.git, commit, "ig1")
        self.assertEqual(ig.text, text)  # byte-exact, CRLF preserved
        # v2 domain (no scheduled_at here); the v1 hash is kept only to honour v1 ledger decisions.
        self.assertEqual(ig.content_hash,
                         content_hash_v2("ig1", "instagram", "feed_post", "media.jpg", None, text, make_jpeg()))
        self.assertEqual(ig.legacy_hash, content_hash("ig1", "instagram", "feed_post", "media.jpg", text, make_jpeg()))
        self.assertEqual(ig.source_commit, commit)
        self.assertEqual(len(ig.meta_blob), 40)

    def test_instagram_png_rejected_not_converted(self):
        self.repo.write_draft("igpng", "instagram", "feed_post", b"x", "media.png", make_png())
        self.assertEqual(self.rejected_code("igpng"), "instagram_requires_jpeg")

    def test_symlink_media_rejected(self):
        self.repo.write_draft("s1", "instagram", "feed_post", b"x", "media.jpg", make_jpeg())
        self.repo.symlink("s1", "media.jpg", "../../posts-log.md")
        self.assertEqual(self.rejected_code("s1"), "symlink_rejected")

    def test_symlink_draft_directory_rejected(self):
        self.repo.write_draft("real", "instagram", "feed_post", b"x", "media.jpg", make_jpeg(), status="draft")
        (self.repo.work / "drafts" / "alias").symlink_to("real")
        commit = self.head()
        scan = scan_drafts(self.git, commit)
        self.assertIn(("alias", "symlink_rejected"), [(n, c) for n, c, _ in scan.rejected])

    def test_path_traversal_in_meta_rejected(self):
        for bad in ("../../posts-log.md", "sub/media.jpg", ".hidden.jpg", "..jpg"):
            self.repo.write_draft("t1", "instagram", "feed_post", b"x", "media.jpg", make_jpeg(),
                                  meta={"media_file": bad})
            self.assertEqual(self.rejected_code("t1"), "unsafe_file_name", bad)

    def test_malformed_metadata(self):
        cases = {
            b"{not json": "meta_malformed_json",
            b"[1,2]": "meta_not_object",
            b'{"draft_id":"m1","draft_id":"m1"}': "meta_duplicate_key",
            b"\xff\xfe": "meta_not_utf8",
            json.dumps({"draft_id": "m1", "platform": "instagram", "format": "feed_post", "status": "aprobat",
                        "text_file": "text.md", "media_file": "media.jpg", "media_type": 3}).encode(): "meta_field_invalid:media_type",
            json.dumps({"draft_id": "other", "platform": "instagram", "format": "feed_post", "status": "aprobat",
                        "text_file": "text.md", "media_file": "media.jpg", "media_type": "image"}).encode(): "draft_id_mismatch",
        }
        for raw, code in cases.items():
            self.repo.write_draft("m1", "instagram", "feed_post", b"x", "media.jpg", make_jpeg(), raw_meta=raw)
            self.assertEqual(self.rejected_code("m1"), code, raw[:30])

    def test_unsupported_formats(self):
        self.repo.write_draft("u1", "facebook", "video", b"x", "media.mp4", make_mp4(5))  # feed video: separate contract
        self.assertEqual(self.rejected_code("u1"), "unsupported_format")
        self.repo.write_draft("u2", "instagram", "story", b"x", "media.jpg", make_jpeg())
        self.assertEqual(self.rejected_code("u2"), "unsupported_format")
        self.repo.write_draft("u3", "instagram", "feed_post", b"x", "media.mp4", make_mp4(5), media_type="video")
        self.assertEqual(self.rejected_code("u3"), "media_type_mismatch")

    def test_oversized_media_rejected_before_read(self):
        big = make_jpeg(payload=b"\x00" * 8_100_000)
        self.repo.write_draft("big", "instagram", "feed_post", b"x", "media.jpg", big)
        self.assertEqual(self.rejected_code("big"), "media_too_large")

    def test_content_checks(self):
        self.repo.write_draft("c1", "instagram", "feed_post", b"x", "media.jpg", make_png())
        self.assertEqual(self.rejected_code("c1"), "instagram_requires_jpeg")
        self.repo.write_draft("c2", "facebook", "feed_post", b"x", "media.jpg", make_png())
        self.assertEqual(self.rejected_code("c2"), "media_extension_mismatch")
        self.repo.write_draft("c3", "instagram", "feed_post", b"x", "media.jpg", make_jpeg(2000, 500))
        self.assertEqual(self.rejected_code("c3"), "aspect_ratio_out_of_range")
        self.repo.write_draft("c4", "instagram", "reel", b"x", "media.mp4", make_mp4(1.0))
        self.assertEqual(self.rejected_code("c4"), "reel_duration_out_of_range")
        self.repo.write_draft("c5", "instagram", "feed_post", "x".encode() * 2201, "media.jpg", make_jpeg())
        self.assertEqual(self.rejected_code("c5"), "caption_too_long")
        self.repo.write_draft("c6", "instagram", "feed_post", b"\xc3\x28", "media.jpg", make_jpeg())
        self.assertEqual(self.rejected_code("c6"), "text_not_utf8")
        self.repo.write_draft("c7", "instagram", "feed_post", b"  \n", "media.jpg", make_jpeg())
        self.assertEqual(self.rejected_code("c7"), "text_empty")
        tags = " ".join(f"#t{i}" for i in range(31)).encode()
        self.repo.write_draft("c8", "instagram", "feed_post", tags, "media.jpg", make_jpeg())
        self.assertEqual(self.rejected_code("c8"), "too_many_hashtags")

    def test_status_is_only_a_hint(self):
        self.repo.write_draft("h1", "instagram", "feed_post", b"x", "media.jpg", make_jpeg(), status="draft")
        commit = self.head()
        self.assertIsNone(load_draft(self.git, commit, "h1"))
        self.assertEqual(scan_drafts(self.git, commit).eligible, [])

    def test_missing_media_file(self):
        self.repo.write_draft("x1", "instagram", "feed_post", b"x", "media.jpg", make_jpeg(),
                              meta={"media_file": "absent.jpg"})
        self.assertEqual(self.rejected_code("x1"), "missing_file")


if __name__ == "__main__":
    unittest.main()
