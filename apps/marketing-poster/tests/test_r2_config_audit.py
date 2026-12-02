import hashlib
import shutil
import tempfile
import unittest
from pathlib import Path

from marketing_poster.audit import AuditLog
from marketing_poster.config import APPROVED_R2_BUCKET, DRY_RUN, LIVE, Config, ConfigError, Secret
from marketing_poster.fakes import FakeCloud
from marketing_poster.fixtures import make_jpeg
from marketing_poster.ledger import Ledger
from marketing_poster.r2 import KEY_PREFIX, PublicFetcher, R2Client, R2Error, TempMediaHost, sigv4_headers

R2_HOST = "0" * 32 + ".r2.cloudflarestorage.com"
PUB_HOST = "pub-" + "0" * 32 + ".r2.dev"
AK, SK = "AKIAIOSFODNN7EXAMPLE", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY"


class SigV4Test(unittest.TestCase):
    """AWS S3 SigV4 header-signing examples from the AWS documentation."""

    def test_get_object_example(self):
        h = sigv4_headers("GET", "https://examplebucket.s3.amazonaws.com/test.txt", {"Range": "bytes=0-9"},
                          hashlib.sha256(b"").hexdigest(), AK, SK, "us-east-1", "20130524T000000Z")
        self.assertTrue(h["Authorization"].endswith(
            "SignedHeaders=host;range;x-amz-content-sha256;x-amz-date, "
            "Signature=f0e8bdb87c964420e857bd35b5d6ed310bd44f0170aba48dd91039c6036bdb41"))

    def test_list_objects_example(self):
        h = sigv4_headers("GET", "https://examplebucket.s3.amazonaws.com/?max-keys=2&prefix=J", {},
                          hashlib.sha256(b"").hexdigest(), AK, SK, "us-east-1", "20130524T000000Z")
        self.assertTrue(h["Authorization"].endswith(
            "Signature=34b48302e7b5fa45bde8084f4b7868a86f0a534bc59db6670ed5711ef69dc6f7"))


class TempMediaHostTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-r2-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.now = [1_800_000_000.0]
        self.ledger = Ledger.initialize(self.tmp / "l.sqlite3", clock=lambda: self.now[0])
        self.audit = AuditLog(None, echo=False)
        self.cloud = FakeCloud("1", "2", R2_HOST, PUB_HOST, APPROVED_R2_BUCKET)
        r2 = R2Client(self.cloud, f"https://{R2_HOST}", APPROVED_R2_BUCKET, Secret("ak"), Secret("sk"),
                      clock=lambda: self.now[0])
        self.host = TempMediaHost(r2, PublicFetcher(self.cloud, f"https://{PUB_HOST}"), self.ledger, self.audit,
                                  clock=lambda: self.now[0])
        self.jpeg = make_jpeg()

    def test_stage_verifies_public_bytes_and_remove_verifies_404(self):
        staged = self.host.stage("att1", self.jpeg)
        self.assertTrue(staged.key.startswith(KEY_PREFIX) and len(staged.key) > 70)
        self.assertTrue(staged.url.startswith(f"https://{PUB_HOST}/"))
        self.assertEqual(self.cloud.objects[staged.key], self.jpeg)
        self.assertTrue(self.host.remove(staged.key, "test"))
        self.assertEqual(self.cloud.objects, {})
        self.assertEqual(self.ledger.r2_objects(), [])

    def test_rate_limited_r2_dev_fails_closed_and_cleans(self):
        self.cloud.public_status = 429
        with self.assertRaises(R2Error) as ctx:
            self.host.stage("att1", self.jpeg)
        self.assertEqual(ctx.exception.code, "r2_dev_rate_limited")
        self.assertEqual(self.cloud.objects, {})  # deleted via S3 API
        # The 404 could not be verified through the rate-limited URL: sweeper keeps it.
        self.assertEqual([r["state"] for r in self.ledger.r2_objects()], ["delete_unverified"])
        self.cloud.public_status = None
        self.assertEqual(self.host.sweep(3600)["deleted"], 1)
        self.assertEqual(self.ledger.r2_objects(), [])

    def test_public_hash_mismatch(self):
        self.cloud.public_corrupt = True
        with self.assertRaises(R2Error) as ctx:
            self.host.stage("att1", self.jpeg)
        self.assertEqual(ctx.exception.code, "r2_public_hash_mismatch")
        self.assertEqual(self.cloud.objects, {})

    def test_delete_not_effective_is_reported(self):
        staged = self.host.stage("att1", self.jpeg)
        self.cloud.delete_noop = True
        self.assertFalse(self.host.remove(staged.key, "test"))
        self.assertEqual(self.ledger.r2_objects()[0]["state"], "delete_unverified")

    def test_sweep_respects_ambiguous_retention_then_deletes(self):
        staged = self.host.stage("att1", self.jpeg)
        self.host.retain(staged.key, "publish_ambiguous")
        self.assertEqual(self.host.sweep(7200)["kept"], 1)
        self.now[0] += 7201
        self.assertEqual(self.host.sweep(7200)["deleted"], 1)
        self.assertEqual(self.cloud.objects, {})

    def test_sweep_deletes_untracked_stragglers(self):
        self.cloud.objects[KEY_PREFIX + "f" * 64 + ".jpg"] = b"orphan"
        summary = self.host.sweep(3600)
        self.assertEqual(summary["untracked_deleted"], 1)
        self.assertEqual(self.cloud.objects, {})

    def test_only_approved_bucket(self):
        with self.assertRaises(ValueError):
            R2Client(self.cloud, f"https://{R2_HOST}", "other-bucket", Secret("a"), Secret("b"))


