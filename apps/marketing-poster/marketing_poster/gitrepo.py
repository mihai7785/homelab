"""Git access through a small injectable interface.

`SubprocessGit` keeps a bare mirror on the poster PVC, fetches only `main`
and `poster-results`, and can push to exactly one ref: refs/heads/poster-results,
never with force. Tests inject fakes or wrap this class to inject failures.
"""
from __future__ import annotations

import enum
import os
import shlex
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Protocol, Sequence

DRAFTS_BRANCH = "main"
RESULTS_BRANCH = "poster-results"
ALLOWED_PUSH_REF = "refs/heads/" + RESULTS_BRANCH
POSTER_IDENTITY = ("focalabs-marketing-poster", "marketing-poster@localhost.invalid")


class GitError(Exception):
    pass


class BlobTooLarge(GitError):
    pass


@dataclass(frozen=True)
class TreeEntry:
    mode: str
    type: str
    oid: str
    name: str
    size: Optional[int]


class PushResult(enum.Enum):
    OK = "ok"
    REJECTED = "rejected"
    ERROR = "error"


class GitBackend(Protocol):
    def fetch(self) -> None: ...
    def head(self, branch: str) -> Optional[str]: ...
    def is_ancestor(self, older: str, newer: str) -> bool: ...
    def entry(self, commit: str, path: str) -> Optional[TreeEntry]: ...
    def ls_tree(self, commit: str, path: str) -> List[TreeEntry]: ...
    def read_blob(self, oid: str, max_size: int) -> bytes: ...
    def make_commit(self, parent: str, path: str, content: bytes, message: str) -> str: ...
    def changed_paths(self, older: str, newer: str) -> List[str]: ...
    def parents(self, commit: str) -> List[str]: ...
    def push(self, commit: str, branch: str) -> PushResult: ...


