# marketing-poster — DRY-RUN deployment runbook

**Status (2026-12-02):** manifests only. Nothing here has been built, imported,
applied or tested against the cluster. **Do not merge this PR before Mihai's
explicit "da" and the image import gate (G0).** `gitops/apps` is synced by the
app-of-apps with auto prune/selfHeal, so merging deploys immediately.

Scope: `gitops/apps/marketing-poster.yaml`, `infrastructure/marketing-poster/`,
static checks in `tests/gitops/`. DRY-RUN only: no Meta or R2 variable, Secret,
volume or config exists in the manifests; enabling live mode needs a separate
spec'd PR and approvals. Spec: [`marketing-poster.md`](marketing-poster.md).

## What the manifests do

| Resource | Wave | Notes |
| --- | --- | --- |
| Namespace `marketing-poster` | -3 | Pod Security `restricted` (enforce/audit/warn); `Delete=false,Prune=false` |
| NetworkPolicy `default-deny` | -2 | All ingress and egress denied for every Pod |
| NetworkPolicy `allow-public-egress` | -1 | UDP/TCP 53 to `1.1.1.1`/`1.0.0.1` only; TCP 443 + 22 to public IPv4 (RFC1918, CGNAT, loopback, link-local, benchmark, multicast, reserved excluded). No ingress, no CoreDNS, no IPv6 |
| ConfigMap `marketing-poster-github-known-hosts` | 0 | GitHub Ed25519 host key only (`SHA256:+DiY3wvvV6TuJJhbpZisF/zLDA0zPMSvHdkr4UvCOqU`) |
| PVC `marketing-poster-data` 1Gi local-path RWO | 1 | `/data`: ledger, audit, Git mirror, snapshots; `Delete=false,Prune=false` |
| Deployment `marketing-poster` | 1 | 1 replica, Recreate, `k3s-server-01`/amd64, `localhost/marketing-poster:v1-8e07d8da3e567019`, `imagePullPolicy: Never`, UID/GID/fsGroup 10001, read-only root, no capabilities, RuntimeDefault seccomp, no SA token, no service links, `dnsPolicy: None` |

No Service, Ingress, Secret, Job, ServiceAccount or RBAC. Image ENTRYPOINT/CMD
are unchanged (`tini -- python -m marketing_poster run`). There are no probes
(the poster has no health endpoint); it exits non-zero on config/ledger errors.

Secret dependencies (created imperatively by Mihai at G4, never in Git):

- `marketing-poster-telegram`: keys `bot-token` (file, mode 0440), `allowed-user-id`, `allowed-chat-id` (env via `secretKeyRef`).
- `marketing-poster-git`: key `id_ed25519` (file, mode 0440).

Both are non-optional: until both exist, the Pod stays in `ContainerCreating`/
`CreateContainerConfigError` and the poster process never starts. Secret files
are root-owned with group 10001, so ssh's "unprotected key" check (which only
applies to files owned by the running UID) does not reject 0440.

## Open blockers (must be resolved before the gate that needs them)

1. **Image not built.** The tag was computed by Hermes with the
   `build-local.sh` algorithm; it was not re-verified in this PR. At G0 the tag
   printed by `build-local.sh` must equal the pin, otherwise stop and update the pin.
2. **SSH UID lookup requires an image smoke test.** This PR adds an explicit
   `poster` passwd/group entry for UID/GID 10001 in the Dockerfile and checks it
   with `getent` during build. The image is not built yet, so the G2 keyless
   `ssh -T` probe must still prove OpenSSH can resolve the UID and verify the
   pinned GitHub host key before the Git Secret is created. Stop if it fails.
3. **Casa Eden draft not publishable.** See "Telegram test" below.
4. **`poster-results` branch** must exist and be readable with the new deploy key.
5. **Network enforcement unproven** until the G2 probes pass.
6. **Home WAN IP is "public".** The public-IPv4 rule allows the home's own
   WAN address; if the router does NAT loopback for forwarded 443/22, the Pod
   could reach LAN services that way. Probe it in G2; if reachable, add the WAN
   IP as a `/32` except (dynamic IPs make that fragile) or bring a new proposal.
