# Marketing poster — live gate (prepare only)

**Do not merge this PR yet.** The current Deployment stays `POSTER_MODE=dry-run`; merging this PR makes ArgoCD switch it to `live` automatically. Do not copy credentials into Git, chat, shell arguments, environment variables, or NAS files. The producer `marketing-agent` never receives Meta/R2 credentials.

## Order and prerequisites

1. Merge the separate `focalabs-site` privacy-policy PR and verify **both production URLs** `/politica-de-confidentialitate/` and `/en/privacy-policy/` return 200. Configure the Meta app's privacy-policy URL to the public site URL only after that verification. The page covers the publishing app, not the entire site.
2. Mihai creates the dedicated R2 bucket `focalabs-poster-ig-temp` in the Cloudflare dashboard: **R2 object storage → Overview → Create bucket**, choose **default jurisdiction** (do not choose the EU/US jurisdiction-restricted bucket: the current poster validates only the default `https://<32-hex-account-id>.r2.cloudflarestorage.com` endpoint), Standard storage class, and create. A location hint is not a jurisdiction guarantee. In the bucket's **Settings → Public Development URL → Enable**, type `allow`, then copy its exact `https://pub-<32-hex>.r2.dev` Public Bucket URL and confirm Public URL Access = Allowed. No custom domain or DNS. The public development URL is rate-limited and not a production SLA; the owner accepted this low-volume v1 risk. Anyone holding an uploaded object's URL can fetch it until deletion (and caches may persist). No automatic lifecycle rule is needed: the poster deletes immediately after confirmed Instagram ingest/publish and verifies public 404; ambiguous attempts follow the bounded 25h reconciliation policy, not blind immediate deletion.
3. In **R2 Overview → Account Details → API Tokens → Manage → Create Account API token**, name it `focalabs-poster-ig-temp-rw`, select **Object Read & Write**, **Apply to specific buckets only** and choose exactly `focalabs-poster-ig-temp`, not Admin/All buckets. Copy the **Access Key ID** and **Secret Access Key** securely when shown (secret cannot be shown again), plus the S3 endpoint from R2 Overview. This is an S3 credential, not a Cloudflare REST API token; it can list/read/write/delete *all* objects inside this bucket. Do not share either key in chat or commit it. The exact dashboard labels may vary; verify the selected bucket and permission in the final review before creating the token.
4. Confirm the system-user `focalabs-poster` token, the **numeric** FocaLabs Facebook Page ID and the linked Instagram professional account ID with the Meta account owner. Do not use a personal-account token. Create the two Secrets below **only when Mihai is ready**; each command runs on `hermes-lab` in a shell with a controlling TTY. They prompt with echo disabled and send only a Secret JSON stream over the pinned `k3s-server-01` SSH alias to `sudo -n k3s kubectl create -f -`. `create` deliberately fails if a Secret already exists; investigate instead of overwriting. The Meta token and R2 keys never appear in argv/env, persistent files or command output. Do not use `set -x` or record the terminal session. The account ID/URLs are collected into the R2 Secret too, so no placeholders or account identifiers enter Git.

### Meta Secret: `marketing-poster-meta`

```bash
(set -o pipefail; set +x; umask 077
python3 - <<'PY' | ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes k3s-server-01 'sudo -n k3s kubectl -n marketing-poster create -f - -o name'
import base64, getpass, json, re

def ask(label, pattern=None):
    value = getpass.getpass(label + ': ')
    if not value or '\n' in value or (pattern and not re.fullmatch(pattern, value)):
        raise SystemExit('Invalid or empty input: ' + label)
    return value

page = ask('FocaLabs numeric Facebook Page ID', r'[1-9][0-9]{0,24}')
ig = ask('Linked numeric Instagram professional user ID', r'[1-9][0-9]{0,24}')
token = ask('focalabs-poster system-user Meta token')
values = {'token': token, 'fb-page-id': page, 'ig-user-id': ig,
          'live-ack': f'publish-live:{page}:{ig}'}
print(json.dumps({'apiVersion': 'v1', 'kind': 'Secret',
                  'metadata': {'name': 'marketing-poster-meta', 'namespace': 'marketing-poster'},
                  'type': 'Opaque',
                  'data': {key: base64.b64encode(value.encode()).decode()
                           for key, value in values.items()}}))
PY
)
```

### R2 Secret: `marketing-poster-r2`

```bash
(set -o pipefail; set +x; umask 077
python3 - <<'PY' | ssh -T -o BatchMode=yes -o StrictHostKeyChecking=yes k3s-server-01 'sudo -n k3s kubectl -n marketing-poster create -f - -o name'
import base64, getpass, json, re

def ask(label, pattern=None):
    value = getpass.getpass(label + ': ')
    if not value or '\n' in value or (pattern and not re.fullmatch(pattern, value)):
        raise SystemExit('Invalid or empty input: ' + label)
    return value

values = {
    'access-key-id': ask('R2 Access Key ID'),
    'secret-access-key': ask('R2 Secret Access Key'),
    'endpoint': ask('Default-jurisdiction S3 endpoint', r'https://[0-9a-f]{32}\.r2\.cloudflarestorage\.com'),
    'public-base-url': ask('Bucket Public Development URL', r'https://pub-[0-9a-f]{32}\.r2\.dev'),
}
print(json.dumps({'apiVersion': 'v1', 'kind': 'Secret',
                  'metadata': {'name': 'marketing-poster-r2', 'namespace': 'marketing-poster'},
                  'type': 'Opaque',
                  'data': {key: base64.b64encode(value.encode()).decode()
                           for key, value in values.items()}}))
PY
)
```

5. Read back **metadata and key names only** (never `kubectl get secret -o yaml/json` in chat, logs, or diagnostics). Before the live merge, verify the default-jurisdiction endpoint and public URL format, the bucket is empty or contains only intentionally managed temporary objects, and a separately authorized bounded R2 upload/public GET/delete test succeeds without leaking media. Verify the intended Meta Page/IG linkage and permissions, token validity without displaying it, app mode **Live**, and any review/advanced-access prerequisites. A dry-run card does not prove a Meta post is publicly visible. An unpublished Facebook test object or public post needs a separate explicit authorization; do not make one as part of this PR.
6. **Only after** the above gates and Mihai's decision to enable live publishing, he merges this GitOps PR last. ArgoCD self-sync changes only the Deployment env and Secret mounts; the Namespace, PVC, network boundary and pinned image stay unchanged. Read back the root and child Application at the merged revision, the running Pod's readiness/restarts, `python -m marketing_poster status` showing `live` without `fail_closed`, and the preserved ledger/PVC. A live-mode restart invalidates old dry-run cards; new media approval still requires Mihai pressing `Publică` on a fresh card. Never treat repo status as approval.

## Rollback

If the live rollout is unhealthy, do not publish or retry an ambiguous attempt. Revert this PR through a **new PR** restoring `POSTER_MODE=dry-run` and removing the Meta/R2 mounts and env references, then verify ArgoCD's merged revision and `dry-run` status; **preserve the existing ledger, PVC, audit and Secrets** for investigation/reconciliation. If the owner needs an immediate stop before a revert can sync, plan the exact Deployment scale-down/restart with the applicable change tier and get approval. Do not delete Secrets, public objects or backups as an automatic rollback; token revocation and R2 public-access changes are separate, explicitly approved network/access actions.
