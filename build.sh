#!/usr/bin/env bash
# Resolve real release digests, avoiding stale 'latest' build-cache layers.
set -euo pipefail
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
version="${1:-${ANTIGRAVITY_AGY_VERSION:-1.5.24}}"
[[ "$version" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || { echo 'Use an exact X.Y.Z release.' >&2; exit 2; }
release=$(curl -fsSL "https://api.github.com/repos/google-antigravity/antigravity-cli/releases/tags/$version")
digest() {
  local hash
  hash=$(jq -er --arg name "agy_cli_linux_$1.tar.gz" '.assets[] | select(.name == $name) | .digest' <<<"$release")
  [[ "$hash" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo 'Release has no SHA256 digest.' >&2; return 1; }
  printf '%s' "${hash#sha256:}"
}
amd64=$(digest x64)
arm64=$(digest arm64)
docker compose config -q
docker compose build --pull --build-arg "AGY_VERSION=$version" \
  --build-arg "AGY_SHA256_AMD64=$amd64" --build-arg "AGY_SHA256_ARM64=$arm64"
echo 'Built. Deploy with bash recreate.sh when active sessions can be interrupted.'
