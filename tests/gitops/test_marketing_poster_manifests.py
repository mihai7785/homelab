"""Static checks for the marketing-poster live GitOps manifests.

Run: python3 -m unittest discover -s tests/gitops
Needs PyYAML (fails, not skips, without it). Proves only what the YAML says,
not runtime isolation.
"""
from __future__ import annotations

import hashlib
import ipaddress
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infrastructure" / "marketing-poster"
APP = ROOT / "gitops" / "apps" / "marketing-poster.yaml"
NS = "marketing-poster"
IMAGE = "localhost/marketing-poster:v2-255bff9c4c692d94"
GITHUB_KEY = ("github.com ssh-ed25519 "
              "AAAAC3NzaC1lZDI1NTE5AAAAIOMqqnkVzrm0SdG6UOoqKLsabgH5C9okWi0dh2l9GKJl")
PUBLIC_EXCEPT = {"0.0.0.0/8", "10.0.0.0/8", "100.64.0.0/10", "127.0.0.0/8", "169.254.0.0/16",
                 "172.16.0.0/12", "192.168.0.0/16", "198.18.0.0/15", "224.0.0.0/4", "240.0.0.0/4"}
RESOLVERS = {"1.1.1.1/32", "1.0.0.1/32"}


def load_all():
    docs = []
    for path in sorted(INFRA.glob("*.yaml")):
        docs += [d for d in yaml.safe_load_all(path.read_text()) if d]
    return docs


