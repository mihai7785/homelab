"""Source readers: wire a transport (live command, gRPC or sample file) to a parser.

Each reader returns one source's data or raises ``SourceError``; the aggregator
turns failures into ``unknown``. Readers never take request input.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
import json
from pathlib import Path
from typing import Any, Callable

import grpc

from . import parse
from .config import Settings, require_loopback_address, validate_ssh_alias
from .rpc import lab_agent_pb2 as pb
from .rpc import lab_agent_pb2_grpc as rpc
from .transport import SourceError, run_json

Reader = Callable[[], dict]
SAMPLES = Path(__file__).parent / "samples"
PROXMOX_ENDPOINTS = ("nodes", "guests")
# Fixed remote command; no part of it comes from configuration or requests.
K8S_REMOTE_COMMAND = "sudo -n k3s kubectl get nodes,pods -A -o json --request-timeout=12s"
_GRPC_OPTIONS = [("grpc.enable_http_proxy", 0)]


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --- Proxmox -----------------------------------------------------------------

def build_proxmox(fetch: Callable[[str], Any]) -> dict:
    """Read both endpoints independently; one missing endpoint means ``partial``."""
    parsers = {"nodes": parse.proxmox_nodes, "guests": parse.proxmox_guests}
    data: dict[str, list | None] = {"nodes": None, "guests": None}
    errors: list[str] = []
    endpoint_count = 0
    pool = ThreadPoolExecutor(max_workers=len(PROXMOX_ENDPOINTS), thread_name_prefix="hlcp-pve")
    try:
        pending = {kind: pool.submit(fetch, kind) for kind in PROXMOX_ENDPOINTS}
        for kind, future in pending.items():
            try:
                items, incomplete, sources = parsers[kind](future.result())
            except SourceError as exc:
                errors.append(f"{kind}:{exc.code}")
                continue
            except Exception:  # noqa: BLE001 - never leak details
                errors.append(f"{kind}:internal_error")
                continue
            if not items and (incomplete or not sources):
                # Nothing answered (or no endpoint configured): not a real zero.
                errors.append(f"{kind}:no_data")
                continue
            data[kind] = items
            endpoint_count = max(endpoint_count, sources)
            if incomplete:
                errors.append(f"{kind}:incomplete")
    finally:
        pool.shutdown(wait=False, cancel_futures=True)
    if data["nodes"] is None and data["guests"] is None:
        raise SourceError("; ".join(errors))
    return {"status": "partial" if errors else "ok", "errors": errors,
            "nodes": data["nodes"], "guests": data["guests"],
            "endpoint_count": endpoint_count, "observed_at": utc_now()}


def proxmox_live(settings: Settings) -> Reader:
    def fetch(kind: str) -> Any:
        if kind not in PROXMOX_ENDPOINTS:
            raise SourceError("bad_endpoint")
        return run_json([settings.proxmox_python, str(settings.proxmox_helper), kind],
                        timeout=settings.proxmox_timeout)

    def read() -> dict:
        if not settings.proxmox_helper.is_file():
            raise SourceError("not_configured")
        result = build_proxmox(fetch)
        result["source"] = "pinned read-only Proxmox helper"
        return result
    return read


# --- Kubernetes --------------------------------------------------------------

def ssh_argv(alias: str) -> list[str]:
    return ["ssh", "-T",
            "-o", "BatchMode=yes", "-o", "StrictHostKeyChecking=yes",
            "-o", "ConnectTimeout=5", "-o", "ForwardAgent=no", "-o", "ForwardX11=no",
            "-o", "ClearAllForwardings=yes", "-o", "RequestTTY=no",
            "--", validate_ssh_alias(alias), K8S_REMOTE_COMMAND]


def build_kubernetes(doc: Any) -> dict:
    summary = parse.kubernetes(doc)
    incomplete = summary.pop("incomplete")
    return {"status": "partial" if incomplete else "ok",
            "errors": ["items:incomplete"] if incomplete else [],
            **summary, "observed_at": utc_now()}


def kubernetes_live(settings: Settings) -> Reader:
    def read() -> dict:
        if not settings.k8s_ssh_alias:
            raise SourceError("not_configured")
        result = build_kubernetes(run_json(ssh_argv(settings.k8s_ssh_alias),
                                           timeout=settings.k8s_timeout))
        result["source"] = "read-only kubectl get over strict SSH alias"
        return result
    return read


# --- Local gRPC agent --------------------------------------------------------

def agent_record(info: dict, usage: dict) -> dict:
    return {"status": "ok", "errors": [],
            "hostname": str(info["hostname"])[:128], "os": str(info["os"])[:64],
            "cpu_cores": int(info["cpu_cores"]),
            "memory_total_mib": round(int(info["total_ram_bytes"]) / parse.MIB),
            "memory_available_mib": round(int(usage["available_ram_bytes"]) / parse.MIB),
            "disk_free_mib": round(int(usage["root_free_bytes"]) / parse.MIB),
            "disk_total_mib": round(int(usage["root_total_bytes"]) / parse.MIB),
            "cpu_load_1m": round(float(usage["cpu_load_1m"]), 2),
            "observed_at": str(usage["observed_at"])[:40]}


def agent_live(settings: Settings) -> Reader:
    address = require_loopback_address(settings.agent_address)

    def read() -> dict:
        try:
            with grpc.insecure_channel(address, options=_GRPC_OPTIONS) as channel:
                stub = rpc.LabAgentStub(channel)
                info = stub.GetSystemInfo(pb.Empty(), timeout=settings.rpc_timeout)
                usage = stub.GetResourceUsage(pb.Empty(), timeout=settings.rpc_timeout)
        except grpc.RpcError as exc:
            code = exc.code() if callable(getattr(exc, "code", None)) else None
            raise SourceError(f"rpc_{code.name.lower()}" if code else "rpc_error") from None
        fields = ("hostname", "os", "cpu_cores", "total_ram_bytes")
        record = agent_record({f: getattr(info, f) for f in fields},
                              {f: getattr(usage, f) for f in (
                                  "cpu_load_1m", "available_ram_bytes", "root_free_bytes",
                                  "root_total_bytes", "observed_at")})
        record["source"] = "gRPC on loopback (plaintext, no auth)"
        return record
    return read


# --- Demo (offline sample data) ----------------------------------------------

def load_sample(name: str) -> Any:
    try:
        with open(SAMPLES / name, encoding="utf-8") as stream:
            return json.load(stream)
    except (OSError, ValueError):
        raise SourceError("sample_unreadable") from None


def _demo(reader: Reader) -> Reader:
    def read() -> dict:
        result = reader()
        result["source"] = "SAMPLE DATA (demo mode, fictional)"
        result["sample"] = True
        return result
    return read


def demo_readers() -> dict[str, Reader]:
    def agent() -> dict:
        doc = load_sample("agent.json")
        try:
            record = agent_record(doc["system_info"], doc["resource_usage"])
        except (KeyError, TypeError, ValueError):
            raise SourceError("unexpected_shape") from None
        record["observed_at"] = utc_now()
        return record
    return {
        "proxmox": _demo(lambda: build_proxmox(lambda kind: load_sample(f"proxmox_{kind}.json"))),
        "kubernetes": _demo(lambda: build_kubernetes(load_sample("kubernetes.json"))),
        "agent": _demo(agent),
    }


def live_readers(settings: Settings) -> dict[str, Reader]:
    return {"proxmox": proxmox_live(settings),
            "kubernetes": kubernetes_live(settings),
            "agent": agent_live(settings)}


def make_readers(settings: Settings) -> dict[str, Reader]:
    return demo_readers() if settings.mode == "demo" else live_readers(settings)
