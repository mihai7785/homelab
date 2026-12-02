"""Transactional SQLite ledger on the poster PVC.

The ledger is the deduplication fence. It is never created implicitly: a
missing, corrupt or foreign-schema file raises LedgerUnavailable and the
service stays fail-closed until an operator reconciles and initialises it.
"""
from __future__ import annotations

import sqlite3
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional

SCHEMA_VERSION = "2"  # 2: attempts.origin_ledger_id, cards.mode; a v1 file is refused (fail closed)
TERMINAL_STATES = ("published", "failed", "outcome_unknown", "dry_run")
SLOT_STATES = ("publishing", "published", "outcome_unknown")

_SCHEMA = """
CREATE TABLE ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE cards (
  nonce_sha256 TEXT PRIMARY KEY,
  draft_id TEXT NOT NULL, content_hash TEXT NOT NULL, platform TEXT NOT NULL, fmt TEXT NOT NULL,
  source_commit TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER,
  publishable INTEGER NOT NULL, mode TEXT NOT NULL, created_at REAL NOT NULL, deadline REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','active','used','invalidated')),
  closed_reason TEXT
);
CREATE INDEX cards_open ON cards(state, draft_id);
CREATE TABLE attempts (
  attempt_id TEXT PRIMARY KEY,
  draft_id TEXT NOT NULL, content_hash TEXT NOT NULL, platform TEXT NOT NULL, fmt TEXT NOT NULL,
  source_commit TEXT NOT NULL, mode TEXT NOT NULL, card_nonce_sha256 TEXT,
  state TEXT NOT NULL CHECK (state IN ('approval_received','publishing','published','failed','outcome_unknown','dry_run')),
  meta_id TEXT, container_id TEXT, permalink TEXT, error TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  result_written INTEGER NOT NULL DEFAULT 0, result_commit TEXT,
  reissue_allowed INTEGER NOT NULL DEFAULT 0, imported INTEGER NOT NULL DEFAULT 0,
  origin_ledger_id TEXT
);
CREATE UNIQUE INDEX attempts_one_live_per_version ON attempts(draft_id, content_hash, platform)
  WHERE state NOT IN ('failed','dry_run');
CREATE TABLE slots (
  draft_id TEXT PRIMARY KEY,
  attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
  content_hash TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('publishing','published','outcome_unknown'))
);
CREATE TABLE rejections (draft_id TEXT NOT NULL, content_hash TEXT NOT NULL, at REAL NOT NULL,
  PRIMARY KEY (draft_id, content_hash));
CREATE TABLE blocks (draft_id TEXT PRIMARY KEY, reason TEXT NOT NULL, at REAL NOT NULL);
CREATE TABLE r2_objects (
  object_key TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, sha256 TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('intent','uploaded','retained_ambiguous','delete_unverified','deleted')),
  reason TEXT, created_at REAL NOT NULL, updated_at REAL NOT NULL
);
CREATE TABLE notices (fingerprint TEXT PRIMARY KEY, at REAL NOT NULL);
"""
_REQUIRED_TABLES = {"ledger_meta", "cards", "attempts", "slots", "rejections", "blocks", "r2_objects", "notices"}


class LedgerUnavailable(Exception):
    pass


