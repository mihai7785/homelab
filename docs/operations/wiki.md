# Wiki.js 3 — operations and staged exposure

**Status (verified 2026-12-10):** Wiki.js and PostgreSQL are running in `wiki`;
the `wiki` Argo CD application is `Synced/Healthy`. The owner configured
Guests to deny page reads and created `sandbox/test`. An anonymous GET of
`/sandbox/test` through a new localhost port-forward returned 404 with the
same login HTML as `/login`; an authenticated MCP `get_page` succeeded. The
exposure changes in this PR are **not live until merge**; Argo CD auto-syncs
and auto-prunes, so merging applies them immediately. NPM #9 remains on its
old, decommissioned backend until a separately approved API update.

Scope: `gitops/apps/wiki.yaml`, `infrastructure/wiki/`,
`tests/gitops/test_wiki_manifests.py`. Wiki.js `3.9.0` + PostgreSQL `18.1` on
`raspberry-agentic-main` (arm64, SSD). Services remain ClusterIP; the new
Traefik IngressRoute uses the existing HTTP VIP `192.168.1.205:80`, after NPM
terminates TLS. The site hostname stays `*` until the owner changes it from
the HTTPS session after the NPM cutover (preserves localhost access meanwhile).

## What the manifests do

| Resource | Wave | Notes |
| --- | --- | --- |
| Namespace `wiki` | -3 | Pod Security `restricted`; `Delete=false,Prune=false` |
| StorageClass `local-path-retain` | -3 | `rancher.io/local-path`, `Retain`, `WaitForFirstConsumer`; default `local-path` class untouched; `Delete=false,Prune=false` |
| NetworkPolicy `default-deny` | -2 | All ingress and egress denied for every Pod |
| NetworkPolicy `postgres-from-wikijs` | -1 | PostgreSQL ingress: TCP 5432 from Wiki.js Pods only |
| NetworkPolicy `wikijs-egress` | -1 | Wiki.js egress: CoreDNS 53, PostgreSQL 5432, public IPv4 TCP 443 (private/reserved ranges excluded) |
| NetworkPolicy `wikijs-from-traefik` | -1 | Wiki.js ingress: TCP 3000 from Pods labelled `app.kubernetes.io/name=traefik` in namespace `traefik` only |
| ConfigMap `wikijs-config`, Services `postgres`, `wikijs` | 0 | ClusterIP only; `wikijs` 80 → 3000 |
| IngressRoute `wiki-7go` | 0 | `web` / Host `wiki.7go.dev` → Service `wikijs:80`; no TLS or redirect in Traefik |
| PVCs `postgres-data` 20Gi, `wikijs-data` 5Gi | 1 | `local-path-retain`, RWO; `Delete=false,Prune=false` |
| Deployments `postgres`, `wikijs` | 1 | 1 replica, Recreate, pinned `tag@digest`, `IfNotPresent`, hostname + arch nodeSelector, non-root, read-only root, no capabilities, RuntimeDefault seccomp, no SA token, no service links, probes, requests/limits |

PVCs share wave 1 with their Pods on purpose: with `WaitForFirstConsumer` a
PVC stays `Pending` until its Pod is scheduled, and Argo would wait forever on
a PVC placed in an earlier wave.

PostgreSQL 18 image layout: the volume is mounted at `/var/lib/postgresql`;
`PGDATA` is `/var/lib/postgresql/18/docker`. Wiki.js `dataPath` is
`/wiki/data` on `wikijs-data` (caches, temporary uploads, future page export).

### Upstream facts checked (Wiki.js tag `3.9.0` source)

