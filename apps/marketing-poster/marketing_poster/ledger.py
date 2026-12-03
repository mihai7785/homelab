"""Transactional SQLite ledger on the poster PVC.

The ledger is the deduplication fence. It is never created implicitly: a
missing, corrupt or foreign-schema file raises LedgerUnavailable and the
service stays fail-closed until an operator reconciles and initialises it.
"""
from __future__ import annotations

import os
import shutil
import sqlite3
import tempfile
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Iterator, List, Optional

SCHEMA_VERSION = "3"  # 3: scheduled approvals/withdrawal (v2 files need the explicit `migrate-ledger`)
TERMINAL_STATES = ("published", "failed", "outcome_unknown", "dry_run")
SLOT_STATES = ("scheduled", "publishing", "published", "outcome_unknown")
# Attempt states that never held a Meta call and never block a new version of the draft.
CLOSED_WITHOUT_META = ("cancelled", "withdrawn", "missed")
WITHDRAWN_BLOCK = "withdrawn_by_owner"
CARD_KINDS = ("publish", "schedule", "publish_now", "withdraw")
WITHDRAW_CARD_GRACE = 7 * 86400  # a withdraw control stays usable while its attempt is still `scheduled`

# Frozen copy of the schema-2 DDL written by the v1 service; only the migration and its tests use it.
SCHEMA_V2_DDL = """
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

_COMMON_TABLES = """
CREATE TABLE ledger_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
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
# New v3 columns are appended so a v2 row copies column for column.
_V2_CARD_COLUMNS = ("nonce_sha256, draft_id, content_hash, platform, fmt, source_commit, chat_id, message_id, "
                    "publishable, mode, created_at, deadline, state, closed_reason")
_V2_ATTEMPT_COLUMNS = ("attempt_id, draft_id, content_hash, platform, fmt, source_commit, mode, card_nonce_sha256, "
                       "state, meta_id, container_id, permalink, error, created_at, updated_at, result_written, "
                       "result_commit, reissue_allowed, imported, origin_ledger_id")
