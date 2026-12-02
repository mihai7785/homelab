import os
import unittest

from marketing_poster.fixtures import make_jpeg
from marketing_poster.service import split_caption

from tests.helpers import (FB_ID, IG_ID, IG_JPEG, IG_TEXT, INTRUDER, OWNER, REEL_ID, REEL_MP4, PosterTestCase)


class DryRunCardsAndCallbacksTest(PosterTestCase):
    def setUp(self):
        super().setUp()
        self.add_standard_drafts()
        self.start()
        self.poster.poll_git()

    def test_cards_show_original_bytes_full_caption_and_destination(self):
        self.assertEqual(len(self.tg.decision_cards()), 3)
        docs = {m["filename"]: m for m in self.tg.messages.values() if m.get("kind") == "document"}
        self.assertEqual({d["data"] for d in docs.values()} >= {IG_JPEG, REEL_MP4}, True)
        card = self.tg.latest_card(IG_ID)
        self.assertIn("Instagram — feed (imagine JPEG + caption)", card["text"])
        self.assertIn("DRY-RUN", card["text"])
        self.assertTrue(any(IG_TEXT.decode() in t for t in self.tg.texts()))
        self.assertIsNotNone(self.tg.button(card, "p"))

    def test_owner_publish_in_dry_run_makes_zero_meta_calls(self):
        results_before = self.repo.remote_head("poster-results")
        for draft in (FB_ID, IG_ID, REEL_ID):
            self.press(draft)
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 3)
        self.assertEqual(self.cloud.mutating_meta_calls(), [])
        self.assertEqual(self.cloud.calls, [])
        self.assertEqual(self.repo.remote_head("poster-results"), results_before)
        self.assertEqual({a.state for a in self.ledger.attempts()}, {"dry_run"})
        self.assertEqual(self.ledger.summary()["slots"], {})

    def test_forged_user_chat_message_and_payload_refused(self):
        card = self.tg.latest_card(IG_ID)
        data = self.tg.button(card, "p")
        self.tg.press(card, data, user_id=INTRUDER)
        self.tg.press(card, data, user_id=OWNER, chat_id=-100123)
        self.tg.press(card, data, user_id=OWNER, message_id=card["message_id"] - 1)
        self.tg.press(card, "p:" + "A" * 21, user_id=OWNER)
        self.tg.press(card, "x:" + data[2:], user_id=OWNER)
        self.poster.process_updates()
        codes = [e["code"] for e in self.events("callback_denied")]
        self.assertEqual(codes, ["unauthorized_sender", "unauthorized_sender", "message_mismatch",
                                 "malformed_callback", "malformed_callback"])
        self.assertEqual(self.ledger.attempts(), [])
        # The genuine press still works afterwards: denials did not consume it.
        self.press(IG_ID, card=card)
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)

    def test_replay_is_refused(self):
        card = self.tg.latest_card(IG_ID)
        original_data = self.tg.button(card, "p")
        self.assertIsNotNone(original_data)
        self.press(IG_ID, card=card)
        self.tg.press(card, original_data, user_id=OWNER)  # replay the captured stale callback
        self.poster.process_updates()
        self.assertEqual([e["code"] for e in self.events("callback_denied")], ["card_used"])
        self.assertEqual(len(self.ledger.attempts()), 1)

    def test_expired_card_refused(self):
        card = self.tg.latest_card(IG_ID)
        self.clock_value += 3601
        self.press(IG_ID, card=card)
        self.assertEqual(self.ledger.attempts(), [])
        self.assertTrue(self.events("callback_denied"))

    def test_unknown_nonce_from_owner_trips_fail_closed(self):
        card = self.tg.latest_card(IG_ID)
        self.tg.press(card, "p:" + "Z" * 22, user_id=OWNER)
        self.poster.process_updates()
        self.assertIn("unknown_callback_nonce", self.ledger.fail_closed_reason())
        self.press(FB_ID)  # every other card is now invalid too
        self.assertEqual(self.ledger.attempts(), [])

    def test_reject_is_terminal_for_version(self):
        self.press(IG_ID, "r")
        self.assertEqual(self.events("version_rejected")[0]["draft_id"], IG_ID)
        self.repo.commit_and_push("agent: unrelated commit")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 1)  # not re-issued
        self.assertEqual(len(self.tg.decision_cards(FB_ID)), 2)  # re-issued after new revision

    def test_changed_version_after_reject_gets_new_card(self):
        self.press(IG_ID, "r")
        self.repo.write_draft(IG_ID, "instagram", "feed_post", b"new caption", "media.jpg", IG_JPEG)
        self.repo.commit_and_push("agent: new version")
        self.poster.poll_git()
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 2)

    def test_messages_are_ignored(self):
        self.tg.updates.append({"update_id": 999, "message": {"from": {"id": OWNER}, "chat": {"id": OWNER},
                                                              "text": "/publish all"}})
        self.poster.process_updates()
        self.assertEqual(self.ledger.attempts(), [])
        self.assertTrue(self.events("message_ignored"))

    def test_telegram_failure_leaves_no_actionable_card(self):
        self.repo.write_draft("2026-12-02-new", "instagram", "feed_post", b"x", "media.jpg", make_jpeg())
        self.repo.commit_and_push("agent: new")
        self.tg.fail_next_document = True
        self.poster.poll_git()
        failed = self.events("card_send_failed")
        self.assertEqual(len(failed), 1)
        # The failed draft has no new card; its old card was invalidated by the new revision.
        self.assertEqual(len(self.tg.decision_cards(failed[0]["draft_id"])), 1)
        self.assertFalse(any(c.draft_id == failed[0]["draft_id"] for c in self.ledger.open_cards()))


