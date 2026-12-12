#!/usr/bin/env bash
# Compatibility entry point for Plan C.
set -euo pipefail
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec bash "$repo/scripts/loki-plan.sh" c "$@"
