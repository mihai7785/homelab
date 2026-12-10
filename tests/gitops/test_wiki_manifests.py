"""Static checks for the Wiki.js 3 GitOps manifests and restricted ingress.

Run: python3 -m unittest discover -s tests/gitops
Needs PyYAML (fails, not skips, without it). Proves only what the YAML says,
not runtime isolation or that the cluster accepts it.
"""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infrastructure" / "wiki"
APP = ROOT / "gitops" / "apps" / "wiki.yaml"
NS = "wiki"
SECRET = "wikijs-runtime"
WIKI_IMAGE = ("ghcr.io/requarks/wiki:3.9.0@sha256:"
              "ca6cea034c6bbdc17b6bfd10f0a382894c01d4348155069ff581bd3de42e5068")
PG_IMAGE = ("docker.io/library/postgres:18.1@sha256:"
            "1090bc3a8ccfb0b55f78a494d76f8d603434f7e4553543d6e807bc7bd6bbd17f")
NODE = {"kubernetes.io/hostname": "raspberry-agentic-main", "kubernetes.io/arch": "arm64"}
SC = "local-path-retain"


def load_all():
    docs = []
    for path in sorted(INFRA.glob("*.yaml")):
        docs += [d for d in yaml.safe_load_all(path.read_text()) if d]
    return docs


def env_map(container):
    return {e["name"]: e for e in container.get("env", [])}


