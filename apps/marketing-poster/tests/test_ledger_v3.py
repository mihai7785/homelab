"""Ledger schema v3: scheduled attempts, withdrawal, and the explicit v2 -> v3 migration."""
import hashlib
import shutil
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace

from marketing_poster.ledger import (SCHEMA_V2_DDL, Card, Ledger, LedgerRefusal, LedgerUnavailable,
                                     migrate_v2_to_v3)

NOW = 1_800_000_000.0
LEDGER_ID = "f" * 32


def pkg(draft="d1", h="a" * 64, scheduled_at=None, scheduled_utc=None, commit="c" * 40):
    return SimpleNamespace(draft_id=draft, content_hash=h, platform="instagram", fmt="feed_post",
                           source_commit=commit, scheduled_at=scheduled_at, scheduled_utc=scheduled_utc)


class V3Case(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-ledger3-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.now = [NOW]
        self.path = self.tmp / "ledger.sqlite3"
        self.ledger = Ledger.initialize(self.path, clock=lambda: self.now[0])

    def schedule_card(self, nonce="n1", draft="d1", h="a" * 64, due=NOW + 3600, message_id=10):
        self.ledger.insert_card(nonce, pkg(draft, h, "2027-01-15T12:00:00+02:00", due), chat_id=5, ttl=86400,
                                publishable=True, mode="dry-run", kind="schedule")
        self.ledger.activate_card(nonce, message_id)
        self.assertTrue(self.ledger.consume_card(nonce, 5, message_id))
        return self.ledger.get_card(nonce)

    def scheduled(self, **kw):
        card = self.schedule_card(**kw)
        attempt_id = self.ledger.schedule_attempt(card, "dry-run", "w-" + card.nonce_sha256, chat_id=5)
        self.ledger.activate_card("w-" + card.nonce_sha256, 99)
        return card, attempt_id


class ScheduledAttemptTest(V3Case):
    def test_new_ledger_is_schema_3(self):
        self.assertEqual(self.ledger.get_meta("schema_version"), "3")

    def test_schedule_reserves_slot_and_persists_binding(self):
        card, attempt_id = self.scheduled()
        a = self.ledger.attempt(attempt_id)
        self.assertEqual((a.state, a.kind, a.scheduled_at, a.scheduled_utc),
                         ("scheduled", "scheduled", "2027-01-15T12:00:00+02:00", NOW + 3600))
        self.assertEqual(self.ledger.slot_owner("d1"), attempt_id)
        self.assertEqual(self.ledger.card_eligibility("d1", "b" * 64), "slot_taken")
        w = self.ledger.get_card("w-n1")
        self.assertEqual((w.kind, w.attempt_id, w.state), ("withdraw", attempt_id, "active"))
        self.assertEqual([x.attempt_id for x in self.ledger.scheduled_attempts()], [attempt_id])
        with self.assertRaises(LedgerRefusal):
            self.ledger.begin_attempt(self.schedule_card(nonce="n2", h="b" * 64, message_id=11), "dry-run")

    def test_schedule_refused_when_time_passed_or_wrong_kind(self):
        card = self.schedule_card(due=NOW)
        with self.assertRaises(LedgerRefusal) as ctx:
            self.ledger.schedule_attempt(card, "dry-run", "w1", chat_id=5)
        self.assertEqual(ctx.exception.code, "slot_time_passed")
        self.ledger.insert_card("p1", pkg(), chat_id=5, ttl=60, publishable=True)
        with self.assertRaises(LedgerRefusal) as ctx:
            self.ledger.schedule_attempt(self.ledger.get_card("p1"), "dry-run", "w2", chat_id=5)
        self.assertEqual(ctx.exception.code, "card_kind_mismatch")

    def test_cancel_releases_slot_and_disables_withdraw(self):
        _, attempt_id = self.scheduled()
        changed, wcard = self.ledger.cancel_scheduled(attempt_id, "cancelled", "version_changed")
        self.assertTrue(changed)
        self.assertEqual(wcard.nonce_sha256, "w-n1")
        self.assertEqual(self.ledger.get_card("w-n1").state, "invalidated")
        self.assertIsNone(self.ledger.slot_owner("d1"))
        self.assertIsNone(self.ledger.card_eligibility("d1", "a" * 64))  # cancellation does not block
        self.assertEqual(self.ledger.cancel_scheduled(attempt_id, "cancelled", "again"), (False, None))

    def test_missed_does_not_block_a_new_explicit_card(self):
        _, attempt_id = self.scheduled()
        self.ledger.cancel_scheduled(attempt_id, "missed", "missed_while_down")
        self.assertEqual(self.ledger.attempt(attempt_id).state, "missed")
        self.assertIsNone(self.ledger.card_eligibility("d1", "a" * 64))

    def test_withdraw_is_terminal_one_use_and_bound(self):
        _, attempt_id = self.scheduled()
        self.assertEqual(self.ledger.withdraw_scheduled("w-n1", 5, 98)[0], "card_unusable")  # other message
        self.assertEqual(self.ledger.withdraw_scheduled("w-n1", 6, 99)[0], "card_unusable")  # other chat
        outcome, attempt = self.ledger.withdraw_scheduled("w-n1", 5, 99)
        self.assertEqual((outcome, attempt.state), ("withdrawn", "withdrawn"))
        self.assertIsNone(self.ledger.slot_owner("d1"))
        self.assertEqual(self.ledger.block_reason("d1"), "withdrawn_by_owner")
        self.assertEqual(self.ledger.card_eligibility("d1", "z" * 64), "draft_blocked")
        self.assertEqual(self.ledger.withdraw_scheduled("w-n1", 5, 99)[0], "card_unusable")  # replay

    def test_withdraw_refused_once_claimed(self):
        _, attempt_id = self.scheduled()
        wcard = self.ledger.claim_scheduled(attempt_id)
        self.assertEqual(wcard.nonce_sha256, "w-n1")
        self.assertEqual(self.ledger.attempt(attempt_id).state, "approval_received")
        outcome, _ = self.ledger.withdraw_scheduled("w-n1", 5, 99)
        self.assertEqual(outcome, "refused:approval_received")  # claim closed the control; reported, not obeyed
        self.assertIsNone(self.ledger.block_reason("d1"))
        self.assertEqual(self.ledger.withdraw_scheduled("w-n1", 5, 98)[0], "card_unusable")  # other message
        with self.assertRaises(LedgerRefusal):
            self.ledger.claim_scheduled(attempt_id)

    def test_withdraw_refused_for_publishing_states_even_with_live_card(self):
        _, attempt_id = self.scheduled()
        # Simulate a withdraw card left active while the attempt moved on.
        self.ledger._conn.execute("UPDATE attempts SET state='publishing' WHERE attempt_id=?", (attempt_id,))
        outcome, attempt = self.ledger.withdraw_scheduled("w-n1", 5, 99)
        self.assertEqual(outcome, "refused:publishing")
        self.assertIsNone(self.ledger.block_reason("d1"))

    def test_claim_and_withdraw_race_on_separate_connections(self):
        for i in range(10):
            draft = f"race{i}"
            card = self.schedule_card(nonce=f"rn{i}", draft=draft, message_id=100 + i)
            attempt_id = self.ledger.schedule_attempt(card, "dry-run", f"rw{i}", chat_id=5)
            self.ledger.activate_card(f"rw{i}", 200 + i)
            barrier = threading.Barrier(2)
            out = {}

            def claim():
                ledger = Ledger(self.path, clock=lambda: self.now[0])
                barrier.wait()
                try:
                    ledger.claim_scheduled(attempt_id)
                    out["claim"] = True
                except LedgerRefusal:
                    out["claim"] = False
                ledger.close()

            def withdraw():
                ledger = Ledger(self.path, clock=lambda: self.now[0])
                barrier.wait()
                out["withdraw"] = ledger.withdraw_scheduled(f"rw{i}", 5, 200 + i)[0] == "withdrawn"
                ledger.close()

            threads = [threading.Thread(target=claim), threading.Thread(target=withdraw)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(sorted(out.values()), [False, True], out)
            state = self.ledger.attempt(attempt_id).state
            self.assertEqual(state, "approval_received" if out["claim"] else "withdrawn")

    def test_rearm_only_lifts_owner_withdrawal(self):
        self.scheduled()
        self.ledger.withdraw_scheduled("w-n1", 5, 99)
        self.assertTrue(self.ledger.rearm_withdrawn("d1"))
        self.assertIsNone(self.ledger.block_reason("d1"))
        self.ledger.block_draft("d2", "outcome_unknown_requires_reconciliation")
        self.assertFalse(self.ledger.rearm_withdrawn("d2"))
        self.assertTrue(self.ledger.block_reason("d2"))

    def test_withdraw_from_past_card_blocks_draft(self):
        self.ledger.insert_card("pn", pkg(scheduled_at="2027-01-15T12:00:00+02:00", scheduled_utc=NOW - 1),
                                chat_id=5, ttl=60, publishable=True, kind="publish_now")
        self.ledger.activate_card("pn", 7)
        self.assertTrue(self.ledger.withdraw_draft("pn", 5, 7))
        self.assertFalse(self.ledger.withdraw_draft("pn", 5, 7))
        self.assertEqual(self.ledger.block_reason("d1"), "withdrawn_by_owner")

    def test_revision_and_fail_closed_do_not_drop_withdraw_controls(self):
        self.scheduled()
        self.ledger.invalidate_open_cards("new_revision")
        self.assertEqual(self.ledger.get_card("w-n1").state, "active")
        self.ledger.set_fail_closed("test")
        self.assertEqual(self.ledger.get_card("w-n1").state, "active")

    def test_legacy_v1_decisions_still_honoured(self):
        self.ledger.record_rejection("d1", "1" * 64)
        self.assertEqual(self.ledger.card_eligibility("d1", "2" * 64, legacy_hash="1" * 64), "version_rejected")
        self.assertIsNone(self.ledger.card_eligibility("d1", "2" * 64, legacy_hash="3" * 64))


def make_v2_ledger(path: Path) -> None:
    """A realistic schema-2 ledger, as the v1 service leaves it on the PVC."""
    conn = sqlite3.connect(str(path), isolation_level=None)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("BEGIN")
    for statement in SCHEMA_V2_DDL.split(";"):
        if statement.strip():
            conn.execute(statement)
    for k, v in (("schema_version", "2"), ("ledger_id", LEDGER_ID), ("created_at", "1"),
                 ("telegram_offset", "42"), ("last_main_commit", "m" * 40), ("last_mode", "live")):
        conn.execute("INSERT INTO ledger_meta VALUES (?,?)", (k, v))
    cards = [("open1", "d-open", "o" * 64, "active"), ("pend1", "d-open", "o" * 64, "pending"),
             ("used1", "d-pub", "p" * 64, "used")]
    for nonce, draft, h, state in cards:
        conn.execute("INSERT INTO cards VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (nonce, draft, h, "instagram", "feed_post", "c" * 40, 5, 9, 1, "live", 1.0, 9e18, state, None))
    attempts = [("a-pub", "d-pub", "p" * 64, "published", "1_2"), ("a-unk", "d-unk", "u" * 64, "outcome_unknown", None),
                ("a-fail", "d-fail", "f" * 64, "failed", None), ("a-dry", "d-dry", "y" * 64, "dry_run", None),
                ("a-busy", "d-busy", "b" * 64, "publishing", None)]
    for aid, draft, h, state, meta_id in attempts:
        conn.execute("INSERT INTO attempts(attempt_id, draft_id, content_hash, platform, fmt, source_commit, mode, "
                     "card_nonce_sha256, state, meta_id, created_at, updated_at, result_written, result_commit) "
                     "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                     (aid, draft, h, "instagram", "feed_post", "c" * 40, "live", "used1", state, meta_id, 1.0, 2.0,
                      1 if state == "published" else 0, "r" * 40 if state == "published" else None))
    for draft, aid, h, state in (("d-pub", "a-pub", "p" * 64, "published"),
                                 ("d-unk", "a-unk", "u" * 64, "outcome_unknown"),
                                 ("d-busy", "a-busy", "b" * 64, "publishing")):
        conn.execute("INSERT INTO slots VALUES (?,?,?,?)", (draft, aid, h, state))
    conn.execute("INSERT INTO rejections VALUES ('d-rej', ?, 1.0)", ("j" * 64,))
    conn.execute("INSERT INTO blocks VALUES ('d-unk', 'outcome_unknown_requires_reconciliation', 1.0)")
    conn.execute("INSERT INTO r2_objects VALUES ('poster-tmp/a-unk.jpg', 'a-unk', ?, 'retained_ambiguous', "
                 "'meta_ambiguous', 1.0, 2.0)", ("s" * 64,))
    conn.execute("INSERT INTO r2_objects VALUES ('poster-tmp/a-busy.jpg', 'a-busy', ?, 'uploaded', NULL, 1.0, 2.0)",
                 ("t" * 64,))
    conn.execute("INSERT INTO notices VALUES ('reject:x', 1.0)")
    conn.execute("COMMIT")
    conn.close()


def table_rows(path: Path, table: str, columns: str = "*"):
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    rows = conn.execute(f"SELECT {columns} FROM {table} ORDER BY 1").fetchall()
    conn.close()
    return rows


class MigrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-migrate-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.src = self.tmp / "copy-of-pvc" / "poster.sqlite3"
        self.src.parent.mkdir()
        make_v2_ledger(self.src)
        self.dst = self.tmp / "migrated" / "poster.sqlite3"

    def digest(self, path: Path) -> str:
        return hashlib.sha256(path.read_bytes()).hexdigest()

    def test_service_refuses_v2_ledger_without_touching_it(self):
        before = self.digest(self.src)
        with self.assertRaises(LedgerUnavailable) as ctx:
            Ledger(self.src)
        self.assertEqual(str(ctx.exception), "ledger_schema_v2_requires_migration")
        self.assertEqual(self.digest(self.src), before)

    def test_migration_preserves_identity_history_and_r2(self):
        before = self.digest(self.src)
        old_attempts = table_rows(self.src, "attempts")
        old_r2 = table_rows(self.src, "r2_objects")
        report = migrate_v2_to_v3(self.src, self.dst, clock=lambda: NOW, source_complete=True)
        self.assertEqual(self.digest(self.src), before)  # source copy never modified
        self.assertEqual(report["ledger_id"], LEDGER_ID)
        self.assertEqual(report["invalidated_cards"], 2)
        ledger = Ledger(self.dst, clock=lambda: NOW)
        self.assertEqual(ledger.ledger_id, LEDGER_ID)
        self.assertEqual(ledger.get_meta("schema_version"), "3")
        self.assertEqual(ledger.get_meta("migrated_from_schema"), "2")
        self.assertEqual(ledger.telegram_offset(), 42)
        self.assertEqual(ledger.get_meta("last_main_commit"), "m" * 40)
        # Every historical attempt survives column for column; new columns get v1 meaning.
        cols = ", ".join(("attempt_id", "draft_id", "content_hash", "platform", "fmt", "source_commit", "mode",
                          "card_nonce_sha256", "state", "meta_id", "container_id", "permalink", "error", "created_at",
                          "updated_at", "result_written", "result_commit", "reissue_allowed", "imported",
                          "origin_ledger_id"))
        self.assertEqual(table_rows(self.dst, "attempts", cols), old_attempts)
        self.assertEqual({a.kind for a in ledger.attempts()}, {"immediate"})
        self.assertEqual(table_rows(self.dst, "r2_objects"), old_r2)
        self.assertEqual(table_rows(self.dst, "slots"), table_rows(self.src, "slots"))
        self.assertEqual(table_rows(self.dst, "blocks"), table_rows(self.src, "blocks"))
        self.assertEqual(table_rows(self.dst, "rejections"), table_rows(self.src, "rejections"))
        self.assertEqual(table_rows(self.dst, "notices"), table_rows(self.src, "notices"))
        # Old open cards can no longer act; the used one keeps its history.
        states = {c: s for c, s in table_rows(self.dst, "cards", "nonce_sha256, state")}
        self.assertEqual(states, {"open1": "invalidated", "pend1": "invalidated", "used1": "used"})
        self.assertFalse(ledger.consume_card("open1", 5, 9))
        # Published slot retained: never re-scheduled or re-published.
        self.assertEqual(ledger.card_eligibility("d-pub", "n" * 64), "slot_taken")
        self.assertEqual(ledger.card_eligibility("d-unk", "n" * 64), "draft_blocked")
        # The interrupted publication is recovered by v3 exactly as v1 would.
        recovered = {a.attempt_id: a.state for a in ledger.recover_on_startup()}
        self.assertEqual(recovered, {"a-busy": "outcome_unknown"})

    def test_refuses_existing_output_and_wrong_sources(self):
        self.dst.parent.mkdir()
        self.dst.write_bytes(b"keep me")
        with self.assertRaises(LedgerUnavailable):
            migrate_v2_to_v3(self.src, self.dst, source_complete=True)
        self.assertEqual(self.dst.read_bytes(), b"keep me")
        v3 = self.tmp / "v3.sqlite3"
        Ledger.initialize(v3)
        with self.assertRaises(LedgerUnavailable):
            migrate_v2_to_v3(v3, self.tmp / "out1.sqlite3", source_complete=True)
        bad = self.tmp / "bad.sqlite3"
        bad.write_bytes(b"not sqlite" * 100)
        with self.assertRaises(LedgerUnavailable):
            migrate_v2_to_v3(bad, self.tmp / "out2.sqlite3", source_complete=True)
        with self.assertRaises(LedgerUnavailable):
            migrate_v2_to_v3(self.tmp / "absent.sqlite3", self.tmp / "out3.sqlite3", source_complete=True)
        for name in ("out1", "out2", "out3"):
            self.assertFalse((self.tmp / f"{name}.sqlite3").exists())

    def test_refuses_v2_with_missing_ledger_id_or_unknown_state(self):
        conn = sqlite3.connect(str(self.src))
        conn.execute("DELETE FROM ledger_meta WHERE key='ledger_id'")
        conn.commit()
        conn.close()
        with self.assertRaises(LedgerUnavailable):
            migrate_v2_to_v3(self.src, self.dst, source_complete=True)
        self.assertFalse(self.dst.exists())

    def test_failure_at_any_stage_leaves_no_output_and_source_intact(self):
        before = self.digest(self.src)
        for failing in ("after_copy", "before_verify", "before_rename"):
            def explode(stage, failing=failing):
                if stage == failing:
                    raise RuntimeError("disk full")
            with self.assertRaises(LedgerUnavailable, msg=failing):
                migrate_v2_to_v3(self.src, self.dst, _fault=explode, source_complete=True)
            self.assertFalse(self.dst.exists(), failing)
            leftovers = sorted(p.name for p in self.dst.parent.iterdir()) if self.dst.parent.exists() else []
            self.assertEqual(leftovers, [], failing)
            self.assertEqual(self.digest(self.src), before)
        migrate_v2_to_v3(self.src, self.dst, source_complete=True)  # a clean retry still works
        self.assertEqual(Ledger(self.dst).ledger_id, LEDGER_ID)

    def test_migrated_ledger_supports_scheduling(self):
        migrate_v2_to_v3(self.src, self.dst, clock=lambda: NOW, source_complete=True)
        ledger = Ledger(self.dst, clock=lambda: NOW)
        ledger.insert_card("s1", pkg("d-new", "q" * 64, "2027-01-15T12:00:00+02:00", NOW + 60), chat_id=5,
                           ttl=600, publishable=True, mode="live", kind="schedule")
        ledger.activate_card("s1", 3)
        self.assertTrue(ledger.consume_card("s1", 5, 3))
        aid = ledger.schedule_attempt(ledger.get_card("s1"), "live", "w1", chat_id=5)
        self.assertEqual(ledger.attempt(aid).state, "scheduled")


if __name__ == "__main__":
    unittest.main()


class MigrationWalTest(unittest.TestCase):
    """A WAL-mode source copied without its -wal sidecar would silently lose commits."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="poster-migrate-wal-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.live = self.tmp / "pvc" / "poster.sqlite3"
        self.live.parent.mkdir()
        make_v2_ledger(self.live)
        # A writer that has not checkpointed yet: the newest commit lives only in -wal.
        self.writer = sqlite3.connect(str(self.live), isolation_level=None)
        self.writer.execute("PRAGMA wal_autocheckpoint=0")
        self.writer.execute("INSERT INTO blocks VALUES ('d-late', 'outcome_unknown_requires_reconciliation', 3.0)")
        self.addCleanup(self.writer.close)

    def copy(self, with_wal: bool) -> Path:
        dst_dir = self.tmp / ("copy-wal" if with_wal else "copy-main")
        dst_dir.mkdir()
        shutil.copy2(self.live, dst_dir / "poster.sqlite3")
        if with_wal:
            shutil.copy2(str(self.live) + "-wal", dst_dir / "poster.sqlite3-wal")
        return dst_dir / "poster.sqlite3"

    def test_main_file_only_copy_is_refused_by_default(self):
        src = self.copy(with_wal=False)
        with self.assertRaises(LedgerUnavailable) as ctx:
            migrate_v2_to_v3(src, self.tmp / "out.sqlite3")
        self.assertEqual(str(ctx.exception), "migration_source_wal_mode_without_wal_file")
        self.assertFalse((self.tmp / "out.sqlite3").exists())

    def test_copy_with_wal_keeps_uncheckpointed_commits_and_source_untouched(self):
        src = self.copy(with_wal=True)
        before = sorted(p.name for p in src.parent.iterdir())
        digests = {p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.parent.iterdir()}
        migrate_v2_to_v3(src, self.tmp / "out.sqlite3")
        self.assertEqual(Ledger(self.tmp / "out.sqlite3").block_reason("d-late"),
                         "outcome_unknown_requires_reconciliation")
        self.assertEqual(sorted(p.name for p in src.parent.iterdir()), before)  # no -shm or other side files
        self.assertEqual({p.name: hashlib.sha256(p.read_bytes()).hexdigest() for p in src.parent.iterdir()},
                         digests)

    def test_operator_may_assert_a_complete_checkpointed_copy(self):
        self.writer.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        src = self.copy(with_wal=False)
        migrate_v2_to_v3(src, self.tmp / "out.sqlite3", source_complete=True)
        self.assertEqual(Ledger(self.tmp / "out.sqlite3").block_reason("d-late"),
                         "outcome_unknown_requires_reconciliation")


class MigrationEmptyWalTest(MigrationWalTest):
    def test_empty_wal_sidecar_counts_as_missing(self):
        dst_dir = self.tmp / "copy-empty-wal"
        dst_dir.mkdir()
        shutil.copy2(self.live, dst_dir / "poster.sqlite3")
        (dst_dir / "poster.sqlite3-wal").write_bytes(b"")
        with self.assertRaises(LedgerUnavailable) as ctx:
            migrate_v2_to_v3(dst_dir / "poster.sqlite3", self.tmp / "out.sqlite3")
        self.assertEqual(str(ctx.exception), "migration_source_wal_mode_without_wal_file")
