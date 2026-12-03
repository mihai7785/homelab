"""Command line: service loop, explicit ledger bootstrap, reconciliation, simulation."""
from __future__ import annotations

import argparse
import fcntl
import json
import signal
import sys
import threading
from contextlib import contextmanager
from pathlib import Path

from .audit import AuditLog
from .config import LIVE, Config, ConfigError
from .ledger import Ledger, LedgerRefusal, LedgerUnavailable, migrate_v2_to_v3
from .results import ResultsError, parse_result


@contextmanager
def instance_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a") as fh:
        try:
            fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("another marketing-poster process holds the lock; stop it first") from None
        yield


def _paths(cfg: Config) -> dict:
    from .wiring import data_paths
    return data_paths(cfg.data_dir)


def cmd_run(cfg: Config, args) -> int:
    from .wiring import build_service
    cfg.require_service()
    paths = _paths(cfg)
    audit = AuditLog(paths["audit"])
    with instance_lock(paths["lock"]):
        try:
            poster = build_service(cfg, audit=audit)
        except LedgerUnavailable as exc:
            # Fail closed: never create or guess a ledger. Exit so the pod is visibly unhealthy.
            audit.event("ledger_unavailable", reason=str(exc))
            print(f"FAIL-CLOSED: {exc}. Reconcile, then run init-ledger explicitly.", file=sys.stderr)
            return 3
        stop = threading.Event()
        signal.signal(signal.SIGTERM, lambda *_: stop.set())
        signal.signal(signal.SIGINT, lambda *_: stop.set())
        poster.run_forever(cfg.poll_seconds, stop)
    return 0


def cmd_init_ledger(cfg: Config, args) -> int:
    if not args.confirm_new_ledger:
        print("Refusing: pass --confirm-new-ledger after reconciling poster-results/Telegram/Meta.", file=sys.stderr)
        return 2
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        ledger = Ledger.initialize(paths["ledger"])
        AuditLog(paths["audit"]).event("ledger_initialized", ledger_id=ledger.ledger_id)
        print(json.dumps(ledger.summary(), indent=2))
    return 0


def _ledger(cfg: Config) -> Ledger:
    return Ledger(_paths(cfg)["ledger"])


def cmd_status(cfg: Config, args) -> int:
    print(json.dumps({"mode": cfg.mode, **_ledger(cfg).summary()}, indent=2, sort_keys=True))
    return 0


def cmd_reconcile_draft(cfg: Config, args) -> int:
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        ledger = _ledger(cfg)
        try:
            attempt_id = ledger.resolve_unknown(args.draft_id, args.resolution, args.meta_id, args.note)
        except LedgerRefusal as exc:
            print(f"refused: {exc.code}", file=sys.stderr)
            return 2
        AuditLog(paths["audit"]).event("manual_reconciliation", draft_id=args.draft_id, attempt_id=attempt_id,
                                       resolution=args.resolution, meta_id=args.meta_id)
        print(f"reconciled {args.draft_id} attempt {attempt_id} as {args.resolution}; result rewritten on next poll")
    return 0


def cmd_import_results(cfg: Config, args) -> int:
    from .gitrepo import RESULTS_BRANCH
    from .results import MAX_RESULT_BYTES
    from .wiring import build_git
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        ledger = _ledger(cfg)
        audit = AuditLog(paths["audit"])
        git = build_git(cfg)
        git.fetch()
        head = git.head(RESULTS_BRANCH)
        if head is None:
            print("poster-results missing", file=sys.stderr)
            return 2
        imported = 0
        for entry in git.ls_tree(head, "published"):
            try:
                record = parse_result(git.read_blob(entry.oid, MAX_RESULT_BYTES))
            except ResultsError:
                print(f"malformed record {entry.name!r}; fix manually", file=sys.stderr)
                return 2
            try:
                if ledger.import_result(record):
                    imported += 1
                    audit.event("result_imported", draft_id=record["draft_id"], attempt_id=record["attempt_id"],
                                state=record["state"])
            except LedgerRefusal as exc:
                print(f"conflict for {record['draft_id']}: {exc.code}", file=sys.stderr)
                return 2
        print(f"imported {imported} record(s) from poster-results@{head[:12]}; "
              "review, then clear-fail-closed explicitly")
    return 0


def cmd_clear_fail_closed(cfg: Config, args) -> int:
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        ledger = _ledger(cfg)
        previous = ledger.fail_closed_reason()
        ledger.clear_fail_closed()
        AuditLog(paths["audit"]).event("fail_closed_cleared", previous=previous, operator_reason=args.reason)
        print(f"cleared fail-closed (was: {previous}); consistency checks run again on next poll")
    return 0