class ConfigTest(unittest.TestCase):
    live_env = {
        "POSTER_MODE": "live", "POSTER_FB_PAGE_ID": "100000000000001", "POSTER_IG_USER_ID": "17841400000000001",
        "POSTER_LIVE_ACK": "publish-live:100000000000001:17841400000000001",
        "POSTER_META_TOKEN_FILE": "/secrets/meta", "POSTER_R2_ENDPOINT": "https://" + R2_HOST,
        "POSTER_R2_PUBLIC_BASE_URL": "https://" + PUB_HOST, "POSTER_R2_ACCESS_KEY_ID_FILE": "/secrets/ak",
        "POSTER_R2_SECRET_ACCESS_KEY_FILE": "/secrets/sk",
    }

    def test_default_is_dry_run_and_ignores_meta_settings(self):
        cfg = Config.from_env({"POSTER_META_TOKEN_FILE": "/x", "POSTER_FB_PAGE_ID": "1"})
        self.assertEqual(cfg.mode, DRY_RUN)
        self.assertIsNone(cfg.meta_token_file)
        self.assertIsNone(cfg.r2)

    def test_live_gate(self):
        self.assertEqual(Config.from_env(self.live_env).mode, LIVE)
        for key, value in (("POSTER_LIVE_ACK", "yes"), ("POSTER_LIVE_ACK", "publish-live:1:2"),
                           ("POSTER_FB_PAGE_ID", "abc"), ("POSTER_IG_USER_ID", ""),
                           ("POSTER_META_TOKEN_FILE", ""), ("POSTER_R2_BUCKET", "another-bucket"),
                           ("POSTER_R2_PUBLIC_BASE_URL", "https://poster-media.focalabs.ro"),
                           ("POSTER_R2_PUBLIC_BASE_URL", "http://" + PUB_HOST),
                           ("POSTER_R2_ENDPOINT", "https://example.com")):
            env = dict(self.live_env, **{key: value})
            with self.assertRaises(ConfigError, msg=f"{key}={value}"):
                Config.from_env(env)

    def test_bad_mode_and_ids(self):
        with self.assertRaises(ConfigError):
            Config.from_env({"POSTER_MODE": "publish"})
        with self.assertRaises(ConfigError):
            Config.from_env({"POSTER_TELEGRAM_ALLOWED_USER_ID": "123,456"})

    def test_secret_never_rendered(self):
        s = Secret("123456:ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghij")
        self.assertNotIn("ABCDEF", repr(s) + str(s) + f"{s}")


class AuditTest(unittest.TestCase):
    def test_redacts_secrets_and_forbidden_keys(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, tmp, True)
        audit = AuditLog(tmp / "a.jsonl", echo=False)
        audit.event("x", caption="private caption", token="t", detail="bot 123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw0 x",
                     meta="access_token=EAAB1234567890abcdefghijk&x=1", nested={"authorization": "Bearer z"})
        line = (tmp / "a.jsonl").read_text()
        for secret in ("private caption", "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsaw0", "EAAB1234567890", "Bearer z"):
            self.assertNotIn(secret, line)


if __name__ == "__main__":
    unittest.main()
