"""Regression tests for the second security review (R2 retention, reconciliation
gate, full result binding, Instagram config_issue)."""
import json
import unittest

from marketing_poster.config import LIVE
from marketing_poster.gitrepo import GitError
from marketing_poster.ledger import Ledger
from marketing_poster.r2 import KEY_PREFIX

from tests.helpers import FB_ID, IG_ID, IG_JPEG, OWNER, R2_HOST, PosterTestCase

DAY = 24 * 3600


class LiveBase(PosterTestCase):
    def setUp(self):
        super().setUp()
        self.add_standard_drafts()
        self.start(LIVE)
        self.poster.poll_git()

    def restart(self, ledger_path=None, **kw):
        path = ledger_path or (self.tmp / "data" / "ledger.sqlite3")
        old_tg = self.tg
        self.start(LIVE, ledger=Ledger(path, clock=self.clock), cloud=self.cloud, **kw)
        return old_tg

    def r2_deletes(self):
        return [c for c in self.cloud.calls if c.host == R2_HOST and c.method == "DELETE"]

    def mutations(self, suffix=""):
        return [c for c in self.cloud.mutating_meta_calls() if c.path.endswith(suffix)]

    def result(self, draft_id):
        raw = self.repo.remote_file("poster-results", f"published/{draft_id}.json")
        return json.loads(raw) if raw else None


class R2RetentionTest(LiveBase):
    def test_crash_after_upload_keeps_object_then_bounded_expiry(self):
        card = [c for c in self.ledger.open_cards() if c.draft_id == IG_ID][0]
        attempt_id = self.ledger.begin_attempt(card, LIVE)
        self.ledger.mark_publishing(attempt_id)
        staged = self.host.stage(attempt_id, IG_JPEG)  # crash right after the upload
        self.restart()
        self.assertEqual(self.ledger.attempt(attempt_id).state, "outcome_unknown")
        deletes_before = len(self.r2_deletes())
        self.poster.poll_git()
        self.assertIn(staged.key, self.cloud.objects)  # Meta may have the URL: kept
        self.assertEqual(len(self.r2_deletes()), deletes_before)
        self.assertEqual([r["state"] for r in self.ledger.r2_objects()], ["retained_ambiguous"])
        self.assertTrue(any("PUBLICE" in t for t in self.tg.texts()))
        # Bounded: after the retention (> 24 h container lifetime) it is deleted, with an alert.
        self.clock_value += 25 * 3600 + 1
        self.poster.poll_git()
        self.assertNotIn(staged.key, self.cloud.objects)
        self.assertEqual(self.ledger.r2_objects(), [])
        self.assertTrue(any("expirarea retenției" in t for t in self.tg.texts()))

    def test_container_status_timeout_is_ambiguous_and_retained(self):
        self.cloud.container_final_status = "IN_PROGRESS"
        self.press(IG_ID)
        a = self.ledger.attempts()[0]
        self.assertEqual(a.state, "outcome_unknown")
        self.assertEqual(self.mutations("/media_publish"), [])
        self.assertEqual(len(self.cloud.objects), 1)
        self.poster.poll_git()
        self.assertEqual(len(self.cloud.objects), 1)  # never deleted while possibly fetched
        # Operator reconciles after checking Meta: now provably not needed.
        self.ledger.resolve_unknown(IG_ID, "failed", None, "container never finished")
        self.poster.poll_git()
        self.assertEqual(self.cloud.objects, {})

    def test_cleanup_after_confirmed_ingestion_is_immediate_and_verified(self):
        self.press(IG_ID)
        self.assertEqual(self.ledger.attempts()[0].state, "published")
        self.assertEqual(self.cloud.objects, {})
        methods = [(c.method, c.host) for c in self.cloud.calls]
        delete_at = methods.index(("DELETE", R2_HOST))
        self.assertIn(("GET", "pub-" + "0" * 32 + ".r2.dev"), methods[delete_at:])  # public 404 check
        self.assertEqual(self.ledger.r2_objects(), [])

    def test_stale_ledger_restore_never_deletes_unknown_object_early(self):
        backup = self.backup_ledger()
        self.cloud.fail["ig_media_publish"] = "timeout_before_effect"
        self.press(IG_ID)  # ambiguous: object retained, outcome_unknown result written
        key = next(iter(self.cloud.objects))
        self.restart(backup, data_name="restored")
        deletes_before = len(self.r2_deletes())
        self.poster.poll_git()
        self.assertIn("ledger_stale_unknown_result", self.ledger.fail_closed_reason())
        self.assertIn(key, self.cloud.objects)
        self.assertEqual(len(self.r2_deletes()), deletes_before)
        # Operator: import + clear. The object is unknown to this ledger: retained, aged by upload time.
        self.assertTrue(self.ledger.import_result(self.result(IG_ID)))
        self.ledger.clear_fail_closed()
        self.poster.poll_git()
        self.assertIsNone(self.ledger.fail_closed_reason())
        self.assertIn(key, self.cloud.objects)
        self.assertEqual(len(self.r2_deletes()), deletes_before)
        self.assertTrue(self.events("r2_untracked_retained"))
        self.clock_value += 25 * 3600 + 1
        self.poster.poll_git()
        self.assertNotIn(key, self.cloud.objects)


