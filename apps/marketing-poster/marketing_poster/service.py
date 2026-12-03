"""Poster engine: Git poll -> Telegram card -> verified callback -> publish.

DRY-RUN never constructs a Meta publisher: a pressed "Publică" runs every
check and records `dry_run`, but makes no Meta, R2 or results-branch write.

v2 scheduling: a draft with a future `scheduled_at` gets a card whose
"Publică" approves that exact slot only. The approval is persisted with a
one-use "Retrage" control; a timer claims the slot at its UTC instant, runs a
fresh Git/poster-results reconciliation and the full recheck, and only then
may touch Meta/R2. Slots that pass before approval, or are missed while the
process or Git is down, are never published late: a new explicit
"Publică acum"/"Retrage" card is required.
"""
from __future__ import annotations

import hashlib
import re
import secrets
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from .config import DRY_RUN, LIVE
from .drafts import DraftPackage, DraftRejected, load_draft, safe_label, scan_drafts
from .gitrepo import DRAFTS_BRANCH, RESULTS_BRANCH, GitBackend, GitError
from .ledger import Attempt, Card, Ledger, LedgerRefusal
from .meta import IdentityMismatch, MetaPublisher, MetaUnavailable, PublishResult, RecheckFailed
from .results import MAX_RESULT_BYTES, ResultsError, ResultWriter, build_result, parse_result
from .schedule import format_local, parse_scheduled_at
from .snapshots import SnapshotCorrupt, SnapshotStore
from .telegram import DOCUMENT_CAPTION_LIMIT, MESSAGE_LIMIT_UTF16, TelegramApi, utf16_len

_CALLBACK_RE = re.compile(r"^([prnw]):([A-Za-z0-9_-]{22})$")
# p = Publică (immediate v1 card, or approve a future slot), r = Respinge,
# n = Publică acum (past slot), w = Retrage. Each card kind accepts only its own.
_ALLOWED_ACTIONS = {"publish": "pr", "schedule": "pr", "publish_now": "nw", "withdraw": "w"}
DUE_GRACE_SECONDS = 15 * 60   # in-process lateness tolerated (lock contention); beyond it the slot is missed
TIMER_MAX_WAIT = 60.0
_RESULT_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9._-]{0,99})\.json$")
MAX_TEXT_CHUNKS = 20
CHUNK_BUDGET_UTF16 = MESSAGE_LIMIT_UTF16 - 200  # header room
BLOCKING_RESULT_STATES = ("published", "outcome_unknown")


def nonce_digest(nonce: str) -> str:
    return hashlib.sha256(nonce.encode("ascii")).hexdigest()


def split_caption(caption: str, budget: int = CHUNK_BUDGET_UTF16) -> List[str]:
    """Split on code points (never inside a surrogate pair) within a UTF-16 budget."""
    chunks, current, size = [], [], 0
    for ch in caption:
        w = utf16_len(ch)
        if size + w > budget and current:
            chunks.append("".join(current))
            current, size = [], 0
        current.append(ch)
        size += w
    if current:
        chunks.append("".join(current))
    return chunks