7. **External DNS reachability.** If the LAN router intercepts or blocks
   outbound port 53, resolution via `1.1.1.1` fails; do not add CoreDNS/Pi-hole
   access to "fix" it — bring a new proposal.
8. **Backup coverage.** Confirm the local-path PV host directory on
   `k3s-server-01` (`/var/lib/rancher/k3s/storage/pvc-…`) is inside the nightly
   PBS backup of VM 301. Mihai accepted the nightly VM backup plus fail-closed
   manual reconciliation for v1; there is no separate PVC backup or restore
   rehearsal in this gate. Do not describe recoverability as tested.

## Order of operations

Each gate needs its own explicit approval. Stop at the first failure.

### G0 — image build and import (before merge)

Only after a new approval: run `apps/marketing-poster/build-local.sh` from the
reviewed GitOps PR branch at its exact tested head (the Dockerfile fix is in
this PR, not yet in `main`). It builds on `dockerhome` (running the offline test
suite) and imports into k3s containerd on `k3s-server-01`. Confirm
the printed image equals `localhost/marketing-poster:v1-8e07d8da3e567019` and
that `k3s ctr -n k8s.io images ls -q` lists it. Do not merge if it differs.

### G1 — merge and read-back (owner merges)

After merge, Argo syncs everything. Expected: Namespace, both policies,
ConfigMap, PVC `Bound` (the Pod is scheduled, which binds WaitForFirstConsumer),
Deployment Pod stuck on missing Secrets. Read back (no credentials involved):

- `kubectl get ns marketing-poster --show-labels` — three `restricted` labels.
- `kubectl -n marketing-poster get networkpolicy -o yaml` — matches Git.
- `kubectl -n marketing-poster get secret` — none.
- Pod spec env names: no `META`, `R2`, `FB_`, `IG_`, `LIVE`; `POSTER_MODE=dry-run`.
- `kubectl -n marketing-poster get pvc,pv -o wide` — PV on `k3s-server-01`.

### G2 — network probes from a scratch Pod (no credentials, no PVC)

The YAML alone proves nothing: k3s enforces NetworkPolicy with its embedded
controller, and Service VIP DNAT, host-local traffic and node ports can behave
differently from the spec. Create a throwaway Pod **in `marketing-poster`**
(so the policies select it) from the same image, not managed by Argo:

```yaml
apiVersion: v1
kind: Pod
metadata: { name: netprobe, namespace: marketing-poster }
spec:
  nodeSelector: { kubernetes.io/hostname: k3s-server-01 }
  automountServiceAccountToken: false
  enableServiceLinks: false
  dnsPolicy: None
  dnsConfig: { nameservers: [1.1.1.1, 1.0.0.1] }
  restartPolicy: Never
  securityContext:
    runAsNonRoot: true
    runAsUser: 10001
    runAsGroup: 10001
    seccompProfile: { type: RuntimeDefault }
  containers:
    - name: probe
      image: localhost/marketing-poster:v1-8e07d8da3e567019
      imagePullPolicy: Never
      command: ["python", "-c", "import socket,time;s=socket.socket();s.bind(('0.0.0.0',18080));s.listen(5);time.sleep(3600)"]
      securityContext:
        allowPrivilegeEscalation: false
        readOnlyRootFilesystem: true
        capabilities: { drop: ["ALL"] }
      volumeMounts:
        - { name: tmp, mountPath: /tmp }
        - { name: kh, mountPath: /run/config/github, readOnly: true }
  volumes:
    - { name: tmp, emptyDir: { sizeLimit: 64Mi } }
    - { name: kh, configMap: { name: marketing-poster-github-known-hosts } }
```

Probe via `kubectl exec` with short Python scripts (timeout 5 s): TCP connects
for TCP targets; for DNS, a hand-built query packet sent over UDP and over TCP
(length-prefixed) to each resolver, checking for a reply (the image has no `dig`;
a UDP "connect" proves nothing).

Must **succeed**:

- DNS queries for `api.telegram.org` and `github.com` to `1.1.1.1` and `1.0.0.1`, over UDP and TCP; `getaddrinfo` via the Pod resolv.conf.
- TCP 443 to `api.telegram.org` and `github.com`; TCP 22 to `github.com`.
- `ssh -F /dev/null -o BatchMode=yes -o StrictHostKeyChecking=yes -o UserKnownHostsFile=/run/config/github/known_hosts -T git@github.com`
  must end with `Permission denied (publickey)` — proves port 22, the pinned
  host key and a working passwd lookup (blocker 2), without any key.

