#!/usr/bin/env bash
# Plan B backend: this branch's orchestration on its own port and state file.
# It runs *without* --audio: spoken output comes from LFM3 (:8082) and
# recognition from the streaming engine (:8083). V1 keeps :8791 untouched.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-4}"
exec /home/fay/.venvs/s2s/bin/python -m opencode_voice_console.web "$@" 2>/dev/null || \
exec /home/fay/.venvs/s2s/bin/python -m opencode_voice_console.web "$@"
