import json
from pathlib import Path
import re
import unittest

from fastapi.testclient import TestClient

from homelab_control_plane import sources
from homelab_control_plane.config import Settings
from homelab_control_plane.web import create_app

from .helpers import SECRET

SAMPLES = Path(sources.__file__).parent / "samples"


def client(app):
    return TestClient(app, base_url="http://127.0.0.1")


class DemoModeTest(unittest.TestCase):
    def setUp(self):
        self.client = client(create_app(Settings(mode="demo")))

    def test_overview_is_marked_sample(self):
        data = self.client.get("/api/overview").json()
        self.assertEqual(data["mode"], "demo")
        self.assertTrue(data["sample_data"])
        for name, src in data["sources"].items():
            self.assertTrue(src["sample"], name)
            self.assertIn("SAMPLE", src["source"])
            self.assertTrue(src["observed_at"])
            self.assertTrue(src["checked_at"])

    def test_demo_exercises_partial_readiness_and_exceptions(self):
        s = self.client.get("/api/overview").json()["sources"]
        self.assertEqual(s["proxmox"]["status"], "partial")
        self.assertEqual(s["proxmox"]["errors"], ["nodes:incomplete"])
        self.assertEqual(len(s["proxmox"]["guests"]), 7)
        self.assertEqual(s["kubernetes"]["status"], "ok")
        self.assertEqual(len(s["kubernetes"]["nodes"]), 4)
        self.assertEqual([n["ready"] for n in s["kubernetes"]["nodes"]].count("True"), 3)
        reasons = {p["reason"] for p in s["kubernetes"]["not_ready_pods"]}
        self.assertEqual(reasons, {"CrashLoopBackOff", "ImagePullBackOff"})
        self.assertEqual(s["kubernetes"]["completed_pod_count"], 1)
        self.assertEqual(s["agent"]["hostname"], "demo-agent-host")

    def test_demo_never_touches_live_transports(self):
        from unittest.mock import patch
        with patch.object(sources, "run_json", side_effect=AssertionError("live call")), \
             patch.object(sources.grpc, "insecure_channel", side_effect=AssertionError("live call")):
            data = client(create_app(Settings(mode="demo"))).get("/api/overview").json()
        self.assertTrue(all(v["status"] != "unknown" for v in data["sources"].values()))

    def test_samples_are_marked_and_fictional(self):
        for path in SAMPLES.glob("*.json"):
            doc = json.loads(path.read_text())
            self.assertIn("DEMO DATA", doc["_sample"], path.name)
            text = path.read_text()
            self.assertIsNone(re.search(r"\b\d{1,3}(\.\d{1,3}){3}\b", text), path.name)
            self.assertNotRegex(text.lower(), r"password|token|secret|bearer|private key")


class WebSurfaceTest(unittest.TestCase):
    def setUp(self):
        self.calls = 0

        def counting():
            self.calls += 1
            return {"status": "ok", "errors": [], "observed_at": "t"}

        def leaky():
            raise RuntimeError(SECRET)
        self.app = create_app(Settings(mode="live"), readers={"proxmox": counting, "kubernetes": leaky})
        self.client = client(self.app)

    def test_index_and_static_with_csp(self):
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Homelab overview", page.text)
        csp = page.headers["content-security-policy"]
        self.assertIn("script-src 'self'", csp)
        self.assertNotIn("unsafe-inline", csp)
        self.assertNotIn("<script>", page.text)  # no inline script under the CSP
        self.assertNotIn("style=", page.text)
        for asset in ("/static/app.js", "/static/app.css"):
            self.assertEqual(self.client.get(asset).status_code, 200, asset)

    def test_failing_source_unknown_without_leak_and_cached(self):
        first = self.client.get("/api/overview")
        self.assertEqual(first.headers["cache-control"], "no-store")
        data = first.json()
        self.assertEqual(data["sources"]["kubernetes"]["status"], "unknown")
        self.assertEqual(data["sources"]["proxmox"]["status"], "ok")
        self.assertNotIn(SECRET, first.text)
        self.assertNotIn("stderr", first.text)
        self.client.get("/api/overview")
        self.assertEqual(self.calls, 1)

    def test_no_write_methods_or_docs(self):
        for method in ("post", "put", "patch", "delete"):
            for path in ("/api/overview", "/"):
                self.assertEqual(getattr(self.client, method)(path).status_code, 405, (method, path))
        for path in ("/docs", "/redoc", "/openapi.json", "/api/exec", "/api/jobs"):
            self.assertEqual(self.client.get(path).status_code, 404, path)
        for route in self.app.routes:
            self.assertTrue(set(getattr(route, "methods", None) or {"GET"}) <= {"GET", "HEAD"}, route)

    def test_foreign_host_header_rejected(self):
        resp = TestClient(self.app, base_url="http://evil.example").get("/api/overview")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(self.calls, 0)

    def test_healthz_is_liveness_only(self):
        self.assertEqual(self.client.get("/api/healthz").json(), {"status": "alive", "mode": "live"})


if __name__ == "__main__":
    unittest.main()
