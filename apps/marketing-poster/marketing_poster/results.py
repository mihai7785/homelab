"""Result records on `poster-results` only: published/<draft_id>.json.

No PR, no merge, no force. Each write is one commit whose only change is the
draft's result file, pushed as a fast-forward and read back by blob ID.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Optional, Tuple

from .canonical import git_blob_id
from .drafts import valid_draft_id
from .gitrepo import RESULTS_BRANCH, GitBackend, PushResult

MAX_RESULT_BYTES = 64 * 1024
RESULT_STATES = ("published", "failed", "outcome_unknown")


class ResultsError(Exception):
    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def result_path(draft_id: str) -> str:
    if not valid_draft_id(draft_id):
        raise ResultsError("invalid_draft_id")
    return f"published/{draft_id}.json"


def build_result(attempt, ledger_id: str) -> bytes:
    if attempt.state not in RESULT_STATES:
        raise ResultsError("not_a_result_state")
    record = {
        "schema": "focalabs-poster-result/v1",
        "draft_id": attempt.draft_id,
        "platform": attempt.platform,
        "format": attempt.fmt,
        "content_sha256": attempt.content_hash,
        "source_commit": attempt.source_commit,
        "state": attempt.state,
        "meta_id": attempt.meta_id,
        "container_id": attempt.container_id,
        "permalink": attempt.permalink,
        "error": attempt.error,
        "attempt_id": attempt.attempt_id,
        "ledger_id": ledger_id,
        "updated_at_utc": datetime.fromtimestamp(attempt.updated_at, timezone.utc).isoformat(timespec="seconds"),
    }
    return (json.dumps(record, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def parse_result(raw: bytes) -> dict:
    try:
        record = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise ResultsError("result_malformed") from None
    if not isinstance(record, dict) or record.get("state") not in RESULT_STATES:
        raise ResultsError("result_malformed")
    for key in ("draft_id", "attempt_id", "content_sha256", "platform", "format", "source_commit"):
        if not isinstance(record.get(key), str):
            raise ResultsError("result_malformed")
    return record


class ResultWriter:
    def __init__(self, git: GitBackend, audit, max_attempts: int = 3):
        self.git = git
        self.audit = audit
        self.max_attempts = max_attempts

    def read(self, commit: Optional[str], draft_id: str) -> Optional[dict]:
        if commit is None:
            return None
        entry = self.git.entry(commit, result_path(draft_id))
        if entry is None:
            return None
        if entry.type != "blob" or entry.mode != "100644":
            raise ResultsError("result_not_regular_file")
        return parse_result(self.git.read_blob(entry.oid, MAX_RESULT_BYTES))

    def write(self, draft_id: str, content: bytes) -> Tuple[str, str]:
        path = result_path(draft_id)
        new = parse_result(content)
        blob = git_blob_id(content)
        for _ in range(self.max_attempts):
            self.git.fetch()
            head = self.git.head(RESULTS_BRANCH)
            if head is None:
                raise ResultsError("results_branch_missing")
            existing_entry = self.git.entry(head, path)
            if existing_entry is not None:
                if existing_entry.oid == blob:
                    return head, blob  # already written and identical
                existing = self.read(head, draft_id)
                if existing["state"] == "published" and new["state"] != "published":
                    raise ResultsError("refuse_overwrite_published")
                if existing["attempt_id"] != new["attempt_id"] and existing["state"] != "failed":
                    raise ResultsError("conflicting_result_for_draft")
            commit = self.git.make_commit(head, path, content,
                                          f"poster: {new['state']} {draft_id}\n\nattempt {new['attempt_id']}")
            if self.git.parents(commit) != [head]:
                raise ResultsError("unexpected_parents")
            if self.git.changed_paths(head, commit) != [path]:
                raise ResultsError("commit_touches_other_paths")
            pushed = self.git.push(commit, RESULTS_BRANCH)
            if pushed is PushResult.REJECTED:
                self.audit.event("results_push_non_fast_forward", draft_id=draft_id)
                continue
            if pushed is not PushResult.OK:
                raise ResultsError("results_push_error")
            self._read_back(commit, path, blob, content)
            self.audit.event("result_written", draft_id=draft_id, state=new["state"], commit=commit, blob=blob)
            return commit, blob
        raise ResultsError("results_push_retries_exhausted")

    def _read_back(self, commit: str, path: str, blob: str, content: bytes) -> None:
        self.git.fetch()
        head = self.git.head(RESULTS_BRANCH)
        if head is None or (head != commit and not self.git.is_ancestor(commit, head)):
            raise ResultsError("readback_branch_mismatch")
        entry = self.git.entry(commit, path)
        if entry is None or entry.oid != blob or self.git.read_blob(entry.oid, MAX_RESULT_BYTES) != content:
            raise ResultsError("readback_blob_mismatch")