Must **fail** (timeout/refused):

- `k3s-server-01` LAN IP and each Pi worker IP on 22, 80, 443 (ServiceLB hostPorts), 6443, 10250, and one NodePort.
- The node-side Pod gateway `10.42.0.1` (cni0) on 22 and 10250.
- Kubernetes API VIP `10.43.0.1:443`; CoreDNS VIP `10.43.0.10:53` UDP/TCP; a CoreDNS Pod IP `:53`.
- marketing-agent Pod IP `:9119` and its Service ClusterIP `:9119`.
- LAN gateway, Pi-hole (primary/secondary) `:53`, NAS `:443`/`:5001`, `dockerhome` `:22`.
- The home WAN IP on 443, 22 and every router-forwarded port (blocker 6).
- `169.254.169.254:80`; DNS to `8.8.8.8:53` over UDP and TCP; public TCP on a non-allowed port (e.g. `1.1.1.1:80`).
- An IPv6 literal, e.g. `[2606:4700:4700::1111]:443` (`github.com` has no AAAA record).

**Ingress check:** the netprobe listens on `0.0.0.0:18080` but has no
credentials or PVC. Confirm a local `127.0.0.1:18080` TCP connection succeeds
inside it. From a separate unpoliced, credential-free scratch Pod on the same
node (outside `marketing-poster`), confirm the sender can reach a known
unpoliced control listener, then confirm TCP to the netprobe Pod IP:18080
**fails**. Otherwise the ingress result is inconclusive; inspect source Pod
policy and CNI dataplane before asserting isolation. Do not expose a Service
or Ingress; remove both scratch Pods after testing.

Kubernetes NetworkPolicy does **not guarantee** blocking a Pod's traffic to its
resident node. The own-node and `10.42.0.1` negatives are nevertheless
**product isolation requirements**, not proof of correct/incorrect policy
syntax. If either actually connects to an open control port, stop before
Secrets and propose a separately approved host firewall/VM boundary; do not
waive the requirement merely because the YAML excludes private IP ranges.

Delete the probe Pod afterwards. If any negative probe connects, stop: no
Secrets, no ledger, new proposal. Record results (no credentials) in the PR.

### G3 — explicit ledger bootstrap (before any Secret exists)

The service never creates a ledger, and there is deliberately no init
container (an automatic init could replace a stale-but-real ledger). While the
Deployment Pod is still blocked on missing Secrets. Create a **new one-off**
restricted Pod based on the netprobe security context and nodeSelector, but
**replace** its listener command with
`["sh", "-c", "python -m marketing_poster init-ledger --confirm-new-ledger && python -m marketing_poster status"]`,
remove the `kh` ConfigMap volume/mount, and add `fsGroup: 10001` to Pod security
context and PVC `marketing-poster-data` mounted at `/data`. Set
`POSTER_MODE=dry-run`, `POSTER_DATA_DIR=/data`, resource limits, no Secrets,
no ConfigMap, no service-account token, and `restartPolicy: Never`. Do not reuse
the live netprobe Pod or attach the PVC to an arbitrary Pod.

`init-ledger` refuses with `ledger_already_exists` if a ledger is present —
that is a stop, not something to work around. Confirm `status` shows
`"mode": "dry-run"` and an empty ledger, then delete the Pod. Not added to
GitOps on purpose.

### G4 — Secrets (Mihai, only after G2 and G3)

- Hermes generates a separate poster deploy key only under a fresh explicit
  Tier 3 access approval; Mihai registers the **public** half as a **write**
  deploy key on `mihai7785/focalabs-marketing`. Deploy keys are repo-wide, not
  branch-scoped: application code limits pushes to `poster-results:published/`
  (accepted risk, see spec). The private half is never put in Git/chat or copied
  to the NAS; after G2/G3, create `marketing-poster-git` (key `id_ed25519`)
  from a protected private-key stream, not by typing it into a command or shell.