class ReconciliationGateTest(LiveBase):
    def test_failed_git_poll_then_valid_old_callback_is_refused(self):
        backup = self.backup_ledger()
        self.press(FB_ID)
        published = len(self.mutations())
        old_tg = self.restart(backup, data_name="restored")

        def broken(_n):
            raise GitError("simulated transient fetch failure")
        self.git.before_fetch = broken
        with self.assertRaises(GitError):
            self.poster.poll_git()
        self.poster.telegram = old_tg
        old_tg.updates.clear()  # the restored offset would replay the earlier FB press too
        card = old_tg.latest_card(IG_ID)  # another draft's card, valid in the restored ledger
        old_tg.press(card, old_tg.button(card, "p"), user_id=OWNER)
        self.poster.process_updates()
        self.assertEqual([e["code"] for e in self.events("callback_denied")], ["not_reconciled"])
        self.assertEqual(self.ledger.attempts(), [])
        self.assertEqual(len(self.mutations()), published)
        self.git.before_fetch = None
        self.poster.poll_git()
        self.assertIn("ledger_stale_unknown_result", self.ledger.fail_closed_reason())

    def test_tampered_result_fields_fail_closed(self):
        self.press(FB_ID)
        original = self.result(FB_ID)
        cases = {"ledger_id": "f" * 32, "content_sha256": "0" * 64, "platform": "instagram",
                 "format": "reel", "source_commit": "1" * 40, "draft_id": "2026-12-02-ig",
                 "meta_id": "999_999", "state": "failed"}
        for field, value in cases.items():
            with self.subTest(field=field):
                self.repo.push_foreign_result(FB_ID, dict(original, **{field: value}))
                self.poster.poll_git()
                reason = self.ledger.fail_closed_reason() or ""
                self.assertTrue(reason.startswith(("results_binding_mismatch", "ledger_stale_phase",
                                                   "results_name_mismatch")), reason)
                self.repo.push_foreign_result(FB_ID, original)
                self.ledger.clear_fail_closed()
                self.poster.poll_git()
                self.assertIsNone(self.ledger.fail_closed_reason())

    def test_ledger_restored_mid_publication_is_stale_phase(self):
        backups = []

        def snapshot_during_publish(call):
            if call.method == "POST" and call.path.endswith("/photos") and not backups:
                backups.append(self.backup_ledger("mid.sqlite3"))
        self.cloud.on_request = snapshot_during_publish
        self.press(FB_ID)
        self.cloud.on_request = None
        self.assertEqual(self.result(FB_ID)["state"], "published")
        self.restart(backups[0], data_name="restored")  # attempt was 'publishing' in the copy
        self.poster.poll_git()
        reason = self.ledger.fail_closed_reason()
        self.assertTrue(reason.startswith("ledger_stale_phase:" + FB_ID), reason)
        self.assertEqual(self.tg.decision_cards(), [])

    def test_new_ledger_import_then_reconcile_rewrite_stays_consistent(self):
        self.cloud.fail["ig_media_publish"] = "timeout_before_effect"
        self.press(IG_ID)
        fresh = self.tmp / "fresh.sqlite3"
        Ledger.initialize(fresh, clock=self.clock).close()  # ledger lost; operator re-initialises
        self.restart(fresh, data_name="fresh")
        self.poster.poll_git()
        self.assertIn("ledger_stale_unknown_result", self.ledger.fail_closed_reason())
        self.assertTrue(self.ledger.import_result(self.result(IG_ID)))
        self.ledger.clear_fail_closed()
        self.poster.poll_git()
        self.assertIsNone(self.ledger.fail_closed_reason())
        self.ledger.resolve_unknown(IG_ID, "failed", None, "checked in Meta: nothing published")
        self.poster.poll_git()  # rewrites the record under this ledger's id
        self.assertEqual(self.result(IG_ID)["ledger_id"], self.ledger.ledger_id)
        self.poster.poll_git()
        self.assertIsNone(self.ledger.fail_closed_reason())

    def test_reconciled_state_only_accepted_for_operator_reconciliation(self):
        self.cloud.fail["fb_photo"] = "timeout_after_effect"
        self.press(FB_ID)  # outcome_unknown result on the branch
        attempt = self.ledger.attempts()[0]
        # A ledger that claims 'published' without operator reconciliation is inconsistent.
        with self.ledger.tx() as c:
            c.execute("UPDATE attempts SET state='published', result_written=0 WHERE attempt_id=?",
                      (attempt.attempt_id,))
        self.poster.poll_git()
        self.assertTrue(self.ledger.fail_closed_reason().startswith("ledger_stale_phase:" + FB_ID))

    def test_r2_sweep_cli_path_refuses_before_reconciliation(self):
        self.repo.push_foreign_result(FB_ID, {"draft_id": FB_ID, "attempt_id": "x" * 32, "state": "published",
                                              "content_sha256": "e" * 64, "platform": "facebook",
                                              "format": "feed_post", "source_commit": "c" * 40,
                                              "ledger_id": "other"})
        self.cloud.objects[KEY_PREFIX + "a" * 64 + ".jpg"] = b"x"
        summary = self.poster.reconcile_and_sweep()
        self.assertIn("refused", summary)
        self.assertEqual(len(self.cloud.objects), 1)


