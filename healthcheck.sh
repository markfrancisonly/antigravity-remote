#!/usr/bin/env bash
# State and PID health in /run/antigravity/state; does not prove remote reachability.
set -euo pipefail
exec python3 /usr/local/lib/antigravity/supervisor.py --health