class WikiManifests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = load_all()
        cls.by_kind = {}
        for d in cls.docs:
            cls.by_kind.setdefault(d["kind"], []).append(d)
        cls.deploys = {d["metadata"]["name"]: d for d in cls.by_kind["Deployment"]}
        cls.pods = {n: d["spec"]["template"]["spec"] for n, d in cls.deploys.items()}

    def wave(self, doc):
        return doc["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave")

    def container(self, name):
        return self.pods[name]["containers"][0]

    def test_only_expected_kinds_and_namespace(self):
        self.assertEqual(set(self.by_kind), {"Namespace", "StorageClass", "NetworkPolicy",
                                             "ConfigMap", "Service", "PersistentVolumeClaim",
                                             "Deployment", "IngressRoute"})
        for d in self.docs:
            if d["kind"] not in ("Namespace", "StorageClass"):
                self.assertEqual(d["metadata"]["namespace"], NS, d["metadata"]["name"])
        self.assertEqual(set(self.deploys), {"postgres", "wikijs"})

    def test_only_expected_public_route_and_no_secret_values(self):
        for kind in ("Ingress", "IngressRouteTCP", "HTTPRoute", "Gateway",
                     "Secret", "Job", "CronJob", "ServiceAccount", "Role", "RoleBinding"):
            self.assertNotIn(kind, self.by_kind)
        routes = self.by_kind["IngressRoute"]
        self.assertEqual(len(routes), 1)
        route = routes[0]
        self.assertEqual((route["metadata"]["name"], route["metadata"]["namespace"]),
                         ("wiki-7go", NS))
        self.assertEqual(route["spec"], {"entryPoints": ["web"], "routes": [{
            "match": "Host(`wiki.7go.dev`)", "kind": "Rule",
            "services": [{"name": "wikijs", "port": 80}]}]})
        self.assertNotIn("tls", route["spec"])
        for svc in self.by_kind["Service"]:
            self.assertEqual(svc["spec"]["type"], "ClusterIP", svc["metadata"]["name"])
            for p in svc["spec"]["ports"]:
                self.assertNotIn("nodePort", p)
        for pod in self.pods.values():
            for key in ("hostNetwork", "hostPID", "hostIPC"):
                self.assertNotIn(key, pod)
            for c in pod["containers"] + pod.get("initContainers", []):
                self.assertNotIn("hostPort", str(c.get("ports", [])))
        text = "\n".join(p.read_text() for p in sorted(INFRA.glob("*.yaml"))) + APP.read_text()
        self.assertNotRegex(text, r"(?i)ingressClassName|traefik\.ingress")

    def test_application(self):
        app = yaml.safe_load(APP.read_text())
        self.assertEqual(app["metadata"]["namespace"], "argocd")
        self.assertIn("resources-finalizer.argocd.argoproj.io", app["metadata"]["finalizers"])
        src = app["spec"]["source"]
        self.assertEqual((src["repoURL"], src["targetRevision"], src["path"]),
                         ("https://github.com/mihai7785/homelab.git", "HEAD", "infrastructure/wiki"))
        self.assertEqual(app["spec"]["destination"]["namespace"], NS)
        self.assertEqual(app["spec"]["syncPolicy"]["automated"], {"prune": True, "selfHeal": True})
        self.assertIn("CreateNamespace=true", app["spec"]["syncPolicy"]["syncOptions"])

    def test_waves_avoid_wffc_deadlock(self):
        self.assertEqual(self.wave(self.by_kind["Namespace"][0]), "-3")
        self.assertEqual(self.wave(self.by_kind["StorageClass"][0]), "-3")
        for pvc in self.by_kind["PersistentVolumeClaim"]:
            self.assertEqual(self.wave(pvc), "1", "PVC must share the consumer wave")
        for d in self.deploys.values():
            self.assertEqual(self.wave(d), "1")
        for d in self.docs:
            self.assertLessEqual(int(self.wave(d)), 1, d["metadata"]["name"])

    def test_retain_storage_on_ssd(self):
        sc = self.by_kind["StorageClass"][0]
        self.assertEqual(sc["metadata"]["name"], SC)
        self.assertEqual((sc["provisioner"], sc["reclaimPolicy"], sc["volumeBindingMode"]),
                         ("rancher.io/local-path", "Retain", "WaitForFirstConsumer"))
        self.assertNotIn("storageclass.kubernetes.io/is-default-class",
                         sc["metadata"].get("annotations", {}))
        pvcs = {p["metadata"]["name"]: p for p in self.by_kind["PersistentVolumeClaim"]}
        self.assertEqual(set(pvcs), {"postgres-data", "wikijs-data"})
        for p in pvcs.values():
            self.assertEqual(p["spec"]["storageClassName"], SC)
            self.assertEqual(p["spec"]["accessModes"], ["ReadWriteOnce"])
        for d in [self.by_kind["Namespace"][0], sc, *pvcs.values()]:
            opts = d["metadata"]["annotations"]["argocd.argoproj.io/sync-options"].split(",")
            self.assertIn("Delete=false", opts)
            self.assertIn("Prune=false", opts)
        claims = {n: {v["name"]: v["persistentVolumeClaim"]["claimName"]
                      for v in pod["volumes"] if "persistentVolumeClaim" in v}
                  for n, pod in self.pods.items()}
        self.assertEqual(claims, {"postgres": {"data": "postgres-data"},
                                  "wikijs": {"data": "wikijs-data"}})

    def test_images_placement_and_hardening(self):
        ns = self.by_kind["Namespace"][0]
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(ns["metadata"]["labels"][f"pod-security.kubernetes.io/{mode}"], "restricted")
        images = {"postgres": PG_IMAGE, "wikijs": WIKI_IMAGE}
        uids = {"postgres": 999, "wikijs": 1000}
        for name, pod in self.pods.items():
            d = self.deploys[name]
            self.assertEqual(d["spec"]["replicas"], 1)
            self.assertEqual(d["spec"]["strategy"], {"type": "Recreate"})
            self.assertEqual(pod["nodeSelector"], NODE)
            self.assertIs(pod["automountServiceAccountToken"], False)
            self.assertIs(pod["enableServiceLinks"], False)
            sc = pod["securityContext"]
            self.assertIs(sc["runAsNonRoot"], True)
            self.assertEqual((sc["runAsUser"], sc["runAsGroup"], sc["fsGroup"]), (uids[name],) * 3)
            self.assertEqual(sc["seccompProfile"], {"type": "RuntimeDefault"})
            for c in pod["containers"] + pod.get("initContainers", []):
                self.assertEqual(c["image"], images[name])
                self.assertEqual(c["imagePullPolicy"], "IfNotPresent")
                csc = c["securityContext"]
                self.assertIs(csc["allowPrivilegeEscalation"], False)
                self.assertIs(csc["readOnlyRootFilesystem"], True)
                self.assertEqual(csc["capabilities"], {"drop": ["ALL"]})
                for key in ("requests", "limits"):
                    self.assertEqual(set(c["resources"][key]), {"cpu", "memory"})
            c = pod["containers"][0]
            for probe in ("startupProbe", "livenessProbe", "readinessProbe"):
                self.assertIn(probe, c)
        self.assertEqual(self.container("wikijs")["readinessProbe"]["httpGet"]["path"], "/_ready")
        self.assertEqual(self.container("wikijs")["livenessProbe"]["httpGet"]["path"], "/_live")

    def test_postgres_18_layout_and_env(self):
        c = self.container("postgres")
        mounts = {m["name"]: m["mountPath"] for m in c["volumeMounts"]}
        self.assertEqual(mounts["data"], "/var/lib/postgresql")
        self.assertNotIn("/var/lib/postgresql/data", mounts.values())
        env = env_map(c)
        self.assertEqual(env["POSTGRES_USER"]["value"], "wiki")
        self.assertEqual(env["POSTGRES_DB"]["value"], "wiki")
        self.assertEqual(env["POSTGRES_PASSWORD"]["valueFrom"]["secretKeyRef"],
                         {"name": SECRET, "key": "DB_PASS"})

    def test_wiki_env_and_config(self):
        env = env_map(self.container("wikijs"))
        for k, v in {"DB_HOST": "postgres", "DB_PORT": "5432", "DB_USER": "wiki",
                     "DB_NAME": "wiki", "CONFIG_FILE": "/etc/wiki/config.yml"}.items():
            self.assertEqual(env[k]["value"], v)
        for k in ("DB_PASS", "ADMIN_EMAIL", "ADMIN_PASS"):
            ref = env[k]["valueFrom"]["secretKeyRef"]
            self.assertEqual(ref, {"name": SECRET, "key": k})
            self.assertNotIn("optional", ref)
        self.assertIn("postgres", {s["metadata"]["name"] for s in self.by_kind["Service"]})
        cm = self.by_kind["ConfigMap"][0]
        raw = cm["data"]["config.yml"]
        # Substitute as Wiki.js does, with a hostile password, then parse.
        fake = {"DB_HOST": "postgres", "DB_PORT": "5432", "DB_USER": "wiki",
                "DB_NAME": "wiki", "DB_PASS": "a'b\"c: #d"}
        cfg = yaml.safe_load(re.sub(r"\$\(([A-Z0-9_]+)(?::(.+))?\)",
                                    lambda m: fake.get(m.group(1)) or m.group(2), raw))
        self.assertEqual(cfg["db"], {"host": "postgres", "port": 5432, "user": "wiki",
                                     "pass": fake["DB_PASS"], "db": "wiki",
                                     "schema": "wiki", "ssl": False})
        self.assertEqual((cfg["port"], cfg["dataPath"]), (3000, "/wiki/data"))
        mounts = {m["mountPath"] for m in self.container("wikijs")["volumeMounts"]}
        self.assertTrue({"/etc/wiki", "/wiki/data", "/tmp", "/home/node"} <= mounts)

    def test_network_policy_keeps_wiki_to_postgres(self):
        pols = {d["metadata"]["name"]: d["spec"] for d in self.by_kind["NetworkPolicy"]}
        deny = pols["default-deny"]
        self.assertEqual(deny["podSelector"], {})
        self.assertEqual(set(deny["policyTypes"]), {"Ingress", "Egress"})
        pg_in = pols["postgres-from-wikijs"]["ingress"]
        self.assertEqual(pg_in, [{"from": [{"podSelector": {"matchLabels": {
            "app.kubernetes.io/name": "wikijs"}}}], "ports": [{"protocol": "TCP", "port": 5432}]}])
        egress = pols["wikijs-egress"]["egress"]
        self.assertIn({"to": [{"podSelector": {"matchLabels": {"app.kubernetes.io/name": "postgres"}}}],
                       "ports": [{"protocol": "TCP", "port": 5432}]}, egress)
        wikijs_in = pols["wikijs-from-traefik"]
        self.assertEqual(wikijs_in["podSelector"],
                         {"matchLabels": {"app.kubernetes.io/name": "wikijs"}})
        self.assertEqual(wikijs_in["policyTypes"], ["Ingress"])
        self.assertEqual(wikijs_in["ingress"], [{"from": [{
            "namespaceSelector": {"matchLabels": {"kubernetes.io/metadata.name": "traefik"}},
            "podSelector": {"matchLabels": {"app.kubernetes.io/name": "traefik"}}
        }], "ports": [{"protocol": "TCP", "port": 3000}]}])
        self.assertEqual(set(pols), {"default-deny", "postgres-from-wikijs",
                                     "wikijs-egress", "wikijs-from-traefik"})
        for rule in egress:
            for peer in rule["to"]:
                if "ipBlock" in peer:
                    self.assertEqual(peer["ipBlock"]["cidr"], "0.0.0.0/0")
                    self.assertIn("192.168.0.0/16", peer["ipBlock"]["except"])
                    self.assertEqual(rule["ports"], [{"protocol": "TCP", "port": 443}])
        for name, spec in pols.items():
            if name not in ("postgres-from-wikijs", "wikijs-from-traefik"):
                self.assertFalse(spec.get("ingress"), f"{name}: unexpected ingress allow")


if __name__ == "__main__":
    unittest.main()
