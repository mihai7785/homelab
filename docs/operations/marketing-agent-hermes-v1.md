# Marketing agent: Hermes v0.22.5 → v1.0.6 upgrade

**Status: draft PR preparation only.** Nothing in this change was built, imported,
deployed, backed up or run against a live host. The PR stays draft until the
pre-merge gates below are done; a merge is the owner's decision, and live
verification starts only after the owner's rollout.

## What changes

| Area | Before (live, v0.22.5) | After (this PR, v1.0.6) |
| --- | --- | --- |
| Base image | `nousresearch/hermes-agent@sha256:9c55…238d` | `nousresearch/hermes-agent:v1.0.6@sha256:0da3…0a80` (amd64 manifest) |
| Local tag | `localhost/marketing-agent:phase1-ef4b693f9079044e` | `localhost/marketing-agent:v1.0.6-<source hash>` (see the Deployment) |
| Containers | `hermes` (`hermes serve` on 9119) + `gateway`, shared PID namespace | one `gateway` (`hermes gateway run --no-supervise --external-supervisor`) serving the Webapp on 9119 |
| Volume steps | none (v0.22.5 config was current) | `marketing-init` initContainer, fails closed |
| Dashboard auth | `marketing-agent-serve-auth` on `hermes` | same Secret and keys on `gateway` |

The Service (`targetPort: http`), NetworkPolicies, PVC, namespace, node pin,
UID/GID 10000, `readOnlyRootFilesystem` and dropped capabilities are unchanged.
The marketing-poster workload is not touched.

## Verified upstream facts (2026-12-17, from the registry and the image layers)

- Tag `v1.0.6` exists; `1.0.6` (no `v`) does not (registry 404). Index digest
  `sha256:31757ca295c4f050a47c2712bf9f2dcb5bc5d0ce3478c9709aa730d81388638b`;
  linux/amd64 manifest
  `sha256:0da3703087b4e8d8382b02259be16d0741dcadd8427fb0cfa7c85370a9fb0a80`.
  `/opt/hermes/install-stamp.json`: `displayVersion` 1.0.6, commit
  `bfc3c81caa2837c53baa6930c3c9a458b1c0acc0`, `dirty: false`. The Dockerfile
  fails the build if the stamp differs.
- Image entrypoint is `/opt/hermes/docker/entrypoint-dispatch.sh` → s6 `/init` →
  `docker/stage2-hook.sh` (as root). `/usr/bin/tini` is still an s6 shim, so the
  derived image keeps installing real tini as `/usr/local/bin/marketing-tini`.
- Chromium is pm-staged at build time and its path baked into
  `/etc/hermes/chromium-executable-path`, which Hermes v1 reads itself
  (`hermes_cli/browser_runtime.py`). `AGENT_BROWSER_EXECUTABLE_PATH` is no longer
  read (config step 51→52 only migrates it), so the image stops exporting it.
  `/usr/local/bin/marketing-chromium` still points at the same binary.
- v1.0.6 has no Playwright extra in `pyproject.toml`/`uv.lock`; the agent's
  browser is `browser_exec` over CDP. The derived image keeps only the
  `playwright==1.64.0` Python library for local template rendering, with no
  `playwright install` (no second browser).
- `webapp` is a `DEFAULT_CONFIG` root in v1.0.6 (`enabled: false`,
  `host: 127.0.0.1`, `port: 9120`); `gateway/webapp_listener.py` binds the
  gateway's listener to `webapp.host:webapp.port` and gates a wildcard bind with
  dashboard sign-in. The basic-auth provider still reads
  `HERMES_DASHBOARD_BASIC_AUTH_USERNAME`, `_PASSWORD` and `_SECRET`.
- `gateway run` still accepts `--no-supervise` and `--external-supervisor`;
  `gateway.control_socket.identify_gateway` is unchanged, so the probes reuse it.

## Why an initContainer

Kubernetes never runs `/init` here (restricted pods cannot start as root, and the
image entrypoint is replaced), so `stage2-hook.sh` steps do **not** happen at
first boot. `apps/marketing-agent/init.sh` runs as the initContainer with the
same image, UID, PVC, `readOnlyRootFilesystem` and dropped capabilities, no
Secret, and its own `/tmp`. In order:

1. Preflight: config backend is `file` and `config.yaml` is a regular file
   (refuses to seed a new config).
2. `scripts/docker_config_migrate.py` (writes `backups/config/*pre-docker-migrate*`
   first), then a check that the schema stamp is current. The script itself exits
   0 on malformed YAML or a stopped step; the extra check fails closed instead.
