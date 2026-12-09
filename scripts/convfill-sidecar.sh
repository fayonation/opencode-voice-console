#!/usr/bin/env bash
# Run the ConvFill Talker sidecar in the foreground (for development).
# Production path is convfill-talker.service (systemd user unit).
set -euo pipefail

REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
export CUDA_VISIBLE_DEVICES="${CUDA_VISIBLE_DEVICES-}"
export CONVFILL_MODEL_DIR="${CONVFILL_MODEL_DIR:-$HOME/Models/store/huggingface/hub/models--vysri--Qwen-0.6B-ConvFill/snapshots/9195fc16f0ba56743d956f0fab5eed2386665aff}"
export CONVFILL_PORT="${CONVFILL_PORT:-18090}"
export CONVFILL_THREADS="${CONVFILL_THREADS:-6}"
export PYTHONUNBUFFERED=1

exec taskset -c 8-19 "$HOME/.venvs/s2s/bin/python" \
  "$REPO/src/opencode_voice_console/talker_sidecar.py"