class SubprocessGit:
    def __init__(
        self,
        git_dir: Path,
        remote_url: str,
        ssh_key_file: Optional[str] = None,
        known_hosts_file: Optional[str] = None,
        git_bin: str = "git",
        timeout: float = 120.0,
    ):
        self.git_dir = Path(git_dir)
        self.remote_url = remote_url
        self._ssh_key_file = ssh_key_file
        self._known_hosts = known_hosts_file
        self._git = git_bin
        self._timeout = timeout

    # -- plumbing -------------------------------------------------------
    def _env(self, extra: Optional[dict] = None) -> dict:
        env = {
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "HOME": str(self.git_dir.parent),
            "LC_ALL": "C",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": POSTER_IDENTITY[0],
            "GIT_AUTHOR_EMAIL": POSTER_IDENTITY[1],
            "GIT_COMMITTER_NAME": POSTER_IDENTITY[0],
            "GIT_COMMITTER_EMAIL": POSTER_IDENTITY[1],
        }
        if self._ssh_key_file:
            if not self._known_hosts:
                raise GitError("deploy key configured without pinned known_hosts")
            env["GIT_SSH_COMMAND"] = " ".join([
                "ssh", "-F", "/dev/null",
                "-i", shlex.quote(self._ssh_key_file),
                "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes",
                "-o", "StrictHostKeyChecking=yes",
                "-o", "UserKnownHostsFile=" + shlex.quote(self._known_hosts),
            ])
        if extra:
            env.update(extra)
        return env

    def _run(self, *args: str, input: Optional[bytes] = None, env: Optional[dict] = None,
             check: bool = True) -> subprocess.CompletedProcess:
        cmd = [self._git, "--git-dir", str(self.git_dir), *args]
        try:
            proc = subprocess.run(cmd, input=input, capture_output=True, env=self._env(env),
                                  timeout=self._timeout, check=False)
        except subprocess.TimeoutExpired:
            raise GitError(f"git {args[0]} timed out") from None
        if check and proc.returncode != 0:
            detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            raise GitError(f"git {args[0]} failed rc={proc.returncode}: {detail[0][:200]}")
        return proc

    def ensure_mirror(self) -> None:
        if not (self.git_dir / "HEAD").exists():
            self.git_dir.mkdir(parents=True, exist_ok=True)
            self._run("init", "--bare", "--quiet")
        self._run("config", "remote.origin.url", self.remote_url)

    # -- reads ----------------------------------------------------------
    def fetch(self) -> None:
        # The glob refspec makes poster-results optional; main is mandatory.
        self._run("fetch", "--quiet", "--prune", "--no-tags", "origin",
                  "+refs/heads/main:refs/remotes/origin/main",
                  "+refs/heads/poster-results*:refs/remotes/origin/poster-results*")

    def head(self, branch: str) -> Optional[str]:
        if branch not in (DRAFTS_BRANCH, RESULTS_BRANCH):
            raise GitError("unexpected branch")
        proc = self._run("rev-parse", "--verify", "--quiet", f"refs/remotes/origin/{branch}^{{commit}}",
                         check=False)
        out = proc.stdout.decode().strip()
        return out if proc.returncode == 0 and out else None

    def is_ancestor(self, older: str, newer: str) -> bool:
        proc = self._run("merge-base", "--is-ancestor", older, newer, check=False)
        if proc.returncode in (0, 1):
            return proc.returncode == 0
        raise GitError("merge-base failed")

    @staticmethod
    def _parse_ls_tree(raw: bytes) -> List[TreeEntry]:
        entries = []
        for record in raw.split(b"\0"):
            if not record:
                continue
            meta, _, name = record.partition(b"\t")
            mode, otype, oid, size = meta.decode().split()
            entries.append(TreeEntry(mode, otype, oid, name.decode("utf-8", "surrogateescape"),
                                     None if size == "-" else int(size)))
        return entries

    def entry(self, commit: str, path: str) -> Optional[TreeEntry]:
        proc = self._run("ls-tree", "-z", "-l", "--full-tree", commit, "--", path)
        found = [e for e in self._parse_ls_tree(proc.stdout) if e.name == path]
        return found[0] if found else None

    def ls_tree(self, commit: str, path: str) -> List[TreeEntry]:
        proc = self._run("ls-tree", "-z", "-l", "--full-tree", commit, "--", path.rstrip("/") + "/")
        prefix = path.rstrip("/") + "/"
        out = []
        for e in self._parse_ls_tree(proc.stdout):
            if not e.name.startswith(prefix):
                continue
            out.append(TreeEntry(e.mode, e.type, e.oid, e.name[len(prefix):], e.size))
        return out

    def read_blob(self, oid: str, max_size: int) -> bytes:
        size = int(self._run("cat-file", "-s", oid).stdout.decode().strip())
        if size > max_size:
            raise BlobTooLarge(f"blob exceeds {max_size} bytes")
        data = self._run("cat-file", "blob", oid).stdout
        if len(data) != size:
            raise GitError("short blob read")
        return data

    def parents(self, commit: str) -> List[str]:
        out = self._run("rev-list", "--parents", "-n", "1", commit).stdout.decode().split()
        return out[1:]

    def changed_paths(self, older: str, newer: str) -> List[str]:
        raw = self._run("diff-tree", "-r", "-z", "--no-commit-id", "--name-only", "--no-renames",
                        older, newer).stdout
        return [p.decode("utf-8", "surrogateescape") for p in raw.split(b"\0") if p]

    # -- writes (poster-results only) -------------------------------------
    def make_commit(self, parent: str, path: str, content: bytes, message: str) -> str:
        blob = self._run("hash-object", "-w", "--stdin", input=content).stdout.decode().strip()
        with tempfile.TemporaryDirectory(dir=str(self.git_dir)) as tmp:
            idx = {"GIT_INDEX_FILE": str(Path(tmp) / "index")}
            self._run("read-tree", parent, env=idx)
            self._run("update-index", "--add", "--cacheinfo", f"100644,{blob},{path}", env=idx)
            tree = self._run("write-tree", env=idx).stdout.decode().strip()
        return self._run("commit-tree", tree, "-p", parent, "-m", message).stdout.decode().strip()

    def push(self, commit: str, branch: str) -> PushResult:
        ref = "refs/heads/" + branch
        if ref != ALLOWED_PUSH_REF:
            raise GitError("refusing to push outside refs/heads/poster-results")
        # No leading '+': the remote must accept it as a fast-forward.
        proc = self._run("push", "--porcelain", "--no-verify", "origin", f"{commit}:{ALLOWED_PUSH_REF}",
                         check=False)
        text = (proc.stdout + proc.stderr).decode("utf-8", "replace")
        if proc.returncode == 0:
            return PushResult.OK
        if "[rejected]" in text or "non-fast-forward" in text or "fetch first" in text:
            return PushResult.REJECTED
        return PushResult.ERROR


def run_git(args: Sequence[str], cwd: Path, env: Optional[dict] = None) -> str:
    """Helper for fixtures/simulation that drive an ordinary working clone."""
    base = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(cwd),
        "LC_ALL": "C",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "fixture-agent",
        "GIT_AUTHOR_EMAIL": "agent@fixture.invalid",
        "GIT_COMMITTER_NAME": "fixture-agent",
        "GIT_COMMITTER_EMAIL": "agent@fixture.invalid",
    }
    if env:
        base.update(env)
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True, env=base, check=False)
    if proc.returncode != 0:
        raise GitError(f"fixture git {args[0]} failed: {proc.stderr.decode('utf-8', 'replace')[-300:]}")
    return proc.stdout.decode("utf-8", "replace")