def cmd_allow_reissue(cfg: Config, args) -> int:
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        n = _ledger(cfg).allow_reissue(args.draft_id)
        AuditLog(paths["audit"]).event("reissue_allowed", draft_id=args.draft_id, attempts=n)
        print(f"{n} failed/dry-run attempt(s) for {args.draft_id} may receive a new card")
    return 0


def cmd_rearm_draft(cfg: Config, args) -> int:
    """Owner decision after a „Retrage”: the only way a withdrawn draft gets cards again."""
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        if not _ledger(cfg).rearm_withdrawn(args.draft_id):
            print(f"refused: {args.draft_id} is not withdrawn by the owner (other blocks need reconcile-draft)",
                  file=sys.stderr)
            return 2
        AuditLog(paths["audit"]).event("draft_rearmed", draft_id=args.draft_id, operator_reason=args.reason)
        print(f"{args.draft_id} rearmed; the next poll may issue a new card for its current version")
    return 0


def cmd_migrate_ledger(args) -> int:
    """Schema 2 -> 3 on an OFFLINE COPY. Never touches the source; never installs the result."""
    try:
        report = migrate_v2_to_v3(Path(args.source), Path(args.output), source_complete=args.source_complete)
    except LedgerUnavailable as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
    print(json.dumps(report, indent=2, sort_keys=True))
    print("migrated copy written; verify it, then install it only through the reviewed rollout plan")
    return 0


def cmd_r2_sweep(cfg: Config, args) -> int:
    from .wiring import build_service
    if cfg.mode != LIVE:
        print("R2 is used only in live mode; nothing to sweep in dry-run", file=sys.stderr)
        return 2
    cfg.require_service()
    paths = _paths(cfg)
    with instance_lock(paths["lock"]):
        poster = build_service(cfg, audit=AuditLog(paths["audit"]))
        poster.startup()  # interrupted attempts become outcome_unknown before any classification
        summary = poster.reconcile_and_sweep()
        print(json.dumps(summary))
    return 0 if "refused" not in summary else 3


def cmd_simulate(cfg, args) -> int:
    from .simulate import main
    return main(args.keep, args.verbose)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="marketing_poster")
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("run", help="long-poll Telegram and Git (DRY-RUN unless the live gate is configured)")
    p = sub.add_parser("init-ledger", help="create a NEW empty ledger (explicit operator action)")
    p.add_argument("--confirm-new-ledger", action="store_true")
    sub.add_parser("status")
    p = sub.add_parser("reconcile-draft", help="resolve an outcome_unknown draft after checking Meta")
    p.add_argument("draft_id")
    p.add_argument("--resolution", choices=["published", "failed"], required=True)
    p.add_argument("--meta-id")
    p.add_argument("--note", required=True)
    sub.add_parser("import-results", help="adopt poster-results records unknown to this ledger")
    p = sub.add_parser("clear-fail-closed")
    p.add_argument("--reason", required=True)
    p = sub.add_parser("allow-reissue")
    p.add_argument("draft_id")
    p = sub.add_parser("rearm-draft", help="lift an owner withdrawal („Retrage”) for one draft")
    p.add_argument("draft_id")
    p.add_argument("--reason", required=True)
    p = sub.add_parser("migrate-ledger", help="migrate an offline COPY of a schema-2 ledger to schema 3")
    p.add_argument("--source", required=True)
    p.add_argument("--output", required=True, help="new file; must not exist")
    p.add_argument("--source-complete", action="store_true",
                   help="assert the copy is complete although it has no -wal file "
                        "(service stopped cleanly, or copy made with sqlite3 .backup)")
    sub.add_parser("r2-sweep")
    p = sub.add_parser("simulate", help="offline DRY-RUN simulation with fakes")
    p.add_argument("--keep", help="keep the simulation directory here")
    p.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    if args.cmd == "simulate":
        return cmd_simulate(None, args)
    if args.cmd == "migrate-ledger":
        return cmd_migrate_ledger(args)
    try:
        cfg = Config.from_env()
    except ConfigError as exc:
        print(f"configuration error: {exc}", file=sys.stderr)
        return 2
    handlers = {"run": cmd_run, "init-ledger": cmd_init_ledger, "status": cmd_status,
                "reconcile-draft": cmd_reconcile_draft, "import-results": cmd_import_results,
                "clear-fail-closed": cmd_clear_fail_closed, "allow-reissue": cmd_allow_reissue,
                "rearm-draft": cmd_rearm_draft,
                "r2-sweep": cmd_r2_sweep}
    try:
        return handlers[args.cmd](cfg, args)
    except (LedgerUnavailable, ConfigError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 3