3. `pm.recovery.refresh_dependencies` so no PM generation built for the old image
   boots the new code. It is a no-op (`base`) when the volume has no
   `installs/*/facts.json`. A failed rebuild does not fail the init: upstream
   falls back to the image's own environment and logs it; only an exception
   does. Unused-generation GC from stage2 is skipped, so old generations stay
   on disk, but the recorded selection may be rewritten (see Rollback).
4. `tools/skills_sync.py`: copies new bundled skills, updates only pristine ones,
   keeps user-modified and user-deleted bundled skills, never touches local
   skills.
5. `hermes config set webapp.enabled true`, `webapp.host 0.0.0.0`,
   `webapp.port 9119` (v1 CLI, no `--force`), read back with
   `hermes config get --json` and validated by the gateway's own
   `webapp_settings()` reader.

Any failure exits non-zero, so the gateway container never starts. Re-running
is safe but not write-free: the migration and `webapp.*` sets change nothing
once current (a `config set` may still rewrite `config.yaml` with the same
values); `skills_sync.py` rewrites `skills/.bundled_manifest` each run and, on a
new image, copies new bundled skills and updates pristine ones; the dependency
refresh is a no-op (`base`) while no `installs/*/facts.json` exists, but would
re-resolve or rebuild a selection if one appeared. Step output goes only to
`/opt/data/.marketing-init/init.log` (mode 0600, directory 0700, previous run
kept as `.1`, outside the `logs/` directory Hermes lists to the agent); the pod
log shows step names and exit codes only, because migration messages can quote
config lines. The first `hermes config set` also runs v1's own once-per-revision
boot maintenance (config migration, read-only `state.db` integrity check, CLI
exposure, default plugins with installs disabled); its errors are logged, not
fatal, and the explicit steps above are what gate the start.

Skipped on purpose: UID remap/chown (fsGroup), `.env` seeding and
`API_SERVER_KEY` generation (no new credentials; the loopback `api_server` stays
off unless `.env` already has a key, as today), `auth.json` bootstrap, s6
profile reconciliation, and the default-plugin preflight (next section). CLI
calls in the init run with `HERMES_DISABLE_LAZY_INSTALLS=1` so they cannot leave
a half-finished background install.

## Default plugins (owner decision, unchanged here)

The only v1.0.6 default catalog plugin is `hermes-mobile-app-connector`
(official, pinned commit `b9edfe2e`, category `platform`, `requires_hermes >=0.23.6`).
The init does not install it. After start, the gateway's own boot maintenance
installs it in the background when `security.allow_lazy_installs` is on (upstream
default), fetching from GitHub over the existing public egress. It adds
mobile pairing routes and device tools but gives no device access until a phone
is paired. To block it, set `security.allow_lazy_installs: false` or
`HERMES_DISABLE_LAZY_INSTALLS=1`; that also blocks other on-demand installs, so
it is not changed in this PR.

## Compatibility notes (no action in this PR)

- v0.23 bot-to-bot loop guard: `max_hops = 4`. The poster's Telegram
  Publish/Reject buttons belong to the separate marketing-poster workload.
- v0.23 removed `browser_navigate`, `browser_click`, `browser_type`,
  `browser_snapshot`, `browser_scroll`, `browser_press`, `browser_back`,
  `browser_vision`, `browser_get_images`, `browser_console` in favour of
  `browser_exec`. Local marketing skills live on the PVC, not in Git; check them
  with the read-only gate below.
- Fewer built-in skills ship; optional skill dependencies are not guaranteed.
- Generic webhooks: `X-Webhook-Signature` is replaced by
  `X-Webhook-Signature-V2` + `X-Webhook-Timestamp`. `hermes webhook list`
  reports the platform disabled, so no routes are created or changed.

## Pre-merge gates (in this order)

1. **Review** of this draft PR.
2. **Read-only legacy check** (planned, not run): from k3s-server-01, against the
   *current* pod, print only matching file paths:
   ```bash
   sudo k3s kubectl -n marketing-agent exec deploy/marketing-agent -c gateway -- \
     grep -rlE 'browser_(navigate|click|type|snapshot|scroll|press|back|vision|get_images|console)\b|AGENT_BROWSER_EXECUTABLE_PATH|X-Webhook-Signature([^-]|$)' \
     /opt/data/skills /opt/data/SOUL.md
   ```
   Any hit is fixed in the agent's own files after the upgrade, not in this PR.