class RevisionAndTamperTest(PosterTestCase):
    def setUp(self):
        super().setUp()
        self.add_standard_drafts()
        self.start()
        self.poster.poll_git()

    def test_new_commit_between_card_and_callback(self):
        card = self.tg.latest_card(IG_ID)
        self.repo.commit_and_push("agent: unrelated change")  # not yet polled
        self.press(IG_ID, card=card)
        attempt = self.ledger.attempts()[0]
        self.assertEqual((attempt.state, attempt.error), ("failed", "recheck:revision_changed"))
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.assertTrue(self.events("card_invalidated"))

    def test_change_detected_at_final_recheck(self):
        card = self.tg.latest_card(IG_ID)
        start = self.git.fetches

        def race(n):
            if n == start + 2:  # after the callback recheck, before the final one
                self.repo.write_draft(IG_ID, "instagram", "feed_post", b"swapped", "media.jpg", IG_JPEG)
                self.repo.commit_and_push("agent: race")
        self.git.before_fetch = race
        self.press(IG_ID, card=card)
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.assertEqual(self.ledger.attempts()[0].error, "recheck:revision_changed")

    def test_snapshot_tampering_detected(self):
        card = self.tg.latest_card(IG_ID)
        h = [e for e in self.events("card_issued") if e["draft_id"] == IG_ID][0]["content_sha256"]
        media = self.snapshots.root / h / "media.bin"
        os.chmod(media, 0o644)
        media.write_bytes(make_jpeg(payload=b"tampered"))
        self.press(IG_ID, card=card)
        self.assertEqual(self.events("dry_run_publish_suppressed"), [])
        self.assertIn("snapshot_corrupt", self.ledger.fail_closed_reason())

    def test_meta_only_edit_keeps_hash_and_does_not_fail_closed(self):
        self.repo.write_draft(IG_ID, "instagram", "feed_post", IG_TEXT, "media.jpg", IG_JPEG,
                              meta={"metadata": {"campaign": "edited"}, "approved_at": "2026-12-02T10:00:00Z"})
        self.repo.commit_and_push("agent: touch meta only")
        self.poster.poll_git()
        self.assertIsNone(self.ledger.fail_closed_reason())
        hashes = {e["content_sha256"] for e in self.events("card_issued") if e["draft_id"] == IG_ID}
        self.assertEqual(len(hashes), 1)
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 2)
        self.press(IG_ID)
        self.assertEqual(len(self.events("dry_run_publish_suppressed")), 1)

    def test_force_push_of_main_fails_closed(self):
        card = self.tg.latest_card(FB_ID)
        original_data = self.tg.button(card, "p")
        self.assertIsNotNone(original_data)
        self.repo.force_push_rewrite("agent: rewritten history")
        self.poster.poll_git()
        self.assertEqual(self.ledger.fail_closed_reason(), "main_force_pushed")
        self.tg.press(card, original_data, user_id=OWNER)  # old message can still deliver a callback
        self.poster.process_updates()
        self.assertEqual(self.ledger.attempts(), [])

    def test_withdrawn_status_blocks_publish(self):
        card = self.tg.latest_card(IG_ID)
        original_data = self.tg.button(card, "p")
        self.assertIsNotNone(original_data)
        self.repo.write_draft(IG_ID, "instagram", "feed_post", IG_TEXT, "media.jpg", IG_JPEG, status="retras")
        self.repo.commit_and_push("agent: withdraw")
        self.poster.poll_git()
        self.tg.press(card, original_data, user_id=OWNER)  # capture before the UI is disabled
        self.poster.process_updates()
        self.assertEqual(self.ledger.attempts(), [])  # card was invalidated before the press
        self.assertEqual(len(self.tg.decision_cards(IG_ID)), 1)


class CaptionSplitTest(unittest.TestCase):
    def test_split_never_breaks_surrogates_and_round_trips(self):
        text = ("a" * 3000 + "😀" * 1000 + "ș" * 500)
        chunks = split_caption(text, budget=1000)
        self.assertEqual("".join(chunks), text)
        for c in chunks:
            self.assertLessEqual(len(c.encode("utf-16-le")) // 2, 1000)


if __name__ == "__main__":
    unittest.main()
