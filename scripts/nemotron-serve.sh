#!/bin/sh
# Preparation only: streaming speech recognition (Nemotron 3.5 ASR + Silero VAD)
# through speech.cpp, on CPU. Nothing in the app calls this yet.
#
# Why: V1 records a clip and runs an offline recogniser at pause boundaries,
# which is why turns wait seconds and why long pauses split thoughts. Nemotron
# is a streaming encoder that emits text as audio arrives, so a later client can
# show words immediately and close turns on speech, not on a timer.
#
#   scripts/nemotron-serve.sh                 # foreground
#   speech 0.15.0 serve ... --port 8083       # what it runs
#
# Prototype client: ws://127.0.0.1:8083/v1/realtime (16 kHz mono PCM16), which
# streams partial text and reports VAD speech start/stop.
set -eu
PORT="${NEMOTRON_PORT:-8083}"
DEVICE="${NEMOTRON_DEVICE:-cpu}"
THREADS="${NEMOTRON_THREADS:-6}"
D="${SPEECHCPP_MODELS:-$HOME/Models/store/speechcpp/models}"

ASR=$(find "$D/sakasegawa--nemotron-3.5-asr-streaming-0.6b-GGUF" -name '*Q8_0.gguf' -print -quit)
VAD=$(find "$D/sakasegawa--silero-vad-GGUF" -name '*F32.gguf' -print -quit)
if [ -z "$ASR" ] || [ -z "$VAD" ]; then
    echo "missing Nemotron or Silero GGUF under $D" >&2
    exit 1
fi

exec speech serve "$ASR" "$VAD" \
    --device "$DEVICE" --threads "$THREADS" \
    --host 127.0.0.1 --port "$PORT" \
    --language en
