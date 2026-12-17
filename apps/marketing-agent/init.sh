#!/bin/sh
# marketing-init: one-shot state preparation run as the Deployment's
# initContainer, with the same image, UID, PVC and restrictions as the gateway.
#
# This image never runs upstream /init or docker/stage2-hook.sh, so their
# volume steps would otherwise be skipped on an image upgrade. This script runs
# the ones this workload needs, explicitly and in upstream order, using the
# pinned v1.0.6 interpreter and CLI:
#   1. config schema migration  (scripts/docker_config_migrate.py)
#   2. dependency generation refresh  (pm.recovery.refresh_dependencies). It
#      fails only if the refresh raises: a failed rebuild already falls back to
#      the image's own environment (logged). No GC of unused generations.
#   3. bundled skills sync  (tools/skills_sync.py; user-modified and
#      user-deleted bundled skills are kept, local skills are never touched)
#   4. webapp.enabled/host/port via `hermes config set`, read back two ways.
# Not run: root-only UID/chown steps (fsGroup covers ownership), .env/API key
# and auth.json seeding (no new credentials), the default-plugin preflight
# (see docs/marketing-agent-rollout.md), and s6 profile reconciliation.
#
# Fails closed: any failing step exits non-zero, so the gateway never starts.
# Idempotent: every step is a no-op once the volume is current.
# Step output goes only to a 0600 log on the PVC, never to the pod log, because
# migration and CLI messages can quote config.yaml or .env lines. It is kept
# outside logs/, which Hermes lists to the agent and the Webapp.
set -eu

home=/opt/data
py=/opt/hermes/.venv/bin/python
hermes=/opt/hermes/.venv/bin/hermes
logdir="$home/.marketing-init"
log="$logdir/init.log"

test -w "$home"
mkdir -p "$XDG_RUNTIME_DIR" "$logdir"
chmod 0700 "$XDG_RUNTIME_DIR" "$logdir"
if [ -L "$log" ]; then rm -f "$log"; elif [ -f "$log" ]; then mv -f "$log" "$log.1"; fi
(umask 077 && : > "$log")
chmod 0600 "$log"

step() {
  name=$1
  shift
  printf '\n== %s ==\n' "$name" >> "$log"
  if "$@" >> "$log" 2>&1; then
    printf '[marketing-init] %s: ok\n' "$name"
  else
    rc=$?
    printf '[marketing-init] %s: FAILED (exit %s); details only in %s\n' "$name" "$rc" "$log" >&2
    exit 1
  fi
}

# A CLI call runs Hermes's boot maintenance; keep it from spawning the detached
# default-plugin installer, which would be killed when this container exits.
cli() { HERMES_DISABLE_LAZY_INSTALLS=1 "$hermes" "$@"; }

# Compare the JSON readback of one key; only the last stdout line counts.
readback() {
  out=$(cli config get "$1" --json) || return 1
  got=$(printf '%s\n' "$out" | tail -n 1)
  if [ "$got" != "$2" ]; then
    printf 'readback mismatch for %s\n' "$1"
    return 1
  fi
}

step preflight "$py" -c '
import sys
from pathlib import Path
from hermes_cli.env_loader import selected_config_backend_name
home = Path(sys.argv[1])
backend = selected_config_backend_name(home)
if backend != "file":
    sys.exit(f"config backend is {backend!r}; this init only supports the file backend")
cfg = home / "config.yaml"
if cfg.is_symlink() or not cfg.is_file():
    sys.exit("config.yaml is missing or not a regular file; refusing to seed a new one")
' "$home"

# Writes backups/config/*pre-docker-migrate* before changing config.yaml/.env.
step config-migrate "$py" /opt/hermes/scripts/docker_config_migrate.py
# docker_config_migrate.py exits 0 on malformed YAML, a below-floor schema or a
# stopped step; require the schema to be current instead.
step config-schema-check "$py" -c '
import sys
from hermes_cli.config_migrations import migration_due
from hermes_cli.config_version_stamp import check_config_version
current, latest = check_config_version(raise_on_parse_error=True)
print(f"config schema {current} (image {latest})")
sys.exit(0 if current >= latest and not migration_due(current, latest) else "config schema migration incomplete")
'

step dependency-refresh "$py" -c '
from pathlib import Path
from pm.recovery import refresh_dependencies
print("dependency environment:", refresh_dependencies(Path("/opt/hermes")))
'

step skills-sync "$py" /opt/hermes/tools/skills_sync.py

step webapp-enabled cli config set webapp.enabled true
step webapp-host cli config set webapp.host 0.0.0.0
step webapp-port cli config set webapp.port 9119
step webapp-readback-enabled readback webapp.enabled true
step webapp-readback-host readback webapp.host '"0.0.0.0"'
step webapp-readback-port readback webapp.port 9119
# The gateway's own reader: a block it cannot use reads as off with a reason.
step webapp-validate "$py" -c '
import sys
from pathlib import Path
from gateway.webapp_listener import webapp_settings
s = webapp_settings(Path("/opt/data"))
print(f"webapp enabled={s.enabled} host={s.host} port={s.port} reason={s.reason}")
sys.exit(0 if (s.enabled, s.host, s.port, s.reason) == (True, "0.0.0.0", 9119, None) else "webapp settings not usable")
'

printf '[marketing-init] complete\n'
