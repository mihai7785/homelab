"""Run every source independently under one deadline; failures become ``unknown``."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeout
import logging
import time
from typing import Mapping

from .sources import Reader, utc_now
from .transport import SourceError

log = logging.getLogger(__name__)


def unknown(code: str) -> dict:
    """An unavailable source: no counts, no data, only a fixed error code."""
    return {"status": "unknown", "error": code, "errors": [code], "observed_at": None}


def collect(readers: Mapping[str, Reader], deadline: float, mode: str) -> dict:
    checked_at = utc_now()
    results: dict[str, dict] = {}
    pool = ThreadPoolExecutor(max_workers=max(1, len(readers)), thread_name_prefix="hlcp-src")
    try:
        pending = {name: pool.submit(fn) for name, fn in readers.items()}
        end = time.monotonic() + deadline
        for name, future in pending.items():
            try:
                result = future.result(timeout=max(0.0, end - time.monotonic()))
                if not isinstance(result, dict) or result.get("status") not in ("ok", "partial"):
                    raise SourceError("invalid_result")
            except FutureTimeout:
                result = unknown("deadline_exceeded")
            except SourceError as exc:
                result = unknown(exc.code)
            except Exception as exc:  # noqa: BLE001 - details may contain secrets
                log.warning("source %s failed: %s", name, type(exc).__name__)
                result = unknown("internal_error")
            if result["status"] == "unknown":
                log.info("source %s unknown: %s", name, result["error"])
            result["checked_at"] = checked_at
            results[name] = result
    finally:
        # Do not block on a hung reader; its subprocess/RPC has its own timeout.
        pool.shutdown(wait=False, cancel_futures=True)
    return {"mode": mode, "sample_data": mode == "demo",
            "generated_at": utc_now(), "sources": results}