- `$(VAR)` substitution in `config.yml`; `CONFIG_FILE` selects the file. The
  config mirrors `dev/build/config.yml` and the upstream Helm chart
  (`DB_PASS` as a block scalar, explicit `ssl: false`; an unset `DB_SSL`
  in the image's built-in config would not mean false).
- `ADMIN_EMAIL` / `ADMIN_PASS` are read **only when seeding an empty
  database** (`backend/models/users.ts`). An empty `ADMIN_PASS` falls back to
  the upstream default password, so the key must be non-empty.
- Health endpoints `/_live` and `/_ready`; image user `node` (UID 1000);
  Wiki.js creates its `wiki` schema and the `ltree`/`pg_trgm` extensions itself.
- Both image indexes contain `linux/arm64` (registry checked 2026-12-10).

## Original private-bootstrap pre-merge gate (historical)

1. Hermes and an independent reviewer have reviewed the diff;
   `python3 -m unittest tests/gitops/test_wiki_manifests.py` passes. (The
   full `discover` run also has a marketing-poster image-pin failure that
   predates this change.)
2. Read-only checks show nothing to collide with:
   ```bash
   kubectl get ns wiki
   kubectl get storageclass local-path-retain
   kubectl get ingress,ingressroute -A | grep -i wiki || true
   ```
   Expected: `NotFound`, `NotFound`, no output.
3. The owner is available to create Secret `wikijs-runtime` soon after merge.
4. NPM proxy host #9 and Pi-hole stay unchanged (still the decommissioned
   `192.168.1.200:3001` target).

## Original bootstrap post-merge observations (before the Secret existed)

```bash
kubectl -n argocd get application wiki
kubectl get ns wiki --show-labels
kubectl get storageclass local-path-retain
kubectl -n wiki get pvc,pods,svc,networkpolicy -o wide
kubectl get pv -o custom-columns=NAME:.metadata.name,CLAIM:.spec.claimRef.name,RECLAIM:.spec.persistentVolumeReclaimPolicy,NODE:.spec.nodeAffinity.required.nodeSelectorTerms[0].matchExpressions[0].values[0] | grep -E 'postgres-data|wikijs-data'
```

Expected: both Pods scheduled on `raspberry-agentic-main`; `postgres` in
`CreateContainerConfigError` (the Secret is referenced but absent) and
`wikijs` in `Init:0/1` (its `wait-for-db` init container needs no Secret and
loops until PostgreSQL listens); both PVCs
`Bound` (binding happens at scheduling, before containers start); PVs
`Retain` on `raspberry-agentic-main`; Argo app health `Progressing`/`Degraded`
until the Secret exists. No `Ingress` in namespace `wiki` at bootstrap time.
Stop and report if a Pod is placed elsewhere or a PV shows `Delete`.

## Owner: create the runtime Secret (after merge, before first start)

Keys: `DB_PASS` (PostgreSQL password for role `wiki`), `ADMIN_EMAIL`,
`ADMIN_PASS`. Values are typed at hidden prompts, written to a private
temporary directory and passed to kubectl as file names, so they never enter
argv, the environment of another process or shell history. Use a long
alphanumeric `DB_PASS` without whitespace and store all three in the password
manager first.

Run it in **bash** (zsh's `read -p` means something else and would write
empty values); the heredoc forces that. It refuses empty values and always
removes the temporary files.

```bash
bash <<'EOF'
set -eu
umask 077
d="$(mktemp -d -p "${XDG_RUNTIME_DIR:-/tmp}")"
trap 'rm -rf -- "$d"' EXIT
for k in DB_PASS ADMIN_EMAIL ADMIN_PASS; do
  IFS= read -rs -p "$k: " v < /dev/tty; echo
  [ -n "$v" ] || { echo "empty $k, aborting" >&2; exit 1; }
  printf '%s' "$v" > "$d/$k"
done
unset v
kubectl -n wiki create secret generic wikijs-runtime \
  --from-file="$d/DB_PASS" --from-file="$d/ADMIN_EMAIL" --from-file="$d/ADMIN_PASS"
EOF
kubectl -n wiki describe secret wikijs-runtime   # key names and byte sizes only
```

The kubelet retries automatically; no restart is needed. Timing matters:
`POSTGRES_PASSWORD` and `ADMIN_*` apply only on the **first** start against
empty volumes. Changing the Secret later does not change either password
(change them in PostgreSQL / the Wiki.js UI instead, then update the Secret).

```bash
kubectl -n wiki get pods -w
kubectl -n wiki logs deploy/postgres --tail=50
kubectl -n wiki logs deploy/wikijs --tail=100
```

