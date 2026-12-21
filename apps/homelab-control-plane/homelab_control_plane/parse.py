"""Pure parsers: raw helper/kubectl JSON in, minimal display records out.

No I/O here. Malformed items are skipped and flagged ``incomplete`` instead of
failing the whole source; a wrong top-level shape raises ``SourceError``.
Only allow-listed fields are copied, so Pod specs, env and annotations never
reach the API.
"""
from __future__ import annotations

from typing import Any

from .transport import SourceError

MIB = 1024 * 1024
_MAX_TEXT = 128


def _text(value: Any) -> str:
    if not isinstance(value, (str, int)) or isinstance(value, bool):
        raise ValueError("not text")
    return str(value)[:_MAX_TEXT]


def _envelope(doc: Any) -> tuple[list, bool, int]:
    """Proxmox helper output: ``{"items": [...], "errors": [...], "sources": [...]}``."""
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise SourceError("unexpected_shape")
    errors = doc.get("errors") or []
    sources = doc.get("sources") or []
    return doc["items"], bool(errors), len(sources) if isinstance(sources, list) else 0


def proxmox_nodes(doc: Any) -> tuple[list[dict], bool, int]:
    items, incomplete, source_count = _envelope(doc)
    nodes = []
    for item in items:
        try:
            memory = item.get("memory") or {}
            used, total = memory.get("used"), memory.get("total")
            ok_mem = all(isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0
                         for v in (used, total))
            nodes.append({
                "name": _text(item["node"]),
                "state": _text(item.get("status", "unknown")),
                "memory_used_mib": round(used / MIB) if ok_mem else None,
                "memory_total_mib": round(total / MIB) if ok_mem else None,
            })
            incomplete |= not ok_mem
        except (AttributeError, KeyError, TypeError, ValueError):
            incomplete = True
    return sorted(nodes, key=lambda n: n["name"]), incomplete, source_count


def proxmox_guests(doc: Any) -> tuple[list[dict], bool, int]:
    items, incomplete, source_count = _envelope(doc)
    guests = []
    for item in items:
        try:
            vmid = item["vmid"]
            if not isinstance(vmid, int) or isinstance(vmid, bool):
                vmid = int(_text(vmid))
            guests.append({
                "name": _text(item.get("name") or f"VM {vmid}"),
                "vmid": vmid,
                "node": _text(item["node"]),
                "kind": _text(item.get("kind", "unknown")),
                "state": _text(item.get("status", "unknown")),
            })
        except (AttributeError, KeyError, TypeError, ValueError):
            incomplete = True
    return sorted(guests, key=lambda g: (g["node"], g["vmid"])), incomplete, source_count


def _ready(status: dict) -> str:
    for cond in status.get("conditions") or []:
        if isinstance(cond, dict) and cond.get("type") == "Ready":
            value = cond.get("status")
            return value if value in ("True", "False") else "Unknown"
    return "Unknown"


def _pod_reason(status: dict) -> str | None:
    """First waiting/terminated container reason, e.g. ``CrashLoopBackOff``."""
    for container in status.get("containerStatuses") or []:
        if not isinstance(container, dict):
            continue
        state = container.get("state") or {}
        for key in ("waiting", "terminated"):
            reason = (state.get(key) or {}).get("reason")
            if isinstance(reason, str) and reason:
                return reason[:64]
    reason = status.get("reason")
    return reason[:64] if isinstance(reason, str) and reason else None


def kubernetes(doc: Any) -> dict:
    """Summarise a ``kubectl get nodes,pods -A -o json`` List."""
    if not isinstance(doc, dict) or not isinstance(doc.get("items"), list):
        raise SourceError("unexpected_shape")
    incomplete = False
    nodes, exceptions = [], []
    pods = completed = 0
    for item in doc["items"]:
        try:
            kind = item.get("kind")
            meta = item["metadata"]
            status = item.get("status") or {}
            if kind == "Node":
                labels = meta.get("labels") or {}
                roles = sorted(k.split("/", 1)[1] for k in labels
                               if k.startswith("node-role.kubernetes.io/") and "/" in k)
                nodes.append({"name": _text(meta["name"]), "ready": _ready(status),
                              "roles": [r[:32] for r in roles if r]})
            elif kind == "Pod":
                namespace, name = _text(meta["namespace"]), _text(meta["name"])
                phase = status.get("phase") if isinstance(status.get("phase"), str) else "Unknown"
                ready, reason = _ready(status), _pod_reason(status)
                pods += 1
                if phase == "Succeeded":
                    # Completed Jobs are never Ready; they are not exceptions.
                    completed += 1
                elif phase == "Failed" or ready != "True":
                    exceptions.append({"namespace": namespace, "name": name, "phase": phase[:32],
                                       "ready": ready, "reason": reason})
            else:
                incomplete = True
        except (AttributeError, KeyError, TypeError, ValueError):
            incomplete = True
    if not nodes:
        raise SourceError("no_nodes")
    return {
        "incomplete": incomplete,
        "nodes": sorted(nodes, key=lambda n: n["name"]),
        "pod_count": pods,
        "completed_pod_count": completed,
        "not_ready_pods": sorted(exceptions, key=lambda p: (p["namespace"], p["name"])),
    }