- Mihai creates `marketing-poster-telegram` **on `k3s-server-01`** only after
  Namespace/policies and G2/G3 are verified, using the command below. It reads
  token, allowed user ID and private chat ID silently via `read -s`; they do not
  enter the command text or shell history. It creates a new Secret from stdin,
  never prints its values, and does not update an existing Secret:

  ```bash
  (
    set +x
    trap 'unset TG_TOKEN TG_USER_ID TG_CHAT_ID' EXIT
    IFS= read -r -s -p 'Publisher bot token: ' TG_TOKEN; printf '\n'
    IFS= read -r -s -p 'Telegram user ID: ' TG_USER_ID; printf '\n'
    IFS= read -r -s -p 'Private chat ID: ' TG_CHAT_ID; printf '\n'
    [[ $TG_TOKEN =~ ^[0-9]+:[A-Za-z0-9_-]+$ && $TG_USER_ID =~ ^[1-9][0-9]{0,24}$ && $TG_CHAT_ID =~ ^-?[1-9][0-9]{0,24}$ ]] || { printf 'Invalid input; Secret not created.\n' >&2; exit 1; }
    printf '{"apiVersion":"v1","kind":"Secret","metadata":{"name":"marketing-poster-telegram","namespace":"marketing-poster"},"type":"Opaque","stringData":{"bot-token":"%s","allowed-user-id":"%s","allowed-chat-id":"%s"}}\n' "$TG_TOKEN" "$TG_USER_ID" "$TG_CHAT_ID" | sudo -n k3s kubectl create -f -
  )
  ```

  Do not run this before the new explicit deployment/network approval; do not
  paste the token into chat. Verify only the Secret name/key names via
  `kubectl describe secret`, never values.

### G5 — readiness and mode verification

- Pod `Running`, restart count 0, logs show DRY-RUN and no config/ledger errors.
- `kubectl exec … -- python -m marketing_poster status` reports `"mode": "dry-run"`.
- Namespace contains exactly the two Secrets; Pod env/volumes contain no Meta/R2 entries.
- First Git fetch succeeded (audit log), `poster-results` head unchanged.

## Telegram test — two one-use cards

**Blocked now:** the promised Casa Eden draft `20261203-ig-casa-eden-buton` is
`aprobat`, `instagram`/`feed_post`, but `media_file` is `media.png`. Poster v1
accepts only JPEG for Instagram feed and never converts, so it cannot send a
Publish card for this draft. Proceed only after the producer replaces it with a
JPEG on `main` of `focalabs-marketing` and Mihai accepts the new content hash.

Each card has a one-use nonce; one card cannot carry both clicks.

1. Card 1: Mihai presses **Publică**. In DRY-RUN this runs all checks and
   records a dry-run attempt; no Meta call, no R2 upload, no `poster-results` write.
2. Stop the poster. `kubectl scale` is reverted by selfHeal, so use a reviewed
   Git change to `replicas: 0`, wait for the Pod to terminate, then run a
   one-off restricted Pod on the PVC with
   `python -m marketing_poster allow-reissue 20261203-ig-casa-eden-buton`.
3. Restore `replicas: 1` via Git. The poster sends card 2 with a new nonce.
4. Mihai presses **Respinge** on card 2; this is terminal for that version.
5. Verify: ledger/audit show one dry-run attempt and one rejection and **zero
   Meta/R2/`poster-results` mutations**; `poster-results` head unchanged
   (`git ls-remote` before/after); runtime has no Meta/R2 variables or Secrets;
   Meta Graph/R2 endpoints were never contacted (no clients exist in DRY-RUN;
   network policy is a backstop, not the proof).

## Rollback

- Preferred: revert the PR or set `replicas: 0` in Git. Namespace and PVC carry
  `Delete=false,Prune=false`, so removing the Application or files keeps the
  ledger PVC (local-path reclaim policy is `Delete`; deleting the PVC or
  Namespace manually destroys the data).
- Emergency: delete the Telegram Secret and the Pod (it cannot restart without
  it); revoke the bot token with BotFather and remove the deploy key on GitHub.
- Never delete the PVC/PV, the node directory or PBS backups without a
  separate approval. After a restore, the poster fails closed until reconciled
  (`import-results`, `clear-fail-closed`), per the spec.
