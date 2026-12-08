"""Contract checks for the *.7go.dev ingress aliases.

Run: python3 -m unittest discover -s tests/gitops
Needs PyYAML. Optional rendered check: set HELM_BIN and KPS_CHART (path to a
kube-prometheus-stack 65.x chart .tgz) to also validate `helm template` output.

Model: NPM terminates client TLS with its own wildcard cert and forwards plain
HTTP to Traefik :80 (entryPoint `web`) preserving Host. So 7go.dev routes must
live on `web` without redirect middleware (redirecting would loop through NPM),
and no 7go.dev name may reach a cert-manager Certificate or Ingress tls.hosts.
The existing *.homelab.local routes are pinned so they cannot drift.
"""
from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROUTE_FILES = {
    "argocd": ROOT / "infrastructure" / "argocd-ingress" / "ingress.yaml",
    "gitea": ROOT / "infrastructure" / "gitea" / "ingress.yaml",
    "traefik": ROOT / "infrastructure" / "traefik" / "config" / "dashboard.yaml",
}
KPS_VALUES = ROOT / "platform" / "values" / "kube-prometheus-stack.yaml"
TRAEFIK_VALUES = ROOT / "infrastructure" / "traefik" / "values.yaml"
DASH = "(PathPrefix(`/dashboard`) || PathPrefix(`/api`))"
REDIRECT = [{"name": "redirect-to-https", "namespace": "traefik"}]

# name -> (entryPoints, match, middlewares, tls secret)
EXPECTED_ROUTES = {
    "argocd": {
        "argocd-http": (["web"], "Host(`argocd.homelab.local`)", REDIRECT, None),
        "argocd": (["websecure"], "Host(`argocd.homelab.local`)", None, "argocd-tls"),
        "argocd-7go": (["web"], "Host(`argocd.7go.dev`)", None, None),
    },
    "gitea": {
        "gitea-http-redirect": (["web"], "Host(`gitea.homelab.local`)", REDIRECT, None),
        "gitea": (["websecure"], "Host(`gitea.homelab.local`)", None, "gitea-tls"),
        "gitea-7go": (["web"], "Host(`gitea.7go.dev`)", None, None),
    },
    "traefik": {
        "traefik-dashboard-http": (["web"], "Host(`traefik.homelab.local`)", REDIRECT, None),
        "traefik-dashboard": (["websecure"], f"Host(`traefik.homelab.local`) && {DASH}",
                              None, "traefik-tls"),
        "traefik-dashboard-7go": (["web"], f"Host(`traefik.7go.dev`) && {DASH}", None, None),
    },
}
EXPECTED_CERTS = {
    "argocd": ("argocd-tls", ["argocd.homelab.local"]),
    "gitea": ("gitea-tls", ["gitea.homelab.local"]),
    "traefik": ("traefik-tls", ["traefik.homelab.local"]),
}
KPS = {
    "grafana": lambda v: v["grafana"]["ingress"],
    "prometheus": lambda v: v["prometheus"]["ingress"],
    "alertmanager": lambda v: v["alertmanager"]["ingress"],
}


def load(path):
    return [d for d in yaml.safe_load_all(path.read_text()) if d]


