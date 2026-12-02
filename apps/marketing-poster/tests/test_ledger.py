import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from marketing_poster.ledger import Card, Ledger, LedgerRefusal, LedgerUnavailable


def card(draft="d1", h="a" * 64, nonce="n1", commit="c" * 40):
    return Card(nonce, draft, h, "instagram", "feed_post", commit, 1, 10, True, 0.0, 9e18, "used")


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-ledger-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.path = self.tmp / "ledger.sqlite3"
        self.ledger = Ledger.initialize(self.path)

    def test_missing_ledger_is_never_created(self):
        with self.assertRaises(LedgerUnavailable) as ctx:
            Ledger(self.tmp / "absent.sqlite3")
        self.assertEqual(str(ctx.exception), "ledger_missing")
        self.assertFalse((self.tmp / "absent.sqlite3").exists())

    def test_corrupt_ledger_fails_closed(self):
        bad = self.tmp / "bad.sqlite3"
        bad.write_bytes(b"this is not sqlite" * 100)
        with self.assertRaises(LedgerUnavailable):
            Ledger(bad)

    def test_foreign_schema_fails_closed(self):
        other = self.tmp / "other.sqlite3"
        conn = sqlite3.connect(str(other))
        conn.execute("CREATE TABLE x (y)")
        conn.commit()
        conn.close()
        with self.assertRaises(LedgerUnavailable):
            Ledger(other)

    def test_initialize_refuses_overwrite(self):
        with self.assertRaises(LedgerUnavailable):
            Ledger.initialize(self.path)

    def test_one_slot_per_draft_across_versions(self):
        a1 = self.ledger.begin_attempt(card(h="a" * 64, nonce="n1"), "live")
        with self.assertRaises(LedgerRefusal) as ctx:
            self.ledger.begin_attempt(card(h="b" * 64, nonce="n2"), "live")
        self.assertEqual(ctx.exception.code, "slot_taken")
        self.ledger.mark_publishing(a1)
        self.ledger.finish_attempt(a1, "published", meta_id="1")
        with self.assertRaises(LedgerRefusal):
            self.ledger.begin_attempt(card(h="b" * 64, nonce="n3"), "live")

    def test_failed_releases_slot_but_needs_reissue(self):
        a1 = self.ledger.begin_attempt(card(), "live")
        self.ledger.finish_attempt(a1, "failed", error="x")
        self.assertIsNone(self.ledger.slot_owner("d1"))
        self.assertEqual(self.ledger.card_eligibility("d1", "a" * 64), "previous_attempt_failed")
        self.ledger.allow_reissue("d1")
        self.assertIsNone(self.ledger.card_eligibility("d1", "a" * 64))
        self.ledger.begin_attempt(card(nonce="n9"), "live")

    def test_outcome_unknown_blocks_draft(self):
        a1 = self.ledger.begin_attempt(card(), "live")
        self.ledger.mark_publishing(a1)
        self.ledger.finish_attempt(a1, "outcome_unknown", error="timeout")
        self.assertTrue(self.ledger.block_reason("d1"))
        with self.assertRaises(LedgerRefusal) as ctx:
            self.ledger.begin_attempt(card(h="b" * 64, nonce="n2"), "live")
        self.assertEqual(ctx.exception.code, "draft_blocked")
        self.ledger.resolve_unknown("d1", "failed", None, "checked Meta: nothing published")
        self.assertIsNone(self.ledger.block_reason("d1"))
        self.assertIsNone(self.ledger.slot_owner("d1"))

    def test_concurrent_approvals_of_two_versions_one_wins(self):
        # Separate connections, as two racing processes/threads would have.
        barrier = threading.Barrier(8)
        wins, refusals = [], []

        def racer(i):
            ledger = Ledger(self.path)
            barrier.wait()
            try:
                wins.append(ledger.begin_attempt(card(h=f"{i:064x}", nonce=f"n{i}"), "live"))
            except LedgerRefusal as exc:
                refusals.append(exc.code)
            finally:
                ledger.close()

        threads = [threading.Thread(target=racer, args=(i,)) for i in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(wins), 1)
        self.assertEqual(refusals, ["slot_taken"] * 7)

    def test_card_is_one_use_and_bound_to_message(self):
        pkg = SimpleNamespace(draft_id="d1", content_hash="a" * 64, platform="instagram", fmt="feed_post",
                              source_commit="c" * 40)
        self.ledger.insert_card("h1", pkg, chat_id=5, ttl=60, publishable=True)
        self.assertFalse(self.ledger.consume_card("h1", 5, 77))  # pending: no message yet
        self.ledger.activate_card("h1", 77)
        self.assertFalse(self.ledger.consume_card("h1", 5, 78))  # other message
        self.assertFalse(self.ledger.consume_card("h1", 6, 77))  # other chat
        self.assertTrue(self.ledger.consume_card("h1", 5, 77))
        self.assertFalse(self.ledger.consume_card("h1", 5, 77))  # replay

    def test_expired_card_cannot_be_consumed(self):
        now = [1000.0]
        ledger = Ledger(self.path, clock=lambda: now[0])
        pkg = SimpleNamespace(draft_id="d1", content_hash="a" * 64, platform="instagram", fmt="feed_post",
                              source_commit="c" * 40)
        ledger.insert_card("h2", pkg, chat_id=5, ttl=60, publishable=True)
        ledger.activate_card("h2", 1)
        now[0] += 61
        self.assertFalse(ledger.consume_card("h2", 5, 1))

    def test_startup_recovery(self):
        a1 = self.ledger.begin_attempt(card(draft="d1"), "live")
        a2 = self.ledger.begin_attempt(card(draft="d2", nonce="n2"), "live")
        self.ledger.mark_publishing(a2)
        recovered = {a.attempt_id: a.state for a in self.ledger.recover_on_startup()}
        self.assertEqual(recovered, {a1: "failed", a2: "outcome_unknown"})
        self.assertIsNone(self.ledger.slot_owner("d1"))
        self.assertEqual(self.ledger.slot_owner("d2"), a2)
        self.assertEqual(self.ledger.block_reason("d2"), "interrupted_during_publish")

    def test_fail_closed_invalidates_cards_and_blocks_attempts(self):
        pkg = SimpleNamespace(draft_id="d1", content_hash="a" * 64, platform="instagram", fmt="feed_post",
                              source_commit="c" * 40)
        self.ledger.insert_card("h3", pkg, chat_id=5, ttl=60, publishable=True)
        self.ledger.activate_card("h3", 9)
        self.assertTrue(self.ledger.set_fail_closed("test"))
        self.assertFalse(self.ledger.set_fail_closed("again"))
        self.assertFalse(self.ledger.consume_card("h3", 5, 9))
        with self.assertRaises(LedgerRefusal):
            self.ledger.begin_attempt(card(), "live")


if __name__ == "__main__":
    unittest.main()
