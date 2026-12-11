#!/bin/sh
# Plan B: LFM3-Audio-2B (llama.cpp) as the spoken voice on CPU.
#
# V1 keeps Parakeet recognition, endpointing and OpenCode routing; this server
# only replaces Kokoro/Qwen synthesis. The GGUF set lives in the central store
# and was placed there by the FDM run in /tmp/opencode/fdm-run-lfm3-audio-q8.json.
set -eu
D="${LFM3_DIR:-/mnt/bigdata/Models/store/lfm3/LFM3-Audio-2B-GGUF}"
SERVER="${LFM3_SERVER:-$HOME/.local/opt/llama.cpp-v1.1.1/build/bin/llama-server}"
PORT="${LFM3_PORT:-8082}"
exec "$SERVER" \
  -m "$D/LFM3-Audio-2B-Q8_0.gguf" \
  -mm "$D/mmproj-LFM3-Audio-2B-Q8_0.gguf" \
  -ngl 0 -t "${LFM3_THREADS:-10}" -tb "${LFM3_THREADS:-10}" \
  --host 127.0.0.1 --port "$PORT" --no-webui \
  --tts-lang en-gb --tts-voice female \
  --ctx-size 4096 --metrics
