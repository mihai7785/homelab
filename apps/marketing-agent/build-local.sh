#!/usr/bin/env bash
# Build on dockerhome, stream to k3s containerd, and remove only this build's cache.
set -Eeuo pipefail

here=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$here"
for cmd in ssh tar sha256sum git; do command -v "$cmd" >/dev/null; done
ssh_opts=(-o BatchMode=yes -o StrictHostKeyChecking=yes -o ConnectTimeout=8)
# Every file streamed into the build context is part of the fingerprint.
sources=(Dockerfile entrypoint.sh init.sh)
# Build only committed sources so the tag names the reviewed PR head.
if ! git diff --quiet HEAD -- "${sources[@]}" || [[ -n $(git ls-files --others --exclude-standard -- "${sources[@]}") ]]; then
  echo 'Image sources differ from HEAD; commit or check out the reviewed head first.' >&2
  exit 1
fi
source_hash=$(sha256sum "${sources[@]}" | sha256sum | cut -c1-16)
printf 'Source commit: %s\n' "$(git rev-parse HEAD)"
image="localhost/marketing-agent:v1.0.6-${source_hash}"
builder="marketing-agent-${source_hash}-$$"
helper_preexisting=1

remote() { ssh "${ssh_opts[@]}" dockerhome "$@"; }
node() { ssh "${ssh_opts[@]}" k3s-server-01 "$@"; }
cleanup() {
  remote "docker buildx rm --force '$builder' >/dev/null 2>&1" || true
  if (( helper_preexisting == 0 )); then
    # Remove only the BuildKit helper pulled for this run; refuse if in use.
    remote 'docker image rm moby/buildkit:buildx-stable-1 >/dev/null 2>&1' || true
  fi
}
trap cleanup EXIT

# This is intentionally not docker system/image/volume prune: other services
# use this daemon. This private buildx builder is the only intermediate cache.
docker_free=$(remote 'df -Pk /var/lib/docker | awk "NR==2 {print \$4}"')
node_free=$(node 'df -Pk /var/lib/rancher/k3s | awk "NR==2 {print \$4}"')
printf 'Image: %s; free KiB dockerhome=%s k3s-server-01=%s\n' "$image" "$docker_free" "$node_free"
# A trial build on 2026-11-01 fell from 4.6 GiB to 0.8 GiB free before
# loading the final image. Preserve headroom for NPM and other services.
min_docker_kib=$((8 * 1024 * 1024))
min_node_kib=$((8 * 1024 * 1024))
if (( docker_free < min_docker_kib || node_free < min_node_kib )); then
  echo 'Insufficient disk headroom (8 GiB required on each host); no build or import attempted.' >&2
  exit 1
fi
if ! remote 'docker image inspect moby/buildkit:buildx-stable-1 >/dev/null 2>&1'; then
  helper_preexisting=0
fi
remote "docker buildx create --name '$builder' --driver docker-container --bootstrap >/dev/null"
tar -cf - "${sources[@]}" | remote "docker buildx build --builder '$builder' --platform linux/amd64 --progress=plain --load --tag '$image' -"
remote "docker image inspect '$image' --format 'Built image={{.Id}} size={{.Size}} architecture={{.Architecture}}'"
image_id=$(remote "docker image inspect '$image' --format '{{.Id}}'")
image_arch=$(remote "docker image inspect '$image' --format '{{.Os}}/{{.Architecture}}'")
if [[ "$image_arch" != linux/amd64 ]]; then
  echo "Built image is $image_arch, not linux/amd64; import refused." >&2
  exit 1
fi
image_bytes=$(remote "docker image inspect '$image' --format '{{.Size}}'")
node_free_bytes=$(node 'df -B1 --output=avail /var/lib/rancher/k3s | awk "NR==2 {print \$1}"')
# Conservative import allowance: image bytes for containerd content and again
# for unpacked snapshots, plus the planned 5 GiB PVC (local-path has no quota).
# Leave 1 GiB above the 8 GiB critical alert even under that projection.
projected=$((node_free_bytes - 2 * image_bytes - 5 * 1024 * 1024 * 1024))
printf 'k3s pre-import free=%s image=%s projected free after import+5GiB PVC=%s bytes\n' "$node_free_bytes" "$image_bytes" "$projected"
if (( projected < 9 * 1024 * 1024 * 1024 )); then
  echo 'Projected disk below 9 GiB safety floor; image built, but import refused.' >&2
  exit 1
fi
if (( projected < 12 * 1024 * 1024 * 1024 )); then
  echo 'WARNING: projected usage of the full PVC could trigger the 12 GiB disk alert.' >&2
fi
# The only target is the k8s.io namespace in this server's k3s containerd.
remote "docker save '$image'" | node 'sudo -n k3s ctr -n k8s.io images import -'
node "sudo -n k3s ctr -n k8s.io images ls -q | grep -Fx '$image' >/dev/null"
node "sudo -n k3s ctr -n k8s.io images check | grep -F '$image'"
# The CRI image ID is the image config digest, the same value as Docker's ID.
node_id=$(node "sudo -n k3s crictl inspecti -o go-template --template '{{.status.id}}' '$image'")
if [[ "$node_id" != "$image_id" ]]; then
  printf 'Imported image ID %s does not match built image ID %s.\n' "$node_id" "$image_id" >&2
  exit 1
fi
printf 'Verified %s on k3s-server-01: image ID %s.\n' "$image" "$image_id"
printf 'Imported %s into k3s containerd (namespace k8s.io); removing dedicated build cache.\n' "$image"
