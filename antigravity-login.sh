#!/usr/bin/env bash
# Guided interactive Google OAuth sign-in for Antigravity CLI.
set -euo pipefail
if [[ ! -t 0 || ! -t 1 ]]; then
  echo 'Run: docker exec -it antigravity antigravity-login' >&2
  exit 2
fi
mkdir -p /run/antigravity
exec 9>/run/antigravity/login.lock
flock -n 9 || { echo 'Another Antigravity login is in progress.' >&2; exit 1; }
echo 'Select Google OAuth, open its URL in your browser, then paste the returned code here.'
echo 'The supervisor detects saved sign-in automatically, even if SSH disconnects.'
echo 'Use /exit when finished to close this login session.'
# The official SSH flow uses a Google HTTPS callback + code, without a listener.
export SSH_CONNECTION="${SSH_CONNECTION:-127.0.0.1 1111 127.0.0.1 22}"
set +e
agy
status=$?
set -e
touch /run/antigravity/login-complete
exit "$status"
