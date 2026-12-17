#!/bin/sh
set -eu
# The upstream root/s6 entrypoint (/init, stage2-hook.sh) is deliberately
# bypassed under restricted. Its state steps run in the marketing-init
# initContainer instead (init.sh). /opt/data is an fsGroup-backed PVC.
test -w /opt/data
mkdir -p "$XDG_RUNTIME_DIR"
chmod 0700 "$XDG_RUNTIME_DIR"
# One foreground gateway per HERMES_HOME, supervised by Kubernetes. With
# webapp.enabled it also serves the dashboard/Webapp on webapp.host:webapp.port.
exec /opt/hermes/.venv/bin/hermes gateway run --no-supervise --external-supervisor
