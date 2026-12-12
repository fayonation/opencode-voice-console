#!/usr/bin/env bash
# Compatibility entry point for the Plan B backend.
set -euo pipefail
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec bash "$repo/scripts/loki-plan.sh" b backend "$@"
