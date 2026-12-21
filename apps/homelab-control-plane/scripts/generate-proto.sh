#!/usr/bin/env bash
# Regenerates the checked-in gRPC stubs from proto/. Run from anywhere:
#   scripts/generate-proto.sh [python]
# The python must have requirements-dev.txt installed (grpcio-tools pins protoc).
set -euo pipefail
app_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
python="${1:-$app_dir/.venv/bin/python}"
cd "$app_dir"
"$python" -m grpc_tools.protoc -Iproto --python_out=. --grpc_python_out=. \
  proto/homelab_control_plane/rpc/lab_agent.proto
echo "generated homelab_control_plane/rpc/lab_agent_pb2{,_grpc}.py with $("$python" -m grpc_tools.protoc --version)"