class MarketingPosterManifests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = load_all()
        cls.by_kind = {}
        for d in cls.docs:
            cls.by_kind.setdefault(d["kind"], []).append(d)
        cls.deploy = cls.by_kind["Deployment"][0]
        cls.pod = cls.deploy["spec"]["template"]["spec"]
        cls.container = cls.pod["containers"][0]

    def wave(self, doc):
        return doc["metadata"].get("annotations", {}).get("argocd.argoproj.io/sync-wave")

    def test_only_expected_kinds_and_namespace(self):
        self.assertEqual(set(self.by_kind),
                         {"Namespace", "NetworkPolicy", "PersistentVolumeClaim", "Deployment", "ConfigMap"})
        for kind in ("Service", "Ingress", "Secret", "Job", "ServiceAccount", "Role", "RoleBinding"):
            self.assertNotIn(kind, self.by_kind)
        for d in self.docs:
            if d["kind"] != "Namespace":
                self.assertEqual(d["metadata"]["namespace"], NS, d["metadata"]["name"])

    def test_application(self):
        app = yaml.safe_load(APP.read_text())
        self.assertEqual(app["metadata"]["namespace"], "argocd")
        self.assertIn("resources-finalizer.argocd.argoproj.io", app["metadata"]["finalizers"])
        self.assertEqual(app["spec"]["source"]["path"], "infrastructure/marketing-poster")
        self.assertEqual(app["spec"]["destination"]["namespace"], NS)
        self.assertEqual(app["spec"]["syncPolicy"]["automated"], {"prune": True, "selfHeal": True})

    def test_namespace_pod_security_and_waves(self):
        ns = self.by_kind["Namespace"][0]
        for mode in ("enforce", "audit", "warn"):
            self.assertEqual(ns["metadata"]["labels"][f"pod-security.kubernetes.io/{mode}"], "restricted")
        self.assertEqual(self.wave(ns), "-3")
        waves = {d["metadata"]["name"]: self.wave(d) for d in self.by_kind["NetworkPolicy"]}
        self.assertEqual(waves, {"default-deny": "-2", "allow-public-egress": "-1"})
        self.assertEqual(self.wave(self.by_kind["PersistentVolumeClaim"][0]), "1")
        self.assertEqual(self.wave(self.deploy), "1")

    def test_data_is_never_deleted_by_argo(self):
        for d in (self.by_kind["Namespace"][0], self.by_kind["PersistentVolumeClaim"][0]):
            opts = d["metadata"]["annotations"]["argocd.argoproj.io/sync-options"].split(",")
            self.assertIn("Delete=false", opts)
            self.assertIn("Prune=false", opts)

    def test_network_policy(self):
        pols = {d["metadata"]["name"]: d["spec"] for d in self.by_kind["NetworkPolicy"]}
        deny = pols["default-deny"]
        self.assertEqual(deny["podSelector"], {})
        self.assertEqual(set(deny["policyTypes"]), {"Ingress", "Egress"})
        self.assertFalse(deny.get("ingress") or deny.get("egress"))
        for spec in pols.values():
            self.assertFalse(spec.get("ingress"), "no ingress allow rule")
        allow = pols["allow-public-egress"]
        self.assertEqual(allow["policyTypes"], ["Egress"])
        seen_dns = seen_public = False
        for rule in allow["egress"]:
            peers = rule["to"]
            ports = {(p["protocol"], p["port"]) for p in rule["ports"]}
            self.assertTrue(peers and ports, "every rule is bounded by peer and port")
            for peer in peers:
                self.assertEqual(set(peer), {"ipBlock"}, "no namespace/pod selectors (no CoreDNS)")
                net = ipaddress.ip_network(peer["ipBlock"]["cidr"])
                self.assertEqual(net.version, 4, "no IPv6 allow")
            cidrs = {p["ipBlock"]["cidr"] for p in peers}
            if cidrs == RESOLVERS:
                self.assertEqual(ports, {("UDP", 53), ("TCP", 53)})
                seen_dns = True
            else:
                self.assertEqual(cidrs, {"0.0.0.0/0"})
                self.assertEqual(set(peers[0]["ipBlock"]["except"]), PUBLIC_EXCEPT)
                self.assertEqual(ports, {("TCP", 443), ("TCP", 22)})
                seen_public = True
        self.assertTrue(seen_dns and seen_public)
        self.assertEqual(len(allow["egress"]), 2)

    def test_image_tag_matches_build_local_source_hash(self):
        """Mirror build-local.sh's sha256sum-of-sha256sum source fingerprint."""
        app = ROOT / "apps" / "marketing-poster"
        sources = [app / "Dockerfile", app / "requirements.txt"]
        for directory in ("marketing_poster", "tests"):
            sources += [p for p in (app / directory).rglob("*")
                        if p.is_file() and "__pycache__" not in p.parts]
        listing = "".join(
            f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.relative_to(app).as_posix()}\n"
            for p in sorted(sources, key=lambda p: p.relative_to(app).as_posix())
        ).encode("utf-8")
        expected = "localhost/marketing-poster:v2-" + hashlib.sha256(listing).hexdigest()[:16]
        self.assertEqual(self.container["image"], expected)

    def test_pod_hardening_and_placement(self):
        pod, c = self.pod, self.container
        self.assertEqual(self.deploy["spec"]["replicas"], 1)
        self.assertEqual(self.deploy["spec"]["strategy"], {"type": "Recreate"})
        self.assertEqual(pod["nodeSelector"],
                         {"kubernetes.io/hostname": "k3s-server-01", "kubernetes.io/arch": "amd64"})
        self.assertIs(pod["automountServiceAccountToken"], False)
        self.assertIs(pod["enableServiceLinks"], False)
        for key in ("hostNetwork", "hostPID", "hostIPC", "serviceAccountName", "initContainers"):
            self.assertNotIn(key, pod)
        sc = pod["securityContext"]
        self.assertEqual((sc["runAsUser"], sc["runAsGroup"], sc["fsGroup"]), (10001, 10001, 10001))
        self.assertIs(sc["runAsNonRoot"], True)
        self.assertEqual(sc["seccompProfile"], {"type": "RuntimeDefault"})
        self.assertEqual(len(pod["containers"]), 1)
        self.assertEqual(c["image"], IMAGE)
        self.assertEqual(c["imagePullPolicy"], "Never")
        self.assertNotIn("command", c)
        self.assertNotIn("args", c)
        csc = c["securityContext"]
        self.assertIs(csc["allowPrivilegeEscalation"], False)
        self.assertIs(csc["readOnlyRootFilesystem"], True)
        self.assertEqual(csc["capabilities"], {"drop": ["ALL"]})
        self.assertNotIn("privileged", csc)
        self.assertIn("limits", c["resources"])

    def test_dns_is_external_only(self):
        self.assertEqual(self.pod["dnsPolicy"], "None")
        self.assertEqual(self.pod["dnsConfig"]["nameservers"], ["1.1.1.1", "1.0.0.1"])
        self.assertNotIn("searches", self.pod["dnsConfig"])

    def test_env_live_requires_secret_bound_ids_and_files(self):
        env = {e["name"]: e for e in self.container["env"]}
        self.assertEqual(env["POSTER_MODE"]["value"], "live")
        self.assertEqual(env["POSTER_GRAPH_API_VERSION"]["value"], "v24.0")
        self.assertEqual(env["POSTER_R2_BUCKET"]["value"], "focalabs-poster-ig-temp")
        for name, secret, key in (
            ("POSTER_FB_PAGE_ID", "marketing-poster-meta", "fb-page-id"),
            ("POSTER_IG_USER_ID", "marketing-poster-meta", "ig-user-id"),
            ("POSTER_LIVE_ACK", "marketing-poster-meta", "live-ack"),
            ("POSTER_R2_ENDPOINT", "marketing-poster-r2", "endpoint"),
            ("POSTER_R2_PUBLIC_BASE_URL", "marketing-poster-r2", "public-base-url"),
            ("POSTER_TELEGRAM_ALLOWED_USER_ID", "marketing-poster-telegram", "allowed-user-id"),
            ("POSTER_TELEGRAM_ALLOWED_CHAT_ID", "marketing-poster-telegram", "allowed-chat-id"),
        ):
            self.assertNotIn("value", env[name], "account IDs and URLs do not belong in Git")
            self.assertEqual(env[name]["valueFrom"]["secretKeyRef"], {"name": secret, "key": key})
        for name, path in (
            ("POSTER_META_TOKEN_FILE", "/run/secrets/meta/token"),
            ("POSTER_R2_ACCESS_KEY_ID_FILE", "/run/secrets/r2/access-key-id"),
            ("POSTER_R2_SECRET_ACCESS_KEY_FILE", "/run/secrets/r2/secret-access-key"),
            ("POSTER_TELEGRAM_TOKEN_FILE", "/run/secrets/telegram/bot-token"),
            ("POSTER_GIT_SSH_KEY_FILE", "/run/secrets/git/id_ed25519"),
            ("POSTER_GIT_KNOWN_HOSTS_FILE", "/run/config/github/known_hosts"),
        ):
            self.assertEqual(env[name]["value"], path)
        self.assertEqual(env["POSTER_DATA_DIR"]["value"], "/data")
        self.assertEqual(env["POSTER_GIT_REMOTE"]["value"], "git@github.com:mihai7785/focalabs-marketing.git")
        self.assertNotIn("envFrom", self.container)

    def test_volumes_and_secret_modes(self):
        vols = {v["name"]: v for v in self.pod["volumes"]}
        mounts = {m["name"]: m for m in self.container["volumeMounts"]}
        self.assertEqual(set(vols), set(mounts))
        self.assertEqual(vols["data"]["persistentVolumeClaim"]["claimName"], "marketing-poster-data")
        self.assertEqual(mounts["data"]["mountPath"], "/data")
        self.assertIn("sizeLimit", vols["tmp"]["emptyDir"])
        self.assertEqual(mounts["tmp"]["mountPath"], "/tmp")
        secrets = {v["secret"]["secretName"]: v for v in vols.values() if "secret" in v}
        self.assertEqual(set(secrets), {"marketing-poster-telegram", "marketing-poster-git",
                                        "marketing-poster-meta", "marketing-poster-r2"})
        expected_items = {"marketing-poster-telegram": ["bot-token"], "marketing-poster-git": ["id_ed25519"],
                          "marketing-poster-meta": ["token"],
                          "marketing-poster-r2": ["access-key-id", "secret-access-key"]}
        for name, vol in secrets.items():
            self.assertEqual(vol["secret"]["defaultMode"], 0o440)
            self.assertEqual([i["key"] for i in vol["secret"]["items"]], expected_items[name])
            self.assertNotIn("optional", vol["secret"])
            self.assertIs(mounts[vol["name"]]["readOnly"], True)
            self.assertTrue(mounts[vol["name"]]["mountPath"].startswith("/run/secrets/"))
        kh = vols["github-known-hosts"]["configMap"]
        self.assertEqual(kh["defaultMode"], 0o444)
        self.assertIs(mounts["github-known-hosts"]["readOnly"], True)
        for v in vols.values():
            self.assertFalse({"hostPath", "projected", "nfs"} & set(v), v["name"])

    def test_known_hosts_is_exactly_github_ed25519(self):
        cm = self.by_kind["ConfigMap"][0]
        self.assertEqual(cm["metadata"]["name"], "marketing-poster-github-known-hosts")
        self.assertEqual(cm["data"]["known_hosts"].splitlines(), [GITHUB_KEY])

    def test_pvc(self):
        pvc = self.by_kind["PersistentVolumeClaim"][0]["spec"]
        self.assertEqual(pvc["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(pvc["storageClassName"], "local-path")
        self.assertEqual(pvc["resources"]["requests"]["storage"], "1Gi")

    def test_no_credential_material(self):
        text = "".join(p.read_text() for p in sorted(INFRA.glob("*.yaml"))) + APP.read_text()
        for marker in ("PRIVATE KEY", "BEGIN OPENSSH", "stringData", "bot_token:", "AKIA"):
            self.assertNotIn(marker, text)


if __name__ == "__main__":
    unittest.main()
