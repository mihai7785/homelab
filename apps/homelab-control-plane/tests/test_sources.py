import json
from pathlib import Path
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

from homelab_control_plane import sources
from homelab_control_plane.aggregate import collect
from homelab_control_plane.config import ConfigError, Settings
from homelab_control_plane.transport import SourceError, run_json

from .helpers import SECRET, k8s_node, pve_doc, pve_node

PY = sys.executable


class TransportTest(unittest.TestCase):
    def test_parses_stdout_json(self):
        self.assertEqual(run_json([PY, "-c", "print('{\"a\": 1}')"], timeout=10), {"a": 1})

    def test_nonzero_exit_hides_stderr(self):
        code = f"import sys; sys.stderr.write({SECRET!r}); print({SECRET!r}); sys.exit(3)"
        with self.assertRaises(SourceError) as ctx:
            run_json([PY, "-c", code], timeout=10)
        self.assertEqual(ctx.exception.code, "exit_nonzero")
        self.assertNotIn(SECRET, str(ctx.exception))

    def test_timeout_is_bounded(self):
        start = time.monotonic()
        with self.assertRaises(SourceError) as ctx:
            run_json([PY, "-c", "import time; time.sleep(30)"], timeout=0.5)
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertLess(time.monotonic() - start, 10)

    def test_invalid_json_and_missing_binary(self):
        with self.assertRaises(SourceError) as ctx:
            run_json([PY, "-c", f"print({SECRET!r})"], timeout=10)
        self.assertEqual(ctx.exception.code, "invalid_json")
        with self.assertRaises(SourceError) as ctx:
            run_json(["/nonexistent/hlcp-binary"], timeout=1)
        self.assertEqual(ctx.exception.code, "not_installed")

    def test_output_cap_kills_child(self):
        start = time.monotonic()
        with self.assertRaises(SourceError) as ctx:
            run_json([PY, "-c", "import sys,time; sys.stdout.write('x'*4096); sys.stdout.flush(); "
                                "time.sleep(30)"], timeout=10, max_bytes=1024)
        self.assertEqual(ctx.exception.code, "output_too_large")
        self.assertLess(time.monotonic() - start, 5)

    def test_timeout_kills_grandchild_holding_stdout(self):
        code = ("import subprocess,sys,time; "
                f"subprocess.Popen([{PY!r}, '-c', 'import time; time.sleep(30)']); time.sleep(30)")
        start = time.monotonic()
        with self.assertRaises(SourceError) as ctx:
            run_json([PY, "-c", code], timeout=0.5)
        self.assertEqual(ctx.exception.code, "timeout")
        self.assertLess(time.monotonic() - start, 5)

    def test_shell_strings_rejected(self):
        with self.assertRaises(TypeError):
            run_json("echo {}", timeout=1)


class ProxmoxSourceTest(unittest.TestCase):
    def test_one_failed_endpoint_is_partial(self):
        def fetch(kind):
            if kind == "guests":
                raise SourceError("timeout")
            return pve_doc([pve_node()])
        result = sources.build_proxmox(fetch)
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["errors"], ["guests:timeout"])
        self.assertIsNone(result["guests"])  # not an empty list: no misleading zero
        self.assertEqual(len(result["nodes"]), 1)

    def test_helper_reported_errors_are_partial(self):
        result = sources.build_proxmox(
            lambda kind: pve_doc([pve_node()], errors=["x"]) if kind == "nodes" else pve_doc([]))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["errors"], ["nodes:incomplete"])
        self.assertEqual(result["guests"], [])  # endpoint answered: a real zero

    def test_empty_reply_with_errors_is_not_a_zero(self):
        result = sources.build_proxmox(
            lambda kind: pve_doc([], errors=["x"]) if kind == "nodes"
            else pve_doc([{"node": "pve-a", "vmid": 100, "kind": "qemu", "status": "running"}]))
        self.assertEqual(result["errors"], ["nodes:no_data"])
        self.assertEqual(len(result["guests"]), 1)
        self.assertIsNone(result["nodes"])

    def test_all_endpoints_empty_or_unconfigured_is_unknown(self):
        for doc in (pve_doc([], errors=["down"]), pve_doc([], sources=())):
            with self.assertRaises(SourceError) as ctx:
                sources.build_proxmox(lambda kind, doc=doc: doc)
            self.assertEqual(ctx.exception.code, "nodes:no_data; guests:no_data")

    def test_complete_is_ok(self):
        result = sources.build_proxmox(lambda kind: pve_doc([pve_node()] if kind == "nodes" else []))
        self.assertEqual((result["status"], result["errors"]), ("ok", []))

    def test_both_endpoints_failing_raises(self):
        def fetch(kind):
            raise RuntimeError(SECRET)
        with self.assertRaises(SourceError) as ctx:
            sources.build_proxmox(fetch)
        self.assertEqual(ctx.exception.code, "nodes:internal_error; guests:internal_error")

    def test_live_helper_absent_is_not_configured(self):
        settings = Settings(mode="live", proxmox_helper=Path("/nonexistent/helper.py"))
        with self.assertRaises(SourceError) as ctx:
            sources.proxmox_live(settings)()
        self.assertEqual(ctx.exception.code, "not_configured")

    def test_live_helper_invoked_with_fixed_argv(self):
        with tempfile.TemporaryDirectory() as tmp:
            helper = Path(tmp) / "helper.py"
            doc = pve_doc([pve_node()])
            helper.write_text(
                "import json, sys\n"
                f"doc = {json.dumps(doc)!r}\n"
                "if sys.argv[1:] == ['nodes']: print(doc)\n"
                "elif sys.argv[1:] == ['guests']: print(json.dumps({'items': [], 'sources': ['s']}))\n"
                "else: sys.exit(9)\n")
            settings = Settings(mode="live", proxmox_helper=helper, proxmox_python=PY)
            result = sources.proxmox_live(settings)()
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["nodes"][0]["name"], "pve-a")


