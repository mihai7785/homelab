# homelab-control-plane (read-only pilot)

A loopback-only dashboard that shows Proxmox nodes/guests, k3s node readiness with
non-ready Pod exceptions, and a small local Linux gRPC agent. It is a **read-only
vertical slice**, not a deployed management service: no write APIs, no shell, no jobs,
no GPU or remote agents, no authentication.

Every source reports its own `status` and `observed_at`:

| status    | meaning |
|-----------|---------|
| `ok`      | the source answered completely |
| `partial` | data shown, but an endpoint failed, returned nothing, or items were malformed (`errors`, e.g. `guests:timeout`, `nodes:no_data`, `nodes:incomplete`); a missing endpoint is `null`, never an empty list |
| `unknown` | no data: the source failed, timed out or is not configured. `error` is a short fixed code (`not_configured`, `timeout`, `exit_nonzero`, `rpc_unavailable`, `deadline_exceeded`, …); no counts are shown |

`status` describes the source's *availability*, not infrastructure health: a stopped VM
or a NotReady node is shown as such inside an `ok` source.

## Quick start (any Linux host, Python ≥ 3.10, offline after install)

```bash
cd apps/homelab-control-plane
python3 -m venv .venv            # or: uv venv --python 3.10 .venv (if ensurepip is missing)
.venv/bin/python -m pip install -r requirements-dev.txt   # or: uv pip install --python .venv/bin/python -r requirements-dev.txt
.venv/bin/python -m homelab_control_plane serve           # demo mode, http://127.0.0.1:8765/
```

`.venv/` is gitignored. Stop the server with Ctrl-C; nothing runs in the background.

## Demo vs live mode

- **Demo** (default, `--mode demo`): reads the bundled, fictional sample JSON in
  `homelab_control_plane/samples/` through the same parsers as live mode. Nothing
  external is contacted. Every file carries a `"_sample": "DEMO DATA …"` marker, the API
  returns `"sample_data": true` and `"sample": true` per source, and the UI shows a
  `DEMO MODE` banner. The samples intentionally include a partial Proxmox endpoint, a
  NotReady node, CrashLoopBackOff/ImagePullBackOff Pods and a completed Job.
- **Live** (`--mode live`, operator only): every dependency is optional and absent ones
  make that source `unknown` (`not_configured`); nothing is assumed to exist on coder-01.

  | source | requires | env |
  |---|---|---|
  | Proxmox | Hermes's pinned-TLS read-only helper (`nodes`, `guests`) | `HLCP_PROXMOX_HELPER` (default `~/.hermes/skills/proxmox-readonly/scripts/proxmox_readonly.py`), `HLCP_PROXMOX_PYTHON` (default `/usr/bin/python3`) |
  | k3s | an existing strict SSH alias (`BatchMode=yes`, `StrictHostKeyChecking=yes`); **unset by default** | `HLCP_K8S_SSH_ALIAS` |
  | agent | `python -m homelab_control_plane agent` running locally | `HLCP_AGENT_ADDRESS` (default `127.0.0.1:50051`, loopback only) |

  Manual validation on Hermes, two foreground terminals:

  ```bash
  .venv/bin/python -m homelab_control_plane agent
  HLCP_K8S_SSH_ALIAS=k3s-server-01 .venv/bin/python -m homelab_control_plane serve --mode live
  ```

Other settings: `HLCP_MODE`, `HLCP_PORT`. Snapshots are cached server-side for 20 s; the
page refreshes every 30 s. Timeouts: Proxmox helper 18 s per endpoint (both in
parallel), SSH/kubectl 20 s (`ConnectTimeout=5`, `--request-timeout=12s`), each gRPC
call 2 s, whole refresh 25 s (late sources become `unknown`). Commands run in their own
session, so a timeout kills the whole process group, and stdout is capped at 32 MiB while
reading. `StreamMetrics` clamps intervals to 1–30 s, stops after 300 s or `max_samples`
(default 60), and allows 2 concurrent streams so unary calls keep a free worker. If a
page refresh fails, the UI marks every source unknown rather than keeping old values.

