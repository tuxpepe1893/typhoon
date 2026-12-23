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
cp -R typhoon pyproject.toml README.md LICENSE packaging/flatpak/requirements.txt "$SRC_DIR/"

# Detect Python minor version inside the SDK (e.g. python3.14)
PY_VER=$(flatpak run --command=python3 "${SDK}//${SDK_VER}" -c 'import sys; print(f"python{sys.version_info.major}.{sys.version_info.minor}")')
SITE_DIR="/app/lib/${PY_VER}/site-packages"

flatpak build-init "$BUILD_DIR" "$APP_ID" "${SDK}//${SDK_VER}" "${RUNTIME}//${RUNTIME_VER}"

# Install typhoon and its runtime dependencies inside the SDK sandbox using pip
flatpak build --share=network --filesystem="$PWD/$SRC_DIR" "$BUILD_DIR" \
  python3 -m pip install --no-cache-dir --prefix=/app -r "$PWD/$SRC_DIR/requirements.txt" "$PWD/$SRC_DIR"

# Install desktop entry, AppStream metainfo, Breeze and Adwaita icons, and fonts
install -Dm644 packaging/com.tuxpepe1893.typhoon.desktop \
  "${BUILD_DIR}/files/share/applications/${APP_ID}.desktop"
install -Dm644 packaging/com.tuxpepe1893.typhoon.metainfo.xml \
  "${BUILD_DIR}/files/share/metainfo/${APP_ID}.metainfo.xml"
install -Dm644 typhoon/gui/typhoon-breeze.svg \
  "${BUILD_DIR}/files/share/icons/breeze/apps/48/${APP_ID}.svg"
install -Dm644 packaging/typhoon.svg \
  "${BUILD_DIR}/files/share/icons/hicolor/scalable/apps/${APP_ID}.svg"
install -Dm644 packaging/typhoon-symbolic.svg \
  "${BUILD_DIR}/files/share/icons/hicolor/symbolic/apps/${APP_ID}-symbolic.svg"
if [ -f packaging/icons/${APP_ID}.png ]; then
  python3 - "$PWD/packaging/icons/${APP_ID}.png" "$PWD/${BUILD_DIR}/files/share/icons/hicolor" "$APP_ID" <<'PY'
import sys
from pathlib import Path
from PIL import Image

src = Image.open(sys.argv[1]).convert("RGBA")
base = Path(sys.argv[2])
app_id = sys.argv[3]
for size in (48, 64, 128, 256, 512):
    out_dir = base / f"{size}x{size}" / "apps"
    out_dir.mkdir(parents=True, exist_ok=True)
    src.resize((size, size), Image.Resampling.LANCZOS).save(out_dir / f"{app_id}.png")
PY
fi
install -d "${BUILD_DIR}/files/share/typhoon/Fonts"
install -m644 packaging/Fonts/*.ttf "${BUILD_DIR}/files/share/typhoon/Fonts/"
install -Dm644 LICENSE "${BUILD_DIR}/files/share/licenses/${APP_ID}/LICENSE"

# Compose AppStream catalog + cached icons so Flatpak, GNOME Software, Bazaar, and Shell show Name + Icon
if command -v appstreamcli >/dev/null 2>&1 && [ -x /usr/libexec/appstreamcli-compose ]; then
  appstreamcli compose \
    --prefix=/ \
    --origin="$APP_ID" \
    --result-root="${BUILD_DIR}/files" \
    --data-dir="${BUILD_DIR}/files/share/app-info/xmls" \
    --icons-dir="${BUILD_DIR}/files/share/app-info/icons/flatpak" \
    "${BUILD_DIR}/files"
else
  python3 - "$PWD/${BUILD_DIR}/files" "$APP_ID" <<'PY'
import gzip
import shutil
import sys
import xml.etree.ElementTree as ET
from pathlib import Path

files = Path(sys.argv[1])
app_id = sys.argv[2]
meta = files / "share/metainfo" / f"{app_id}.metainfo.xml"
tree = ET.parse(meta)
comp = tree.getroot()

for size in (64, 128):
    src_icon = files / "share/icons/hicolor" / f"{size}x{size}" / "apps" / f"{app_id}.png"
    dst_dir = files / "share/app-info/icons/flatpak" / f"{size}x{size}"
    dst_dir.mkdir(parents=True, exist_ok=True)
    if src_icon.is_file():
        shutil.copy2(src_icon, dst_dir / f"{app_id}.png")
        ic = ET.SubElement(comp, "icon", {"type": "cached", "width": str(size), "height": str(size)})
        ic.text = f"{app_id}.png"

catalog = ET.Element("components", {"version": "1.0"})
catalog.append(comp)
xml_dir = files / "share/app-info/xmls"
xml_dir.mkdir(parents=True, exist_ok=True)
payload = b'<?xml version="1.0" encoding="utf-8"?>\n' + ET.tostring(catalog, encoding="utf-8")
with gzip.open(xml_dir / f"{app_id}.xml.gz", "wb") as fh:
    fh.write(payload)
PY
fi

flatpak build-finish "$BUILD_DIR" \
  --command=typhoon-gui \
  --share=network \
  --share=ipc \
  --socket=wayland \
  --socket=fallback-x11 \
  --device=dri \
  --talk-name=org.kde.StatusNotifierWatcher \
  --talk-name=org.freedesktop.secrets \
  --env="PYTHONPATH=${SITE_DIR}"

flatpak build-export "$REPO_DIR" "$BUILD_DIR"
flatpak build-bundle "$REPO_DIR" "$BUNDLE" "$APP_ID"

flatpak install --user --reinstall -y "$BUNDLE"
if command -v gtk-update-icon-cache >/dev/null 2>&1; then
  gtk-update-icon-cache -f -t "$HOME/.local/share/flatpak/exports/share/icons/hicolor" >/dev/null 2>&1 || true
fi
echo "Built bundle: $PWD/$BUNDLE"
echo "Installed Flatpak: $APP_ID (run with: flatpak run $APP_ID)"
