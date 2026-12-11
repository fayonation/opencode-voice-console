#!/usr/bin/env bash
# Launch one half of Plan C without changing the existing voice services.
set -euo pipefail
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo"
export PYTHONPATH="$repo/src${PYTHONPATH:+:$PYTHONPATH}"
export LOKI_PROFILE=c
export LOKI_CHAT_URL=http://127.0.0.1:8084
export LOKI_STATE_DIR="${XDG_STATE_HOME:-"$HOME/.local/state"}/opencode-voice-console-plan-c"

case "${1:-}" in
    backend)
        shift
        mkdir -p "$LOKI_STATE_DIR"
        exec "$HOME/.venvs/s2s/bin/python" -m opencode_voice_console.web \
            --port 8793 --state "$LOKI_STATE_DIR/web-plan-c.sqlite3" "$@"
        ;;
    desktop)
        shift
        exec bash "$repo/scripts/loki-desktop.sh" c "$@"
        ;;
    *)
        echo "Usage: $0 backend | desktop [--full | --show]" >&2
        exit 2
        ;;
esac