## Layout

| path | role |
|---|---|
| `homelab_control_plane/transport.py` | bounded subprocess runner: argv list only, `shell=False`, stdin closed, stderr discarded, output cap, process-group kill on timeout, fixed error codes |
| `homelab_control_plane/parse.py` | pure parsers; allow-listed fields only (no Pod specs, env, annotations, helper error text or endpoint URLs) |
| `homelab_control_plane/sources.py` | wires transport → parser per source; demo readers use the samples |
| `homelab_control_plane/aggregate.py` | runs sources concurrently under one deadline; isolates failures as `unknown` |
| `homelab_control_plane/web.py` | FastAPI app: `GET /`, `/static/*`, `/api/overview`, `/api/healthz` only |
| `homelab_control_plane/agent.py` | gRPC `LabAgent` server (`/proc/meminfo`, root fs, 1-min load average) |
| `proto/homelab_control_plane/rpc/lab_agent.proto` | contract: `GetSystemInfo`, `GetResourceUsage`, `StreamMetrics` |
| `homelab_control_plane/rpc/lab_agent_pb2*.py` | generated stubs, checked in |

Regenerate stubs after editing the proto (grpcio-tools is pinned in
`requirements-dev.txt`, so output is reproducible; a test fails if they drift):

```bash
scripts/generate-proto.sh
```

## Testing

```bash
cd apps/homelab-control-plane
.venv/bin/python -m unittest discover -s tests -t . -v
.venv/bin/python -m compileall -q homelab_control_plane tests
```

The tests need no infrastructure. They cover parsing and readiness (Running-but-not-Ready
is an exception, Succeeded is not), partial Proxmox endpoints, failure isolation and
sanitised errors, subprocess/aggregate timeouts, SSH argv and alias validation, demo
mode, the web surface (CSP, Host header, no write methods) and the gRPC contract against
a real loopback server on an ephemeral port that is stopped after each test.

## Security limitations

- **Loopback only, no authentication.** The dashboard always binds `127.0.0.1` and
  rejects non-loopback Host headers; the agent refuses non-loopback addresses. gRPC is
  plaintext. Do not reverse-proxy, port-forward or expose either service.
- **No user input reaches a command.** Commands are fixed argv lists; the SSH alias comes
  from operator env and must match `^[A-Za-z0-9][A-Za-z0-9._-]{0,62}$` and is placed after
  `--`. The remote command is a constant `kubectl get`.
- **Kubernetes identity — deployment gate.** The live k3s reader runs
  `sudo -n k3s kubectl` over the Hermes SSH alias, i.e. the node's **cluster-admin**
  kubeconfig. That is acceptable only for the existing Hermes read-only pilot during
  manual, attended validation. **Any deployment of this app (service, timer, container,
  in-cluster workload, or any always-on use) is blocked until a dedicated read-only
  Kubernetes identity (e.g. a ServiceAccount bound to a `get/list` ClusterRole on
  `nodes` and `pods` only) has been separately designed and approved**, and the reader
  switched to it. cluster-admin must never be a production service identity.
- The Proxmox helper is Hermes's existing pinned-TLS read-only tool; this app neither
  ships nor reads its credentials. Raw stderr, exception text, helper error messages and
  endpoint URLs never appear in JSON; logs record only source name and error code.
- No credentials are in this directory; samples are fictional (`*.example.invalid`).

## Deliberate exclusions

No write/mutating APIs, generic shell or command execution, job scheduling, GPU or
Windows support, remote/installed agents, authentication or multi-user access, database
or persisted snapshots, alerts, Grafana replacement, container image, Kubernetes
manifests, GitOps or CI changes. Stopped guests are inventory, not failures. Metrics are
point-in-time snapshots.

## Rollback

The app is self-contained in `apps/homelab-control-plane/` and nothing deploys it.
Stop any foreground process (Ctrl-C), then revert the commit or delete the directory.
There is no state, service, or cluster object to clean up.
