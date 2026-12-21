from pathlib import Path
import tempfile
import time
import unittest

import grpc

from homelab_control_plane import agent, sources
from homelab_control_plane.config import ConfigError, Settings
from homelab_control_plane.rpc import lab_agent_pb2 as pb
from homelab_control_plane.rpc import lab_agent_pb2_grpc as rpc
from homelab_control_plane.transport import SourceError


class GrpcContractTest(unittest.TestCase):
    """Real loopback server on an ephemeral port; stopped in tearDown."""

    def setUp(self):
        self.server, self.servicer, self.port = agent.build_server("127.0.0.1:0")
        self.server.start()
        self.channel = grpc.insecure_channel(f"127.0.0.1:{self.port}",
                                             options=[("grpc.enable_http_proxy", 0)])
        self.stub = rpc.LabAgentStub(self.channel)

    def tearDown(self):
        self.channel.close()
        self.servicer.stop()
        self.server.stop(grace=0).wait(timeout=5)

    def test_service_surface_is_read_only(self):
        methods = set(pb.DESCRIPTOR.services_by_name["LabAgent"].methods_by_name)
        self.assertEqual(methods, {"GetSystemInfo", "GetResourceUsage", "StreamMetrics"})

    def test_get_system_info(self):
        info = self.stub.GetSystemInfo(pb.Empty(), timeout=3)
        self.assertGreater(info.total_ram_bytes, 0)
        self.assertGreater(info.cpu_cores, 0)
        self.assertEqual(info.os, "Linux")

    def test_get_resource_usage(self):
        usage = self.stub.GetResourceUsage(pb.Empty(), timeout=3)
        self.assertGreater(usage.root_total_bytes, 0)
        self.assertLessEqual(usage.available_ram_bytes, usage.total_ram_bytes)
        self.assertTrue(usage.observed_at.endswith("+00:00"))

    def test_stream_metrics_is_bounded(self):
        start = time.monotonic()
        samples = list(self.stub.StreamMetrics(
            pb.MetricsRequest(interval_seconds=1, max_samples=2), timeout=10))
        self.assertEqual(len(samples), 2)
        self.assertTrue(all(s.observed_at for s in samples))
        self.assertLess(time.monotonic() - start, 5)

    def test_concurrent_streams_are_limited_and_unary_still_served(self):
        streams = [self.stub.StreamMetrics(pb.MetricsRequest(interval_seconds=30), timeout=10)
                   for _ in range(agent.MAX_CONCURRENT_STREAMS)]
        try:
            for stream in streams:
                next(stream)
            with self.assertRaises(grpc.RpcError) as ctx:
                next(self.stub.StreamMetrics(pb.MetricsRequest(interval_seconds=1), timeout=5))
            self.assertEqual(ctx.exception.code(), grpc.StatusCode.RESOURCE_EXHAUSTED)
            self.assertGreater(self.stub.GetSystemInfo(pb.Empty(), timeout=3).cpu_cores, 0)
        finally:
            for stream in streams:
                stream.cancel()

    def test_stream_cancel(self):
        stream = self.stub.StreamMetrics(pb.MetricsRequest(interval_seconds=30), timeout=10)
        self.assertTrue(next(stream).observed_at)
        stream.cancel()

    def test_dashboard_agent_reader(self):
        settings = Settings(mode="live", agent_address=f"127.0.0.1:{self.port}")
        result = sources.agent_live(settings)()
        self.assertEqual(result["status"], "ok")
        self.assertGreater(result["memory_total_mib"], 0)
        self.assertTrue(result["observed_at"])


class GrpcFailureTest(unittest.TestCase):
    def test_agent_not_running_is_coded_error(self):
        settings = Settings(mode="live", agent_address="127.0.0.1:1", rpc_timeout=1)
        start = time.monotonic()
        with self.assertRaises(SourceError) as ctx:
            sources.agent_live(settings)()
        self.assertIn(ctx.exception.code, ("rpc_unavailable", "rpc_deadline_exceeded"))
        self.assertLess(time.monotonic() - start, 5)

    def test_non_loopback_bind_refused(self):
        for address in ("0.0.0.0:0", "[::]:0", "192.0.2.1:0"):
            with self.assertRaises(ConfigError):
                agent.build_server(address)

    def test_meminfo_parser(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "meminfo"
            path.write_text("MemTotal:       2048 kB\nMemFree: 1 kB\nMemAvailable:   1024 kB\n")
            self.assertEqual(agent.read_meminfo(str(path)), (2048 * 1024, 1024 * 1024))


if __name__ == "__main__":
    unittest.main()
