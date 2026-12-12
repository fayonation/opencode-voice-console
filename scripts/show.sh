#!/bin/sh
# Open the current Loki plan from the desktop shortcut, defaulting to Plan D.
set -e
REPO=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)

plan=d
for candidate in b c d; do
  if systemctl --user is-active --quiet "loki-plan-$candidate-desktop.service" ||
     systemctl --user is-active --quiet "loki-plan-$candidate-web.service"; then
    plan=$candidate
    break
  fi
done

systemctl --user start "loki-plan-$plan-desktop.service"
i=0
while [ "$i" -lt 40 ]; do
  if bash "$REPO/scripts/loki-desktop.sh" "$plan" --show; then
    exit 0
  fi
  i=$((i + 1))
  sleep 0.2
done

echo "Loki Plan $plan desktop did not open. Check loki-plan-$plan-desktop.service." >&2
exit 1
