#!/bin/sh
# Desktop Haru config (2026-12-09), on the Intel iGPU.
# The NVIDIA card stays with the loaded coding model.
# No reference voice. Nemotron + Silero (already fetched) transcribe the
# same call so the console can hand the words to the OpenCode session.
set -eu
DEVICE="${1:-${HARU_DEVICE:-Vulkan1}}"
# The NVIDIA card normally holds the coding model. HARU_ALLOW_NVIDIA=1 is for
# runs where a small coding model was switched in to leave room for Haru.
case "$DEVICE" in
  gpu|Vulkan0)
    if [ "${HARU_ALLOW_NVIDIA:-0}" != "1" ]; then
      echo "refusing: ${DEVICE} is the NVIDIA card holding the coding model. Use Vulkan1, or set HARU_ALLOW_NVIDIA=1." >&2
      exit 1
    fi
    ;;
esac
# Readback voice for OpenCode's answers (HARU_READBACK_URL). It runs on the
# CPU at ~1.4x realtime: beside Haru on NVIDIA it ran Haru out of memory, and
# the iGPU is below realtime. It lives and dies with the Haru server.
speech serve qwen3-tts-0.6b --device cpu --host 127.0.0.1 --port 8081 &
READBACK=$!
trap 'kill "$READBACK" 2>/dev/null || true' EXIT INT TERM
# Sampling, seed and the card are sent by the client in each `start`
# (config.py), so they are not repeated here.
speech serve \
  haru-4b:q8_0 \
  nemotron-3.5-asr-streaming-0.6b \
  silero-vad \
  --device "$DEVICE" \
  --host 127.0.0.1 \
  --port 8080 \
  --language en
