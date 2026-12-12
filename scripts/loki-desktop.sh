#!/usr/bin/env bash
# Compatibility entry point used by desktop services and the shortcut.
set -euo pipefail
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
plan=${1:?Specify a plan: b, c or d}
shift
exec bash "$repo/scripts/loki-plan.sh" "$plan" desktop "$@"
