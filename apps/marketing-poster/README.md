# marketing-poster

Publishes FocaLabs drafts to the Facebook Page and the Instagram professional
account **only** after Mihai presses "Publică" on a Telegram card for that exact
version. Specification: [`docs/operations/marketing-poster.md`](../../docs/operations/marketing-poster.md).

Default mode is **DRY-RUN**: Telegram cards and callbacks can run against the
real bot once a token exists. A pressed "Publică" runs every check, but never
constructs a Meta client, never uploads to R2 and never writes `poster-results`.

## v1 formats

| platform  | format      | media                          |
|-----------|-------------|--------------------------------|
| facebook  | `feed_post` | JPEG or PNG + text (`/{page}/photos`, bytes as multipart `source`) |
| instagram | `feed_post` | **JPEG only** + caption (temporary R2 `r2.dev` URL; PNG is rejected, never converted) |
| instagram | `reel`      | MP4 + caption (resumable upload to `rupload.facebook.com`, no R2) |
| facebook  | `reel`      | MP4 + description, Page Reel, audience **Public** (`/{page}/video_reels`, direct binary upload, no R2) |

Anything else is rejected and reported on Telegram without a Publish button.

### Facebook Page Reel (`facebook`/`reel`)

Contract: `docs/operations/marketing-poster-facebook-reels.md` (spec PR #30). The Instagram rules are not changed
(the generic header-only MP4 check still applies there, 3–900 s).

- Draft gate (`drafts.py`, `media.py`): `video/mp4`, `.mp4`, `media_type=video`, ≤ 50,000,000 B, description
  ≤ 2,200 characters (conservative: Meta documents none), **3–90 s**. A bounded stdlib sample-table probe
  (`media.video_profile`, ≤ 4096 boxes, no decoding, no subprocess, no ffmpeg) must positively establish: one
  non-fragmented video track `avc1`/`avc3` (with `avcC`) or `hvc1`/`hev1` (with `hvcC`); display size after
  the `tkhd` rotation (only 0/90/180/270° matrices) portrait 9:16 ±1 %, ≥ 540×960, coded sample-entry size
  agreeing with the `tkhd` size, square pixels (`pasp` 1:1 if present); average 23.97–60 fps from
  `stts`/`mdhd`; at most one audio track, `mp4a` with an `esds` proving MPEG-4 AAC LC (object type 2). Other
  handlers than `vide`/`soun`/`meta`/`tmcd` are rejected. This proves container metadata only, never that Meta
  will accept the stream; anything unprovable is rejected, never transcoded.
- Token: every Reel request (start, upload, status, finish, read-back) uses only the configured Page's own token
  from `MetaPublisher._page_graph` (as Facebook photos); it is derived and verified read-only after the callback recheck
  and before the first-mutation guard, and a missing/duplicate/unverified Page token or missing `CREATE_CONTENT` ⇒ `failed`
  `fb_page_token:<code>` (scheduled: `cancelled`) with no Meta mutation. Instagram keeps the system-user token.
- Publication (`meta.FacebookReel`): recheck → `POST /{page}/video_reels upload_phase=start` → the returned
  `video_id` is persisted (`ledger.record_progress`: existing `container_id` column, phase in `error` as
  `progress:<phase>`; no schema change) → the returned `upload_url` must be byte-for-byte one of Meta's two
  documented forms, `https://rupload.facebook.com/video-upload/<video_id>` or
  `https://rupload.facebook.com/video-upload/<configured version>/<video_id>` (anything else, or a missing URL,
  ⇒ `outcome_unknown`, no upload). Every start response audits `fb_reel_upload_url` with fixed labels only:
  `host` (`rupload.facebook.com`/`graph.facebook.com` when that is the parsed hostname, else `other_facebook_com`,
  `other_host`, `no_host`, `unparseable`, `not_string`, `missing`), `path_form` (`unversioned`/`versioned` when
  the path alone is `/video-upload/[<configured version>/]<video_id>`, else `other_path`/`missing`) and
  `reasons` (`none` when accepted, else e.g. `scheme`, `userinfo`, `port`, `host`, `path`, `query`, `fragment`,
  `control_or_space`, `non_ascii`), plus `path_shape`: the path only, digit runs as `<n>` (e.g.
  `/video-upload/<n>/<n>`), segments containing `%` as `<pct>` (never decoded), any other segment that is not a known structural literal
  as `<seg>`, or one fixed label (`<missing>`, `<not_string>`, `<unparseable>`, `<empty>`, `<too_long>`,
  `<too_many_segments>`, `<control>`, `<non_ascii>`); never the URL, hostname text, userinfo, query, fragment, raw
  path or video ID → binary POST of the
  snapshot bytes to that returned URL, unchanged, with
  `Authorization: OAuth`, `offset: 0`, `file_size` → `GET /<video_id>?fields=status` until upload and
  processing are `complete` → recheck again → phase `finish_sent` persisted → `upload_phase=finish`,
  `video_state=PUBLISHED`, `description=<exact caption>` **once** → read-back of `status,published,description,
  permalink_url,privacy`. `published` only with publishing `complete`, `published=true`, byte-exact
  description and privacy `EVERYONE` (all must be read back; the exact-caption comparison and the read-back
  fields must be confirmed against live Graph behaviour at the deployment gate).
- Outcomes: definitive rejection of `start`/upload, processing `error` or a failed recheck, all before `finish` ⇒
  `failed` (nothing can be published; the video ID is kept). Any `finish` error, even a 4xx, ⇒ `outcome_unknown`. Timeout/5xx/rate limit/unparseable answer at any stage, unexpected upload URL, processing not
  confirmed, contradictory or missing read-back ⇒ `outcome_unknown` + draft blocked, video ID kept. A crash
  after `start` recovers as `outcome_unknown` with `interrupted_during_publish:<phase>`. Nothing is retried or
  resumed automatically; read-only status reads may resolve an ambiguous `finish` only with full proof.

## v2 scheduling (`scheduled_at`)

Optional `meta.json` field: ISO 8601 local time with an explicit numeric offset, e.g.
`2026-12-05T10:00:00+02:00`, always interpreted in `Europe/Bucharest` (`schedule.py`). Absent or JSON
`null` = v1 immediate publish after an explicit „Publică”; both hash identically (same absence marker in the
v2 canonical hash), while changing to or from a non-null schedule changes the hash. A non-null value must be
a valid string: malformed strings, non-string types, naive times, `Z`, offsets that do not match
Europe/Bucharest at that instant and the nonexistent spring-forward hour are rejected without a card; the
autumn fold is told apart by the offset.
The zone rule is embedded (deterministic) and cross-checked against IANA tzdata when the host has it.

- Card: `Programat: sâmbătă 5 dec 2026, 10:00 (Europe/Bucharest, UTC+02:00)` (weekday computed).
- Future slot: „Publică” approves that exact version and slot only; it persists a `scheduled` attempt,
  reserves the per-draft slot and sends a one-use „Retrage” bound to the attempt. No Meta/R2 call before the slot.
- At the slot a timer thread (independent of the Telegram long poll) refetches Git, reconciles `poster-results`,
  claims `scheduled -> approval_received` atomically and runs the full recheck before the first mutation.
- Text/media/`scheduled_at`/status change while `scheduled` (seen by a poll or at the slot): the attempt is
  cancelled, „Retrage” disabled, a short notice sent and one new card issued only if the new version is eligible.
- „Retrage” is terminal for the draft (`blocks.withdrawn_by_owner`) until `rearm-draft`; refused once claimed.
- Past slot at card issue or at the press: only „Publică acum” (explicit immediate approval) or „Retrage”.
  A slot missed while the service or Git was down is never published late: `missed` + alert + new card.
- Cancelled/withdrawn/missed attempts are ledger/audit/Telegram only; `poster-results` keeps only real
  publish outcomes. Ledger schema 3; a schema-2 ledger is refused until migrated offline (below).

## Safety properties (enforced in code and tests)

- `H = SHA-256(v2 domain ‖ len‖draft_id ‖ len‖platform ‖ len‖format ‖ len‖media name ‖ len‖presence tag
  [‖ len‖scheduled_at bytes] ‖ len‖text bytes ‖ len‖media bytes)`, 8-byte big-endian lengths, no normalisation
  (`canonical.py`). v1 hashes never authorize a v2 approval; they are only used to honour v1 rejections.
- Card bytes are snapshotted immutably by `H` with the Git commit and blob IDs; publishing reads the
  snapshot and re-verifies `H` (`snapshots.py`).
- Callback: allowlisted numeric user **and** chat, same message ID, 128-bit one-use nonce (only its SHA-256
  is stored), deadline; atomic consume (`ledger.py`).
- Any new commit on `main` invalidates open cards. Before the first Meta mutation (and before the R2
  upload and `media_publish`) the poster refetches and requires the same commit, blobs, hash, `aprobat`
  status, no blocking result on `poster-results`, its own per-draft slot and the fixed Page/IG identity.
- One transactional slot per `draft_id`; no retries of mutating calls; ambiguous responses ⇒
  `outcome_unknown` + draft blocked until `reconcile-draft`.
- Results: one commit per result touching only `published/<draft_id>.json`, pushed without force to
  `refs/heads/poster-results` (the only ref the code can push), then read back by blob ID.
- Ledger missing/corrupt/foreign ⇒ the service refuses to start; results on `poster-results` unknown to
  the ledger, rewritten branches or an unknown nonce pressed by Mihai ⇒ global fail-closed.

## Commands

```bash
# Offline DRY-RUN simulation (local fixture repo, fake Telegram/Meta/R2):
python3 -m marketing_poster simulate            # prints a JSON report, exit 0 = passed

# Full offline test suite:
python3 -m unittest discover -s tests -t . -v

# In the Pod (all mutating commands take the instance lock: stop the service first):
python -m marketing_poster init-ledger --confirm-new-ledger   # explicit, refuses to overwrite
python -m marketing_poster run                                # long polling; DRY-RUN by default
python -m marketing_poster status
python -m marketing_poster reconcile-draft <draft_id> --resolution published|failed [--meta-id ID] --note "..."
python -m marketing_poster import-results                     # adopt poster-results records after a restore
python -m marketing_poster clear-fail-closed --reason "..."
python -m marketing_poster allow-reissue <draft_id>           # new card after failed/dry-run attempt
python -m marketing_poster rearm-draft <draft_id> --reason "..."   # lift an owner „Retrage” (explicit decision)
# Offline only, on a COPY of the schema-2 ledger (copy poster.sqlite3-wal too if it exists); never modifies
# the source or installs the result. A WAL-mode copy without -wal is refused unless --source-complete
# (service stopped cleanly, or the copy was made with `sqlite3 ... ".backup ..."`):
python -m marketing_poster migrate-ledger --source /backup/poster.sqlite3 --output /work/poster-v3.sqlite3
python -m marketing_poster r2-sweep                           # live only
```

## Configuration (environment; secrets are mounted files, never values)

| variable | notes |
|----------|-------|
| `POSTER_MODE` | `dry-run` (default) or `live` |
| `POSTER_DATA_DIR` | PVC mount, default `/data` (ledger, audit, snapshots, Git mirror) |
| `POSTER_GIT_REMOTE`, `POSTER_GIT_SSH_KEY_FILE`, `POSTER_GIT_KNOWN_HOSTS_FILE` | poster deploy key + pinned host key |
| `POSTER_TELEGRAM_TOKEN_FILE`, `POSTER_TELEGRAM_ALLOWED_USER_ID`, `POSTER_TELEGRAM_ALLOWED_CHAT_ID` | dedicated poster bot |
| `POSTER_FB_PAGE_ID`, `POSTER_IG_USER_ID`, `POSTER_LIVE_ACK` | live only; ACK must equal `publish-live:<page_id>:<ig_user_id>` |
| `POSTER_META_TOKEN_FILE`, `POSTER_GRAPH_API_VERSION` | live only; version default `v24.0`, verify at the Meta gate |
| `POSTER_R2_ENDPOINT`, `POSTER_R2_ACCESS_KEY_ID_FILE`, `POSTER_R2_SECRET_ACCESS_KEY_FILE`, `POSTER_R2_PUBLIC_BASE_URL` | live only; bucket fixed to `focalabs-poster-ig-temp`, public base must be its `https://pub-<id>.r2.dev` |

In dry-run, Meta and R2 variables are not read at all.

## Build

`build-local.sh` follows `apps/marketing-agent`: build on dockerhome, import into k3s containerd. The
Dockerfile runs the offline tests and simulation, so a failing check fails the build. Pin the base image
digest in the build PR (coder-01 has no registry access).