class InstagramConfigIssueTest(LiveBase):
    def test_caption_not_attached_is_not_clean_success(self):
        self.cloud.publish_extra = {"config_issue": "CAPTION_NOT_ATTACHED"}
        self.press(IG_ID)
        a = self.ledger.attempts()[0]
        self.assertEqual(a.state, "outcome_unknown")
        self.assertTrue(a.meta_id)  # the ID is preserved
        self.assertIn("config_issue:CAPTION_NOT_ATTACHED", a.error)
        self.assertEqual(len(self.mutations("/media_publish")), 1)  # no retry
        self.assertTrue(self.ledger.block_reason(IG_ID))
        self.assertEqual(self.cloud.objects, {})  # ingestion confirmed: temp media removed
        self.assertTrue(any("config_issue" in t for t in self.tg.texts()))
        rec = self.result(IG_ID)
        self.assertEqual((rec["state"], rec["meta_id"]), ("outcome_unknown", a.meta_id))

    def test_definitive_publish_rejection_propagates_r2_delete_warning(self):
        self.cloud.fail["ig_media_publish"] = "http400"
        self.cloud.delete_noop = True
        self.press(IG_ID)
        self.assertEqual(self.ledger.attempts()[0].state, "failed")
        self.assertTrue(any("nu a putut fi confirmat șters" in t for t in self.tg.texts()))


if __name__ == "__main__":
    unittest.main()
