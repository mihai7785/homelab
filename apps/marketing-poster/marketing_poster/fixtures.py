"""Offline fixtures: structural media samples and a local focalabs-marketing clone.

Used by tests and the `simulate` command only. Nothing here touches a network
remote: the "origin" is a local bare repository.
"""
from __future__ import annotations

import json
import os
import struct
import zlib
from pathlib import Path
from typing import Optional

from .gitrepo import run_git


def make_jpeg(width: int = 1080, height: int = 1350, payload: bytes = b"poster-fixture",
              components: int = 3) -> bytes:
    app0 = b"\xff\xe0" + (16).to_bytes(2, "big") + b"JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    comps = b"".join(bytes([i + 1, 0x11, 0]) for i in range(components))
    sof = (b"\xff\xc0" + (8 + 3 * components).to_bytes(2, "big") + bytes([8]) + height.to_bytes(2, "big")
           + width.to_bytes(2, "big") + bytes([components]) + comps)
    sos = (b"\xff\xda" + (6 + 2 * components).to_bytes(2, "big") + bytes([components])
           + b"".join(bytes([i + 1, 0]) for i in range(components)) + b"\x00\x3f\x00")
    return b"\xff\xd8" + app0 + sof + sos + payload.replace(b"\xff", b"\xfe") + b"\xff\xd9"


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def make_png(width: int = 4, height: int = 5) -> bytes:
    raw = b"".join(b"\x00" + b"\x80\x40\x20" * width for _ in range(height))
    return (b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0))
            + _png_chunk(b"IDAT", zlib.compress(raw)) + _png_chunk(b"IEND", b""))


def _box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def make_mp4(duration_seconds: float = 6.0, payload: bytes = b"reel-fixture-frames") -> bytes:
    ftyp = _box(b"ftyp", b"isom" + struct.pack(">I", 0x200) + b"isomiso2mp41")
    timescale = 1000
    mvhd = (b"\x00\x00\x00\x00" + struct.pack(">IIII", 0, 0, timescale, int(duration_seconds * timescale))
            + b"\x00\x01\x00\x00" + b"\x01\x00" + b"\x00" * 10 + b"\x00" * 36 + b"\x00" * 24 + struct.pack(">I", 2))
    return ftyp + _box(b"moov", _box(b"mvhd", mvhd)) + _box(b"mdat", payload)


class FixtureRepo:
    """A local bare 'origin' plus an agent-side working clone that writes drafts."""

    def __init__(self, root: Path):
        self.root = Path(root)
        self.remote = self.root / "focalabs-marketing.git"
        self.work = self.root / "agent-work"
        self.root.mkdir(parents=True, exist_ok=True)
        run_git(["init", "--bare", "--quiet", str(self.remote)], cwd=self.root)
        run_git(["--git-dir", str(self.remote), "symbolic-ref", "HEAD", "refs/heads/main"], cwd=self.root)
        self.work.mkdir()
        run_git(["init", "--quiet"], cwd=self.work)
        run_git(["symbolic-ref", "HEAD", "refs/heads/main"], cwd=self.work)
        run_git(["remote", "add", "origin", str(self.remote)], cwd=self.work)
        (self.work / "drafts").mkdir()
        (self.work / "drafts" / "README.md").write_text(
            "# Drafts\n\nmeta.json + text.md + media.png|media.mp4; status 'aprobat' is a hint only.\n")
        (self.work / "posts-log.md").write_text("# Posts log\n")
        self.commit_and_push("init drafts contract")

    def write_draft(self, draft_id: str, platform: str, fmt: str, text: bytes, media_name: str, media: bytes,
                    status: str = "aprobat", media_type: Optional[str] = None, meta: Optional[dict] = None,
                    raw_meta: Optional[bytes] = None, text_name: str = "text.md") -> Path:
        d = self.work / "drafts" / draft_id
        d.mkdir(parents=True, exist_ok=True)
        (d / text_name).write_bytes(text)
        media_path = d / media_name
        if media_path.is_symlink():
            media_path.unlink()
        media_path.write_bytes(media)
        if raw_meta is None:
            body = {"draft_id": draft_id, "platform": platform, "format": fmt, "status": status,
                    "text_file": text_name, "media_file": media_name,
                    "media_type": media_type or ("video" if fmt == "reel" else "image"),
                    "approved_by": "marketing-agent (hint only)", "metadata": {"campaign": "fixture"}}
            body.update(meta or {})
            raw_meta = json.dumps(body, ensure_ascii=False, indent=2).encode("utf-8")
        (d / "meta.json").write_bytes(raw_meta)
        (d / "visual.html").write_text("<script>never executed</script>")
        return d

    def symlink(self, draft_id: str, name: str, target: str) -> None:
        path = self.work / "drafts" / draft_id / name
        if path.exists() or path.is_symlink():
            path.unlink()
        os.symlink(target, path)

    def commit_and_push(self, message: str) -> str:
        run_git(["add", "-A"], cwd=self.work)
        run_git(["commit", "--quiet", "--allow-empty", "-m", message], cwd=self.work)
        run_git(["push", "--quiet", "origin", "HEAD:refs/heads/main"], cwd=self.work)
        return self.remote_head("main")

    def force_push_rewrite(self, message: str) -> str:
        run_git(["commit", "--quiet", "--amend", "--allow-empty", "-m", message], cwd=self.work)
        run_git(["push", "--quiet", "--force", "origin", "HEAD:refs/heads/main"], cwd=self.work)
        return self.remote_head("main")

    def create_results_branch(self) -> str:
        run_git(["push", "--quiet", "origin", "HEAD:refs/heads/poster-results"], cwd=self.work)
        return self.remote_head("poster-results")

    def remote_head(self, branch: str) -> Optional[str]:
        try:
            return run_git(["--git-dir", str(self.remote), "rev-parse", "--verify", "--quiet",
                            f"refs/heads/{branch}"], cwd=self.root).strip() or None
        except Exception:  # noqa: BLE001
            return None

    def remote_refs(self) -> dict:
        out = run_git(["--git-dir", str(self.remote), "for-each-ref", "--format=%(refname) %(objectname)"],
                      cwd=self.root)
        return dict(line.split(" ", 1) for line in out.strip().splitlines() if line)

    def remote_file(self, branch: str, path: str) -> Optional[bytes]:
        try:
            return run_git(["--git-dir", str(self.remote), "show", f"refs/heads/{branch}:{path}"],
                           cwd=self.root).encode("utf-8")
        except Exception:  # noqa: BLE001
            return None

    def remote_changed_paths(self, older: str, newer: str) -> list:
        out = run_git(["--git-dir", str(self.remote), "diff", "--name-only", older, newer], cwd=self.root)
        return [p for p in out.splitlines() if p]

    def push_foreign_result(self, draft_id: str, record: dict) -> str:
        """Simulate a result written by a ledger this poster does not have."""
        tmp = self.root / "results-work"
        if not tmp.exists():
            run_git(["clone", "--quiet", "--branch", "poster-results", str(self.remote), str(tmp)], cwd=self.root)
        else:
            run_git(["pull", "--quiet", "--ff-only"], cwd=tmp)
        (tmp / "published").mkdir(exist_ok=True)
        (tmp / "published" / f"{draft_id}.json").write_text(json.dumps(record))
        run_git(["add", "-A"], cwd=tmp)
        run_git(["commit", "--quiet", "-m", "foreign result"], cwd=tmp)
        run_git(["push", "--quiet", "origin", "HEAD:refs/heads/poster-results"], cwd=tmp)
        return self.remote_head("poster-results")
