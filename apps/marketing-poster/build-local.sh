#!/usr/bin/env bash
# Build on dockerhome, stream to k3s containerd, and remove only this build's cache.
# Same conventions as apps/marketing-agent/build-local.sh. Run only at the
# approved deploy gate; it does not create Secrets, workloads or credentials.
set -Eeuo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$here"
for cmd in ssh tar sha256sum find sort; do command -v "$cmd" >/dev/null; done
ssh_opts=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8)
mapfile -t sources < <(find Dockerfile requirements.txt marketing_poster tests -type f -not -path '*/__pycache__/*' | LC_ALL=C sort)
source_hash=$(sha256sum "${sources[@]}" | sha256sum | cut -c1-16)
image="localhost/marketing-poster:v2-${source_hash}"
builder="marketing-poster-${source_hash}-$$"
helper_preexisting=1

remote() { ssh "${ssh_opts[@]}" dockerhome "$@"; }
node() { ssh "${ssh_opts[@]}" k3s-server-01 "$@"; }
cleanup() {
  remote "docker buildx rm --force '$builder' >/dev/null 2>&1" || true
  if (( helper_preexisting == 0 )); then
    remote 'docker image rm moby/buildkit:buildx-stable-1 >/dev/null 2>&1' || true
  fi
}
trap cleanup EXIT

# Not docker system/image/volume prune: other services use this daemon.
docker_free=$(remote 'df -Pk /var/lib/docker | awk "NR==2 {print \$4}"')
node_free=$(node 'df -Pk /var/lib/rancher/k3s | awk "NR==2 {print \$4}"')
printf 'Image: %s; free KiB dockerhome=%s k3s-server-01=%s\n' "$image" "$docker_free" "$node_free"
min_kib=$((8 * 1024 * 1024))
if (( docker_free < min_kib || node_free < min_kib )); then
  echo 'Insufficient disk headroom (8 GiB required on each host); no build or import attempted.' >&2
  exit 1
fi
if ! remote 'docker image inspect moby/buildkit:buildx-stable-1 >/dev/null 2>&1'; then
  helper_preexisting=0
fi
remote "docker buildx create --name '$builder' --driver docker-container --bootstrap >/dev/null"
# The Dockerfile runs the offline test suite and simulation; a failure aborts the build.
tar -cf - "${sources[@]}" | remote "docker buildx build --builder '$builder' --platform linux/amd64 --progress=plain --load --tag '$image' -"
remote "docker image inspect '$image' --format 'Built image={{.Id}} size={{.Size}} architecture={{.Architecture}}'"
image_bytes=$(remote "docker image inspect '$image' --format '{{.Size}}'")
node_free_bytes=$(node 'df -B1 --output=avail /var/lib/rancher/k3s | awk "NR==2 {print \$1}"')
# Image counted twice (content + snapshot) plus a planned 1 GiB ledger/Git PVC.
projected=$((node_free_bytes - 2 * image_bytes - 1024 * 1024 * 1024))
printf 'k3s pre-import free=%s image=%s projected=%s bytes\n' "$node_free_bytes" "$image_bytes" "$projected"
if (( projected < 9 * 1024 * 1024 * 1024 )); then
  echo 'Projected disk below 9 GiB safety floor; image built, but import refused.' >&2
  exit 1
fi
remote "docker save '$image'" | node 'sudo -n k3s ctr -n k8s.io images import -'
node "sudo -n k3s ctr -n k8s.io images ls -q | grep -Fx '$image' >/dev/null"
node "sudo -n k3s ctr -n k8s.io images check | grep -F '$image'"
printf 'Imported %s into k3s containerd (namespace k8s.io); removing dedicated build cache.\n' "$image"
