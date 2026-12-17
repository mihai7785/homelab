"""Static checks for the marketing-agent (Hermes v1.0.6 gateway) manifests and image sources.

Run: python3 -m unittest discover -s tests/gitops
Needs PyYAML (fails, not skips, without it). Proves only what the files say,
not that the image builds or that the pod starts.
"""
from __future__ import annotations

import hashlib
import re
import shutil
import subprocess
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
INFRA = ROOT / "infrastructure" / "marketing-agent"
APP_SRC = ROOT / "apps" / "marketing-agent"
NS = "marketing-agent"
UPSTREAM_AMD64 = "sha256:0da3703087b4e8d8382b02259be16d0741dcadd8427fb0cfa7c85370a9fb0a80"
VENV = "/opt/hermes/.venv/bin/"
AUTH_KEYS = {
    "HERMES_DASHBOARD_BASIC_AUTH_USERNAME": "username",
    "HERMES_DASHBOARD_BASIC_AUTH_PASSWORD": "password",
    "HERMES_DASHBOARD_BASIC_AUTH_SECRET": "signing-secret",
}


def source_tag() -> str:
    """Mirror build-local.sh: sha256sum of `sha256sum Dockerfile entrypoint.sh init.sh`."""
    listing = "".join(f"{hashlib.sha256((APP_SRC / n).read_bytes()).hexdigest()}  {n}\n"
                      for n in ("Dockerfile", "entrypoint.sh", "init.sh")).encode()
    return "localhost/marketing-agent:v1.0.6-" + hashlib.sha256(listing).hexdigest()[:16]