class TraefikRouteAliases(unittest.TestCase):
    def test_routes_exact(self):
        for app, path in ROUTE_FILES.items():
            routes = {d["metadata"]["name"]: d for d in load(path) if d["kind"] == "IngressRoute"}
            self.assertEqual(set(routes), set(EXPECTED_ROUTES[app]), app)
            for name, (eps, match, mws, tls) in EXPECTED_ROUTES[app].items():
                spec = routes[name]["spec"]
                self.assertEqual(spec["entryPoints"], eps, name)
                self.assertEqual(len(spec["routes"]), 1, name)
                r = spec["routes"][0]
                self.assertEqual(r["match"], match, name)
                self.assertEqual(r.get("middlewares"), mws, name)
                if tls is None:
                    self.assertNotIn("tls", spec, name)  # even tls: {} makes web HTTPS-only
                else:
                    self.assertEqual(spec["tls"], {"secretName": tls}, name)
            # Every route for an app, including the alias, hits the same backend.
            backends = {yaml.safe_dump(d["spec"]["routes"][0]["services"]) for d in routes.values()}
            self.assertEqual(len(backends), 1, app)

    def test_certificates_unchanged(self):
        for app, path in ROUTE_FILES.items():
            certs = [d for d in load(path) if d["kind"] == "Certificate"]
            self.assertEqual(len(certs), 1, app)
            secret, names = EXPECTED_CERTS[app]
            self.assertEqual(certs[0]["spec"]["secretName"], secret)
            self.assertEqual(certs[0]["spec"]["dnsNames"], names)

    def test_no_7go_in_any_tls_or_cert(self):
        for path in ROUTE_FILES.values():
            for d in load(path):
                if d["kind"] == "Certificate":
                    self.assertFalse(any("7go.dev" in n for n in d["spec"]["dnsNames"]))
                tls = d.get("spec", {}).get("tls")
                if tls:
                    self.assertNotIn("7go.dev", yaml.safe_dump(tls))
                    for r in d["spec"]["routes"]:
                        self.assertNotIn("7go.dev", r["match"])

    def test_no_entrypoint_level_redirect(self):
        # A global web->websecure redirect would loop NPM's plain-HTTP upstream.
        text = TRAEFIK_VALUES.read_text()
        for needle in ("redirectTo", "redirections"):
            self.assertNotIn(needle, text)


class MonitoringIngressAliases(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.values = yaml.safe_load(KPS_VALUES.read_text())

    def test_hosts_and_tls(self):
        for svc, get in KPS.items():
            ing = get(self.values)
            # hosts[0] drives grafana domain / prometheus+alertmanager externalUrl.
            self.assertEqual(ing["hosts"], [f"{svc}.homelab.local", f"{svc}.7go.dev"], svc)
            self.assertEqual(ing["tls"], [{"secretName": f"{svc}-tls",
                                           "hosts": [f"{svc}.homelab.local"]}], svc)
            self.assertEqual(ing["annotations"],
                             {"cert-manager.io/cluster-issuer": "homelab-ca-issuer"}, svc)

    @unittest.skipUnless(os.environ.get("HELM_BIN") and os.environ.get("KPS_CHART"),
                         "set HELM_BIN and KPS_CHART for the rendered-manifest check")
    def test_rendered_manifests(self):
        out = subprocess.run(
            [os.environ["HELM_BIN"], "template", "kps", os.environ["KPS_CHART"],
             "-n", "monitoring", "-f", str(KPS_VALUES)],
            check=True, capture_output=True, text=True).stdout
        docs = [d for d in yaml.safe_load_all(out) if d]
        self.assertFalse([d for d in docs if d["kind"] == "Certificate"
                          and "7go.dev" in yaml.safe_dump(d)])
        ingresses = [d for d in docs if d["kind"] == "Ingress"]
        self.assertEqual(len(ingresses), 3)
        for ing in ingresses:
            hosts = [r["host"] for r in ing["spec"]["rules"]]
            svc = hosts[0].split(".")[0]
            self.assertEqual(hosts, [f"{svc}.homelab.local", f"{svc}.7go.dev"])
            self.assertEqual([h for t in ing["spec"]["tls"] for h in t["hosts"]],
                             [f"{svc}.homelab.local"])
            annotations = ing["metadata"].get("annotations", {})
            self.assertFalse([k for k in annotations if k.startswith("traefik.")], annotations)
        for d in docs:
            if d["kind"] in ("Prometheus", "Alertmanager"):
                self.assertIn(".homelab.local", d["spec"]["externalUrl"])
        self.assertIn("domain = grafana.homelab.local", out)


if __name__ == "__main__":
    unittest.main()
