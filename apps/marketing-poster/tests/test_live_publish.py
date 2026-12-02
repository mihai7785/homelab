"""Live code path against offline fakes (no network, no credentials)."""
import json
import sqlite3
import threading
import unittest
from types import SimpleNamespace

from marketing_poster.config import LIVE
from marketing_poster.gitrepo import PushResult
from marketing_poster.ledger import Ledger
from marketing_poster.service import nonce_digest

from tests.helpers import (FB_ID, FB_PNG, FB_TEXT, IG, IG_ID, IG_JPEG, IG_TEXT, OWNER, PAGE, PUB_HOST, R2_HOST,
                           REEL_ID, REEL_MP4, REEL_TEXT, PosterTestCase)


class LiveTestCase(PosterTestCase):
    def setUp(self):
        super().setUp()
        self.main_head = self.add_standard_drafts()
        self.start(LIVE)
        self.results_before = self.repo.remote_head("poster-results")
        self.poster.poll_git()

    def mutations(self, path_suffix=""):
        return [c for c in self.cloud.mutating_meta_calls() if c.path.endswith(path_suffix)]

    def uploads_or_public_gets(self):
        return [c for c in self.cloud.calls if (c.host == R2_HOST and c.method == "PUT") or c.host == PUB_HOST]

    def result(self, draft_id):
        raw = self.repo.remote_file("poster-results", f"published/{draft_id}.json")
        return json.loads(raw) if raw else None

    def attempt(self):
        attempts = self.ledger.attempts()
        self.assertEqual(len(attempts), 1)
        return attempts[0]


class HappyPathTest(LiveTestCase):
    def test_facebook_image_publishes_exact_bytes_and_records_result(self):
        self.press(FB_ID)
        fb = [p for p in self.cloud.published if p["kind"] == "fb"]
        self.assertEqual(len(fb), 1)
        self.assertEqual(fb[0]["media"], FB_PNG)
        self.assertEqual(fb[0]["caption"], FB_TEXT.decode())
        self.assertEqual(fb[0]["published"], "true")
        a = self.attempt()
        self.assertEqual(a.state, "published")
        self.assertTrue(a.meta_id.startswith(PAGE + "_"))
        self.assertEqual(len(self.mutations()), 1)
        # Result: only published/<draft_id>.json on poster-results, main untouched.
        rec = self.result(FB_ID)
        self.assertEqual((rec["state"], rec["attempt_id"], rec["content_sha256"]),
                         ("published", a.attempt_id, a.content_hash))
        new_head = self.repo.remote_head("poster-results")
        self.assertEqual(self.repo.remote_changed_paths(self.results_before, new_head), [f"published/{FB_ID}.json"])
        self.assertEqual(self.repo.remote_head("main"), self.main_head)
        self.assertEqual(sorted(self.repo.remote_refs()), ["refs/heads/main", "refs/heads/poster-results"])
        self.assertTrue(self.ledger.attempts()[0].result_written)

    def test_instagram_image_r2_lifecycle(self):
        # Before approval only the straggler sweep may list the bucket: no upload, no public URL.
        self.assertEqual(self.uploads_or_public_gets(), [])
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual(a.state, "published")
        ig = [p for p in self.cloud.published if p["kind"] == "image"]
        self.assertEqual(ig[0]["media"], IG_JPEG)  # what Meta fetched from r2.dev
        self.assertEqual(ig[0]["caption"], IG_TEXT.decode())
        seq = [(c.method, c.host, c.path.rsplit("/", 1)[-1] if c.host == "graph.facebook.com" else "")
               for c in self.cloud.calls if c.method != "GET" or c.host == PUB_HOST]
        self.assertEqual([s[0] + " " + s[1] for s in seq], [
            f"PUT {R2_HOST}", f"GET {PUB_HOST}", "POST graph.facebook.com", "POST graph.facebook.com",
            f"DELETE {R2_HOST}", f"GET {PUB_HOST}"])
        self.assertEqual([s[2] for s in seq if s[1] == "graph.facebook.com"], ["media", "media_publish"])
        self.assertEqual(self.cloud.objects, {})
        self.assertEqual(self.ledger.r2_objects(), [])
        self.assertEqual(self.result(IG_ID)["state"], "published")

    def test_reel_resumable_upload_without_r2(self):
        self.press(REEL_ID)
        self.assertEqual(self.attempt().state, "published")
        reel = [p for p in self.cloud.published if p["kind"] == "reel"]
        self.assertEqual((reel[0]["media"], reel[0]["caption"]), (REEL_MP4, REEL_TEXT.decode()))
        self.assertEqual(len([c for c in self.cloud.calls if c.host == "rupload.facebook.com"]), 1)
        self.assertEqual(self.uploads_or_public_gets(), [])

    def test_published_draft_never_gets_another_card(self):
        self.press(IG_ID)
        self.repo.write_draft(IG_ID, "instagram", "feed_post", b"edited after publish", "media.jpg", IG_JPEG)
        self.repo.commit_and_push("agent: edit published draft")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 1)


