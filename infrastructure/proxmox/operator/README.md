# Proxmox operator helper (multi-host review artifact)

This directory holds the reviewed source for the Hermes Proxmox operator helper.
It is **not installed**. It is a review artifact: Hermes keeps running the
installed helper until the install gate below is passed.

## Approved hosts

The two PVE instances are standalone. They are not a cluster. The same VMID on
the two hosts means two unrelated guests, and the helper never migrates between
hosts.

| `--host`                | Node          | API endpoint         | Clone sources | Always refused           |
|-------------------------|---------------|----------------------|---------------|--------------------------|
| `homelab` (default, HP) | `homelab`     | `192.168.1.100:8006` | `120`, `9000` | `200`, `120`, `9000`     |
| `proxmox-rog` (ROG)     | `proxmox-rog` | `192.168.1.12:8006`  | `400`         | `200` (PBS), `102`, `400`|

The helper only uses these two entries of `~/.config/proxmox/operator.json`.
It ignores any other keys in that file and never adds them as hosts.

On both hosts:
- Clone targets must be VMIDs 400–499 that are free on the selected host.
- Every clone is a full clone into pool `agent-managed`.
- Normal actions (power, snapshot, backup, config, delete) apply only to unique,
  non-template QEMU members of `agent-managed` whose `node` matches the
  selected host.
- The ROG template `400` can be used as a clone source. It is never a target
  for power, config or delete actions.

## Config requirements (fail closed)

`operator.json` must meet all of these:
- It is a regular file. Symlinks are rejected.
- It is owned by the user running the helper.
- Its mode is exactly `0600`.

Each selected entry must meet all of these:
- It has exactly `host`, `token_id`, `secret` and `fingerprint`, plus an
  optional `node`. If `node` is present, it must equal the expected node.
- `host` resolves to the approved endpoint shown above.
- `fingerprint` is a SHA-256 certificate pin.
- The two hosts do not share a pin.

Every request checks the TLS pin before any token or HTTP bytes are sent. If a
certificate rotates, the helper fails until the pin is updated deliberately.
Plans record the pin, so a plan made before a pin change cannot be applied
afterwards. Errors never include token values.

## Invocation

```sh
H=<path to installed proxmox_operator.py>
python3 "$H" permissions                       # HP (default, unchanged behaviour)
python3 "$H" permissions --host proxmox-rog    # ROG: pool, 400, 200, 102, pbs, local-lvm, /
python3 "$H" pool --host proxmox-rog
python3 "$H" guard-check 401 --host proxmox-rog
python3 "$H" plan clone 400 --newid 401 --name rog-test --host proxmox-rog
python3 "$H" apply --plan <path> --approved-sha256 <sha> --confirm-approved   # no --host
```

### Output contract

Each command prints one JSON line. Its `result` has the same shape as in the
single-host helper:
- `permissions`: a flat `{path: {privilege: propagate-flag}}` map
- `guard-check`: `{vmid, member}`
- `plan`: `{plan, sha256, action, vmid, node, request, rollback}`
- `apply`: `{operation, vmid, task, readback}`

The only change for `permissions`, `guard-check`, `plan` and `apply` is an
additive top-level `"host"` field, so a success line looks like
`{"command":..., "host":..., "result":...}`. For `apply`, `host` is the host the
plan was bound to. `pool` keeps `result.pool` and `result.members`, and also adds
`result.host` and `result.node`. The paths listed by `permissions` depend on the
selected host (see the table above). Errors are still
`{"command":..., "error":...}` and exit with status 2.

`apply` has no `--host` option. The host, API endpoint, node and TLS pin all
come from the approved plan, which is bound to its hash, and are checked
against the current configuration.

On the plan's host, `apply` re-reads these before any write:
- pool membership
- privileges
- config digest
- VM status

`apply` then:
1. Reserves a one-use receipt.
2. Writes once.
3. Polls the UPID for identity and an `OK` exit status.
4. Reads back the result.

Plan formats:
- Schema-1 plans, written by the old helper, are accepted only for `homelab`.
- New plans use schema 2. They are written with mode `0600`.

Backups go to `pbs` with `remove=0`. The helper never deletes or prunes
backups.

## Tests (offline)

```sh
cd infrastructure/proxmox/operator
python3 -m py_compile scripts/proxmox_operator.py
python3 -m unittest discover -s tests -v
```

The tests use only fake config files and fake transports. They make no network
calls and need no credentials.

## Install gate

Hermes installs this **only after a separate explicit "da"** from the owner,
given after this review. Install steps at that point:
1. Back up the currently installed helper, for example to
   `proxmox_operator.py.bak-<UTC timestamp>`, with mode `0700`.
2. Copy `scripts/proxmox_operator.py` over it.
3. Run the offline tests, then the read-only `permissions` and `pool` commands
   for each host.

Nothing in this change modifies the installed helper, the skill or the config.
No VM is created.
