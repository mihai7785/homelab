"""v2 canonical hash domain with scheduled_at, draft parsing and snapshot binding."""
import hashlib
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from marketing_poster.canonical import HASH_DOMAIN_V2, content_hash, content_hash_v2
from marketing_poster.drafts import load_draft, scan_drafts
from marketing_poster.fixtures import FixtureRepo
from marketing_poster.gitrepo import SubprocessGit
from marketing_poster.snapshots import SnapshotCorrupt, SnapshotStore

from tests.helpers import IG_ID, IG_JPEG, IG_TEXT


def reference_v2(draft, platform, fmt, media_name, scheduled, text, media) -> str:
    def frame(b: bytes) -> bytes:
        return len(b).to_bytes(8, "big") + b
    out = frame(HASH_DOMAIN_V2)
    for f in (draft, platform, fmt, media_name):
        out += frame(f.encode())
    out += frame(b"\x00") if scheduled is None else frame(b"\x01") + frame(scheduled.encode())
    return hashlib.sha256(out + frame(text) + frame(media)).hexdigest()


class CanonicalV2Test(unittest.TestCase):
    base = ("d1", "instagram", "feed_post", "media.jpg", "2026-12-05T10:00:00+02:00", b"caption\n", b"\xff\xd8x")

    def test_matches_documented_framing(self):
        self.assertEqual(content_hash_v2(*self.base), reference_v2(*self.base))
        absent = self.base[:4] + (None,) + self.base[5:]
        self.assertEqual(content_hash_v2(*absent), reference_v2(*absent))

    def test_new_domain_never_equals_v1(self):
        d, p, f, m, _, t, b = self.base
        self.assertNotEqual(content_hash_v2(d, p, f, m, None, t, b), content_hash(d, p, f, m, t, b))
        self.assertNotEqual(HASH_DOMAIN_V2, b"focalabs-marketing-poster/content-sha256/v1")

    def test_every_field_and_schedule_bound(self):
        h = content_hash_v2(*self.base)
        alts = ["d2", "facebook", "reel", "media.jpeg", "2026-12-05T10:00+02:00", b"caption", b"\xff\xd8y"]
        for i, alt in enumerate(alts):
            fields = list(self.base)
            fields[i] = alt
            self.assertNotEqual(content_hash_v2(*fields), h, f"field {i} not bound")

    def test_missing_sentinel_distinct_from_any_string(self):
        d, p, f, m, _, t, b = self.base
        absent = content_hash_v2(d, p, f, m, None, t, b)
        for s in ("", "\x00", "null", "absent"):
            self.assertNotEqual(content_hash_v2(d, p, f, m, s, t, b), absent, repr(s))

    def test_schedule_cannot_shift_into_text(self):
        d, p, f, m, _, _, b = self.base
        self.assertNotEqual(content_hash_v2(d, p, f, m, "ab", b"c", b), content_hash_v2(d, p, f, m, "a", b"bc", b))


class DraftScheduleTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-v2-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.repo = FixtureRepo(self.tmp / "fixture")
        self.git = SubprocessGit(self.tmp / "mirror.git", str(self.repo.remote))
        self.git.ensure_mirror()

    def load(self, **meta):
        self.repo.write_draft(IG_ID, "instagram", "feed_post", IG_TEXT, "media.jpg", IG_JPEG, meta=meta)
        commit = self.repo.commit_and_push("agent: draft")
        self.git.fetch()
        return commit, scan_drafts(self.git, commit)

    def test_absent_schedule_keeps_immediate_contract(self):
        commit, scan = self.load()
        pkg = scan.eligible[0]
        self.assertIsNone(pkg.scheduled_at)
        self.assertIsNone(pkg.scheduled_utc)
        self.assertEqual(pkg.content_hash,
                         content_hash_v2(IG_ID, "instagram", "feed_post", "media.jpg", None, IG_TEXT, IG_JPEG))
        self.assertEqual(pkg.legacy_hash, content_hash(IG_ID, "instagram", "feed_post", "media.jpg", IG_TEXT, IG_JPEG))

    def test_valid_schedule_is_bound(self):
        commit, scan = self.load(scheduled_at="2026-12-05T10:00:00+02:00")
        pkg = scan.eligible[0]
        self.assertEqual(pkg.scheduled_at, "2026-12-05T10:00:00+02:00")
        self.assertEqual(pkg.scheduled_utc, 1796457600.0)
        self.assertEqual(pkg.content_hash, content_hash_v2(IG_ID, "instagram", "feed_post", "media.jpg",
                                                           "2026-12-05T10:00:00+02:00", IG_TEXT, IG_JPEG))

    def test_equivalent_rewrite_changes_hash(self):
        _, a = self.load(scheduled_at="2026-12-05T10:00:00+02:00")
        _, b = self.load(scheduled_at="2026-12-05T10:00+02:00")
        self.assertEqual(a.eligible[0].scheduled_utc, b.eligible[0].scheduled_utc)
        self.assertNotEqual(a.eligible[0].content_hash, b.eligible[0].content_hash)

    def test_null_schedule_is_same_immediate_package_as_absent(self):
        _, absent = self.load()
        _, null = self.load(scheduled_at=None)
        self.assertEqual(null.rejected, [])
        a, n = absent.eligible[0], null.eligible[0]
        self.assertIsNone(n.scheduled_at)
        self.assertIsNone(n.scheduled_utc)
        self.assertEqual(n.content_hash, a.content_hash)
        self.assertEqual(n.legacy_hash, a.legacy_hash)
        self.assertEqual(n.content_hash,
                         content_hash_v2(IG_ID, "instagram", "feed_post", "media.jpg", None, IG_TEXT, IG_JPEG))
        store = SnapshotStore(self.tmp / "snaps")
        store.put(n)
        snap = store.load(n.content_hash)
        self.assertEqual((snap.scheduled_at, snap.scheduled_utc), (None, None))

    def test_invalid_schedules_rejected_without_card(self):
        cases = {"2026-12-05T10:00:00": "scheduled_at_missing_offset",
                 "2026-12-05T08:00:00Z": "scheduled_at_utc_designator",
                 "2026-12-05T10:00:00+03:00": "scheduled_at_offset_mismatch",
                 "2026-03-29T03:30:00+03:00": "scheduled_at_nonexistent_local_time",
                 "mâine la 10": "scheduled_at_malformed", "": "scheduled_at_malformed",
                 "null": "scheduled_at_malformed", 5: "scheduled_at_not_string"}
        for value, code in cases.items():
            _, scan = self.load(scheduled_at=value)
            self.assertEqual(scan.eligible, [], value)
            self.assertEqual([r[1] for r in scan.rejected], [code], value)

    def test_non_null_non_string_schedules_still_rejected(self):
        for value in (False, 0, [], {}, ["2026-12-05T10:00:00+02:00"]):
            _, scan = self.load(scheduled_at=value)
            self.assertEqual(scan.eligible, [], value)
            self.assertEqual([r[1] for r in scan.rejected], ["scheduled_at_not_string"], value)

    def test_schedule_ignored_for_non_approved_status(self):
        self.repo.write_draft(IG_ID, "instagram", "feed_post", IG_TEXT, "media.jpg", IG_JPEG, status="draft",
                              meta={"scheduled_at": "garbage"})
        commit = self.repo.commit_and_push("agent: wip")
        self.git.fetch()
        self.assertIsNone(load_draft(self.git, commit, IG_ID))


class SnapshotScheduleTest(DraftScheduleTest):
    def test_snapshot_binds_schedule_and_detects_tampering(self):
        _, scan = self.load(scheduled_at="2026-12-05T10:00:00+02:00")
        pkg = scan.eligible[0]
        store = SnapshotStore(self.tmp / "snaps")
        store.put(pkg)
        snap = store.load(pkg.content_hash)
        self.assertEqual((snap.scheduled_at, snap.scheduled_utc), ("2026-12-05T10:00:00+02:00", 1796457600.0))
        manifest = store.root / pkg.content_hash / "manifest.json"
        data = json.loads(manifest.read_text())
        data["scheduled_at"] = "2026-12-05T11:00:00+02:00"
        os.chmod(manifest, 0o644)
        manifest.write_text(json.dumps(data))
        with self.assertRaises(SnapshotCorrupt):
            store.load(pkg.content_hash)

    def test_snapshot_absent_schedule(self):
        _, scan = self.load()
        store = SnapshotStore(self.tmp / "snaps")
        store.put(scan.eligible[0])
        snap = store.load(scan.eligible[0].content_hash)
        self.assertIsNone(snap.scheduled_at)
        self.assertIsNone(snap.scheduled_utc)


if __name__ == "__main__":
    unittest.main()
