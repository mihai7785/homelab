"""Loopback-only Linux gRPC lab agent. Read-only, unprivileged, no remote use."""
from __future__ import annotations

from concurrent import futures
from datetime import datetime, timezone
import os
import platform
import shutil
import signal
import socket
import threading

import grpc

from .config import require_loopback_address
from .rpc import lab_agent_pb2 as pb
from .rpc import lab_agent_pb2_grpc as rpc

DEFAULT_STREAM_SAMPLES = 60
MAX_STREAM_SAMPLES = 720
MAX_STREAM_SECONDS = 300
# Streams hold a worker each; keep workers free for the dashboard's unary calls.
MAX_CONCURRENT_STREAMS = 2


def read_meminfo(path: str = "/proc/meminfo") -> tuple[int, int]:
    """Return (MemTotal, MemAvailable) in bytes."""
    fields = {}
    with open(path, encoding="ascii") as stream:
        for line in stream:
            name, _, value = line.partition(":")
            if name in ("MemTotal", "MemAvailable"):
                fields[name] = int(value.split()[0]) * 1024
    return fields["MemTotal"], fields["MemAvailable"]


class LabAgent(rpc.LabAgentServicer):
    def __init__(self) -> None:
        self._stopping = threading.Event()
        self._streams = threading.BoundedSemaphore(MAX_CONCURRENT_STREAMS)

    def stop(self) -> None:
        self._stopping.set()

    def GetSystemInfo(self, request, context):
        total, _ = read_meminfo()
        return pb.SystemInfo(hostname=socket.gethostname(), os=platform.system(),
                             cpu_cores=os.cpu_count() or 0, total_ram_bytes=total)

    def GetResourceUsage(self, request, context):
        total, available = read_meminfo()
        root = shutil.disk_usage("/")
        return pb.ResourceUsage(
            cpu_load_1m=os.getloadavg()[0], total_ram_bytes=total,
            available_ram_bytes=available, root_total_bytes=root.total,
            root_free_bytes=root.free,
            observed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"))

    def StreamMetrics(self, request, context):
        interval = max(1, min(30, request.interval_seconds or 5))
        limit = min(MAX_STREAM_SAMPLES, request.max_samples or DEFAULT_STREAM_SAMPLES,
                    MAX_STREAM_SECONDS // interval + 1)
        if not self._streams.acquire(blocking=False):
            context.abort(grpc.StatusCode.RESOURCE_EXHAUSTED, "too many concurrent streams")
        try:
            for sent in range(limit):
                if not context.is_active() or self._stopping.is_set():
                    return
                yield self.GetResourceUsage(pb.Empty(), context)
                if sent + 1 == limit:
                    return
                # Sleep in 1 s slices so a cancelled client frees its worker quickly.
                for _ in range(interval):
                    if self._stopping.wait(1) or not context.is_active():
                        return
        finally:
            self._streams.release()


def build_server(address: str) -> tuple[grpc.Server, LabAgent, int]:
    """Bind a server (not started) to a loopback ``host:port``; port 0 picks one."""
    require_loopback_address(address)
    server = grpc.server(futures.ThreadPoolExecutor(max_workers=4, thread_name_prefix="hlcp-agent"),
                         maximum_concurrent_rpcs=8)
    servicer = LabAgent()
    rpc.add_LabAgentServicer_to_server(servicer, server)
    port = server.add_insecure_port(address)
    if port == 0:
        raise RuntimeError("cannot bind the agent address")
    return server, servicer, port


def serve(address: str) -> None:
    server, servicer, port = build_server(address)
    server.start()
    host = address.rpartition(":")[0]
    print(f"read-only lab agent on {host}:{port} (loopback only, Ctrl-C to stop)", flush=True)
    done = threading.Event()

    def _stop(*_):
        servicer.stop()
        server.stop(grace=1).wait()
        done.set()
    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)
    done.wait()
