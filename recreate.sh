#!/usr/bin/env bash
# Run only after approval when this hub has active sessions.
set -euo pipefail

# Native session idleness and operator approval are separate prerequisites.
compose_args=()
if (( $# )); then
  if (( $# != 1 )) || [[ "$1" != --force-recreate ]]; then
    echo "Usage: ${0##*/} [--force-recreate]" >&2
    exit 2
  fi
  compose_args=(--force-recreate)
fi
stack_dir=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
cd "$stack_dir"
docker compose config -q
in_self() { [[ -f /.dockerenv && "$(cat /etc/hostname 2>/dev/null)" == "$(docker inspect antigravity --format '{{.Config.Hostname}}' 2>/dev/null)" ]]; }
sibling_status=$(docker inspect antigravity-recreate --format '{{.State.Status}}' 2>/dev/null || true)
case "$sibling_status" in
  ''|exited|dead) ;;
  *) echo "Cannot recreate Antigravity: antigravity-recreate is ${sibling_status}; inspect docker logs antigravity-recreate." >&2; exit 1 ;;
esac
if in_self; then
  if [[ -n "$sibling_status" ]]; then docker rm antigravity-recreate >/dev/null; fi
  image=$(docker inspect antigravity --format '{{.Config.Image}}')
  docker run -d --name antigravity-recreate \
    -v /var/run/docker.sock:/var/run/docker.sock \
    -v "$stack_dir:$stack_dir" -w "$stack_dir" --entrypoint bash "$image" \
    -c 'sleep 2 && docker compose config -q && docker compose up -d --remove-orphans "$@"' bash "${compose_args[@]}" >/dev/null
  echo 'Sibling started; inspect docker logs antigravity-recreate if needed.'
else
  docker compose up -d --remove-orphans "${compose_args[@]}"
fi
