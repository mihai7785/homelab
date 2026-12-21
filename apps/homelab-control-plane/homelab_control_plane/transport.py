"""Bounded subprocess transport. Fixed argv only; never a shell; stderr discarded."""
from __future__ import annotations

import json
import os
import selectors
import signal
import subprocess
import time
from typing import Any, Sequence

MAX_OUTPUT_BYTES = 32 * 1024 * 1024
_CHUNK = 64 * 1024


class SourceError(Exception):
    """A failure described only by a short fixed code, safe to show in the API.

    Raw stderr, exception text, hostnames and paths are never attached, because
    infrastructure tooling can echo tokens or private addresses.
    """

    def __init__(self, code: str):
        super().__init__(code)
        self.code = code


def _kill_group(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


def run_json(argv: Sequence[str], timeout: float, max_bytes: int = MAX_OUTPUT_BYTES) -> Any:
    """Run ``argv`` (a list, never a shell string) and parse its stdout as JSON.

    The child runs in its own session so a timeout kills grandchildren too
    (e.g. an ssh ProxyCommand); stdout is read incrementally and capped.
    """
    if isinstance(argv, (str, bytes)):
        raise TypeError("argv must be a sequence, not a shell string")
    deadline = time.monotonic() + timeout
    try:
        proc = subprocess.Popen(list(argv), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, shell=False, start_new_session=True)
    except FileNotFoundError:
        raise SourceError("not_installed") from None
    except OSError:
        raise SourceError("exec_failed") from None
    finished = False
    chunks: list[bytes] = []
    size = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise SourceError("timeout")
                if not selector.select(remaining):
                    continue
                chunk = os.read(proc.stdout.fileno(), _CHUNK)
                if not chunk:
                    break
                size += len(chunk)
                if size > max_bytes:
                    raise SourceError("output_too_large")
                chunks.append(chunk)
        try:
            returncode = proc.wait(timeout=max(0.0, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            raise SourceError("timeout") from None
        finished = True
    finally:
        if not finished:
            _kill_group(proc)
            proc.wait()
        proc.stdout.close()
    if returncode:
        raise SourceError("exit_nonzero")
    try:
        return json.loads(b"".join(chunks))
    except ValueError:
        raise SourceError("invalid_json") from None