3. **Minimal backup** (PLANNED: this procedure has not been run). Exactly
   three files, `config.yaml`, `.env` and an SQLite online backup of
   `state.db` (about 20.7 MB on 2026-12-17), go into a new owner-only directory
   on k3s-server-01 (not the NAS). The database is copied read-only
   (`mode=ro`) into memory inside the current pod and streamed to stdout, so no
   file is created, changed or deleted on the PVC, and nothing is written
   outside the backup directory. Nothing is printed except the directory name;
   do not open the copied `.env`. Run it on k3s-server-01, or from Hermes-lab
   with `ssh k3s-server-01 'bash -s' < backup.sh` (no TTY):
   ```bash
   set -euo pipefail
   umask 077
   k() { sudo -n k3s kubectl -n marketing-agent exec deploy/marketing-agent -c gateway -- "$@"; }
   # facts.json was absent on 2026-12-17; if a dependency selection appeared, stop and reassess.
   if [ "$(k sh -c 'set -- /opt/data/installs/*/facts.json; [ -e "$1" ] && echo present || echo absent')" != absent ]; then
     echo 'installs/*/facts.json present or unreadable: stop and reassess before merge' >&2; exit 1
   fi
   d="$HOME/marketing-agent-pre-v106-$(date -u +%Y%m%dT%H%M%SZ)"
   mkdir -m 700 "$d"
   k cat /opt/data/config.yaml > "$d/config.yaml"
   k cat /opt/data/.env > "$d/.env"
   k /opt/hermes/.venv/bin/python -c 'import sqlite3, sys; src = sqlite3.connect("file:/opt/data/state.db?mode=ro", uri=True); dst = sqlite3.connect(":memory:"); src.backup(dst); src.close(); sys.stdout.buffer.write(dst.serialize()); dst.close()' > "$d/state.db"
   for f in config.yaml .env state.db; do
     test -s "$d/$f" || { echo "backup file empty: $f" >&2; exit 1; }
   done
   head -c 16 "$d/state.db" | cmp -s - <(printf 'SQLite format 3\0') || { echo 'state.db copy is not an SQLite file' >&2; exit 1; }
   echo "backup complete: $d"
   ```
   The copy is checked only for existence, non-zero size and the SQLite
   header; there is no integrity audit, inventory or poster baseline. The
   backup directory is never deleted or changed by any later step.
4. **Build and import from the reviewed PR head**, before the merge:
   `bash apps/marketing-agent/build-local.sh` from a checkout of the exact head
   commit. It keeps the 8 GiB/9 GiB disk gates and the no-prune rule, refuses a
   non-amd64 image, and checks that the CRI image ID on k3s-server-01 equals the
   built Docker image ID. The printed tag must equal the Deployment's image (the
   test suite checks the hash). The old `phase1-ef4b693f9079044e` image stays on
   the node for rollback; do not delete it. The script refuses sources that
   differ from `HEAD`. If the CRI ID check reports a
   mismatch (e.g. a Docker containerd image store reports a manifest digest as
   `.Id`), stop and compare by hand before merging.
5. **Owner merge.** Argo auto-syncs; `Recreate` stops the old pod, then
   `marketing-init` runs once against the PVC. These config/skills writes are
   the rollout's state changes, not the PR's.

## Live verification after the owner's rollout

- `kubectl -n marketing-agent logs deploy/marketing-agent -c marketing-init`
  ends with `[marketing-init] complete`; pod Ready with one `gateway` container.
- Desktop: the existing loopback SSH tunnel to port 9119 shows the basic-auth
  sign-in, then the Webapp.
- Mobile SSH tab: Gateway host/port through the existing k3s-server-01
  port-forward (owner test).
- Cron jobs and local skills still listed; `hermes webhook list` unchanged.
- Poster: one dry-run Publish card and one Reject card (owner test).
- Chromium via `browser_exec` on a trusted local template only.

## Rollback

1. Confirm the old image is still on the node (kubelet may garbage-collect an
   unused image under disk pressure):
   `sudo k3s ctr -n k8s.io images ls -q | grep -Fx localhost/marketing-agent:phase1-ef4b693f9079044e`.
   If it is gone, rebuild it from commit `20fb6da` with that commit's
   `build-local.sh` before reverting.
2. Revert the PR (new PR, owner merge). `Recreate` stops the v1 pod and the
   two-container v0.22.5 pod returns. Do not delete the PVC.
3. Required before the old pod is trusted: restore the gate-3 `config.yaml`
   (it predates the migration and has no `webapp:` block; whether v0.22.5
   ignores `webapp:` is not verified). `backups/config/*pre-docker-migrate*`
   exists only if a migration ran. `facts.json` is not backed up (owner's
   minimal-backup decision): it was absent before merge, so
   `refresh_dependencies` should have reported `base` and recorded nothing.
   If `.marketing-init/init.log` shows any other result, stop and reassess
   before reverting instead of assuming the old selection can be restored.
4. Only if v0.22.5 cannot open `state.db`: move the current file aside (never
   delete it) and restore the gate-3 copy. Do not replace the database blindly.
   Synced bundled skills stay on the volume; their effect on v0.22.5 is not
   verified.