_V2_SLOT_COLUMNS = "draft_id, attempt_id, content_hash, state"
_CARDS_V3 = """
CREATE TABLE {name} (
  nonce_sha256 TEXT PRIMARY KEY,
  draft_id TEXT NOT NULL, content_hash TEXT NOT NULL, platform TEXT NOT NULL, fmt TEXT NOT NULL,
  source_commit TEXT NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER,
  publishable INTEGER NOT NULL, mode TEXT NOT NULL, created_at REAL NOT NULL, deadline REAL NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('pending','active','used','invalidated')),
  closed_reason TEXT,
  kind TEXT NOT NULL DEFAULT 'publish' CHECK (kind IN ('publish','schedule','publish_now','withdraw')),
  scheduled_at TEXT, scheduled_utc REAL, attempt_id TEXT
)"""
_ATTEMPTS_V3 = """
CREATE TABLE {name} (
  attempt_id TEXT PRIMARY KEY,
  draft_id TEXT NOT NULL, content_hash TEXT NOT NULL, platform TEXT NOT NULL, fmt TEXT NOT NULL,
  source_commit TEXT NOT NULL, mode TEXT NOT NULL, card_nonce_sha256 TEXT,
  state TEXT NOT NULL CHECK (state IN ('scheduled','approval_received','publishing','published','failed',
    'outcome_unknown','dry_run','cancelled','withdrawn','missed')),
  meta_id TEXT, container_id TEXT, permalink TEXT, error TEXT,
  created_at REAL NOT NULL, updated_at REAL NOT NULL,
  result_written INTEGER NOT NULL DEFAULT 0, result_commit TEXT,
  reissue_allowed INTEGER NOT NULL DEFAULT 0, imported INTEGER NOT NULL DEFAULT 0,
  origin_ledger_id TEXT,
  kind TEXT NOT NULL DEFAULT 'immediate' CHECK (kind IN ('immediate','scheduled','publish_now')),
  scheduled_at TEXT, scheduled_utc REAL
)"""
_SLOTS_V3 = """
CREATE TABLE {name} (
  draft_id TEXT PRIMARY KEY,
  attempt_id TEXT NOT NULL UNIQUE REFERENCES attempts(attempt_id),
  content_hash TEXT NOT NULL,
  state TEXT NOT NULL CHECK (state IN ('scheduled','publishing','published','outcome_unknown'))
)"""
_INDEXES_V3 = """
CREATE INDEX cards_open ON cards(state, draft_id);
CREATE UNIQUE INDEX attempts_one_live_per_version ON attempts(draft_id, content_hash, platform)
  WHERE state NOT IN ('failed','dry_run','cancelled','withdrawn','missed');
"""
_SCHEMA = (_COMMON_TABLES + _CARDS_V3.format(name="cards") + ";" + _ATTEMPTS_V3.format(name="attempts") + ";"
           + _SLOTS_V3.format(name="slots") + ";" + _INDEXES_V3)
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
    kind: str = "publish"                  # publish | schedule | publish_now | withdraw
    scheduled_at: Optional[str] = None
    scheduled_utc: Optional[float] = None
    attempt_id: Optional[str] = None       # withdraw controls only: the bound scheduled attempt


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
    kind: str = "immediate"                 # immediate | scheduled | publish_now
    scheduled_at: Optional[str] = None
    scheduled_utc: Optional[float] = None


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
            version = self.get_meta("schema_version")
            if version == "2":
                # Never migrated implicitly: an operator runs `migrate-ledger` on a verified offline copy.
                raise LedgerUnavailable("ledger_schema_v2_requires_migration")
            if version != SCHEMA_VERSION or not self.get_meta("ledger_id"):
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
            # Withdraw controls stay usable: withdrawing only ever prevents a publication.
            c.execute("UPDATE cards SET state='invalidated', closed_reason='fail_closed' "
                      "WHERE state IN ('pending','active') AND kind != 'withdraw'")
            return True

    def clear_fail_closed(self) -> None:
        self.set_meta("fail_closed", "")

    # -- cards ----------------------------------------------------------
    def insert_card(self, nonce_sha256, pkg, chat_id: int, ttl: float, publishable: bool,
                    mode: str = "dry-run", kind: str = "publish") -> None:
        if kind not in ("publish", "schedule", "publish_now"):
            raise ValueError("decision card kind")
        scheduled_at, scheduled_utc = getattr(pkg, "scheduled_at", None), getattr(pkg, "scheduled_utc", None)
        if (kind == "publish") != (scheduled_at is None):
            raise ValueError("card kind does not match scheduled_at")
        now = self.clock()
        with self.tx() as c:
            c.execute("INSERT INTO cards(nonce_sha256, draft_id, content_hash, platform, fmt, source_commit, "
                      "chat_id, publishable, mode, created_at, deadline, state, kind, scheduled_at, scheduled_utc) "
                      "VALUES (?,?,?,?,?,?,?,?,?,?,?, 'pending', ?,?,?)",
                      (nonce_sha256, pkg.draft_id, pkg.content_hash, pkg.platform, pkg.fmt, pkg.source_commit,
                       chat_id, int(publishable), mode, now, now + ttl, kind, scheduled_at, scheduled_utc))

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
                    row["created_at"], row["deadline"], row["state"], row["mode"], row["kind"],
                    row["scheduled_at"], row["scheduled_utc"], row["attempt_id"])

    def open_cards(self) -> List[Card]:
        rows = self._conn.execute("SELECT * FROM cards WHERE state IN ('pending','active')").fetchall()
        return [self._card(r) for r in rows]

    def has_open_card(self, draft_id: str, content_hash: str, source_commit: str) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM cards WHERE draft_id=? AND content_hash=? AND source_commit=? "
            "AND state='active' AND deadline>? AND kind != 'withdraw'", (draft_id, content_hash, source_commit, self.clock())).fetchone()
        return row is not None

    def invalidate_card(self, nonce_sha256: str, reason: str) -> None:
        with self.tx() as c:
            c.execute("UPDATE cards SET state='invalidated', closed_reason=? "
                      "WHERE nonce_sha256=? AND state IN ('pending','active')", (reason, nonce_sha256))

    def invalidate_card_if_active(self, nonce_sha256: str, reason: str) -> bool:
        with self.tx() as c:
            return c.execute("UPDATE cards SET state='invalidated', closed_reason=? "
                             "WHERE nonce_sha256=? AND state='active'", (reason, nonce_sha256)).rowcount == 1

    def invalidate_open_cards(self, reason: str, draft_id: Optional[str] = None,
                              include_withdraw: bool = False) -> List[Card]:
        """Decision cards only by default: a withdraw control is bound to its attempt,
        not to a revision, and is closed when that attempt leaves `scheduled`."""
        with self.tx() as c:
            q = "SELECT * FROM cards WHERE state IN ('pending','active')"
            if not include_withdraw:
                q += " AND kind != 'withdraw'"
            args: tuple = ()
            if draft_id is not None:
                q += " AND draft_id=?"
                args = (draft_id,)
            cards = [self._card(r) for r in c.execute(q, args).fetchall()]
            for card in cards:
                c.execute("UPDATE cards SET state='invalidated', closed_reason=? WHERE nonce_sha256=?",
                          (reason, card.nonce_sha256))
        return cards

    def crossed_schedule_cards(self) -> List[Card]:
        """Close open future-slot cards whose time has come: they must be reissued in past form."""
        with self.tx() as c:
            cards = [self._card(r) for r in c.execute(
                "SELECT * FROM cards WHERE state IN ('pending','active') AND kind='schedule' AND scheduled_utc<=?",
                (self.clock(),)).fetchall()]
            for card in cards:
                c.execute("UPDATE cards SET state='invalidated', closed_reason='slot_time_passed' "
                          "WHERE nonce_sha256=?", (card.nonce_sha256,))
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

    def card_eligibility(self, draft_id: str, content_hash: str, mode: str = "dry-run",
                         legacy_hash: Optional[str] = None) -> Optional[str]:
        """Return why no card may be issued for this version, or None.

        A failed attempt blocks new cards (no automatic retry) unless it failed
        in a pre-Meta recheck (`recheck:*`, provably no Meta call) or an operator
        ran allow-reissue. A dry-run attempt only blocks cards in dry-run.
        Cancelled/missed scheduled attempts never called Meta and do not block;
        an owner withdrawal blocks the whole draft (see `blocks`).
        `legacy_hash` is the v1 hash of the same bytes: v1 rejections/attempts still count.
        """
        c = self._conn
        hashes = (content_hash, legacy_hash or content_hash)
        if self.block_reason(draft_id):
            return "draft_blocked"
        if c.execute("SELECT 1 FROM slots WHERE draft_id=?", (draft_id,)).fetchone():
            return "slot_taken"
        if c.execute("SELECT 1 FROM rejections WHERE draft_id=? AND content_hash IN (?,?)",
                     (draft_id, *hashes)).fetchone():
            return "version_rejected"
        row = c.execute("SELECT state, mode, error, reissue_allowed FROM attempts WHERE draft_id=? "
                        "AND content_hash IN (?,?) AND state NOT IN ('cancelled','withdrawn','missed') "
                        "AND (state != 'dry_run' OR mode=?) ORDER BY created_at DESC, rowid DESC LIMIT 1",
                        (draft_id, *hashes, mode)).fetchone()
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
        """Immediate publication (v1 card or explicit „Publică acum”): reserve the slot now."""
        kinds = {"publish": "immediate", "publish_now": "publish_now"}
        if card.kind not in kinds:
            raise LedgerRefusal("card_kind_mismatch")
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
                          "mode, card_nonce_sha256, state, created_at, updated_at, kind, scheduled_at, scheduled_utc) "
                          "VALUES (?,?,?,?,?,?,?,?, 'approval_received', ?,?,?,?,?)",
                          (attempt_id, card.draft_id, card.content_hash, card.platform, card.fmt,
                           card.source_commit, mode, card.nonce_sha256, now, now, kinds[card.kind],
                           card.scheduled_at, card.scheduled_utc))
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

    def record_progress(self, attempt_id: str, container_id: str, phase: str) -> None:
        """Durably note a provider object ID and the phase reached by a `publishing`
        attempt before the next external mutation (existing columns, no schema change).
        The ID can be set once and never replaced; the phase lives in `error` with a
        `progress:` prefix until the attempt finishes."""
        with self.tx() as c:
            row = c.execute("SELECT state, container_id FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None or row[0] != "publishing":
                raise LedgerRefusal("attempt_not_publishing")
            if row[1] is not None and row[1] != container_id:
                raise LedgerRefusal("container_id_conflict")
            if c.execute("SELECT 1 FROM slots WHERE attempt_id=?", (attempt_id,)).fetchone() is None:
                raise LedgerRefusal("slot_lost")
            c.execute("UPDATE attempts SET container_id=?, error=?, updated_at=? WHERE attempt_id=?",
                      (container_id, "progress:" + phase, self.clock(), attempt_id))

    # -- scheduled approvals (v2) -------------------------------------------
    def schedule_attempt(self, card: Card, mode: str, withdraw_nonce_sha256: str, chat_id: int) -> str:
        """One transaction: the approved future slot, its per-draft reservation and
        a pending withdraw control bound to this attempt. No external call."""
        if card.kind != "schedule" or card.scheduled_at is None or card.scheduled_utc is None:
            raise LedgerRefusal("card_kind_mismatch")
        attempt_id = uuid.uuid4().hex
        now = self.clock()
        with self.tx() as c:
            if card.scheduled_utc <= now:
                raise LedgerRefusal("slot_time_passed")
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
                          "mode, card_nonce_sha256, state, created_at, updated_at, kind, scheduled_at, scheduled_utc) "
                          "VALUES (?,?,?,?,?,?,?,?, 'scheduled', ?,?, 'scheduled', ?,?)",
                          (attempt_id, card.draft_id, card.content_hash, card.platform, card.fmt,
                           card.source_commit, mode, card.nonce_sha256, now, now, card.scheduled_at,
                           card.scheduled_utc))
                c.execute("INSERT INTO slots(draft_id, attempt_id, content_hash, state) VALUES (?,?,?, 'scheduled')",
                          (card.draft_id, attempt_id, card.content_hash))
                c.execute("INSERT INTO cards(nonce_sha256, draft_id, content_hash, platform, fmt, source_commit, "
                          "chat_id, publishable, mode, created_at, deadline, state, kind, scheduled_at, "
                          "scheduled_utc, attempt_id) VALUES (?,?,?,?,?,?,?, 0, ?,?,?, 'pending', 'withdraw', ?,?,?)",
                          (withdraw_nonce_sha256, card.draft_id, card.content_hash, card.platform, card.fmt,
                           card.source_commit, chat_id, mode, now, card.scheduled_utc + WITHDRAW_CARD_GRACE,
                           card.scheduled_at, card.scheduled_utc, attempt_id))
            except sqlite3.IntegrityError:
                raise LedgerRefusal("slot_taken") from None
        return attempt_id

    def scheduled_attempts(self) -> List[Attempt]:
        rows = self._conn.execute("SELECT * FROM attempts WHERE state='scheduled' ORDER BY scheduled_utc, rowid")
        return [self._attempt(r) for r in rows]

    def next_scheduled_utc(self) -> Optional[float]:
        row = self._conn.execute("SELECT MIN(scheduled_utc) FROM attempts WHERE state='scheduled'").fetchone()
        return row[0] if row else None

    def withdraw_card_for(self, attempt_id: str) -> Optional[Card]:
        row = self._conn.execute("SELECT * FROM cards WHERE kind='withdraw' AND attempt_id=?", (attempt_id,)).fetchone()
        return self._card(row) if row else None

    def _close_withdraw_card(self, c, attempt_id: str, reason: str) -> Optional[Card]:
        row = c.execute("SELECT * FROM cards WHERE kind='withdraw' AND attempt_id=? AND state IN ('pending','active')",
                        (attempt_id,)).fetchone()
        if row is None:
            return None
        c.execute("UPDATE cards SET state='invalidated', closed_reason=? WHERE nonce_sha256=?",
                  (reason, row["nonce_sha256"]))
        return self._card(row)

    def claim_scheduled(self, attempt_id: str) -> Optional[Card]:
        """At the slot: `scheduled -> approval_received` atomically, the slot becomes
        `publishing` and the withdraw control closes. Exactly one of claim/withdraw/cancel wins."""
        with self.tx() as c:
            if self.get_meta("fail_closed"):
                raise LedgerRefusal("fail_closed")
            cur = c.execute("UPDATE attempts SET state='approval_received', updated_at=? "
                            "WHERE attempt_id=? AND state='scheduled'", (self.clock(), attempt_id))
            if cur.rowcount != 1:
                raise LedgerRefusal("not_scheduled")
            if c.execute("UPDATE slots SET state='publishing' WHERE attempt_id=? AND state='scheduled'",
                         (attempt_id,)).rowcount != 1:
                raise LedgerRefusal("slot_lost")
            return self._close_withdraw_card(c, attempt_id, "slot_due")

    def cancel_scheduled(self, attempt_id: str, state: str, reason: str):
        """`scheduled -> cancelled|missed`, slot released, withdraw control closed.
        Returns (changed, withdraw card to disable). No effect once claimed."""
        if state not in ("cancelled", "missed"):
            raise ValueError("cancel state")
        with self.tx() as c:
            cur = c.execute("UPDATE attempts SET state=?, error=?, updated_at=? WHERE attempt_id=? AND state='scheduled'",
                            (state, reason[:200], self.clock(), attempt_id))
            if cur.rowcount != 1:
                return False, None
            c.execute("DELETE FROM slots WHERE attempt_id=?", (attempt_id,))
            return True, self._close_withdraw_card(c, attempt_id, state)

    def withdraw_scheduled(self, nonce_sha256: str, chat_id: int, message_id: int):
        """Owner „Retrage”: consume the one-use control and, only if the attempt is
        still `scheduled`, mark it withdrawn, release the slot and block the draft
        (terminal until an explicit `rearm-draft`). Returns (outcome, attempt)."""
        with self.tx() as c:
            row = c.execute("SELECT * FROM cards WHERE nonce_sha256=? AND kind='withdraw'", (nonce_sha256,)).fetchone()
            if row is None:
                return "card_unusable", None
            cur = c.execute("UPDATE cards SET state='used', closed_reason='withdraw' WHERE nonce_sha256=? "
                            "AND state='active' AND chat_id=? AND message_id=? AND deadline>?",
                            (nonce_sha256, chat_id, message_id, self.clock()))
            attempt_id = row["attempt_id"]
            if cur.rowcount != 1:
                # Closed because the slot was claimed: tell the owner it can no longer be stopped.
                if row["chat_id"] == chat_id and row["message_id"] == message_id and row["closed_reason"] == "slot_due":
                    state = c.execute("SELECT state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
                    if state and state[0] in CLOSED_WITHOUT_META:
                        # Claimed, then aborted before any Meta call: honour the owner's terminal withdrawal.
                        c.execute("UPDATE cards SET state='used', closed_reason='withdraw' WHERE nonce_sha256=?",
                                  (nonce_sha256,))
                        self._block_withdrawn(c, row["draft_id"], self.clock())
                        return "withdrawn_after_close", self._attempt(c.execute(
                            "SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone())
                    return f"refused:{state[0] if state else 'missing'}", None
                return "card_unusable", None
            state = c.execute("SELECT state FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if state is None or state[0] != "scheduled":
                return f"refused:{state[0] if state else 'missing'}", None
            now = self.clock()
            c.execute("UPDATE attempts SET state='withdrawn', error='withdrawn_by_owner', updated_at=? "
                      "WHERE attempt_id=? AND state='scheduled'", (now, attempt_id))
            c.execute("DELETE FROM slots WHERE attempt_id=?", (attempt_id,))
            self._block_withdrawn(c, row["draft_id"], now)
        return "withdrawn", self.attempt(attempt_id)

    def withdraw_draft(self, nonce_sha256: str, chat_id: int, message_id: int) -> bool:
        """„Retrage” on a past-slot card (no attempt yet): consume and block the draft."""
        with self.tx() as c:
            row = c.execute("SELECT draft_id FROM cards WHERE nonce_sha256=? AND kind='publish_now'",
                            (nonce_sha256,)).fetchone()
            if row is None:
                return False
            cur = c.execute("UPDATE cards SET state='used', closed_reason='withdraw' WHERE nonce_sha256=? "
                            "AND state='active' AND chat_id=? AND message_id=? AND deadline>?",
                            (nonce_sha256, chat_id, message_id, self.clock()))
            if cur.rowcount != 1:
                return False
            self._block_withdrawn(c, row["draft_id"], self.clock())
        return True

    @staticmethod
    def _block_withdrawn(c, draft_id: str, now: float) -> None:
        c.execute("INSERT OR IGNORE INTO blocks(draft_id, reason, at) VALUES (?,?,?)", (draft_id, WITHDRAWN_BLOCK, now))
        c.execute("UPDATE cards SET state='invalidated', closed_reason='withdrawn' "
                  "WHERE draft_id=? AND state IN ('pending','active')", (draft_id,))

    def rearm_withdrawn(self, draft_id: str) -> bool:
        """Explicit owner/operator decision: lift only an owner withdrawal block."""
        with self.tx() as c:
            return c.execute("DELETE FROM blocks WHERE draft_id=? AND reason=?",
                             (draft_id, WITHDRAWN_BLOCK)).rowcount == 1

    def slot_owner(self, draft_id: str) -> Optional[str]:
        row = self._conn.execute("SELECT attempt_id FROM slots WHERE draft_id=?", (draft_id,)).fetchone()
        return row[0] if row else None

    def finish_attempt(self, attempt_id: str, state: str, *, meta_id=None, container_id=None,
                       permalink=None, error=None) -> None:
        if state not in TERMINAL_STATES and state != "cancelled":
            raise ValueError("not a terminal state")
        with self.tx() as c:
            row = c.execute("SELECT * FROM attempts WHERE attempt_id=?", (attempt_id,)).fetchone()
            if row is None or row["state"] not in ("approval_received", "publishing"):
                raise LedgerRefusal("attempt_not_active")
            if state == "cancelled" and row["state"] != "approval_received":
                # Once `publishing`, a Meta call may have happened: never claim a cancellation.
                raise LedgerRefusal("cancel_after_publishing")
            # A container/video ID persisted by record_progress is never dropped by the final write.
            c.execute("UPDATE attempts SET state=?, meta_id=?, container_id=COALESCE(?, container_id), permalink=?, "
                      "error=?, updated_at=? WHERE attempt_id=?",
                      (state, meta_id, container_id, permalink, error, self.clock(), attempt_id))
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
                       bool(row["result_written"]), row["result_commit"], row["origin_ledger_id"], row["kind"],
                       row["scheduled_at"], row["scheduled_utc"])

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
                if row["state"] == "approval_received" and row["kind"] == "scheduled":
                    # Claimed slot, provably before any Meta call: not a publish outcome (no result
                    # record); the owner gets an explicit Publică acum/Retrage card, never a retry.
                    c.execute("UPDATE attempts SET state='missed', error='interrupted_before_meta', updated_at=? "
                              "WHERE attempt_id=?", (self.clock(), row["attempt_id"]))
                    c.execute("DELETE FROM slots WHERE attempt_id=?", (row["attempt_id"],))
                elif row["state"] == "approval_received":
                    c.execute("UPDATE attempts SET state='failed', error='interrupted_before_meta', updated_at=? "
                              "WHERE attempt_id=?", (self.clock(), row["attempt_id"]))
                    c.execute("DELETE FROM slots WHERE attempt_id=?", (row["attempt_id"],))
                else:
                    # Keep the last persisted phase (record_progress) next to the reason.
                    error = "interrupted_during_publish"
                    if (row["error"] or "").startswith("progress:"):
                        error += ":" + row["error"][len("progress:"):]
                    c.execute("UPDATE attempts SET state='outcome_unknown', error=?, updated_at=? WHERE attempt_id=?",
                              (error, self.clock(), row["attempt_id"]))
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
    def cards_closed_for(self, reason: str) -> List[Card]:
        rows = self._conn.execute("SELECT * FROM cards WHERE state='invalidated' AND closed_reason=? "
                                  "AND message_id IS NOT NULL", (reason,)).fetchall()
        return [self._card(r) for r in rows]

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
            "scheduled": {r[0]: r[1] for r in c.execute(
                "SELECT draft_id, scheduled_at FROM attempts WHERE state='scheduled'")},
            "blocks": {r[0]: r[1] for r in c.execute("SELECT draft_id, reason FROM blocks")},
            "r2_pending": c.execute("SELECT COUNT(*) FROM r2_objects WHERE state != 'deleted'").fetchone()[0],
        }


# -- explicit, offline schema 2 -> 3 migration ----------------------------------
def _table_columns(conn: sqlite3.Connection, table: str) -> str:
    return ", ".join(r[1] for r in conn.execute(f"PRAGMA table_info({table})"))


def _counts(conn: sqlite3.Connection) -> dict:
    return {t: conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in sorted(_REQUIRED_TABLES)}


def _private_source_copy(source: Path, source_complete: bool) -> Path:
    """Copy the source (and its -wal, if any) into a private directory, so that
    reading it never creates or changes files next to the source and committed
    transactions still in the WAL are included."""
    with open(source, "rb") as fh:
        header = fh.read(100)
    wal = Path(str(source) + "-wal")
    wal_present = wal.exists() and wal.stat().st_size >= 32  # shorter than a WAL header = no WAL content
    if header[18:20] == b"\x02\x02" and not wal_present and not source_complete:
        # WAL mode: a copy of the main file alone may miss committed transactions.
        raise LedgerUnavailable("migration_source_wal_mode_without_wal_file")
    private = Path(tempfile.mkdtemp(prefix="poster-migrate-src-"))
    try:
        shutil.copyfile(source, private / "source.sqlite3")
        if wal_present:
            shutil.copyfile(wal, private / "source.sqlite3-wal")
    except BaseException:
        shutil.rmtree(private, ignore_errors=True)
        raise
    return private / "source.sqlite3"


def migrate_v2_to_v3(source: Path, output: Path, clock=time.time, _fault=None, source_complete: bool = False) -> dict:
    """Copy a schema-2 ledger to a NEW file and migrate the copy to schema 3.

    The source is never opened in place: it is copied (with its -wal) to a
    private directory first. A WAL-mode file without -wal is refused unless the
    operator asserts `source_complete` (clean shutdown or `sqlite3 .backup`).
    `output` must not exist.
    ledger_id, attempts, slots (published/outcome_unknown included), blocks,
    rejections, R2 objects and notices are kept row for row; open v1 cards are
    invalidated. Everything happens in one transaction on a temporary file that
    is renamed into place only after verification. Any doubt raises
    LedgerUnavailable and leaves no output.
    """
    source, output = Path(source), Path(output)
    fault = _fault or (lambda stage: None)
    if not source.is_file():
        raise LedgerUnavailable("migration_source_missing")
    if output.exists():
        raise LedgerUnavailable("migration_output_exists")
    tmp = output.with_name(output.name + ".migrating")
    renamed = False
    for leftover in (tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm"), Path(str(tmp) + "-journal")):
        if leftover.exists():
            raise LedgerUnavailable("migration_leftover_exists")
    try:
        private = _private_source_copy(source, source_complete)
    except OSError:
        raise LedgerUnavailable("migration_source_unreadable") from None
    try:
        src = sqlite3.connect(str(private), isolation_level=None)
    except sqlite3.DatabaseError:
        shutil.rmtree(private.parent, ignore_errors=True)
        raise LedgerUnavailable("migration_source_unreadable") from None
    try:
        try:
            if (src.execute("PRAGMA integrity_check").fetchone() or [None])[0] != "ok":
                raise LedgerUnavailable("migration_source_corrupt")
            tables = {r[0] for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if not _REQUIRED_TABLES <= tables:
                raise LedgerUnavailable("migration_source_schema_incomplete")
            meta = dict(src.execute("SELECT key, value FROM ledger_meta").fetchall())
            if meta.get("schema_version") != "2":
                raise LedgerUnavailable("migration_source_not_schema_2")
            if not meta.get("ledger_id"):
                raise LedgerUnavailable("migration_source_missing_ledger_id")
            for table, cols in (("cards", _V2_CARD_COLUMNS), ("attempts", _V2_ATTEMPT_COLUMNS),
                                ("slots", _V2_SLOT_COLUMNS)):
                if _table_columns(src, table) != cols:
                    raise LedgerUnavailable("migration_source_unexpected_columns:" + table)
            before = _counts(src)
            snapshot = {t: src.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall()
                        for t in ("attempts", "slots", "blocks", "rejections", "r2_objects", "notices")}
            open_cards = src.execute("SELECT COUNT(*) FROM cards WHERE state IN ('pending','active')").fetchone()[0]
            output.parent.mkdir(parents=True, exist_ok=True)
            dst = sqlite3.connect(str(tmp), isolation_level=None)
            try:
                src.backup(dst)  # consistent copy, WAL included
            finally:
                dst.close()
        except sqlite3.DatabaseError:
            raise LedgerUnavailable("migration_source_corrupt") from None
    finally:
        src.close()
        shutil.rmtree(private.parent, ignore_errors=True)

    try:
        fault("after_copy")
        conn = sqlite3.connect(str(tmp), isolation_level=None)
        try:
            conn.execute("PRAGMA foreign_keys=OFF")
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(_CARDS_V3.format(name="cards_v3"))
                conn.execute(_ATTEMPTS_V3.format(name="attempts_v3"))
                conn.execute(_SLOTS_V3.format(name="slots_v3"))
                conn.execute(f"INSERT INTO cards_v3({_V2_CARD_COLUMNS}) SELECT {_V2_CARD_COLUMNS} FROM cards")
                conn.execute(f"INSERT INTO attempts_v3({_V2_ATTEMPT_COLUMNS}) SELECT {_V2_ATTEMPT_COLUMNS} FROM attempts")
                conn.execute(f"INSERT INTO slots_v3({_V2_SLOT_COLUMNS}) SELECT {_V2_SLOT_COLUMNS} FROM slots")
                for table in ("slots", "attempts", "cards"):
                    conn.execute(f"DROP TABLE {table}")
                for table in ("cards", "attempts", "slots"):
                    conn.execute(f"ALTER TABLE {table}_v3 RENAME TO {table}")
                for statement in _INDEXES_V3.split(";"):
                    if statement.strip():
                        conn.execute(statement)
                invalidated = conn.execute(
                    "UPDATE cards SET state='invalidated', closed_reason='migrated_v2_to_v3' "
                    "WHERE state IN ('pending','active')").rowcount
                conn.execute("UPDATE ledger_meta SET value='3' WHERE key='schema_version'")
                for key, value in (("migrated_from_schema", "2"), ("migrated_at", str(clock()))):
                    conn.execute("INSERT INTO ledger_meta(key, value) VALUES (?, ?) "
                                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))
                fault("before_verify")
                if conn.execute("PRAGMA foreign_key_check").fetchall():
                    raise LedgerUnavailable("migration_foreign_key_violation")
                after = _counts(conn)
                expected = dict(before, ledger_meta=before["ledger_meta"] + 1 + ("migrated_at" not in meta))
                if after != expected or invalidated != open_cards:
                    raise LedgerUnavailable("migration_count_mismatch")
                if conn.execute("SELECT value FROM ledger_meta WHERE key='ledger_id'").fetchone()[0] != meta["ledger_id"]:
                    raise LedgerUnavailable("migration_ledger_id_changed")
                for table, rows in snapshot.items():
                    cols = {"attempts": _V2_ATTEMPT_COLUMNS, "slots": _V2_SLOT_COLUMNS}.get(table, "*")
                    if conn.execute(f"SELECT {cols} FROM {table} ORDER BY 1").fetchall() != rows:
                        raise LedgerUnavailable("migration_rows_changed:" + table)
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            if conn.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise LedgerUnavailable("migration_output_corrupt")
            conn.execute("PRAGMA journal_mode=DELETE")  # single self-contained file before the rename
        finally:
            conn.close()
        fault("before_rename")
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, output)
        renamed = True
        verified = Ledger(output, clock=clock)
        report = {"ledger_id": verified.ledger_id, "invalidated_cards": invalidated, "counts": after,
                  "schema_version": verified.get_meta("schema_version")}
        verified.close()
        return report
    except LedgerUnavailable:
        _remove_quietly(tmp, output if renamed else None)
        raise
    except Exception as exc:  # noqa: BLE001 - never leave a half-migrated file behind
        _remove_quietly(tmp, output if renamed else None)
        raise LedgerUnavailable("migration_failed:" + type(exc).__name__) from None


def _remove_quietly(tmp: Path, created_output: Optional[Path]) -> None:
    """Remove only files this migration created (the output only if we renamed it into place)."""
    paths = [tmp, Path(str(tmp) + "-wal"), Path(str(tmp) + "-shm"), Path(str(tmp) + "-journal")]
    if created_output is not None:
        paths += [created_output, Path(str(created_output) + "-wal"), Path(str(created_output) + "-shm")]
    for path in paths:
        try:
            path.unlink()
        except FileNotFoundError:
            pass