class Poster:
    def __init__(self, *, mode: str, allowed_user_id: int, allowed_chat_id: int, git: GitBackend,
                 ledger: Ledger, snapshots: SnapshotStore, telegram: TelegramApi, audit,
                 results: ResultWriter, publisher: Optional[MetaPublisher] = None, temp_host=None,
                 card_ttl: float = 86400, r2_ambiguous_max_age: float = 25 * 3600, clock=time.time,
                 due_grace: float = DUE_GRACE_SECONDS):
        if mode not in (DRY_RUN, LIVE):
            raise ValueError("invalid mode")
        if mode == DRY_RUN and (publisher is not None or temp_host is not None):
            raise ValueError("dry-run must not hold a Meta publisher or R2 host")
        if mode == LIVE and publisher is None:
            raise ValueError("live mode requires a publisher")
        self.mode = mode
        self.allowed_user_id = int(allowed_user_id)
        self.allowed_chat_id = int(allowed_chat_id)
        self.git = git
        self.ledger = ledger
        self.snapshots = snapshots
        self.telegram = telegram
        self.audit = audit
        self.results = results
        self.publisher = publisher
        self.temp_host = temp_host
        self.card_ttl = card_ttl
        self.r2_ambiguous_max_age = r2_ambiguous_max_age
        self.clock = clock
        self.due_grace = due_grace
        # One publication/poll/callback/due-run at a time; every ledger access holds it,
        # so the timer thread and the Telegram loop never share a transaction.
        self._lock = threading.Lock()
        self._timer_wake = threading.Event()
        self._early_handled: set = set()
        self._last_bucket_listing = 0.0
        # False until a whole-branch poster-results/ledger check succeeds in this
        # process: no callback is processed and no R2 object is swept before that.
        self._reconciled = False

    # ------------------------------------------------------------------ utils
    def _say(self, text: str, **kw) -> Optional[dict]:
        try:
            return self.telegram.send_message(self.allowed_chat_id, text, **kw)
        except Exception as exc:  # noqa: BLE001 - alerts are best effort; audited
            self.audit.event("telegram_send_failed", error=type(exc).__name__)
            return None

    def _fail_closed(self, reason: str) -> None:
        if self.ledger.set_fail_closed(reason):
            self.audit.event("fail_closed_set", reason=reason)
            self._say("⛔ marketing-poster în FAIL-CLOSED: " + reason +
                      "\nNu emit carduri și nu public până la reconcilierea manuală.")

    def _remove_buttons(self, card: Card) -> None:
        if card.message_id is None:
            return
        try:
            self.telegram.remove_buttons(card.chat_id, card.message_id)
        except Exception as exc:  # noqa: BLE001
            self.audit.event("telegram_edit_failed", error=type(exc).__name__)

    def _invalidate(self, reason: str, draft_id: Optional[str] = None) -> List[Card]:
        cards = self.ledger.invalidate_open_cards(reason, draft_id)  # DB first, UI second
        for card in cards:
            self._remove_buttons(card)
            self.audit.event("card_invalidated", draft_id=card.draft_id, content_sha256=card.content_hash,
                             nonce_sha256=card.nonce_sha256[:16], reason=reason)
        if cards:
            ids = ", ".join(sorted({c.draft_id for c in cards}))
            self._say(f"Carduri invalidate ({reason}): {ids}. Se reemit numai versiunile încă eligibile.")
        return cards

    # ---------------------------------------------------------------- startup
    def startup(self) -> None:
        for attempt in self.ledger.recover_on_startup():
            self.audit.event("attempt_recovered", attempt_id=attempt.attempt_id, draft_id=attempt.draft_id,
                             state=attempt.state, error=attempt.error)
            if attempt.state == "outcome_unknown":
                self._say(f"⚠️ {attempt.draft_id}: publicare întreruptă, rezultat necunoscut. "
                          "Blocat până la reconciliere manuală (fără retry).")
            elif attempt.state == "missed":
                self._say(f"⚠️ {attempt.draft_id}: slotul programat ({self._local(attempt.scheduled_at)}) a fost "
                          "întrerupt înainte de orice apel Meta. Nu public târziu; cer un card nou "
                          "„Publică acum” / „Retrage”.")
        last_mode = self.ledger.get_meta("last_mode")
        if last_mode != self.mode:
            # A card shown as DRY-RUN must never publish after a switch to live (or vice versa).
            self._invalidate(f"mode_changed:{last_mode}->{self.mode}")
            self.ledger.set_meta("last_mode", self.mode)
        for attempt in self.ledger.scheduled_attempts():
            if attempt.mode != self.mode:
                self._cancel_scheduled(attempt, "cancelled", f"mode_changed:{attempt.mode}->{self.mode}")
            elif self._unconfirmed(attempt):
                # Crash between the scheduling transaction and an active Retrage: the owner
                # may never have seen a confirmation, so the slot must not run.
                self._cancel_scheduled(attempt, "cancelled", "confirmation_unconfirmed")
            elif attempt.scheduled_utc <= self.clock():
                # No catch-up: the slot passed while the service was down.
                self._cancel_scheduled(attempt, "missed", "missed_while_down")
        if self.ledger.get_meta("migrated_from_schema") and not self.ledger.get_meta("migration_cards_closed"):
            for card in self.ledger.cards_closed_for("migrated_v2_to_v3"):
                self._remove_buttons(card)
            self.ledger.set_meta("migration_cards_closed", "1")
        if self.mode == LIVE:
            try:
                self.publisher.verify_identity()
            except IdentityMismatch as exc:
                self._fail_closed(f"meta_identity:{exc}")
            except MetaUnavailable as exc:
                # Not ready is not a mismatch: every publish re-verifies anyway.
                self.audit.event("meta_identity_unavailable", detail=str(exc))
        self.audit.event("startup", mode=self.mode, ledger_id=self.ledger.ledger_id,
                         fail_closed=self.ledger.fail_closed_reason())

    # ---------------------------------------------------------------- polling
    def poll_git(self) -> None:
        with self._lock:
            self._poll_git_locked()

    def _poll_git_locked(self) -> None:
        state = self._reconcile_locked(sweep=True)
        if state is not None:
            self._issue_locked(*state)

    def _reconcile_locked(self, sweep: bool) -> Optional[Tuple[str, Dict[str, dict]]]:
        """Fetch, rewrite checks, whole-branch poster-results reconciliation and the
        per-poll check of scheduled approvals. None means fail-closed/unverified."""
        try:
            self.git.fetch()
        except Exception:
            self._r2_paused_alert()
            raise
        head = self.git.head(DRAFTS_BRANCH)
        if head is None:
            self._fail_closed("main_missing")
            self._r2_paused_alert()
            return
        last = self.ledger.get_meta("last_main_commit")
        if last and last != head and not self._descends(last, head):
            self._invalidate("main_rewritten")
            self._fail_closed("main_force_pushed")
            self._r2_paused_alert()
            return
        results_head = self.git.head(RESULTS_BRANCH)
        blocking = self._check_results(results_head)
        if blocking is None:
            self._r2_paused_alert()  # fail-closed: nothing is deleted before reconciliation
            return
        # Whole-branch poster-results/ledger reconciliation succeeded: only now may
        # callbacks be processed and R2 objects be classified for cleanup.
        if not self._reconciled:
            self._reconciled = True
            self.audit.event("reconciled", results_commit=results_head, main_commit=head)
        if sweep and self.temp_host is not None:
            self._sweep_r2()
        if last != head:
            self._invalidate("new_revision")
            self.ledger.set_meta("last_main_commit", head)
            self.audit.event("revision_seen", commit=head, previous=last)
        for card in self.ledger.expire_cards():
            self._remove_buttons(card)
            self.audit.event("card_expired", draft_id=card.draft_id, nonce_sha256=card.nonce_sha256[:16])
        if self.ledger.fail_closed_reason():
            return None
        self._check_scheduled(head)
        return head, blocking

    def _issue_locked(self, head: str, blocking: Dict[str, dict]) -> None:
        if self.ledger.fail_closed_reason():
            return
        self._flush_results()
        for card in self.ledger.crossed_schedule_cards():
            self._remove_buttons(card)
            self.audit.event("card_slot_time_passed", draft_id=card.draft_id, nonce_sha256=card.nonce_sha256[:16])
        self._scan_and_issue(head, blocking)

    def _descends(self, older: str, newer: str) -> bool:
        """Ancestry check; an unknown older commit (e.g. lost after a rewrite) is not descent."""
        try:
            return self.git.is_ancestor(older, newer)
        except GitError:
            return False

    def _binding_problem(self, record: dict, attempt) -> Optional[str]:
        """Compare the full result-to-attempt binding; None means consistent."""
        # An imported attempt may carry its origin ledger's id, or ours once we rewrote it.
        allowed_ledgers = {self.ledger.ledger_id, attempt.origin_ledger_id} - {None}
        if record.get("ledger_id") not in allowed_ledgers:
            return "binding_ledger_id"
        expected = (
            ("attempt_id", attempt.attempt_id),
            ("draft_id", attempt.draft_id),
            ("content_sha256", attempt.content_hash),
            ("platform", attempt.platform),
            ("format", attempt.fmt),
            ("source_commit", attempt.source_commit),
        )
        for key, want in expected:
            if record.get(key) != want:
                return "binding_" + key
        if attempt.mode != LIVE:
            return "binding_mode_" + attempt.mode
        if attempt.state in ("approval_received", "publishing", "dry_run"):
            # The ledger is behind the branch (e.g. restored mid-publication).
            return "phase_" + attempt.state
        if record["state"] == attempt.state:
            if record.get("meta_id") != attempt.meta_id:
                return "binding_meta_id"
            return None
        if record["state"] == "outcome_unknown" and attempt.state in ("published", "failed") \
                and not attempt.result_written and (attempt.error or "").startswith("reconciled:"):
            return None  # operator reconciliation; rewrite of the record is pending
        return f"phase_{attempt.state}_vs_{record['state']}"

    def _check_results(self, results_head: Optional[str]) -> Optional[Dict[str, dict]]:
        """Cross-check poster-results with the ledger. None means fail-closed."""
        if self.ledger.fail_closed_reason():
            return None
        if results_head is None:
            if self.mode == LIVE:
                self._fail_closed("results_branch_missing")
                return None
            if self.ledger.first_notice("results_branch_missing"):
                self.audit.event("results_branch_missing", mode=self.mode)
            return {}
        last = self.ledger.get_meta("last_results_commit")
        if last and last != results_head and not self._descends(last, results_head):
            self._fail_closed("results_branch_rewritten")
            return None
        records: Dict[str, dict] = {}
        for entry in self.git.ls_tree(results_head, "published"):
            match = _RESULT_NAME_RE.match(entry.name)
            if not match or entry.type != "blob" or entry.mode != "100644":
                self._fail_closed("results_malformed_entry")
                return None
            try:
                record = parse_result(self.git.read_blob(entry.oid, MAX_RESULT_BYTES))
            except (ResultsError, GitError):
                self._fail_closed("results_malformed_record")
                return None
            if record["draft_id"] != match.group(1):
                self._fail_closed("results_name_mismatch")
                return None
            attempt = self.ledger.attempt(record["attempt_id"])
            if attempt is None:
                # A result this ledger never produced: restored/stale/missing ledger.
                self._fail_closed("ledger_stale_unknown_result:" + match.group(1))
                return None
            problem = self._binding_problem(record, attempt)
            if problem:
                kind = "ledger_stale_phase" if problem.startswith("phase_") else "results_binding_mismatch"
                self._fail_closed(f"{kind}:{match.group(1)}:{problem}")
                return None
            records[record["draft_id"]] = record
        self.ledger.set_meta("last_results_commit", results_head)
        return {k: v for k, v in records.items() if v["state"] in BLOCKING_RESULT_STATES}

    def _flush_results(self) -> None:
        if self.mode != LIVE:
            return
        for attempt in self.ledger.pending_result_writes():
            self._write_result(attempt.attempt_id)

    def _write_result(self, attempt_id: str) -> None:
        attempt = self.ledger.attempt(attempt_id)
        try:
            commit, blob = self.results.write(attempt.draft_id, build_result(attempt, self.ledger.ledger_id))
        except (ResultsError, GitError) as exc:
            code = getattr(exc, "code", type(exc).__name__)
            self.audit.event("result_write_failed", attempt_id=attempt_id, draft_id=attempt.draft_id, code=code)
            if code in ("refuse_overwrite_published", "conflicting_result_for_draft", "commit_touches_other_paths",
                        "unexpected_parents", "readback_blob_mismatch", "readback_branch_mismatch",
                        "results_push_retries_exhausted"):
                # Spec: on conflict, fail closed and reconcile manually.
                self.ledger.block_draft(attempt.draft_id, "result_write_" + code)
                self._fail_closed(f"result_write_{code}:{attempt.draft_id}")
            return
        self.ledger.mark_result_written(attempt_id, commit)
        # Advance the verified head only if our commit sits directly on it; after a
        # non-fast-forward rebase onto someone else's commit, the next recheck/poll
        # must re-verify the whole branch.
        previous = self.ledger.get_meta("last_results_commit")
        try:
            on_verified = previous is not None and self.git.parents(commit) == [previous]
        except GitError:
            on_verified = False
        if on_verified:
            self.ledger.set_meta("last_results_commit", commit)

    def _sweep_r2(self, expired_only: bool = False) -> None:
        list_bucket = self.clock() - self._last_bucket_listing >= 3600
        try:
            summary = self.temp_host.sweep(self.r2_ambiguous_max_age, list_bucket=list_bucket,
                                           expired_only=expired_only)
            if list_bucket:
                self._last_bucket_listing = self.clock()
        except Exception as exc:  # noqa: BLE001
            self.audit.event("r2_sweep_failed", error=getattr(exc, "code", type(exc).__name__))
            if self.ledger.first_notice(f"r2_sweep_failed:{int(self.clock() // 3600)}"):
                self._say("⚠️ Curățarea R2 temporar a eșuat; reîncerc la următorul poll.")
            return
        if summary["deleted"] or summary["unverified"] or summary["unresolved"]:
            self.audit.event("r2_sweep", **summary)
        if summary["unverified"]:
            self._say(f"⚠️ R2: {summary['unverified']} obiect(e) temporare încă neconfirmate șterse.")
        if summary["expired_deleted"]:
            self._say(f"⚠️ R2: {summary['expired_deleted']} obiect(e) ambigue șterse după expirarea retenției "
                      f"({int(self.r2_ambiguous_max_age // 3600)} h); reconcilierea manuală rămâne necesară.")
        if summary["unresolved"] and self._notice_window("r2_unresolved"):
            remaining = max(0.0, self.r2_ambiguous_max_age - summary["oldest_unresolved_age"])
            self._say(f"⚠️ R2: {summary['unresolved']} obiect(e) temporare PUBLICE păstrate (rezultat Meta ambiguu, "
                      f"încercare întreruptă sau necunoscută ledgerului). Reconciliază; cel mai vechi se șterge "
                      f"automat în ~{remaining / 3600:.1f} h.")

    def _notice_window(self, name: str, seconds: int = 6 * 3600) -> bool:
        """True at most once per time window: repeated, bounded alerts."""
        return self.ledger.first_notice(f"{name}:{int(self.clock() // seconds)}")

    def _r2_paused_alert(self) -> None:
        """Before reconciliation: delete only objects past the bounded retention
        (Meta can no longer fetch them for their container), then alert."""
        if self.temp_host is None:
            return
        self._sweep_r2(expired_only=True)
        pending = len(self.ledger.r2_objects())
        if pending and self._notice_window("r2_cleanup_paused"):
            self.audit.event("r2_cleanup_paused", pending=pending)
            self._say(f"⚠️ Curățarea R2 este suspendată până la reconcilierea completă; {pending} obiect(e) "
                      "temporare pot fi încă publice.")

    def _scan_and_issue(self, head: str, blocking_results: Dict[str, dict]) -> None:
        scan = scan_drafts(self.git, head)
        for name, code, oid in scan.rejected:
            self.audit.event("draft_rejected", draft=safe_label(name), code=code, commit=head)
            if self.ledger.first_notice(f"reject:{name}:{code}:{oid}"):
                self._say(f"Draft respins la validare: {safe_label(name)} — {code}. Fără card de publicare.")
        for pkg in scan.eligible:
            if pkg.draft_id in blocking_results:
                continue
            reason = self.ledger.card_eligibility(pkg.draft_id, pkg.content_hash, self.mode, pkg.legacy_hash)
            if reason:
                if self.ledger.first_notice(f"skip:{pkg.draft_id}:{pkg.content_hash}:{reason}"):
                    self.audit.event("card_not_issued", draft_id=pkg.draft_id, content_sha256=pkg.content_hash,
                                     reason=reason)
                continue
            if self.ledger.has_open_card(pkg.draft_id, pkg.content_hash, head):
                continue
            try:
                self.snapshots.put(pkg)
            except SnapshotCorrupt:
                self._fail_closed("snapshot_corrupt")
                return
            self._issue_card(pkg)

    # ------------------------------------------------------------------ cards
    def _issue_card(self, pkg: DraftPackage) -> None:
        nonce = secrets.token_urlsafe(16)
        digest = nonce_digest(nonce)
        chat = self.allowed_chat_id
        chunks = split_caption(pkg.text.decode("utf-8"))
        problems = []
        if len(pkg.media) > 50_000_000:
            problems.append("media peste limita Telegram")
        if len(chunks) > MAX_TEXT_CHUNKS:
            problems.append("caption prea lung pentru verificare în Telegram")
        try:
            doc_caption = (f"Document original • {pkg.draft_id}\n{pkg.platform}/{pkg.fmt} • {pkg.media_file} • "
                           f"{len(pkg.media)} B\nSHA {pkg.content_hash[:16]} • rev {pkg.source_commit[:12]}")
            doc = self.telegram.send_document(chat, pkg.media_file, pkg.media, pkg.media_info.mime,
                                              doc_caption[:DOCUMENT_CAPTION_LIMIT])
            sent_size = (doc.get("document") or {}).get("file_size")
            if sent_size is not None and sent_size != len(pkg.media):
                problems.append("dimensiunea documentului primit de Telegram diferă")
            doc_id = doc["message_id"]
            for i, chunk in enumerate(chunks, 1):
                header = f"Caption complet {i}/{len(chunks)} — {pkg.draft_id}\n———\n"
                self.telegram.send_message(chat, header + chunk, reply_to=doc_id)
            publishable = not problems
            kind = self._card_kind(pkg)
            self.ledger.insert_card(digest, pkg, chat, self.card_ttl, publishable, mode=self.mode, kind=kind)
            if kind == "publish_now":
                buttons = [[{"text": "⚡ Publică acum", "callback_data": f"n:{nonce}"}]] if publishable else [[]]
                buttons[0].append({"text": "↩ Retrage", "callback_data": f"w:{nonce}"})
            else:
                buttons = [[{"text": "✅ Publică", "callback_data": f"p:{nonce}"},
                            {"text": "✖ Respinge", "callback_data": f"r:{nonce}"}]] if publishable else \
                    [[{"text": "✖ Respinge", "callback_data": f"r:{nonce}"}]]
            decision = self.telegram.send_message(chat, self._decision_text(pkg, len(chunks), problems, kind),
                                                  reply_markup={"inline_keyboard": buttons}, reply_to=doc_id)
            self.ledger.activate_card(digest, decision["message_id"])
        except Exception as exc:  # noqa: BLE001 - incomplete card is never actionable
            self.ledger.invalidate_card(digest, "send_failed")
            self.audit.event("card_send_failed", draft_id=pkg.draft_id, error=type(exc).__name__)
            return
        self.audit.event("card_issued", draft_id=pkg.draft_id, content_sha256=pkg.content_hash, card_kind=kind,
                         scheduled_at=pkg.scheduled_at,
                         source_commit=pkg.source_commit, blobs=pkg.blob_ids(), nonce_sha256=digest[:16],
                         message_id=decision["message_id"], document_message_id=doc_id,
                         publishable=publishable, text_bytes=len(pkg.text), media_bytes=len(pkg.media),
                         approved_by_hint_present=pkg.approved_by_hint is not None)

    def _card_kind(self, pkg: DraftPackage) -> str:
        if pkg.scheduled_at is None:
            return "publish"
        return "schedule" if pkg.scheduled_utc > self.clock() else "publish_now"

    def _decision_text(self, pkg: DraftPackage, chunk_count: int, problems: List[str], kind: str = "publish") -> str:
        dry = self.mode == DRY_RUN
        if kind == "schedule":
            mode = ("DRY-RUN — „Publică” aprobă slotul; la oră rulează verificările, dar NU apelează Meta" if dry
                    else "LIVE — „Publică” aprobă DOAR acest slot; publicarea are loc la ora programată, o singură "
                         "dată, după reverificări (fără Meta/R2 până atunci)")
        elif kind == "publish_now":
            mode = ("DRY-RUN — „Publică acum” rulează verificările, dar NU apelează Meta" if dry
                    else "LIVE — „Publică acum” publică imediat, o singură dată, după reverificări")
        else:
            mode = ("DRY-RUN — „Publică” rulează verificările, dar NU apelează Meta"
                    if dry else "LIVE — „Publică” publică imediat, o singură dată")
        lines = [
            f"Decizie pentru {pkg.draft_id}",
            f"Destinație: {pkg.spec.label}",
            *([f"Audiență: {pkg.spec.audience}"] if pkg.spec.audience else []),
            f"Media: {pkg.media_file} ({pkg.media_info.describe()}, {len(pkg.media)} B) — documentul de mai sus",
            f"Caption: {len(pkg.text)} B în {chunk_count} mesaj(e) de mai sus, octeți exacți",
            f"Hash: {pkg.content_hash}",
            f"Revizie: {pkg.source_commit}",
            f"Mod: {mode}",
            f"Expiră în {int(self.card_ttl // 3600)} h sau la orice commit nou.",
        ]
        if pkg.scheduled_at is not None:
            when = format_local(parse_scheduled_at(pkg.scheduled_at))
            if kind == "publish_now":
                lines[1:1] = [f"Programat: {when} — ORA A TRECUT",
                              "Nu public automat. „Publică acum” = aprobare nouă pentru publicare imediată; "
                              "„Retrage” = terminal pentru acest draft."]
            else:
                lines[1:1] = [f"Programat: {when}"]
        if problems:
            lines.append("Publicare indisponibilă: " + "; ".join(problems))
        return "\n".join(lines)

    # -------------------------------------------------------------- callbacks
    def process_updates(self, timeout: int = 25) -> int:
        with self._lock:
            offset = self.ledger.telegram_offset()
        updates = self.telegram.get_updates(offset, timeout)  # long poll without the lock: the timer may run
        for update in updates:
            update_id = update.get("update_id")
            if not isinstance(update_id, int):
                continue
            if update_id in self._early_handled:
                self._early_handled.discard(update_id)  # a „Retrage” already handled while unreconciled
            else:
                try:
                    self.handle_update(update)
                except Exception as exc:  # noqa: BLE001
                    self.audit.event("update_failed", update_id=update_id, error=type(exc).__name__)
            with self._lock:
                self.ledger.set_telegram_offset(update_id + 1)
        return len(updates)

    def process_withdrawals_while_unreconciled(self) -> int:
        """Before reconciliation only „Retrage” callbacks are handled; the offset is
        not advanced, so every other update stays queued for after reconciliation."""
        with self._lock:
            offset = self.ledger.telegram_offset()
        handled = 0
        for update in self.telegram.get_updates(offset, 0):
            update_id, cq = update.get("update_id"), update.get("callback_query")
            if not isinstance(update_id, int) or update_id in self._early_handled or not isinstance(cq, dict):
                continue
            data = cq.get("data")
            if not (isinstance(data, str) and data.startswith("w:")):
                continue
            try:
                self.handle_update(update)
            except Exception as exc:  # noqa: BLE001 - retried on the next pass (a used card is then refused)
                self.audit.event("update_failed", update_id=update_id, error=type(exc).__name__)
                continue
            self._early_handled.add(update_id)
            handled += 1
        return handled

    def handle_update(self, update: Dict[str, Any]) -> None:
        if "callback_query" in update:
            with self._lock:
                self._handle_callback(update["callback_query"])
            return
        message = update.get("message") or {}
        self.audit.event("message_ignored", from_id=(message.get("from") or {}).get("id"),
                         chat_id=(message.get("chat") or {}).get("id"))

    def _deny(self, cq: dict, code: str, text: str = "Refuzat.") -> None:
        self.audit.event("callback_denied", code=code, from_id=(cq.get("from") or {}).get("id"),
                         chat_id=((cq.get("message") or {}).get("chat") or {}).get("id"))
        try:
            self.telegram.answer_callback(str(cq.get("id", "")), text)
        except Exception:  # noqa: BLE001
            pass

    def _handle_callback(self, cq: dict) -> None:
        from_id = (cq.get("from") or {}).get("id")
        message = cq.get("message") or {}
        chat_id = (message.get("chat") or {}).get("id")
        message_id = message.get("message_id")
        data = cq.get("data") if isinstance(cq.get("data"), str) else ""
        self.audit.event("callback_received", from_id=from_id, chat_id=chat_id, message_id=message_id,
                         data_sha256=hashlib.sha256(data.encode()).hexdigest()[:16])
        if from_id != self.allowed_user_id or chat_id != self.allowed_chat_id:
            return self._deny(cq, "unauthorized_sender", "Neautorizat.")
        match = _CALLBACK_RE.match(data)
        if not match or not isinstance(message_id, int):
            return self._deny(cq, "malformed_callback")
        action, nonce = match.groups()
        card = self.ledger.get_card(nonce_digest(nonce))
        if card is None:
            # Our allowlisted user pressing a nonce this ledger never issued:
            # the ledger is older than the Telegram history.
            self._deny(cq, "unknown_nonce", "Card necunoscut — ledger posibil restaurat.")
            self._fail_closed("unknown_callback_nonce_possible_stale_ledger")
            return
        if card.chat_id != chat_id or card.message_id != message_id:
            return self._deny(cq, "message_mismatch")
        if not self._reconciled and action != "w":
            # Not consumed: a restored stale ledger must be detected before any card
            # (for any draft) can act, even if the first Git poll failed transiently.
            # „Retrage” is exempt: it can only prevent a publication.
            return self._deny(cq, "not_reconciled", "Poster în sincronizare; apasă din nou după confirmare.")
        if card.mode != self.mode:
            return self._deny(cq, "card_mode_mismatch", "Card emis în alt mod; așteaptă un card nou.")
        if action not in _ALLOWED_ACTIONS.get(card.kind, ""):
            return self._deny(cq, "action_not_allowed")
        if self.ledger.fail_closed_reason() and action != "w":
            # Withdrawing only ever prevents a publication, so it stays available.
            return self._deny(cq, "fail_closed", "Blocat: fail-closed.")
        if card.kind == "withdraw":
            return self._withdraw_scheduled(cq, card, chat_id, message_id)
        if card.kind == "publish_now" and action == "w":
            return self._withdraw_past(cq, card, chat_id, message_id)
        if card.kind == "schedule" and action == "p" and self.clock() >= card.scheduled_utc:
            return self._slot_crossed(cq, card)
        if not self.ledger.consume_card(card.nonce_sha256, chat_id, message_id):
            return self._deny(cq, f"card_{card.state}", "Card expirat, folosit sau invalidat.")
        self._remove_buttons(card)
        self.audit.event("callback_accepted", action=action, draft_id=card.draft_id,
                         content_sha256=card.content_hash, nonce_sha256=card.nonce_sha256[:16])
        if action == "r":
            self.ledger.record_rejection(card.draft_id, card.content_hash)
            self.audit.event("version_rejected", draft_id=card.draft_id, content_sha256=card.content_hash)
            self._answer(cq, "Respins.")
            self._say(f"✖ {card.draft_id} respins pentru hash {card.content_hash[:16]} (terminal pentru versiune).")
            return
        if not card.publishable:
            return self._deny(cq, "card_not_publishable")
        if card.kind == "schedule":
            self._answer(cq, "Verific și programez…")
            self._schedule(card)
            return
        self._answer(cq, "Verific versiunea…")
        self._publish(card)

    def _answer(self, cq: dict, text: str) -> None:
        # After consume: an expired query ("query is too old") must not skip the decision.
        try:
            self.telegram.answer_callback(str(cq.get("id", "")), text)
        except Exception as exc:  # noqa: BLE001
            self.audit.event("telegram_answer_failed", error=type(exc).__name__)

    # ---------------------------------------------------- scheduling (v2)
    @staticmethod
    def _local(scheduled_at: Optional[str]) -> str:
        try:
            return format_local(parse_scheduled_at(scheduled_at)) if scheduled_at else "?"
        except Exception:  # noqa: BLE001 - e.g. a tzdata change: a notice must still go out
            return str(scheduled_at)

    def _unconfirmed(self, attempt: Attempt) -> bool:
        wcard = self.ledger.withdraw_card_for(attempt.attempt_id)
        return wcard is None or wcard.state != "active"

    def _slot_crossed(self, cq: dict, card: Card) -> None:
        """A future-slot "Publică" pressed after its time: never converted into a publication."""
        if not self.ledger.invalidate_card_if_active(card.nonce_sha256, "slot_time_passed"):
            return self._deny(cq, f"card_{card.state}", "Card expirat, folosit sau invalidat.")
        self._remove_buttons(card)
        self._deny(cq, "slot_time_passed", "Ora programată a trecut; trimit un card nou.")
        self._say(f"⏰ {card.draft_id}: ora programată ({self._local(card.scheduled_at)}) a trecut înainte de "
                  "aprobare. Nu public automat; card nou cu „Publică acum” / „Retrage”.")
        self._reissue_now()

    def _reissue_now(self) -> None:
        try:
            self._poll_git_locked()
        except Exception as exc:  # noqa: BLE001 - the next regular poll reissues
            self.audit.event("reissue_deferred", error=type(exc).__name__)

    def _schedule(self, card: Card) -> None:
        nonce = secrets.token_urlsafe(16)
        digest = nonce_digest(nonce)
        try:
            attempt_id = self.ledger.schedule_attempt(card, self.mode, digest, self.allowed_chat_id)
        except LedgerRefusal as exc:
            self.audit.event("schedule_refused", draft_id=card.draft_id, content_sha256=card.content_hash,
                             code=exc.code)
            self._say(f"⛔ {card.draft_id}: neprogramat ({exc.code}).")
            if exc.code == "slot_time_passed":
                self._reissue_now()
            return
        self.audit.event("schedule_approved", attempt_id=attempt_id, draft_id=card.draft_id,
                         content_sha256=card.content_hash, source_commit=card.source_commit,
                         scheduled_at=card.scheduled_at, scheduled_utc=card.scheduled_utc, mode=self.mode)
        try:
            # Same checks as an immediate approval, but no Meta request before the slot.
            self._recheck(card, attempt_id, "schedule", card.source_commit, verify_meta=False)
            self.snapshots.load(card.content_hash)
        except Exception as exc:  # noqa: BLE001 - nothing external happened: release the reservation
            code = self._failure_code(exc)
            self.ledger.cancel_scheduled(attempt_id, "cancelled", "recheck:" + code)
            self.audit.event("schedule_aborted", attempt_id=attempt_id, draft_id=card.draft_id, code=code)
            if code == "revision_changed":
                self._invalidate("revision_changed_at_callback")
            if code == "snapshot_corrupt":
                self._fail_closed("snapshot_corrupt")
            self._say(f"⛔ {card.draft_id}: neprogramat — {code}. Niciun apel Meta.")
            return
        when = self._local(card.scheduled_at)
        text = (f"⏰ {card.draft_id} programat: {when}.\nHash {card.content_hash[:16]} • rev {card.source_commit[:12]}\n"
                "La oră reverific Git, poster-results și snapshotul, apoi public o singură dată"
                + (" (DRY-RUN: fără Meta)." if self.mode == DRY_RUN else ".")
                + "\n„Retrage” anulează definitiv acest draft (fără card nou până la rearm explicit).")
        try:
            msg = self.telegram.send_message(self.allowed_chat_id, text, reply_markup={"inline_keyboard": [
                [{"text": "↩ Retrage", "callback_data": f"w:{nonce}"}]]})
            self.ledger.activate_card(digest, msg["message_id"])
        except Exception as exc:  # noqa: BLE001 - no visible confirmation/withdraw control: do not keep the slot
            self.audit.event("schedule_confirmation_failed", attempt_id=attempt_id, error=type(exc).__name__)
            self._cancel_scheduled(self.ledger.attempt(attempt_id), "cancelled", "confirmation_send_failed")
            return
        self.audit.event("schedule_confirmed", attempt_id=attempt_id, draft_id=card.draft_id,
                         withdraw_nonce_sha256=digest[:16], message_id=msg["message_id"])
        self._timer_wake.set()

    def _cancel_scheduled(self, attempt: Attempt, state: str, reason: str) -> bool:
        changed, wcard = self.ledger.cancel_scheduled(attempt.attempt_id, state, reason)
        if not changed:
            return False
        if wcard is not None:
            self._remove_buttons(wcard)
        self.audit.event("schedule_" + state, attempt_id=attempt.attempt_id, draft_id=attempt.draft_id,
                         content_sha256=attempt.content_hash, reason=reason)
        if state == "missed":
            self._say(f"⚠️ {attempt.draft_id}: ora programată ({self._local(attempt.scheduled_at)}) a fost ratată "
                      f"({reason}). Nu public târziu; cer un card nou „Publică acum” / „Retrage”.")
        else:
            self._say(f"⏹ {attempt.draft_id}: programarea aprobată a fost anulată ({reason}); „Retrage” "
                      "dezactivat, niciun apel Meta. Card nou doar dacă noua versiune este eligibilă.")
        return True

    def _scheduled_problem(self, attempt: Attempt, head: str) -> Optional[str]:
        """Why a still-`scheduled` approval no longer matches the current revision, or None."""
        try:
            pkg = load_draft(self.git, head, attempt.draft_id)
        except DraftRejected as exc:
            return "draft_invalid:" + exc.code
        if pkg is None:
            return "draft_not_approved"
        if self.ledger.block_reason(attempt.draft_id):
            return "draft_blocked"
        if pkg.content_hash == attempt.content_hash:
            return None
        try:
            snap = self.snapshots.load(attempt.content_hash)
        except SnapshotCorrupt:
            return "version_changed"
        changed = [name for name, old, new in (("text", snap.text, pkg.text), ("media", snap.media, pkg.media),
                                               ("scheduled_at", snap.scheduled_at, pkg.scheduled_at))
                   if old != new]
        return "changed:" + "+".join(changed or ["version"])

    def _check_scheduled(self, head: str) -> None:
        for attempt in self.ledger.scheduled_attempts():
            problem = self._scheduled_problem(attempt, head)
            if problem:
                self._cancel_scheduled(attempt, "cancelled", problem)
            elif self.clock() > attempt.scheduled_utc + self.due_grace:
                self._cancel_scheduled(attempt, "missed", "missed_due_time")

    def _withdraw_scheduled(self, cq: dict, card: Card, chat_id: int, message_id: int) -> None:
        outcome, attempt = self.ledger.withdraw_scheduled(card.nonce_sha256, chat_id, message_id)
        if outcome == "card_unusable":
            current = self.ledger.get_card(card.nonce_sha256)
            return self._deny(cq, f"card_{current.state if current else 'missing'}",
                              "„Retrage” indisponibil: folosit, expirat sau programarea s-a închis.")
        self._remove_buttons(card)
        if outcome == "withdrawn_after_close":
            self.audit.event("draft_withdrawn", draft_id=attempt.draft_id, attempt_id=attempt.attempt_id,
                             attempt_state=attempt.state, nonce_sha256=card.nonce_sha256[:16])
            self._answer(cq, "Retras.")
            self._say(f"↩ {attempt.draft_id}: slotul se închisese deja fără apel Meta ({attempt.state}); draftul este "
                      "retras, terminal până la rearm explicit.")
            return
        if outcome != "withdrawn":
            state = outcome.split(":", 1)[1]
            self._deny(cq, "withdraw_refused_" + state, "Nu mai poate fi retras.")
            self._say(f"⛔ {card.draft_id}: „Retrage” refuzat — încercarea este deja {state}; nu pot opri un apel "
                      "Meta deja pornit.")
            return
        self.audit.event("schedule_withdrawn", attempt_id=attempt.attempt_id, draft_id=attempt.draft_id,
                         content_sha256=attempt.content_hash, nonce_sha256=card.nonce_sha256[:16])
        self._answer(cq, "Retras.")
        self._say(f"↩ {attempt.draft_id}: programarea ({self._local(attempt.scheduled_at)}) a fost retrasă. Terminal "
                  "pentru acest draft: fără card nou, nici după commituri noi, până la rearm explicit.")

    def _withdraw_past(self, cq: dict, card: Card, chat_id: int, message_id: int) -> None:
        if not self.ledger.withdraw_draft(card.nonce_sha256, chat_id, message_id):
            current = self.ledger.get_card(card.nonce_sha256)
            return self._deny(cq, f"card_{current.state if current else 'missing'}",
                              "Card expirat, folosit sau invalidat.")
        self._remove_buttons(card)
        self.audit.event("draft_withdrawn", draft_id=card.draft_id, content_sha256=card.content_hash,
                         nonce_sha256=card.nonce_sha256[:16])
        self._answer(cq, "Retras.")
        self._say(f"↩ {card.draft_id} retras. Terminal pentru acest draft până la rearm explicit.")

    # ------------------------------------------------------------- due slots
    def run_due(self) -> int:
        with self._lock:
            return self._run_due_locked()

    def _run_due_locked(self) -> int:
        due = [a for a in self.ledger.scheduled_attempts() if a.scheduled_utc <= self.clock()]
        if not due:
            return 0
        # Fresh fetch + whole-branch poster-results reconciliation; also cancels
        # approvals whose version changed since the last poll. Card uploads, R2
        # sweeps and result flushes wait until the due slots have run.
        poll_error, reconciled = None, None
        try:
            reconciled = self._reconcile_locked(sweep=False)
        except Exception as exc:  # noqa: BLE001
            poll_error = "git_unavailable:" + type(exc).__name__
        executed = 0
        for stale in due:
            attempt = self.ledger.attempt(stale.attempt_id)
            if attempt is None or attempt.state != "scheduled":
                continue  # withdrawn, cancelled or missed meanwhile
            problem = poll_error
            if problem is None and self.ledger.fail_closed_reason():
                problem = "fail_closed"
            if problem is None and not self._reconciled:
                problem = "not_reconciled"
            if problem is None and self.clock() > attempt.scheduled_utc + self.due_grace:
                problem = "missed_due_time"
            if problem:
                self._cancel_scheduled(attempt, "missed", problem)
                continue
            if self._unconfirmed(attempt):
                self._cancel_scheduled(attempt, "cancelled", "confirmation_unconfirmed")
                continue
            self._execute_scheduled(attempt)
            executed += 1
        if reconciled is not None:
            try:
                self._issue_locked(*reconciled)  # e.g. the one new card for a version cancelled at the slot
            except Exception as exc:  # noqa: BLE001 - the next regular poll issues it
                self.audit.event("post_due_issue_failed", error=type(exc).__name__)
        return executed

    def _execute_scheduled(self, attempt: Attempt) -> None:
        try:
            wcard = self.ledger.claim_scheduled(attempt.attempt_id)
        except LedgerRefusal as exc:
            self.audit.event("due_claim_refused", attempt_id=attempt.attempt_id, code=exc.code)
            if exc.code == "fail_closed":
                self._cancel_scheduled(attempt, "missed", "fail_closed")
            return
        if wcard is not None:
            self._remove_buttons(wcard)
        self.audit.event("scheduled_due", attempt_id=attempt.attempt_id, draft_id=attempt.draft_id,
                         content_sha256=attempt.content_hash, scheduled_at=attempt.scheduled_at)
        try:
            # Version binding, not the approval checkout: any later head is fine
            # only if it descends and still yields exactly the approved hash.
            head = self._recheck(attempt, attempt.attempt_id, "due_version", None)
        except Exception as exc:  # noqa: BLE001
            code = self._failure_code(exc)
            self.ledger.finish_attempt(attempt.attempt_id, "cancelled", error="recheck:" + code)
            self.audit.event("publish_aborted", attempt_id=attempt.attempt_id, draft_id=attempt.draft_id, code=code)
            if code == "snapshot_corrupt":
                self._fail_closed("snapshot_corrupt")
            self._say(f"⏹ {attempt.draft_id}: programarea anulată la scadență — {code}. Niciun apel Meta; "
                      "card nou doar dacă versiunea este eligibilă.")
            return
        self._execute(attempt, attempt.attempt_id, head, "due", scheduled=True)

    def timer_tick(self) -> float:
        """Run due slots now; return how long the timer may sleep."""
        with self._lock:
            nxt = self.ledger.next_scheduled_utc()
        if nxt is not None and nxt <= self.clock():
            try:
                self.run_due()
            except Exception as exc:  # noqa: BLE001
                self.audit.event("due_run_failed", error=type(exc).__name__)
            with self._lock:
                nxt = self.ledger.next_scheduled_utc()
            if nxt is not None and nxt <= self.clock():
                return 5.0  # should not happen (run_due closes every due slot); never spin
        if nxt is None:
            return TIMER_MAX_WAIT
        return max(0.0, min(TIMER_MAX_WAIT, nxt - self.clock()))

    def _timer_loop(self, stop: threading.Event, error_wait: float = 5.0) -> None:
        while not stop.is_set():
            try:
                wait = self.timer_tick()
            except Exception as exc:  # noqa: BLE001 - the timer thread must not die silently
                self.audit.event("timer_error", error=type(exc).__name__)
                wait = error_wait
            self._timer_wake.wait(wait)
            self._timer_wake.clear()

    # ------------------------------------------------------------ publication
    @staticmethod
    def _failure_code(exc: BaseException) -> str:
        if isinstance(exc, RecheckFailed):
            return exc.code
        if isinstance(exc, SnapshotCorrupt):
            return "snapshot_corrupt"
        return "internal_" + type(exc).__name__

    def _recheck(self, binding, attempt_id: str, stage: str, expected_head: Optional[str],
                 verify_meta: bool = True) -> str:
        """Fresh fetch and full re-verification; returns the verified main head.

        `expected_head` pins the exact revision (immediate approvals, and every
        guard after a slot's first recheck). None is used once at a slot: the
        head may have advanced by unrelated commits, but must descend from the
        last verified head and still produce exactly the approved hash.
        """
        if self.ledger.fail_closed_reason():
            raise RecheckFailed("fail_closed")
        if self.ledger.block_reason(binding.draft_id):
            raise RecheckFailed("draft_blocked")
        if self.ledger.slot_owner(binding.draft_id) != attempt_id:
            raise RecheckFailed("slot_lost")
        try:
            self.git.fetch()
            head = self.git.head(DRAFTS_BRANCH)
            if expected_head is not None:
                if head != expected_head:
                    raise RecheckFailed("revision_changed")
            else:
                last = self.ledger.get_meta("last_main_commit")
                if head is None or (last and head != last and not self._descends(last, head)):
                    raise RecheckFailed("main_rewritten")
            try:
                pkg = load_draft(self.git, head, binding.draft_id)
            except DraftRejected as exc:
                raise RecheckFailed("draft_invalid:" + exc.code) from None
            if pkg is None:
                raise RecheckFailed("draft_withdrawn")
            if pkg.content_hash != binding.content_hash:
                raise RecheckFailed("hash_changed")
            snap = self.snapshots.load(binding.content_hash)
            if (snap.blobs.get("text"), snap.blobs.get("media")) != (pkg.text_blob, pkg.media_blob):
                raise RecheckFailed("blob_changed")
            if snap.scheduled_at != pkg.scheduled_at:
                raise RecheckFailed("schedule_changed")
            results_head = self.git.head(RESULTS_BRANCH)
            if results_head is None and self.mode == LIVE:
                raise RecheckFailed("results_branch_missing")
            last_results = self.ledger.get_meta("last_results_commit")
            if results_head and last_results and last_results != results_head \
                    and not self._descends(last_results, results_head):
                raise RecheckFailed("results_branch_rewritten")
            if results_head and results_head != last_results and self._check_results(results_head) is None:
                # The branch moved since the last whole-branch check: re-verify all of it.
                raise RecheckFailed("results_inconsistent")
            existing = self.results.read(results_head, binding.draft_id)
            if existing and existing["state"] in BLOCKING_RESULT_STATES:
                raise RecheckFailed("already_published")
        except (GitError, ResultsError) as exc:
            raise RecheckFailed("git_unavailable:" + getattr(exc, "code", type(exc).__name__)) from None
        except SnapshotCorrupt:
            raise RecheckFailed("snapshot_corrupt") from None
        if self.mode == LIVE and verify_meta:
            try:
                self.publisher.verify_identity()
            except IdentityMismatch:
                raise RecheckFailed("meta_identity") from None
            except MetaUnavailable:
                raise RecheckFailed("meta_unavailable") from None
        self.audit.event("recheck_ok", stage=stage, attempt_id=attempt_id, draft_id=binding.draft_id,
                         content_sha256=binding.content_hash, source_commit=head)
        return head

    def _publish(self, card: Card) -> None:
        try:
            attempt_id = self.ledger.begin_attempt(card, self.mode)
        except LedgerRefusal as exc:
            self.audit.event("publish_refused", draft_id=card.draft_id, content_sha256=card.content_hash,
                             code=exc.code)
            self._say(f"⛔ {card.draft_id}: nepublicat ({exc.code}).")
            return
        self.audit.event("approval_received", attempt_id=attempt_id, draft_id=card.draft_id,
                         content_sha256=card.content_hash, source_commit=card.source_commit, mode=self.mode)
        self._execute(card, attempt_id, card.source_commit, "callback", scheduled=False)

    def _execute(self, binding, attempt_id: str, expected_head: str, first_stage: str, scheduled: bool) -> None:
        """Shared publication path. A failure before the first external mutation
        is `failed` (v1, immediate) or `cancelled` (scheduled: no result record)."""
        pre_meta = "cancelled" if scheduled else "failed"
        try:
            self._recheck(binding, attempt_id, first_stage, expected_head)
            snap = self.snapshots.load(binding.content_hash)
        except Exception as exc:  # noqa: BLE001 - nothing external happened yet: never leave the slot held
            code = self._failure_code(exc)
            self.ledger.finish_attempt(attempt_id, pre_meta, error="recheck:" + code)
            self.audit.event("publish_aborted", attempt_id=attempt_id, draft_id=binding.draft_id, code=code)
            if code == "revision_changed":
                self._invalidate("revision_changed_at_callback")
            if code == "snapshot_corrupt":
                self._fail_closed("snapshot_corrupt")
            self._say(f"⛔ {binding.draft_id}: nepublicat — {code}. Niciun apel Meta.")
            if not scheduled:
                self._write_result_if_live(attempt_id)
            return

        if self.mode == DRY_RUN:
            try:
                self._recheck(binding, attempt_id, "dry_run_final", expected_head)
            except Exception as exc:  # noqa: BLE001
                code = self._failure_code(exc)
                self.ledger.finish_attempt(attempt_id, pre_meta, error="recheck:" + code)
                self._say(f"⛔ DRY-RUN {binding.draft_id}: verificarea finală a eșuat — {code}.")
                return
            self.ledger.finish_attempt(attempt_id, "dry_run", error="dry_run_no_meta_call")
            self.audit.event("dry_run_publish_suppressed", attempt_id=attempt_id, draft_id=binding.draft_id,
                             content_sha256=binding.content_hash, platform=binding.platform, fmt=binding.fmt,
                             scheduled=scheduled)
            self._say(f"🧪 DRY-RUN {binding.draft_id}: aprobare validă, verificări finale OK; "
                      "NU s-a apelat Meta/R2 și nu s-a scris rezultat.")
            return

        def guard(stage: str) -> None:
            self._recheck(binding, attempt_id, stage, expected_head)
            self.ledger.mark_publishing(attempt_id)

        def progress(container_id: str, phase: str) -> None:
            self.ledger.record_progress(attempt_id, container_id, phase)

        try:
            result = self.publisher.publish(attempt_id, snap, guard, progress)
        except RecheckFailed as exc:
            # Raised by a guard before the next mutation: media_publish was not called.
            result = PublishResult("failed", error="recheck:" + exc.code)
        except LedgerRefusal as exc:
            result = PublishResult("failed", error="ledger:" + exc.code)
        except Exception as exc:  # noqa: BLE001 - cannot prove no effect once publishing
            state = self.ledger.attempt(attempt_id).state
            result = PublishResult("outcome_unknown" if state == "publishing" else "failed",
                                   error="internal:" + type(exc).__name__)
        if scheduled and result.state == "failed" and self.ledger.attempt(attempt_id).state == "approval_received":
            # The first guard refused: provably no Meta/R2 call, so not a publish outcome.
            self.ledger.finish_attempt(attempt_id, "cancelled", error=result.error)
            self.audit.event("publish_aborted", attempt_id=attempt_id, draft_id=binding.draft_id, code=result.error)
            self._say(f"⏹ {binding.draft_id}: programarea anulată la scadență — {result.error}. Niciun apel Meta.")
            return
        self.ledger.finish_attempt(attempt_id, result.state, meta_id=result.meta_id,
                                   container_id=result.container_id, permalink=result.permalink,
                                   error=result.error)
        self.audit.event("publish_" + result.state, attempt_id=attempt_id, draft_id=binding.draft_id,
                         content_sha256=binding.content_hash, meta_id=result.meta_id,
                         container_id=result.container_id, permalink=result.permalink, error=result.error)
        if result.state == "published":
            self._say(f"✅ {binding.draft_id} publicat. ID {result.meta_id or result.container_id} "
                      f"{result.permalink or ''}".strip())
        elif result.state == "failed":
            self._say(f"⛔ {binding.draft_id}: publicare eșuată ({result.error}). Fără retry automat.")
        else:
            self._say(f"⚠️ {binding.draft_id}: rezultat Meta AMBIGUU ({result.error}). Fără retry; "
                      "draft blocat până la reconciliere manuală.")
        for alert in result.alerts:
            self._say("⚠️ " + alert)
        self._write_result_if_live(attempt_id)

    def _write_result_if_live(self, attempt_id: str) -> None:
        if self.mode == LIVE:
            self._write_result(attempt_id)

    # ------------------------------------------------------------------- loop
    def reconcile_and_sweep(self) -> dict:
        """Operator `r2-sweep`: same whole-branch reconciliation gate as the service."""
        with self._lock:
            if self.temp_host is None:
                return {"refused": "no_r2_host"}
            try:
                self.git.fetch()
            except GitError as exc:
                return {"refused": "git_unavailable:" + str(exc)[:80]}
            head = self.git.head(DRAFTS_BRANCH)
            last = self.ledger.get_meta("last_main_commit")
            if head is None or (last and last != head and not self._descends(last, head)):
                return {"refused": "main_missing_or_rewritten"}
            blocking = self._check_results(self.git.head(RESULTS_BRANCH))
            if blocking is None:
                return {"refused": self.ledger.fail_closed_reason() or "results_unverified"}
            self._reconciled = True
            return self.temp_host.sweep(self.r2_ambiguous_max_age)

    def run_forever(self, poll_seconds: int, stop: threading.Event, sleep=time.sleep) -> None:
        self.startup()
        # Due slots fire from their own thread: never wait for a Telegram long poll or a Git poll interval.
        timer = threading.Thread(target=self._timer_loop, args=(stop,), name="poster-due-timer", daemon=True)
        timer.start()
        try:
            self._loop(poll_seconds, stop, sleep)
        finally:
            stop.set()
            self._timer_wake.set()
            timer.join(timeout=10)

    def _loop(self, poll_seconds: int, stop: threading.Event, sleep) -> None:
        next_poll = 0.0
        while not stop.is_set():
            if self.clock() >= next_poll:
                try:
                    self.poll_git()
                except Exception as exc:  # noqa: BLE001
                    self.audit.event("poll_failed", error=type(exc).__name__)
                # Until reconciled, retry sooner and leave Telegram updates queued.
                next_poll = self.clock() + (poll_seconds if self._reconciled else min(poll_seconds, 30))
            if not self._reconciled:
                try:
                    self.process_withdrawals_while_unreconciled()
                except Exception as exc:  # noqa: BLE001
                    self.audit.event("telegram_poll_failed", error=type(exc).__name__)
                sleep(5)
                continue
            try:
                self.process_updates(timeout=min(25, poll_seconds))
            except Exception as exc:  # noqa: BLE001
                self.audit.event("telegram_poll_failed", error=type(exc).__name__)
                sleep(5)