Expect `Created administrator account <…> with the password from ADMIN_PASS`.
If it says "default password", stop: `ADMIN_PASS` was empty. Both Pods must
reach `Ready`: the Wiki.js HTTP probes come from the node, which relies on
k3s kube-router admitting node-local traffic despite `default-deny`. If
`wikijs` stays unready with probe timeouts, stop and report; do not loosen
the policy by hand.

## Owner: localhost-only setup

```bash
kubectl -n wiki port-forward --address 127.0.0.1 svc/wikijs 8080:80
```

Open `http://127.0.0.1:8080` on the same machine, sign in with the admin
account, then configure the title, Trust Proxy, authentication, groups and
the **Guests** group to deny read access. Keep the site hostname `*` while
administering over localhost; the owner will set `wiki.7go.dev` after the
approved NPM switch from the HTTPS session.

Anonymous-deny check: in a private browser window (no session) through the
same port-forward, the home page and a known page path must show the login
screen or an access-denied page, never page content.

A port-forward is tunnelled through the API server and kubelet straight into
the Pod network namespace. It bypasses NetworkPolicy and proves nothing about
normal ingress.

## Network policy probes (from Pods)

```bash
# Wiki.js -> PostgreSQL must connect; LAN targets must time out.
for t in postgres:5432 192.168.1.200:443 192.168.1.205:443; do
  kubectl -n wiki exec deploy/wikijs -c wikijs -- node -e '
    const [h, p] = process.argv[1].split(":");
    const s = require("node:net").connect({ host: h, port: +p, timeout: 3000 });
    s.on("connect", () => { console.log(process.argv[1], "OPEN"); process.exit(0) });
    s.on("timeout", () => { console.log(process.argv[1], "TIMEOUT"); process.exit(1) });
    s.on("error", (e) => { console.log(process.argv[1], e.code); process.exit(1) });' "$t"
done
```

Expected: `postgres:5432 OPEN`, both LAN targets `TIMEOUT`. Optionally, from
another namespace, a temporary probe Pod must time out on
`postgres.wiki.svc.cluster.local:5432` and `wikijs.wiki.svc.cluster.local:80`.
Like the marketing-poster rule, public TCP 443 includes the home WAN address:
if the router hairpins it, the Pod could reach NPM that way; probe and report.

## Restricted Traefik exposure (this PR)

**Pre-merge:** the owner has denied Guests page reads and the known published
`sandbox/test` returned login HTML for an anonymous request; authenticated MCP
`get_page` succeeded. Verify Traefik Pod label `app.kubernetes.io/name=traefik`
and namespace label `kubernetes.io/metadata.name=traefik` are still present.
This PR adds exactly one HTTP IngressRoute on `web` for `wiki.7go.dev` and
one ingress allow rule for Traefik Pods to Wiki.js TCP 3000. No new TLS Secret,
redirect, Pi-hole or NPM change. **The route is reachable directly on the VIP
as soon as Argo CD syncs**, before the NPM switch; the application must keep
Guests blocked. This is not a network-level access control for the VIP.

**Immediately after merge, before touching NPM:** read back Argo CD
`wiki` `Synced/Healthy`, `IngressRoute/wiki-7go`, and
`NetworkPolicy/wikijs-from-traefik`. Through `http://192.168.1.205` with
`Host: wiki.7go.dev`, verify `/` returns login HTML and `/sandbox/test` does
not reveal page content; confirm the six existing 7go.dev routes remain healthy
and NPM #9 still targets the old backend. If the VIP probe fails or reveals
content, stop; revert this PR through a new PR (never patch Argo objects by
hand). Only after these checks may the owner explicitly approve updating NPM
#9 to `http://192.168.1.205:80`, preserving all its other settings. Snapshot
NPM #9 JSON before any approved change. After cutover, test HTTPS/TLS, page
privacy and authenticated MCP externally, plus the six existing routes. The
owner then sets the Wiki hostname to `wiki.7go.dev` in the HTTPS admin session.
Restoring NPM #9's original target is a configuration rollback, **not** a
working service rollback: Wiki.js v2 at `192.168.1.200:3001` was removed.
Do not mutate the cluster by hand to expose or gate the wiki.