class LedgerRefusal(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Card:
    nonce_sha256: str
    draft_id: str
    content_hash: str
    platform: str
    fmt: str
    source_commit: str
    chat_id: int
    message_id: Optional[int]
    publishable: bool
    created_at: float
    deadline: float
    state: str
    mode: str = "dry-run"


@dataclass(frozen=True)
class Attempt:
    attempt_id: str
    draft_id: str
    content_hash: str
    platform: str
    fmt: str
    source_commit: str
    mode: str
    state: str
    meta_id: Optional[str]
    container_id: Optional[str]
    permalink: Optional[str]
    error: Optional[str]
    created_at: float
    updated_at: float
    result_written: bool
    result_commit: Optional[str]
    origin_ledger_id: Optional[str] = None  # set only for records imported from poster-results


class Ledger:
    def __init__(self, path: Path, clock=time.time):
        self.path = Path(path)
        self.clock = clock
        if not self.path.is_file():
            raise LedgerUnavailable("ledger_missing")
        try:
            self._conn = self._connect()
            row = self._conn.execute("PRAGMA integrity_check").fetchone()
            if not row or row[0] != "ok":
                raise LedgerUnavailable("ledger_corrupt")
            tables = {r[0] for r in self._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not _REQUIRED_TABLES <= tables:
                raise LedgerUnavailable("ledger_schema_incomplete")
            if self.get_meta("schema_version") != SCHEMA_VERSION or not self.get_meta("ledger_id"):
                raise LedgerUnavailable("ledger_schema_mismatch")
        except sqlite3.DatabaseError:
            raise LedgerUnavailable("ledger_corrupt") from None

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), isolation_level=None, timeout=15, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=FULL")
        return conn

    @classmethod
    def initialize(cls, path: Path, clock=time.time) -> "Ledger":
        """Explicit operator action only; refuses to overwrite anything."""
        path = Path(path)
        if path.exists():
            raise LedgerUnavailable("ledger_already_exists")
        path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(path), isolation_level=None)
        try:
            conn.execute("BEGIN")
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            for key, value in (("schema_version", SCHEMA_VERSION), ("ledger_id", uuid.uuid4().hex),
                               ("created_at", str(clock())), ("telegram_offset", "0")):
                conn.execute("INSERT INTO ledger_meta(key, value) VALUES (?, ?)", (key, value))
            conn.execute("COMMIT")
        finally:
            conn.close()
        return cls(path, clock)

    def close(self) -> None:
        self._conn.close()

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        else:
            self._conn.execute("COMMIT")

    # -- meta -----------------------------------------------------------
    def get_meta(self, key: str) -> Optional[str]:
        row = self._conn.execute("SELECT value FROM ledger_meta WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self.tx() as c:
            c.execute("INSERT INTO ledger_meta(key, value) VALUES (?, ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))

    @property
    def ledger_id(self) -> str:
        return self.get_meta("ledger_id")

    def fail_closed_reason(self) -> Optional[str]:
        return self.get_meta("fail_closed") or None

    def set_fail_closed(self, reason: str) -> bool:
        """Set the global fail-closed flag; returns True if it was newly set."""
        with self.tx() as c:
            row = c.execute("SELECT value FROM ledger_meta WHERE key='fail_closed'").fetchone()
            if row and row[0]:
                return False
            c.execute("INSERT INTO ledger_meta(key, value) VALUES ('fail_closed', ?) "
                      "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (reason,))
            c.execute("UPDATE cards SET state='invalidated', closed_reason='fail_closed' "
                      "WHERE state IN ('pending','active')")
            return True

    def clear_fail_closed(self) -> None:
        self.set_meta("fail_closed", "")

    # -- cards ----------------------------------------------------------
    def insert_card(self, nonce_sha256, pkg, chat_id: int, ttl: float, publishable: bool,
                    mode: str = "dry-run") -> None:
        now = self.clock()
        with self.tx() as c:
            c.execute("INSERT INTO cards(nonce_sha256, draft_id, content_hash, platform, fmt, source_commit, "
                      "chat_id, publishable, mode, created_at, deadline, state) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'pending')",
                      (nonce_sha256, pkg.draft_id, pkg.content_hash, pkg.platform, pkg.fmt, pkg.source_commit,
                       chat_id, int(publishable), mode, now, now + ttl))

    def activate_card(self, nonce_sha256: str, message_id: int) -> None:
        with self.tx() as c:
            cur = c.execute("UPDATE cards SET state='active', message_id=? WHERE nonce_sha256=? AND state='pending'",
                            (message_id, nonce_sha256))
            if cur.rowcount != 1:
                raise LedgerRefusal("card_not_pending")

    def get_card(self, nonce_sha256: str) -> Optional[Card]:
        row = self._conn.execute("SELECT * FROM cards WHERE nonce_sha256=?", (nonce_sha256,)).fetchone()
        return self._card(row) if row else None

    @staticmethod
    def _card(row) -> Card:
        return Card(row["nonce_sha256"], row["draft_id"], row["content_hash"], row["platform"], row["fmt"],
                    row["source_commit"], row["chat_id"], row["message_id"], bool(row["publishable"]),
                    row["created_at"], row["deadline"], row["state"], row["mode"])

    def open_cards(self) -> List[Card]:
        rows = self._conn.execute("SELECT * FROM cards WHERE state IN ('pending','active')").fetchall()
        return [self._card(r) for r in rows]

    def has_open_card(self, draft_id: str, content_hash: str, source_commit: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM cards WHERE draft_id=? AND content_hash=? AND source_commit=? "
            "AND state='active' AND deadline>?", (draft_id, content_hash, source_commit, self.clock())).fetchone()
        return row is not None

    def invalidate_card(self, nonce_sha256: str, reason: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE cards SET state='invalidated', closed_reason=? "
                      "WHERE nonce_sha256=? AND state IN ('pending','active')", (reason, nonce_sha256))

    def invalidate_open_cards(self, reason: str, draft_id: Optional[str] = None) -> List[Card]:
        with self.tx() as c:
            q = "SELECT * FROM cards WHERE state IN ('pending','active')"
            args: tuple = ()
            if draft_id is not None:
                q += " AND draft_id=?"
                args = (draft_id,)
            cards = [self._card(r) for r in c.execute(q, args).fetchall()]
            for card in cards:
                c.execute("UPDATE cards SET state='invalidated', closed_reason=? WHERE nonce_sha256=?",
                          (reason, card.nonce_sha256))
        return cards

    def expire_cards(self) -> List[Card]:
        with self.tx() as c:
            cards = [self._card(r) for r in c.execute(
                "SELECT * FROM cards WHERE state='active' AND deadline<=?", (self.clock(),)).fetchall()]
            for card in cards:
                c.execute("UPDATE cards SET state='invalidated', closed_reason='expired' WHERE nonce_sha256=?",
                          (card.nonce_sha256,))
        return cards

    def consume_card(self, nonce_sha256: str, chat_id: int, message_id: int) -> bool:
        """One-use, atomic: only an active, unexpired card on the same message."""
        with self.tx() as c:
            cur = c.execute(
                "UPDATE cards SET state='used', closed_reason='callback' WHERE nonce_sha256=? AND state='active' "
                "AND chat_id=? AND message_id=? AND deadline>?",
                (nonce_sha256, chat_id, message_id, self.clock()))
            return cur.rowcount == 1

    # -- versions, blocks -------------------------------------------------
    def record_rejection(self, draft_id: str, content_hash: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO rejections(draft_id, content_hash, at) VALUES (?,?,?)",
                      (draft_id, content_hash, self.clock()))

    def block_reason(self, draft_id: str) -> Optional[str]:
        row = self._conn.execute("SELECT reason FROM blocks WHERE draft_id=?", (draft_id,)).fetchone()
        return row[0] if row else None

    def block_draft(self, draft_id: str, reason: str) -> None:
        with self.tx() as c:
            c.execute("INSERT OR IGNORE INTO blocks(draft_id, reason, at) VALUES (?,?,?)",
                      (draft_id, reason, self.clock()))

    def card_eligibility(self, draft_id: str, content_hash: str, mode: str = "dry-run") -> Optional[str]:
        """Return why no card may be issued for this version, or None.

        A failed attempt blocks new cards (no automatic retry) unless it failed
        in a pre-Meta recheck (`recheck:*`, provably no Meta call) or an operator
        ran allow-reissue. A dry-run attempt only blocks cards in dry-run.
        """
        c = self._conn
        if self.block_reason(draft_id):
            return "draft_blocked"
        if c.execute("SELECT 1 FROM slots WHERE draft_id=?", (draft_id,)).fetchone():
            return "slot_taken"
        if c.execute("SELECT 1 FROM rejections WHERE draft_id=? AND content_hash=?",
                     (draft_id, content_hash)).fetchone():
            return "version_rejected"
        row = c.execute("SELECT state, mode, error, reissue_allowed FROM attempts WHERE draft_id=? AND content_hash=? "
                        "AND (state != 'dry_run' OR mode=?) ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (draft_id, content_hash, mode)).fetchone()
        if row is None or row["reissue_allowed"]:
            return None
        if row["state"] == "failed" and (row["error"] or "").startswith("recheck:"):
            return None
        return f"previous_attempt_{row['state']}"

    def allow_reissue(self, draft_id: str) -> int:
        with self.tx() as c:
            return c.execute("UPDATE attempts SET reissue_allowed=1 WHERE draft_id=? AND state IN ('failed','dry_run')",
                             (draft_id,)).rowcount

    # -- attempts and the per-draft slot -------------------------------------
    def begin_attempt(self, card: Card, mode: str) -> str:
        attempt_id = uuid.uuid4().hex
        now = self.clock()
        with self.tx() as c:
            if self.get_meta("fail_closed"):
                raise LedgerRefusal("fail_closed")
            if c.execute("SELECT 1 FROM blocks WHERE draft_id=?", (card.draft_id,)).fetchone():
                raise LedgerRefusal("draft_blocked")
            if c.execute("SELECT 1 FROM rejections WHERE draft_id=? AND content_hash=?",
                         (card.draft_id, card.content_hash)).fetchone():
                raise LedgerRefusal("version_rejected")
            if c.execute("SELECT 1 FROM slots WHERE draft_id=?", (card.draft_id,)).fetchone():
                raise LedgerRefusal("slot_taken")
            try:
                c.execute("INSERT INTO attempts(attempt_id, draft_id, content_hash, platform, fmt, source_commit, "
                          "mode, card_nonce_sha256, state, created_at, updated_at) "
                          "VALUES (?,?,?,?,?,?,?,?, 'approval_received', ?, ?)",
                          (attempt_id, card.draft_id, card.content_hash, card.platform, card.fmt,
                           card.source_commit, mode, card.nonce_sha256, now, now))
                c.execute("INSERT INTO slots(draft_id, attempt_id, content_hash, state) VALUES (?,?,?, 'publishing')",
                          (card.draft_id, attempt_id, card.content_hash))
            except sqlite3.IntegrityError:
                raise LedgerRefusal("slot_taken") from None
        return attempt_id

    def mark_publishing(self, attempt_id: str) -> None:
        with self.tx() as c:
            row = c.execute("SELECT state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None or row[0] not in ("approval_received", "publishing"):
                raise LedgerRefusal("attempt_not_active")
            slot = c.execute("SELECT attempt_id FROM slots WHERE attempt_id=?", (attempt_id,)).fetchone()
            if slot is None:
                raise LedgerRefusal("slot_lost")
            c.execute("UPDATE attempts SET state='publishing', updated_at=? WHERE attempt_id=?",
                      (self.clock(), attempt_id))

    def slot_owner(self, draft_id: str) -> Optional[str]:
        row = self._conn.execute("SELECT attempt_id FROM slots WHERE draft_id=?", (draft_id,)).fetchone()
        return row[0] if row else None

    def finish_attempt(self, attempt_id: str, state: str, *, meta_id=None, container_id=None,
                       permalink=None, error=None) -> None:
        if state not in TERMINAL_STATES:
            raise ValueError("not a terminal state")
        with self.tx() as c:
            row = c.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None or row["state"] not in ("approval_received", "publishing"):
                raise LedgerRefusal("attempt_not_active")
            c.execute("UPDATE attempts SET state=?, meta_id=?, container_id=?, permalink=?, error=?, updated_at=? "
                      "WHERE attempt_id=?", (state, meta_id, container_id, permalink, error, self.clock(), attempt_id))
            if state in ("published", "outcome_unknown"):
                c.execute("UPDATE slots SET state=? WHERE attempt_id=?", (state, attempt_id))
            else:
                c.execute("DELETE FROM slots WHERE attempt_id=?", (attempt_id,))
            if state == "outcome_unknown":
                c.execute("INSERT OR IGNORE INTO blocks(draft_id, reason, at) VALUES (?,?,?)",
                          (row["draft_id"], "outcome_unknown_requires_reconciliation", self.clock()))

    def resolve_unknown(self, draft_id: str, resolution: str, meta_id: Optional[str], note: str) -> str:
        """Operator reconciliation of an outcome_unknown attempt (after checking Meta)."""
        if resolution not in ("published", "failed"):
            raise ValueError("resolution must be published or failed")
        with self.tx() as c:
            row = c.execute("SELECT attempt_id FROM attempts WHERE draft_id=? AND state='outcome_unknown' "
                            "ORDER BY created_at DESC, rowid DESC LIMIT 1", (draft_id,)).fetchone()
            if row is None:
                raise LedgerRefusal("no_outcome_unknown_attempt")
            attempt_id = row[0]
            c.execute("UPDATE attempts SET state=?, meta_id=COALESCE(?, meta_id), error=?, updated_at=?, "
                      "result_written=0 WHERE attempt_id=?",
                      (resolution, meta_id, "reconciled: " + note[:120], self.clock(), attempt_id))
            if resolution == "published":
                c.execute("UPDATE slots SET state='published' WHERE attempt_id=?", (attempt_id,))
            else:
                c.execute("DELETE FROM slots WHERE attempt_id=?", (attempt_id,))
            c.execute("DELETE FROM blocks WHERE draft_id=?", (draft_id,))
        return attempt_id

    def attempt(self, attempt_id: str) -> Optional[Attempt]:
        row = self._conn.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
        return self._attempt(row) if row else None

    @staticmethod
    def _attempt(row) -> Attempt:
        return Attempt(row["attempt_id"], row["draft_id"], row["content_hash"], row["platform"], row["fmt"],
                       row["source_commit"], row["mode"], row["state"], row["meta_id"], row["container_id"],
                       row["permalink"], row["error"], row["created_at"], row["updated_at"],
                       bool(row["result_written"]), row["result_commit"], row["origin_ledger_id"])

    def attempts(self) -> List[Attempt]:
        return [self._attempt(r) for r in self._conn.execute("SELECT * FROM attempts ORDER BY created_at")]

    def pending_result_writes(self) -> List[Attempt]:
        rows = self._conn.execute("SELECT * FROM attempts WHERE result_written=0 AND mode='live' "
                                  "AND state IN ('published','failed','outcome_unknown') ORDER BY created_at")
        return [self._attempt(r) for r in rows]

    def mark_result_written(self, attempt_id: str, commit: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE attempts SET result_written=1, result_commit=? WHERE attempt_id=?", (commit, attempt_id))

    def recover_on_startup(self) -> List[Attempt]:
        """Interrupted attempts: before Meta -> failed; possibly at Meta -> outcome_unknown."""
        changed = []
        with self.tx() as c:
            for row in c.execute("SELECT * FROM attempts WHERE state IN ('approval_received','publishing')").fetchall():
                if row["state"] == "approval_received":
                    c.execute("UPDATE attempts SET state='failed', error='interrupted_before_meta', updated_at=? "
                              "WHERE attempt_id=?", (self.clock(), row["attempt_id"]))
                    c.execute("DELETE FROM slots WHERE attempt_id=?", (row["attempt_id"],))
                else:
                    c.execute("UPDATE attempts SET state='outcome_unknown', error='interrupted_during_publish', "
                              "updated_at=? WHERE attempt_id=?", (self.clock(), row["attempt_id"]))
                    c.execute("UPDATE slots SET state='outcome_unknown' WHERE attempt_id=?", (row["attempt_id"],))
                    c.execute("INSERT OR IGNORE INTO blocks(draft_id, reason, at) VALUES (?,?,?)",
                              (row["draft_id"], "interrupted_during_publish", self.clock()))
                changed.append(row["attempt_id"])
        return [self.attempt(a) for a in changed]

    def import_result(self, record: dict) -> bool:
        """Read-only reconciliation: adopt a poster-results record unknown to this ledger."""
        attempt_id = record["attempt_id"]
        if self.attempt(attempt_id) is not None:
            return False
        state = record["state"]
        if state not in ("published", "failed", "outcome_unknown"):
            raise LedgerRefusal("unsupported_result_state")
        if not isinstance(record.get("ledger_id"), str) or not record["ledger_id"]:
            raise LedgerRefusal("result_missing_ledger_id")
        now = self.clock()
        try:
            self._import(record, attempt_id, state, now)
        except sqlite3.IntegrityError:
            raise LedgerRefusal("import_conflict") from None
        return True

    def _import(self, record: dict, attempt_id: str, state: str, now: float) -> None:
        with self.tx() as c:
            if state != "failed" and c.execute("SELECT 1 FROM slots WHERE draft_id=?", (record["draft_id"],)).fetchone():
                raise LedgerRefusal("slot_taken")
            c.execute("INSERT INTO attempts(attempt_id, draft_id, content_hash, platform, fmt, source_commit, mode, "
                      "state, meta_id, container_id, permalink, error, created_at, updated_at, result_written, "
                      "imported, origin_ledger_id) VALUES (?,?,?,?,?,?, 'live', ?,?,?,?,?,?,?, 1, 1, ?)",
                      (attempt_id, record["draft_id"], record["content_sha256"], record["platform"],
                       record["format"], record["source_commit"], state, record.get("meta_id"),
                       record.get("container_id"), record.get("permalink"), "imported_from_poster_results",
                       now, now, record["ledger_id"]))
            if state != "failed":
                c.execute("INSERT INTO slots(draft_id, attempt_id, content_hash, state) VALUES (?,?,?,?)",
                          (record["draft_id"], attempt_id, record["content_sha256"], state))
            if state == "outcome_unknown":
                c.execute("INSERT OR IGNORE INTO blocks(draft_id, reason, at) VALUES (?,?,?)",
                          (record["draft_id"], "imported_outcome_unknown", now))

    # -- R2 temporary objects ----------------------------------------------
    def r2_record(self, key: str, attempt_id: str, sha256: str, state: str = "intent",
                  created_at: Optional[float] = None, reason: Optional[str] = None) -> None:
        now = self.clock()
        with self.tx() as c:
            c.execute("INSERT INTO r2_objects(object_key, attempt_id, sha256, state, reason, created_at, updated_at) "
                      "VALUES (?,?,?,?,?,?,?)",
                      (key, attempt_id, sha256, state, reason, now if created_at is None else created_at, now))

    def r2_set(self, key: str, state: str, reason: Optional[str] = None) -> None:
        with self.tx() as c:
            c.execute("UPDATE r2_objects SET state=?, reason=?, updated_at=? WHERE object_key=?",
                      (state, reason, self.clock(), key))

    def r2_objects(self, include_deleted: bool = False) -> List[sqlite3.Row]:
        q = "SELECT * FROM r2_objects" + ("" if include_deleted else " WHERE state != 'deleted'")
        return self._conn.execute(q).fetchall()

    def r2_known(self, key: str) -> bool:
        return self._conn.execute("SELECT 1 FROM r2_objects WHERE object_key=?", (key,)).fetchone() is not None

    # -- misc -------------------------------------------------------------
    def first_notice(self, fingerprint: str) -> bool:
        with self.tx() as c:
            return c.execute("INSERT OR IGNORE INTO notices(fingerprint, at) VALUES (?,?)",
                             (fingerprint, self.clock())).rowcount == 1

    def telegram_offset(self) -> int:
        return int(self.get_meta("telegram_offset") or "0")

    def set_telegram_offset(self, offset: int) -> None:
        self.set_meta("telegram_offset", str(offset))

    def summary(self) -> dict:
        c = self._conn
        return {
            "ledger_id": self.ledger_id,
            "fail_closed": self.fail_closed_reason(),
            "open_cards": c.execute("SELECT COUNT(*) FROM cards WHERE state IN ('pending','active')").fetchone()[0],
            "attempts": {r[0]: r[1] for r in c.execute("SELECT state, COUNT(*) FROM attempts GROUP BY state")},
            "slots": {r[0]: r[1] for r in c.execute("SELECT draft_id, state FROM slots")},
            "blocks": {r[0]: r[1] for r in c.execute("SELECT draft_id, reason FROM blocks")},
            "r2_pending": c.execute("SELECT COUNT(*) FROM r2_objects WHERE state != 'deleted'").fetchone()[0],
        }
