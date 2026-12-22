#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")/.."

APP_ID="com.tuxpepe1893.typhoon"
RUNTIME="org.gnome.Platform"
RUNTIME_VER="${TYPHOON_FLATPAK_RUNTIME:-51}"
SDK="org.freedesktop.Sdk"
SDK_VER="${TYPHOON_FLATPAK_SDK:-26.08}"
BUILD_DIR="build/flatpak-build"
REPO_DIR="build/flatpak-repo"
BUNDLE="build/${APP_ID}.flatpak"

SRC_DIR="build/flatpak-src"
rm -rf "$BUILD_DIR" "$REPO_DIR" "$SRC_DIR"
mkdir -p build "$SRC_DIR"
cp -R typhoon pyproject.toml README.md LICENSE "$SRC_DIR/"

# Detect Python minor version inside the SDK (e.g. python3.14)
PY_VER=$(flatpak run --command=python3 "${SDK}//${SDK_VER}" -c 'import sys; print(f"python{sys.version_info.major}.{sys.version_info.minor}")')
SITE_DIR="/app/lib/${PY_VER}/site-packages"

flatpak build-init "$BUILD_DIR" "$APP_ID" "${SDK}//${SDK_VER}" "${RUNTIME}//${RUNTIME_VER}"

# Install typhoon and its runtime dependencies inside the SDK sandbox using pip
flatpak build --share=network --filesystem="$PWD/$SRC_DIR" "$BUILD_DIR" \
  python3 -m pip install --no-cache-dir --prefix=/app "$PWD/$SRC_DIR"

# Install desktop entry, AppStream metainfo, icon, and fonts
install -Dm644 packaging/com.tuxpepe1893.typhoon.desktop \
  "${BUILD_DIR}/files/share/applications/${APP_ID}.desktop"
install -Dm644 packaging/com.tuxpepe1893.typhoon.metainfo.xml \
  "${BUILD_DIR}/files/share/metainfo/${APP_ID}.metainfo.xml"
install -Dm644 packaging/typhoon.svg \
  "${BUILD_DIR}/files/share/icons/hicolor/scalable/apps/${APP_ID}.svg"
install -d "${BUILD_DIR}/files/share/typhoon/Fonts"
install -m644 packaging/Fonts/*.ttf "${BUILD_DIR}/files/share/typhoon/Fonts/"
install -Dm644 LICENSE "${BUILD_DIR}/files/share/licenses/${APP_ID}/LICENSE"

flatpak build-finish "$BUILD_DIR" \
  --command=typhoon-gui \
  --share=network \
  --share=ipc \
  --socket=wayland \
  --socket=fallback-x11 \
  --device=dri \
  --talk-name=org.freedesktop.secrets \
  --env="PYTHONPATH=${SITE_DIR}"

flatpak build-export "$REPO_DIR" "$BUILD_DIR"
flatpak build-bundle "$REPO_DIR" "$BUNDLE" "$APP_ID"

flatpak install --user --reinstall -y "$BUNDLE"
echo "Built bundle: $PWD/$BUNDLE"
echo "Installed Flatpak: $APP_ID (run with: flatpak run $APP_ID)"
