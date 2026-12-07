#!/bin/sh
set -e
REPO=$(CDPATH= cd -- "$(dirname "$0")/.." && pwd)
"$REPO/scripts/install-service.sh"
DESKTOP_DIR="$HOME/.local/share/applications"
mkdir -p "$DESKTOP_DIR"
ENTRY="$DESKTOP_DIR/opencode-voice-console.desktop"
cat > "$ENTRY" <<EOF
[Desktop Entry]
Type=Application
Name=OpenCode Voice Console
Comment=Local voice console for OpenCode sessions
Exec=/usr/bin/systemctl --user start opencode-voice-console.service
Path=$REPO
Icon=audio-input-microphone
Terminal=false
StartupNotify=true
Categories=Development;Utility;AudioVideo;
EOF
chmod +x "$ENTRY"
if [ -d "$HOME/Desktop" ]; then
  SHORTCUT="$HOME/Desktop/OpenCode Voice Console.desktop"
  cp "$ENTRY" "$SHORTCUT"
  chmod +x "$SHORTCUT"
  printf 'Installed desktop shortcut %s\n' "$SHORTCUT"
fi
command -v update-desktop-database >/dev/null 2>&1 && update-desktop-database "$DESKTOP_DIR" >/dev/null 2>&1 || true
printf 'Installed %s\n' "$ENTRY"
