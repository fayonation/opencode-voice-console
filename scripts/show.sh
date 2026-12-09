#!/bin/sh
# Open or raise the single voice-console window. Starts the user service when
# it is not running; otherwise asks the live instance to come to the front.
set -e
REPO=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
set -a
# shellcheck disable=SC1091
. "$REPO/scripts/console-voice.env"
set +a

systemctl --user start opencode-voice-console.service >/dev/null 2>&1 || true
i=0
while [ "$i" -lt 40 ]; do
  if "$REPO/scripts/run.sh" --show >/dev/null 2>&1; then
    exit 0
  fi
  i=$((i + 1))
  sleep 0.2
done

# The service did not answer (for example, no systemd session). Start the app
# directly rather than leaving the click doing nothing.
exec "$REPO/scripts/run.sh"
