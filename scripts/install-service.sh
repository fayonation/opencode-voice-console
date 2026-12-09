#!/bin/sh
# Install this branch's user service only. The main-branch unit
# opencode-voice-console.service is left as it is.
set -e
REPO=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
UID_NUM=$(id -u)
RUNTIME=${XDG_RUNTIME_DIR:-/run/user/$UID_NUM}
if [ -z "${WAYLAND_DISPLAY:-}" ] && [ -S "$RUNTIME/wayland-0" ]; then
  WAYLAND_DISPLAY=wayland-0
fi
if [ -z "${QT_QPA_PLATFORM:-}" ]; then
  if [ -n "${WAYLAND_DISPLAY:-}" ]; then
    QT_QPA_PLATFORM=wayland
  else
    QT_QPA_PLATFORM=xcb
  fi
fi
if [ -x "$REPO/.venv/bin/python" ]; then
  PY="$REPO/.venv/bin/python"
else
  PY=$(command -v python3)
fi
DBUS=${DBUS_SESSION_BUS_ADDRESS:-unix:path=$RUNTIME/bus}
EXTRA=""
if [ "$QT_QPA_PLATFORM" = "xcb" ]; then
  EXTRA="Environment=DISPLAY=${DISPLAY:-:0}"
  if [ -n "${XAUTHORITY:-}" ]; then
    EXTRA="$EXTRA
Environment=XAUTHORITY=$XAUTHORITY"
  fi
fi
UNIT_DIR="$HOME/.config/systemd/user"
mkdir -p "$UNIT_DIR"
UNIT="$UNIT_DIR/opencode-voice-console-haru.service"
cat > "$UNIT" <<EOF
[Unit]
Description=OpenCode Voice Console (Haru, this checkout)
After=graphical-session.target
StartLimitIntervalSec=60
StartLimitBurst=10

[Service]
Type=simple
Environment=XDG_RUNTIME_DIR=$RUNTIME
Environment=WAYLAND_DISPLAY=${WAYLAND_DISPLAY:-}
Environment=QT_QPA_PLATFORM=$QT_QPA_PLATFORM
Environment=DBUS_SESSION_BUS_ADDRESS=$DBUS
Environment=PYTHONUNBUFFERED=1
EnvironmentFile=$REPO/scripts/haru-voice.env
$EXTRA
WorkingDirectory=$REPO
ExecStart=$PY -m opencode_voice_console --compact
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF
systemctl --user daemon-reload
printf 'Installed %s\n' "$UNIT"
printf 'Main unit opencode-voice-console.service was not changed.\n'