## Backups — PLANNED, NOT RUNNING

No backup exists for this wiki after merge. The PVs live on the Pi SSD, which
is not covered by the Proxmox VM backups; `Retain` only protects against
accidental PVC deletion, not disk loss. Until the items below are implemented
and a restore has been tested, treat the wiki as unbacked.

Nothing below exists yet. It describes a future Hermes-side procedure, to be
implemented and reviewed as a separate change once the wiki is running; it
is intentionally prose, not copy-ready commands. The model is Hermes' existing
one-time Homarr backup script, which lives in the Hermes workspace (not this
repo). No key material, passphrase or passphrase file belongs in Git.

1. **Passphrase.** Hermes generates a new random passphrase locally on the
   Hermes host into a private file (mode 0600). It is never written to the NAS,
   never passed on a command line and never stored in this repository. The
   owner decides where its recovery copy is kept; without it the encrypted
   backups are unrecoverable.
2. **PostgreSQL dump.** Hermes streams a custom-format `pg_dump` of database
   `wiki` (run inside the `postgres` Pod over its local socket, as role
   `wiki`) through `kubectl exec` straight into `gpg --symmetric --cipher-algo
   AES256 --s2k-count 65011712`, reading the passphrase from the 0600 file, so
   no plaintext dump touches disk. Whether the in-Pod local socket needs a
   password must be confirmed on the first real run.
3. **Page export.** The owner or Hermes adds a Wiki.js Local File System
   storage target with path `/wiki/data/export` (not the default
   `./data/content`: the image declares `VOLUME`s at `/wiki/data/content` and
   `/wiki/data/repo`, which the runtime may back with ephemeral storage; check
   with `kubectl -n wiki exec deploy/wikijs -c wikijs -- grep /wiki/data /proc/self/mountinfo`)
   and runs "Export Everything". Hermes then streams a tar of
   `/wiki/data/export` out of the `wikijs` Pod and encrypts it the same way.
4. **NAS copy and verification.** Only the encrypted files are copied to the
   NAS. Hermes then reads each file back from the NAS, compares its SHA-256
   with the local encrypted file, and test-decrypts the NAS copy: the dump
   must be readable by `pg_restore --list`, and the export tar must list
   cleanly. A run counts as a backup only if all of these checks pass.
5. **Still to agree with the owner:** schedule, retention, NAS target path
   and failure alerts. Git storage sync and NAS copies are **not** configured
   by this PR.

### Restore outline (planned; rehearse before relying on it)

1. Stop Wiki.js through a reviewed GitOps change (`replicas: 0`); `kubectl
   scale` would be reverted by selfHeal.
2. On the Hermes host, verify the NAS file's SHA-256 against the recorded
   value, decrypt it with the local passphrase file, and stream the dump into
   `pg_restore` running in the `postgres` Pod (`--clean --if-exists
   --no-owner` into database `wiki`). The exact command is written and tested
   with the backup job, in a scratch database first.
3. Restore `replicas: 1` via GitOps; check logs, sign in, spot-check pages.
4. If the PVC/PV itself is lost: first set `wikijs` to `replicas: 0` via
   GitOps (otherwise Wiki.js seeds and migrates the empty database before the
   restore), let the new `postgres-data` PVC bind, ensure Secret
   `wikijs-runtime` exists, restore the dump as above, then restore
   `replicas: 1`. A Released PV keeps its node directory for manual recovery.
5. The page export is a secondary copy: it can be re-imported through the
   Local File System target's import actions if the database cannot be
   restored.

## Notes

- `POSTGRES_USER=wiki` makes `wiki` the cluster superuser (the upstream chart
  instead creates a separate non-superuser app role). The impact is limited
  because the container is non-root and has no egress; splitting the roles
  would be a later change.

- Changing `wikijs-config` does not restart the Pod; follow with a Git change
  to the Deployment's pod template.
- Admin-area extension installs that write into the image's install directory
  will fail on the read-only root filesystem; that is intended.