class AmbiguityTest(LiveTestCase):
    def test_ambiguous_media_publish_is_not_retried(self):
        self.cloud.fail["ig_media_publish"] = "timeout_before_effect"
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual(a.state, "outcome_unknown")
        self.assertEqual(len(self.mutations("/media_publish")), 1)
        self.assertTrue(self.ledger.block_reason(IG_ID))
        self.assertEqual([r["state"] for r in self.ledger.r2_objects()], ["retained_ambiguous"])
        self.assertEqual(len(self.cloud.objects), 1)
        self.assertEqual(self.result(IG_ID)["state"], "outcome_unknown")
        self.assertTrue(any("AMBIGUU" in t for t in self.tg.texts()))
        # Nothing re-publishes it: not a new revision, not a new card.
        self.repo.commit_and_push("agent: later commit")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 1)
        self.assertEqual(len(self.mutations("/media_publish")), 1)

    def test_ambiguous_publish_resolved_read_only_by_container_status(self):
        self.cloud.fail["ig_media_publish"] = "timeout_after_effect"
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("published", "resolved_by_container_status"))
        self.assertEqual(len(self.mutations("/media_publish")), 1)
        self.assertEqual(self.cloud.objects, {})

    def test_facebook_timeout_is_outcome_unknown(self):
        self.cloud.fail["fb_photo"] = "timeout_after_effect"
        self.press(FB_ID)
        self.assertEqual(self.attempt().state, "outcome_unknown")
        self.assertEqual(len(self.mutations("/photos")), 1)
        self.assertEqual(self.ledger.block_reason(FB_ID), "outcome_unknown_requires_reconciliation")

    def test_server_error_is_ambiguous(self):
        self.cloud.fail["fb_photo"] = "http500"
        self.press(FB_ID)
        self.assertEqual(self.attempt().state, "outcome_unknown")

    def test_definitive_rejection_is_failed_and_cleans_r2(self):
        self.cloud.fail["ig_container"] = "http400"
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual(a.state, "failed")
        self.assertIsNone(self.ledger.slot_owner(IG_ID))
        self.assertEqual(self.mutations("/media_publish"), [])
        self.assertEqual(self.cloud.objects, {})
        self.assertEqual(self.result(IG_ID)["state"], "failed")
        self.repo.commit_and_push("agent: later")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 1)  # no automatic retry card

    def test_container_error_status_is_failed(self):
        self.cloud.container_final_status = "ERROR"
        self.press(IG_ID)
        self.assertEqual(self.attempt().state, "failed")
        self.assertEqual(self.mutations("/media_publish"), [])
        self.assertEqual(self.cloud.objects, {})


class ReviewRegressionTest(LiveTestCase):
    def test_definitive_error_but_container_published_is_outcome_unknown(self):
        self.cloud.fail["ig_media_publish"] = "http400_after_effect"
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual(a.state, "outcome_unknown")
        self.assertTrue(a.error.startswith("contradictory:"))
        self.assertTrue(self.ledger.block_reason(IG_ID))
        self.assertEqual(len(self.mutations("/media_publish")), 1)

    def test_expired_callback_answer_does_not_skip_publication(self):
        self.tg.fail_answers = True
        self.press(FB_ID)
        self.assertEqual(self.attempt().state, "published")
        self.assertTrue(self.events("telegram_answer_failed"))

    def test_transient_identity_read_is_not_global_fail_closed(self):
        self.cloud.identity_unavailable = True
        self.poster.startup()
        self.assertIsNone(self.ledger.fail_closed_reason())
        self.press(FB_ID)
        self.assertEqual(self.attempt().error, "recheck:meta_unavailable")
        self.assertEqual(self.mutations(), [])
        self.assertIsNone(self.ledger.slot_owner(FB_ID))
        # A pre-Meta failure may get a fresh card on the next revision.
        self.cloud.identity_unavailable = False
        self.repo.commit_and_push("agent: later")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(FB_ID)), 2)

    def test_results_branch_vanishing_blocks_publish_at_recheck(self):
        from marketing_poster.gitrepo import run_git
        run_git(["--git-dir", str(self.repo.remote), "update-ref", "-d", "refs/heads/poster-results"],
                cwd=self.repo.root)
        self.press(FB_ID)
        self.assertEqual(self.attempt().error, "recheck:results_branch_missing")
        self.assertEqual(self.mutations(), [])