class MarketingAgentManifests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docs = []
        for path in sorted(INFRA.glob("*.yaml")):
            docs += [d for d in yaml.safe_load_all(path.read_text()) if d]
        cls.by_kind = {}
        for d in docs:
            cls.by_kind.setdefault(d["kind"], []).append(d)
        cls.deploy = cls.by_kind["Deployment"][0]
        cls.pod = cls.deploy["spec"]["template"]["spec"]
        cls.init = cls.pod["initContainers"]
        cls.gateway = cls.pod["containers"][0]
        cls.init_sh = (APP_SRC / "init.sh").read_text()
        cls.dockerfile = (APP_SRC / "Dockerfile").read_text()

    def test_image_pin_matches_build_source_hash(self):
        tag = source_tag()
        self.assertEqual([c["image"] for c in self.init + self.pod["containers"]], [tag, tag])
        for c in self.init + self.pod["containers"]:
            self.assertEqual(c["imagePullPolicy"], "Never")
        build = (APP_SRC / "build-local.sh").read_text()
        self.assertIn("sources=(Dockerfile entrypoint.sh init.sh)", build)
        self.assertIn('image="localhost/marketing-agent:v1.0.6-${source_hash}"', build)
        self.assertIn('tar -cf - "${sources[@]}"', build)

    def test_dockerfile_pins_verified_upstream_release(self):
        froms = re.findall(r"^FROM\s+(\S+)", self.dockerfile, re.M)
        self.assertEqual(froms, [f"nousresearch/hermes-agent:v1.0.6@{UPSTREAM_AMD64}"])
        self.assertIn('("1.0.6", "bfc3c81caa2837c53baa6930c3c9a458b1c0acc0")', self.dockerfile)
        self.assertIn("USER 10000:10000", self.dockerfile)
        self.assertIn('ENTRYPOINT ["/usr/local/bin/marketing-tini", "-g", "--", '
                      '"/usr/local/bin/marketing-entrypoint"]', self.dockerfile)
        self.assertIn("/etc/hermes/chromium-executable-path", self.dockerfile)
        code = "\n".join(l for l in self.dockerfile.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("AGENT_BROWSER_EXECUTABLE_PATH", code)
        self.assertNotIn("playwright install", code, "no second browser download")

    def test_entrypoint_runs_one_foreground_gateway(self):
        text = (APP_SRC / "entrypoint.sh").read_text()
        self.assertIn(f"exec {VENV}hermes gateway run --no-supervise --external-supervisor", text)
        self.assertNotIn("hermes serve", text)

    def test_single_gateway_container_and_no_shared_pid_namespace(self):
        self.assertEqual([c["name"] for c in self.pod["containers"]], ["gateway"])
        self.assertNotIn("shareProcessNamespace", self.pod)
        g = self.gateway
        self.assertNotIn("command", g, "the image entrypoint runs the gateway")
        self.assertNotIn("args", g)
        self.assertEqual(g["ports"], [{"name": "http", "containerPort": 9119, "protocol": "TCP"}])
        svc = self.by_kind["Service"][0]["spec"]
        self.assertEqual(svc["ports"], [{"name": "http", "port": 9119, "targetPort": "http", "protocol": "TCP"}])
        self.assertEqual(svc["type"], "ClusterIP")

    def test_probes_cover_listener_and_control_loop(self):
        for kind in ("startupProbe", "readinessProbe"):
            cmd = self.gateway[kind]["exec"]["command"]
            self.assertEqual(cmd[0], f"{VENV}python")
            script = cmd[-1]
            self.assertIn('create_connection(("127.0.0.1", 9119)', script, kind)
            self.assertIn('identify_gateway(Path("/opt/data")', script, kind)
        live = self.gateway["livenessProbe"]
        self.assertEqual(live["tcpSocket"], {"port": "http"})
        for kind in ("startupProbe", "readinessProbe", "livenessProbe"):
            self.assertLess(self.gateway[kind]["timeoutSeconds"], self.gateway[kind]["periodSeconds"])

    def test_secret_auth_only_on_gateway(self):
        env = {e["name"]: e for e in self.gateway["env"]}
        self.assertEqual(set(env), set(AUTH_KEYS))
        for name, key in AUTH_KEYS.items():
            self.assertEqual(env[name]["valueFrom"]["secretKeyRef"],
                             {"name": "marketing-agent-serve-auth", "key": key})
        self.assertNotIn("envFrom", self.gateway)
        for c in self.init:
            self.assertNotIn("env", c)
            self.assertNotIn("envFrom", c)
        self.assertNotIn("Secret", self.by_kind)

    def test_pod_and_container_hardening(self):
        pod = self.pod
        self.assertEqual(self.deploy["spec"]["replicas"], 1)
        self.assertEqual(self.deploy["spec"]["strategy"], {"type": "Recreate"})
        self.assertEqual(pod["nodeSelector"],
                         {"kubernetes.io/hostname": "k3s-server-01", "kubernetes.io/arch": "amd64"})
        self.assertIs(pod["automountServiceAccountToken"], False)
        for key in ("hostNetwork", "hostPID", "hostIPC", "serviceAccountName"):
            self.assertNotIn(key, pod)
        sc = pod["securityContext"]
        self.assertEqual((sc["runAsUser"], sc["runAsGroup"], sc["fsGroup"]), (10000, 10000, 10000))
        self.assertIs(sc["runAsNonRoot"], True)
        self.assertEqual(sc["seccompProfile"], {"type": "RuntimeDefault"})
        for c in self.init + pod["containers"]:
            csc = c["securityContext"]
            self.assertEqual(csc, {"allowPrivilegeEscalation": False, "readOnlyRootFilesystem": True,
                                   "capabilities": {"drop": ["ALL"]}}, c["name"])
            self.assertIn("limits", c["resources"])

    def test_volumes(self):
        vols = {v["name"]: v for v in self.pod["volumes"]}
        self.assertEqual(vols["home"]["persistentVolumeClaim"]["claimName"], "marketing-agent-home")
        mounts = lambda c: {m["name"]: m["mountPath"] for m in c["volumeMounts"]}
        self.assertEqual(mounts(self.init[0]), {"home": "/opt/data", "init-tmp": "/tmp"})
        self.assertEqual(mounts(self.gateway), {"home": "/opt/data", "tmp": "/tmp", "shm": "/dev/shm"})
        used = set(mounts(self.init[0])) | set(mounts(self.gateway))
        self.assertEqual(set(vols), used)
        for name in ("init-tmp", "tmp", "shm"):
            self.assertIn("sizeLimit", vols[name]["emptyDir"])
        self.assertEqual(vols["shm"]["emptyDir"]["medium"], "Memory")
        for v in vols.values():
            self.assertFalse({"hostPath", "secret", "projected", "nfs"} & set(v), v["name"])

    def test_init_container_runs_marketing_init(self):
        self.assertEqual([c["name"] for c in self.init], ["marketing-init"])
        self.assertEqual(self.init[0]["command"],
                         ["/usr/local/bin/marketing-tini", "-g", "--", "/usr/local/bin/marketing-init"])
        self.assertIn("COPY --chmod=0755 init.sh /usr/local/bin/marketing-init", self.dockerfile)

    def test_init_script_order_and_fail_closed(self):
        text = self.init_sh
        self.assertTrue(text.startswith("#!/bin/sh\n"))
        self.assertIn("\nset -eu\n", text)
        order = [
            "step preflight",
            "step config-migrate \"$py\" /opt/hermes/scripts/docker_config_migrate.py",
            "step config-schema-check",
            "step dependency-refresh",
            "step skills-sync \"$py\" /opt/hermes/tools/skills_sync.py",
            "step webapp-enabled cli config set webapp.enabled true",
            "step webapp-host cli config set webapp.host 0.0.0.0",
            "step webapp-port cli config set webapp.port 9119",
            "step webapp-readback-enabled readback webapp.enabled true",
            "step webapp-readback-host readback webapp.host '\"0.0.0.0\"'",
            "step webapp-readback-port readback webapp.port 9119",
            "step webapp-validate",
        ]
        positions = [text.index(s) for s in order]
        self.assertEqual(positions, sorted(positions))
        self.assertIn(f"py={VENV}python", text)
        self.assertIn(f"hermes={VENV}hermes", text)
        self.assertIn("exit 1", text)
        self.assertIn('"$@" >> "$log" 2>&1', text, "step output never reaches the pod log")
        self.assertIn("(umask 077 && : > \"$log\")", text)
        self.assertIn('logdir="$home/.marketing-init"', text, "kept out of Hermes-listed logs/")

    def test_init_script_avoids_unsafe_operations(self):
        code = "\n".join(l for l in self.init_sh.splitlines() if not l.lstrip().startswith("#"))
        for forbidden in ("--force", "collect_generations", "default_plugins", "cat ", "/.env",
                          "auth.json", "state.db", "config show", "rm -rf", "set -x"):
            self.assertNotIn(forbidden, code)

    def test_shell_syntax(self):
        for name, shell in (("init.sh", "sh"), ("entrypoint.sh", "sh"), ("build-local.sh", "bash")):
            subprocess.run([shell, "-n", str(APP_SRC / name)], check=True)
        if shutil.which("shellcheck"):
            subprocess.run(["shellcheck", "-s", "sh", str(APP_SRC / "init.sh"), str(APP_SRC / "entrypoint.sh")],
                           check=True)

    def test_network_policy_unchanged_scope(self):
        pols = {d["metadata"]["name"]: d["spec"] for d in self.by_kind["NetworkPolicy"]}
        self.assertEqual(set(pols), {"default-deny", "allow-coredns", "allow-public-ipv4", "allow-traefik-ingress"})
        ingress = pols["allow-traefik-ingress"]["ingress"]
        self.assertEqual(len(ingress), 1)
        self.assertEqual(ingress[0]["ports"], [{"protocol": "TCP", "port": 9119}])

    def test_build_script_keeps_safety_gates(self):
        build = (APP_SRC / "build-local.sh").read_text()
        for marker in ("min_docker_kib=$((8 * 1024 * 1024))", "9 * 1024 * 1024 * 1024",
                       "--platform linux/amd64", "images check", "crictl inspecti", "linux/amd64",
                       'git diff --quiet HEAD -- "${sources[@]}"'):
            self.assertIn(marker, build)
        code = "\n".join(l for l in build.splitlines() if not l.lstrip().startswith("#"))
        for forbidden in ("prune", "images rm", "image rm '$image'", "rmi"):
            self.assertNotIn(forbidden, code)

    def test_runbook_backup_never_writes_or_deletes_on_pvc(self):
        doc = (ROOT / "docs" / "operations" / "marketing-agent-hermes-v1.md").read_text()
        gate = doc[doc.index("3. **Minimal backup**"):doc.index("4. **Build and import")]
        self.assertIn("PLANNED", gate)
        script = re.search(r"```bash\n(.*?)```", gate, re.S).group(1)
        lines = [l.strip() for l in script.splitlines() if l.strip() and not l.strip().startswith("#")]
        code = "\n".join(lines)
        for required in ("set -euo pipefail", "umask 077", 'mkdir -m 700 "$d"', "sudo -n k3s kubectl",
                         'file:/opt/data/state.db?mode=ro", uri=True', 'sqlite3.connect(":memory:")',
                         "dst.serialize()", '> "$d/state.db"', "test -s", "facts.json"):
            self.assertIn(required, code)
        for forbidden in ("rm ", "mv ", "/opt/data/backups", "mkdir -p /opt", " -t ", " -it ", " -i ",
                          "cat \"$d", "cp ", "installs/*/facts.json > "):
            self.assertNotIn(forbidden, code)
        # Every redirect targets the local backup directory only.
        for target in re.findall(r"(?<![<2&])> (\S+)", code):
            self.assertTrue(target.startswith('"$d/'), target)
        self.assertEqual(sorted(re.findall(r'> "\$d/([^"]+)"', code)), [".env", "config.yaml", "state.db"])
        rollback = doc[doc.index("## Rollback"):]
        self.assertNotIn("restore those too", rollback)


if __name__ == "__main__":
    unittest.main()
