#!/usr/bin/env bash
# Plan D shares the resident Qwen4 through local-admit; it never loads a model.
set -euo pipefail
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo"
export PYTHONPATH="$repo/src${PYTHONPATH:+:$PYTHONPATH}"
export LOKI_PROFILE=d
export LOKI_CHAT_URL=http://127.0.0.1:18081 LOKI_SHARED_QWEN=1 LOKI_CHAT_TIMEOUT=12
export LOKI_LOCAL_MODEL=local-llama/qwen4-35b-a3b-heretic-v2-ud-q4-k-xl
export LOKI_STATE_DIR="${XDG_STATE_HOME:-"$HOME/.local/state"}/opencode-voice-console-plan-d"

case "${1:-}" in
    backend)
        shift
        mkdir -p "$LOKI_STATE_DIR"
        exec "$HOME/.venvs/s2s/bin/python" -m opencode_voice_console.web \
            --port 8794 --state "$LOKI_STATE_DIR/web-plan-d.sqlite3" "$@"
        ;;
    desktop)
        shift
        exec bash "$repo/scripts/loki-desktop.sh" d "$@"
        ;;
    *)
        echo "Usage: $0 backend | desktop [--full | --show]" >&2
        exit 2
        ;;
esac