class KubernetesSourceTest(unittest.TestCase):
    def test_ssh_argv_is_strict_and_fixed(self):
        argv = sources.ssh_argv("k3s-server-01")
        self.assertIn("BatchMode=yes", argv)
        self.assertIn("StrictHostKeyChecking=yes", argv)
        self.assertEqual(argv[-3:], ["--", "k3s-server-01", sources.K8S_REMOTE_COMMAND])
        self.assertNotIn("apply", sources.K8S_REMOTE_COMMAND)

    def test_option_like_or_shell_aliases_rejected(self):
        for alias in ("-oProxyCommand=x", "host;id", "a b", "", "$(id)", "user@host"):
            with self.assertRaises(ConfigError):
                sources.ssh_argv(alias)
            with self.assertRaises(ConfigError):
                Settings(mode="live", k8s_ssh_alias=alias or "-")

    def test_unconfigured_alias_never_runs_ssh(self):
        with patch.object(sources, "run_json") as run:
            with self.assertRaises(SourceError) as ctx:
                sources.kubernetes_live(Settings(mode="live"))()
        run.assert_not_called()
        self.assertEqual(ctx.exception.code, "not_configured")

    def test_live_reader_parses_output(self):
        settings = Settings(mode="live", k8s_ssh_alias="k3s-server-01")
        with patch.object(sources, "run_json", return_value={"items": [k8s_node("n1"), 5]}) as run:
            result = sources.kubernetes_live(settings)()
        self.assertEqual(run.call_args.args[0], sources.ssh_argv("k3s-server-01"))
        self.assertEqual(result["status"], "partial")
        self.assertEqual(result["nodes"][0]["ready"], "True")


class AggregateTest(unittest.TestCase):
    def test_failures_are_isolated_and_sanitised(self):
        def boom():
            raise RuntimeError(SECRET)

        def coded():
            raise SourceError("timeout")
        ok = lambda: {"status": "ok", "errors": [], "observed_at": "t"}  # noqa: E731
        with self.assertLogs("homelab_control_plane.aggregate", "INFO") as logs:
            result = collect({"a": boom, "b": ok, "c": coded}, deadline=5, mode="live")
        s = result["sources"]
        self.assertEqual(s["a"], {**s["a"], "status": "unknown", "error": "internal_error",
                                  "observed_at": None})
        self.assertEqual(s["b"]["status"], "ok")
        self.assertEqual(s["c"]["error"], "timeout")
        self.assertTrue(all("checked_at" in v for v in s.values()))
        self.assertNotIn(SECRET, json.dumps(result) + "".join(logs.output))
        self.assertFalse(result["sample_data"])

    def test_deadline_bounds_a_hung_source(self):
        def slow():
            time.sleep(3)
            return {"status": "ok"}
        start = time.monotonic()
        result = collect({"slow": slow, "fast": lambda: {"status": "ok"}}, deadline=0.3, mode="live")
        self.assertLess(time.monotonic() - start, 2)
        self.assertEqual(result["sources"]["slow"]["error"], "deadline_exceeded")
        self.assertEqual(result["sources"]["fast"]["status"], "ok")

    def test_invalid_result_is_unknown(self):
        result = collect({"x": lambda: {"status": "healthy"}}, deadline=1, mode="live")
        self.assertEqual(result["sources"]["x"]["error"], "invalid_result")

    def test_live_on_host_without_dependencies_is_all_unknown(self):
        settings = Settings(mode="live", proxmox_helper=Path("/nonexistent/h.py"),
                            agent_address="127.0.0.1:1", rpc_timeout=0.5)
        result = collect(sources.make_readers(settings), deadline=5, mode="live")
        statuses = {k: v["status"] for k, v in result["sources"].items()}
        self.assertEqual(statuses, {"proxmox": "unknown", "kubernetes": "unknown", "agent": "unknown"})
        for value in result["sources"].values():
            self.assertNotIn("nodes", value)
            self.assertNotIn("pod_count", value)


class ConfigTest(unittest.TestCase):
    def test_remote_agent_rejected(self):
        for address in ("10.0.0.5:50051", "example.com:50051", "0.0.0.0:50051", "nohost"):
            with self.assertRaises(ConfigError):
                Settings(agent_address=address)
        Settings(agent_address="[::1]:50051")

    def test_mode_validated(self):
        with self.assertRaises(ConfigError):
            Settings(mode="prod")

    def test_env_defaults_to_demo_without_alias(self):
        with patch.dict("os.environ", {}, clear=True):
            settings = Settings.from_env()
        self.assertEqual(settings.mode, "demo")
        self.assertIsNone(settings.k8s_ssh_alias)


if __name__ == "__main__":
    unittest.main()
