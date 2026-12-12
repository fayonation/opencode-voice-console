#!/usr/bin/env bash
# Shared desktop and backend. Plans differ only in engine and state settings.
set -euo pipefail
repo=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$repo"
plan=${1:-}
role=${2:-}
if [[ "$role" != desktop && "$role" != backend ]]; then
    echo "Usage: $0 {b|c|d} {desktop|backend} [options]" >&2
    exit 2
fi
case "$plan" in
    b) port=8792; state_name=opencode-voice-console ;;
    c) port=8793; state_name=opencode-voice-console-plan-c ;;
    d) port=8794; state_name=opencode-voice-console-plan-d ;;
    *) echo "Usage: $0 {b|c|d} {desktop|backend} [options]" >&2; exit 2 ;;
esac
shift 2

export PYTHONPATH="$repo/src${PYTHONPATH:+:$PYTHONPATH}"
export LOKI_PROFILE="$plan"
export LOKI_STATE_DIR="${XDG_STATE_HOME:-"$HOME/.local/state"}/$state_name"
unset LOKI_KOKORO_URL LOKI_LFM3_TTS LOKI_QWEN_TTS LOKI_SHARED_QWEN LOKI_LOCAL_MODEL LOKI_CHAT_TIMEOUT
export LOKI_CHAT_URL=http://127.0.0.1:8084
if [[ "$plan" == b ]]; then
    export LOKI_LFM3_TTS=1 LOKI_STREAMING_ASR=1
else
    export LOKI_KOKORO_URL=http://127.0.0.1:8791 LOKI_STREAMING_ASR=0
    if [[ "$plan" == d ]]; then
        export LOKI_SHARED_QWEN=1 LOKI_CHAT_URL=http://127.0.0.1:18081 LOKI_CHAT_TIMEOUT=12
        export LOKI_LOCAL_MODEL=local-llama/qwen4-35b-a3b-heretic-v2-ud-q4-k-xl
    fi
fi

case "$role" in
    backend)
        exec bash "$repo/scripts/loki-web.sh" --port "$port" \
            --state "$LOKI_STATE_DIR/web-plan-$plan.sqlite3" "$@"
        ;;
    desktop)
        export VOICE_TALKER=local VOICE_INSTANCE="opencode-voice-console-plan-$plan"
        export XDG_CONFIG_HOME="${LOKI_CONFIG_HOME:-${LOKI_PLAN_D_CONFIG_HOME:-"$HOME/.config/opencode-voice-console-plan-d"}}"
        export OPENCODE_VOICE_AUTOSTART=0
        export LOKI_BACKEND_URL="http://127.0.0.1:$port" LOKI_BACKEND_UNIT="loki-plan-$plan-web.service"
        python="$repo/.venv/bin/python"
        if [[ ! -x "$python" ]]; then
            python="$HOME/Projects/opencode-voice-console/.venv/bin/python"
        fi
        exec "$python" -m opencode_voice_console --restore-layout "$@"
        ;;
esac
