#!/usr/bin/env bash
# Backend entry point. The shared audio service needs the s2s environment;
# backend-only runs can use the project venv.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")/.."
export PYTHONPATH="$PWD/src${PYTHONPATH:+:$PYTHONPATH}"
export OMP_NUM_THREADS="${OMP_NUM_THREADS:-4}"
export MKL_NUM_THREADS="${MKL_NUM_THREADS:-4}"

if [[ -n "${LOKI_WEB_PYTHON:-}" ]]; then
    python="$LOKI_WEB_PYTHON"
elif [[ -x "$HOME/.venvs/s2s/bin/python" ]]; then
    python="$HOME/.venvs/s2s/bin/python"
elif [[ -x "$PWD/.venv/bin/python" ]]; then
    python="$PWD/.venv/bin/python"
else
    python=python3
fi
if [[ ! -x "$python" ]]; then
    echo "Backend interpreter is not executable: $python" >&2
    echo "Set LOKI_WEB_PYTHON to a Python with the audio stack." >&2
    exit 1
fi
exec "$python" -m opencode_voice_console.web "$@"