class ModeSwitchTest(PosterTestCase):
    def test_dry_run_card_never_publishes_after_switch_to_live(self):
        self.add_standard_drafts()
        self.start()  # dry-run
        self.poster.poll_git()
        card = self.tg.latest_card(FB_ID)
        tg = self.tg
        self.start(LIVE, ledger=Ledger(self.tmp / "data" / "ledger.sqlite3", clock=self.clock))
        self.poster.telegram = tg
        tg.press(card, tg.button(card, "p"), user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual(self.cloud.mutating_meta_calls(), [])
        self.assertEqual(self.ledger.attempts(), [])
        self.assertTrue(any(e["reason"].startswith("mode_changed") for e in self.events("card_invalidated")))


class R2FailureTest(LiveTestCase):
    def test_r2_dev_rate_limit_fails_closed_before_meta(self):
        self.cloud.public_status = 429
        self.press(IG_ID)
        a = self.attempt()
        self.assertEqual((a.state, a.error), ("failed", "r2:r2_dev_rate_limited"))
        self.assertEqual(self.mutations(), [])
        self.assertTrue(any("R2" in t and "fallback" in t for t in self.tg.texts()))
        self.assertEqual([r["state"] for r in self.ledger.r2_objects()], ["delete_unverified"])
        self.cloud.public_status = None
        self.poster.poll_git()  # sweeper
        self.assertEqual(self.ledger.r2_objects(), [])

    def test_public_hash_mismatch_fails_before_meta(self):
        self.cloud.public_corrupt = True
        self.press(IG_ID)
        self.assertEqual(self.attempt().error, "r2:r2_public_hash_mismatch")
        self.assertEqual(self.mutations(), [])

    def test_delete_failure_alerts_and_sweeper_retries(self):
        self.cloud.delete_noop = True
        self.press(IG_ID)
        self.assertEqual(self.attempt().state, "published")
        self.assertEqual([r["state"] for r in self.ledger.r2_objects()], ["delete_unverified"])
        self.assertTrue(any("R2" in t for t in self.tg.texts()))
        self.cloud.delete_noop = False
        self.poster.poll_git()
        self.assertEqual(self.cloud.objects, {})
        self.assertEqual(self.ledger.r2_objects(), [])


class GuardTest(LiveTestCase):
    def race_on_fetch(self, offset):
        start = self.git.fetches

        def hook(n):
            if n == start + offset:
                self.repo.commit_and_push("agent: concurrent commit")
        self.git.before_fetch = hook

    def test_recheck_immediately_before_first_meta_mutation(self):
        self.race_on_fetch(2)  # 1 = callback recheck, 2 = guard before /photos
        self.press(FB_ID)
        self.assertEqual(self.attempt().error, "recheck:revision_changed")
        self.assertEqual(self.mutations(), [])

    def test_instagram_recheck_after_upload_removes_object(self):
        self.race_on_fetch(3)  # 2 = before R2 upload, 3 = before the container POST
        self.press(IG_ID)
        self.assertEqual(self.attempt().error, "recheck:revision_changed")
        self.assertEqual(self.mutations(), [])
        self.assertEqual(self.cloud.objects, {})

    def test_meta_identity_mismatch_blocks(self):
        self.cloud.identity_ig = "999"
        self.press(FB_ID)
        self.assertEqual(self.attempt().error, "recheck:meta_identity")
        self.assertEqual(self.mutations(), [])

    def test_two_versions_concurrently_only_one_publishes(self):
        first = self.tg.latest_card(IG_ID)
        h = [e for e in self.events("card_issued") if e["draft_id"] == IG_ID][0]["content_sha256"]
        # A second, forged-but-ledger-valid card for another version of the same draft.
        nonce = "B" * 22
        pkg = SimpleNamespace(draft_id=IG_ID, content_hash="f" * 64, platform="instagram", fmt="feed_post",
                              source_commit=first["text"].split("Revizie: ")[1].splitlines()[0])
        self.ledger.insert_card(nonce_digest(nonce), pkg, OWNER, 3600, True, mode=LIVE)
        second = self.tg.send_message(OWNER, "Decizie pentru " + IG_ID + " (v2)")
        self.ledger.activate_card(nonce_digest(nonce), second["message_id"])
        u1 = self.tg.press(first, self.tg.button(first, "p"), user_id=OWNER)
        u2 = self.tg.press(second, "p:" + nonce, user_id=OWNER)
        threads = [threading.Thread(target=self.poster.handle_update, args=(u,)) for u in (u2, u1)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        published = [a for a in self.ledger.attempts() if a.state == "published"]
        self.assertEqual(len(published), 1)
        self.assertEqual(len(self.mutations("/media_publish")), 1)
        self.assertIn(published[0].content_hash, (h, "f" * 64))


class ResultsBranchTest(LiveTestCase):
    def test_non_fast_forward_is_retried_without_force(self):
        calls = []

        def once_rejected(commit, branch):
            calls.append(branch)
            return PushResult.REJECTED if len(calls) == 1 else None
        self.git.push_override = once_rejected
        self.press(FB_ID)
        self.assertEqual(calls, ["poster-results", "poster-results"])
        self.assertTrue(self.events("results_push_non_fast_forward"))
        self.assertEqual(self.result(FB_ID)["state"], "published")

    def test_failed_result_write_is_retried_on_next_poll(self):
        self.git.push_override = lambda c, b: PushResult.ERROR
        self.press(FB_ID)
        self.assertFalse(self.attempt().result_written)
        self.assertIsNone(self.result(FB_ID))
        self.git.push_override = None
        self.poster.poll_git()
        self.assertTrue(self.attempt().result_written)
        self.assertEqual(self.result(FB_ID)["state"], "published")


class StaleLedgerTest(PosterTestCase):
    def test_restored_old_ledger_fails_closed_until_reconciled(self):
        self.add_standard_drafts()
        self.start(LIVE)
        self.poster.poll_git()
        backup_path = self.tmp / "backup.sqlite3"
        dst = sqlite3.connect(str(backup_path))
        self.ledger._conn.backup(dst)  # nightly "PBS" copy before the publication
        dst.close()
        self.press(FB_ID)
        self.assertEqual(self.ledger.attempts()[0].state, "published")
        # Disk restore: the poster comes back with yesterday's ledger.
        self.start(LIVE, ledger=Ledger(backup_path, clock=self.clock), data_name="restored")
        self.poster.poll_git()
        self.assertIn("ledger_stale_unknown_result", self.ledger.fail_closed_reason())
        self.assertEqual(self.tg.decision_cards(), [])
        # Operator: import-results then explicit clear.
        rec = json.loads(self.repo.remote_file("poster-results", f"published/{FB_ID}.json"))
        self.assertTrue(self.ledger.import_result(rec))
        self.ledger.clear_fail_closed()
        self.poster.poll_git()
        self.assertIsNone(self.ledger.fail_closed_reason())
        carded = {c["text"].splitlines()[0] for c in self.tg.decision_cards()}
        self.assertNotIn("Decizie pentru " + FB_ID, carded)  # never re-published
        self.assertIn("Decizie pentru " + IG_ID, carded)

    def test_old_telegram_card_after_restore_trips_fail_closed(self):
        self.add_standard_drafts()
        self.start()
        backup_path = self.tmp / "backup.sqlite3"
        dst = sqlite3.connect(str(backup_path))
        self.ledger._conn.backup(dst)
        dst.close()
        self.poster.poll_git()  # cards issued after the backup
        card = self.tg.latest_card(IG_ID)
        tg = self.tg
        self.start(ledger=Ledger(backup_path, clock=self.clock), data_name="restored")
        self.tg = tg
        self.poster.telegram = tg
        tg.press(card, tg.button(card, "p"), user_id=OWNER)
        self.poster.process_updates()
        self.assertIn("unknown_callback_nonce", self.ledger.fail_closed_reason())
        self.assertEqual(self.ledger.attempts(), [])

    def test_interrupted_publish_becomes_outcome_unknown_on_restart(self):
        self.add_standard_drafts()
        self.start(LIVE)
        self.poster.poll_git()
        card = self.ledger.open_cards()[0]
        attempt_id = self.ledger.begin_attempt(card, "live")
        self.ledger.mark_publishing(attempt_id)  # crash here, mid-publication
        self.start(LIVE, ledger=Ledger(self.tmp / "data" / "ledger.sqlite3", clock=self.clock))
        a = self.ledger.attempt(attempt_id)
        self.assertEqual(a.state, "outcome_unknown")
        self.assertTrue(self.ledger.block_reason(card.draft_id))
        self.assertTrue(any("întreruptă" in t for t in self.tg.texts()))


if __name__ == "__main__":
    unittest.main()
