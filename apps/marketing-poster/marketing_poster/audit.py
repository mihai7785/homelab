"""Durable, append-only JSONL audit without secrets or caption text."""
from __future__ import annotations

import json
import os
import re
import sys
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

# Keys whose values must never be written, whatever the caller passes.
_FORBIDDEN_KEYS = {"token", "caption", "text", "secret", "authorization", "callback_data",
                   "access_token", "password", "url", "image_url", "body"}
_REDACTIONS = [
    re.compile(r"\b\d{6,12}:[A-Za-z0-9_-]{30,}\b"),            # Telegram bot token
    re.compile(r"\bEA[A-Za-z0-9]{20,}\b"),                      # Meta access tokens
    re.compile(r"(?i)access_token=[^&\s\"']+"),
    re.compile(r"(?i)(authorization|signature|credential|x-amz-[a-z-]+)[=:]\s*[^\s,\"']+"),
    re.compile(r"/bot[^/\s]+/"),
]
MAX_STRING = 300
ROTATE_BYTES = 10 * 1024 * 1024
KEEP_ROTATIONS = 5


def redact(value: str) -> str:
    for pattern in _REDACTIONS:
        value = pattern.sub("[REDACTED]", value)
    return value[:MAX_STRING]


def _sanitize(value: Any, depth: int = 0) -> Any:
    if depth > 4:
        return "[depth]"
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if str(k).lower() in _FORBIDDEN_KEYS else _sanitize(v, depth + 1))
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_sanitize(v, depth + 1) for v in list(value)[:50]]
    if isinstance(value, bytes):
        return f"[{len(value)} bytes]"
    if isinstance(value, str):
        return redact(value)
    if value is None or isinstance(value, (bool, int, float)):
        return value
    return redact(repr(value))


class AuditLog:
    def __init__(self, path: Optional[Path], echo: bool = True, clock: Callable[[], float] = time.time):
        self.path = Path(path) if path else None
        self.echo = echo
        self.clock = clock
        self.events: List[Dict[str, Any]] = []  # in-memory copy for tests/simulation
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def event(self, kind: str, **fields: Any) -> Dict[str, Any]:
        record = {
            "ts": datetime.fromtimestamp(self.clock(), timezone.utc).isoformat(timespec="milliseconds"),
            "event_id": uuid.uuid4().hex,
            "event": kind,
        }
        record.update(_sanitize(fields))
        line = json.dumps(record, ensure_ascii=False, sort_keys=True)
        with self._lock:
            self.events.append(record)
            if self.path:
                self._rotate_if_needed()
                with open(self.path, "a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
                    os.fsync(fh.fileno())
            if self.echo:
                print(line, file=sys.stderr, flush=True)
        return record

    def _rotate_if_needed(self) -> None:
        try:
            if self.path.stat().st_size < ROTATE_BYTES:
                return
        except FileNotFoundError:
            return
        for i in range(KEEP_ROTATIONS - 1, 0, -1):
            older = self.path.with_name(f"{self.path.name}.{i}")
            if older.exists():
                older.replace(self.path.with_name(f"{self.path.name}.{i + 1}"))
        self.path.replace(self.path.with_name(f"{self.path.name}.1"))

    def kinds(self) -> List[str]:
        return [e["event"] for e in self.events]
