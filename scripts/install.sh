#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."

if [ "$(uname -s)" = "Linux" ]; then
  uv sync
  mkdir -p "$HOME/.local/bin" \
    "$HOME/.local/share/applications" \
    "$HOME/.local/share/icons/hicolor/scalable/apps" \
    "$HOME/.local/share/icons/hicolor/symbolic/apps" \
    "$HOME/.local/share/icons/hicolor/512x512/apps" \
    "$HOME/.local/share/typhoon/Fonts"

  for bin_name in typhoon typhoon-gui; do
    target_bin="$HOME/.local/bin/$bin_name"
    if [ -e "$target_bin" ] && [ ! -L "$target_bin" ]; then
      echo "Refusing to replace an existing nonsymlink executable at $target_bin" >&2
      exit 1
    fi
    ln -sfn "$PWD/.venv/bin/$bin_name" "$target_bin"
  done

  "$HOME/.local/bin/typhoon" --json --version >/dev/null

  cp packaging/Fonts/*.ttf "$HOME/.local/share/typhoon/Fonts/"
  install -Dm644 typhoon/gui/typhoon-breeze.svg \
    "$HOME/.local/share/icons/breeze/apps/48/com.tuxpepe1893.typhoon.svg"
  cp packaging/typhoon.svg "$HOME/.local/share/icons/hicolor/scalable/apps/com.tuxpepe1893.typhoon.svg"
  cp packaging/typhoon-symbolic.svg "$HOME/.local/share/icons/hicolor/symbolic/apps/com.tuxpepe1893.typhoon-symbolic.svg"
  cp packaging/icons/com.tuxpepe1893.typhoon.png "$HOME/.local/share/icons/hicolor/512x512/apps/com.tuxpepe1893.typhoon.png"
  sed "s|^Exec=.*|Exec=$HOME/.local/bin/typhoon-gui|" \
    packaging/com.tuxpepe1893.typhoon.desktop \
    > "$HOME/.local/share/applications/com.tuxpepe1893.typhoon.desktop"

  if command -v update-desktop-database >/dev/null 2>&1; then
    update-desktop-database "$HOME/.local/share/applications" >/dev/null 2>&1 || true
  fi
  if command -v gtk-update-icon-cache >/dev/null 2>&1; then
    gtk-update-icon-cache -f -t "$HOME/.local/share/icons/hicolor" >/dev/null 2>&1 || true
  fi

  systemd_unit="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user/typhoon-homekit.service"
  if [ -f "$systemd_unit" ]; then
    "$HOME/.local/bin/typhoon" --json homekit enable >/dev/null
    systemctl --user restart typhoon-homekit.service || true
  fi

  echo "Installed Typhoon for Linux"
  echo "CLI: $HOME/.local/bin/typhoon"
  echo "GUI: $HOME/.local/bin/typhoon-gui (GTK4/Libadwaita on GNOME, Qt6 on KDE)"
  exit 0
fi

test -d build/Typhoon.app || ./scripts/build-app.sh
mkdir -p "$HOME/Applications" "$HOME/.local/bin"
target="$HOME/Applications/Typhoon.app"
if [ ! -e "$target" ] && [ -d /Applications/Typhoon.app ]; then
  target=/Applications/Typhoon.app
fi
if [ -e "$target" ]; then
  bundle_id=$(/usr/libexec/PlistBuddy -c 'Print CFBundleIdentifier' "$target/Contents/Info.plist" 2>/dev/null || true)
  if [ "$bundle_id" != "com.tuxpepe1893.typhoon" ]; then
    echo "Refusing to replace an unrelated application at $target" >&2
    exit 1
  fi
fi
if [ -e "$HOME/.local/bin/typhoon" ] && [ ! -L "$HOME/.local/bin/typhoon" ]; then
  echo "Refusing to replace an existing nonsymlink CLI at $HOME/.local/bin/typhoon" >&2
  exit 1
fi
staging=$(mktemp -d "$(dirname "$target")/.typhoon-install.XXXXXX")
cleanup() {
  install_status=$?
  if [ "$install_status" -ne 0 ] && [ -d "$staging/previous.app" ]; then
    if [ -e "$target" ]; then mv "$target" "$staging/failed.app"; fi
    mv "$staging/previous.app" "$target"
  fi
  rm -rf "$staging"
}
trap cleanup EXIT
ditto build/Typhoon.app "$staging/Typhoon.app"
codesign --verify --deep --strict "$staging/Typhoon.app"
"$staging/Typhoon.app/Contents/Resources/typhoon-backend" --json --version >/dev/null
if [ -e "$target" ]; then mv "$target" "$staging/previous.app"; fi
mv "$staging/Typhoon.app" "$target"
codesign --verify --deep --strict "$target"
ln -sfn "$target/Contents/Resources/typhoon-backend" "$HOME/.local/bin/typhoon"
python3 scripts/background.py enable
if [ -f "$HOME/Library/LaunchAgents/com.tuxpepe1893.typhoon.homekit.plist" ]; then
  "$target/Contents/Resources/typhoon-backend" --json homekit enable >/dev/null
  # enable is idempotent; an unchanged plist can still reference a replaced
  # executable. Restart the job so this installation's code is actually used.
  /bin/launchctl kickstart -k "gui/$(id -u)/com.tuxpepe1893.typhoon.homekit"
fi
echo "Installed $target"
echo "CLI: $HOME/.local/bin/typhoon"
