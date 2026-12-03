"""Immutable, content-addressed snapshots of the exact bytes shown on a card.

Publication reads these files, never a mutable worktree, and re-verifies the
canonical hash on every load.
"""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

from .canonical import content_hash_v2, git_blob_id
from .schedule import ScheduleError, parse_scheduled_at

_HASH_RE = re.compile(r"^[0-9a-f]{64}$")


class SnapshotCorrupt(Exception):
    pass


@dataclass(frozen=True)
class Snapshot:
    content_hash: str
    draft_id: str
    platform: str
    fmt: str
    media_file: str
    media_mime: str
    source_commit: str
    blobs: dict
    text: bytes = field(repr=False)
    media: bytes = field(repr=False)
    scheduled_at: Optional[str] = None
    scheduled_utc: Optional[float] = None

    @property
    def caption(self) -> str:
        return self.text.decode("utf-8")


class SnapshotStore:
    def __init__(self, root: Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)

    def _dir(self, h: str) -> Path:
        if not _HASH_RE.match(h):
            raise SnapshotCorrupt("invalid hash")
        return self.root / h

    @staticmethod
    def _write(path: Path, data: bytes) -> None:
        tmp = path.with_name(path.name + ".tmp")
        if tmp.exists():
            tmp.unlink()  # read-only leftover of an interrupted write
        with open(tmp, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o444)
        os.replace(tmp, path)

    def put(self, pkg) -> None:
        d = self._dir(pkg.content_hash)
        if (d / "manifest.json").exists():
            snap = self.load(pkg.content_hash)
            # meta.json is not part of H (it may change without changing the
            # approved bytes); text/media blobs are fully determined by H.
            if (snap.blobs.get("text"), snap.blobs.get("media")) != (pkg.text_blob, pkg.media_blob) \
                    or snap.scheduled_at != pkg.scheduled_at:
                raise SnapshotCorrupt("blob mismatch for existing snapshot")
            return
        d.mkdir(parents=True, exist_ok=True)
        self._write(d / "text.bin", pkg.text)
        self._write(d / "media.bin", pkg.media)
        manifest = {
            "content_hash": pkg.content_hash, "draft_id": pkg.draft_id, "platform": pkg.platform,
            "format": pkg.fmt, "media_file": pkg.media_file, "media_mime": pkg.media_info.mime,
            "source_commit": pkg.source_commit, "blobs": pkg.blob_ids(),
            "scheduled_at": pkg.scheduled_at, "scheduled_utc": pkg.scheduled_utc,
        }
        self._write(d / "manifest.json", json.dumps(manifest, sort_keys=True).encode())

    def load(self, h: str) -> Snapshot:
        d = self._dir(h)
        try:
            manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
            text = (d / "text.bin").read_bytes()
            media = (d / "media.bin").read_bytes()
            scheduled_at = manifest["scheduled_at"]  # a v1 manifest has no key: unreadable for v2
            recomputed = content_hash_v2(manifest["draft_id"], manifest["platform"], manifest["format"],
                                         manifest["media_file"], scheduled_at, text, media)
            # The UTC instant is recomputed from the bound string, never trusted from the file.
            scheduled_utc = None if scheduled_at is None else parse_scheduled_at(scheduled_at).utc
            blobs = manifest["blobs"]
            snap = Snapshot(h, manifest["draft_id"], manifest["platform"], manifest["format"],
                            manifest["media_file"], manifest["media_mime"], manifest["source_commit"],
                            dict(blobs), text, media, scheduled_at, scheduled_utc)
        except (OSError, ValueError, KeyError, TypeError, AttributeError, ScheduleError):
            raise SnapshotCorrupt("snapshot unreadable") from None
        if manifest.get("scheduled_utc") != scheduled_utc:
            raise SnapshotCorrupt("snapshot schedule mismatch")
        if recomputed != h or manifest.get("content_hash") != h:
            raise SnapshotCorrupt("snapshot hash mismatch")
        if git_blob_id(text) != snap.blobs.get("text") or git_blob_id(media) != snap.blobs.get("media"):
            raise SnapshotCorrupt("snapshot blob mismatch")
        return snap
