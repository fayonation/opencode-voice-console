#!/bin/sh
# This branch's desktop launcher. Raises this checkout's window, or starts
# its own service. It does not start opencode-voice-console.service: that
# unit stays the main-branch configuration.
set -e
REPO=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
set -a
# shellcheck disable=SC1091
. "$REPO/scripts/haru-voice.env"
set +a

systemctl --user start opencode-voice-console-haru.service >/dev/null 2>&1 || true
i=0
while [ "$i" -lt 40 ]; do
  if "$REPO/scripts/run.sh" --show >/dev/null 2>&1; then
    exit 0
  fi
  i=$((i + 1))
  sleep 0.2
done

exec "$REPO/scripts/run.sh"
