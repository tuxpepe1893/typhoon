"""Desktop environment detection and toolkit selection for Linux."""

from collections.abc import Mapping
import os
from pathlib import Path
import re
import subprocess
import sys

APP_ID = "com.tuxpepe1893.typhoon"
BREEZE_ICON = Path(__file__).with_name("typhoon-breeze.svg")
VALID_TOOLKITS = ("gtk", "qt")

_GTK_PROBE = (
    "import gi; "
    "gi.require_version('Gtk', '4.0'); "
    "gi.require_version('Adw', '1'); "
    "from gi.repository import Gtk, Adw"
)

_QT_PROBE = (
    "try:\n"
    "    from PySide6 import QtWidgets\n"
    "except ImportError:\n"
    "    from PyQt6 import QtWidgets\n"
)


def detect_desktop(env: Mapping[str, str] | None = None) -> str:
    """Prefer the current desktop over older session names and inherited flags."""
    env = os.environ if env is None else env
    for key in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
        for value in re.split(r"[:;,\s]+", env.get(key, "").lower()):
            # Some display managers provide the full path to a .desktop file.
            name = value.rsplit("/", 1)[-1].removesuffix(".desktop")
            if name.startswith(("plasma", "kde")) or name.endswith("-kde"):
                return "kde"
            if name.startswith("gnome") or name.endswith("-gnome"):
                return "gnome"
    if env.get("KDE_FULL_SESSION", "").strip().lower() in {"true", "1", "yes"}:
        return "kde"
    if env.get("KDE_SESSION_VERSION", "").strip().isdigit():
        return "kde"
    return "other"


def detect_toolkit(env: Mapping[str, str] | None = None) -> str:
    """Select the preferred Linux GUI toolkit ('gtk' for GNOME, 'qt' for KDE)."""
    env = os.environ if env is None else env
    override = env.get("TYPHOON_GUI_BACKEND", "").strip().lower()
    if override in VALID_TOOLKITS:
        return override
    desktop = detect_desktop(env)
    if desktop == "kde":
        return "qt"
    if desktop == "gnome":
        return "gtk"
    qpa = env.get("QT_QPA_PLATFORMTHEME", "").strip().lower()
    if "kde" in qpa or "qt" in qpa:
        return "qt"
    return "gtk"


def resolve_toolkit(requested: str = "auto", env: Mapping[str, str] | None = None) -> str:
    """Resolve an explicit --toolkit argument or auto-detect from the desktop."""
    normalized = (requested or "auto").strip().lower()
    if normalized in VALID_TOOLKITS:
        return normalized
    if normalized == "auto":
        return detect_toolkit(env)
    raise ValueError(f"Unsupported toolkit {requested!r}; choose 'auto', 'gtk', or 'qt'.")


def toolkit_available_in_current_python(toolkit: str) -> bool:
    """Check whether the requested GUI toolkit can be imported in this interpreter."""
    if toolkit == "gtk":
        try:
            import gi  # type: ignore[import-not-found]
            gi.require_version("Gtk", "4.0")
            gi.require_version("Adw", "1")
            from gi.repository import Adw, Gtk  # type: ignore[import-not-found]
            return Gtk is not None and Adw is not None
        except Exception:
            return False
    if toolkit == "qt":
        try:
            from PySide6 import QtWidgets  # type: ignore[import-not-found]
            return QtWidgets is not None
        except Exception:
            pass
        try:
            from PyQt6 import QtWidgets  # type: ignore[import-not-found]
            return QtWidgets is not None
        except Exception:
            return False
    return False


def find_python_for_toolkit(toolkit: str) -> str | None:
    """Find a system Python interpreter that has the requested toolkit bindings."""
    probe = _GTK_PROBE if toolkit == "gtk" else _QT_PROBE
    # A venv may symlink the same binary but hide the system GUI packages.
    current = Path(sys.executable).absolute()
    candidates = ["/usr/bin/python3", "/usr/local/bin/python3"]
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        if path == current:
            continue
        try:
            result = subprocess.run(
                [candidate, "-c", probe],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=5,
                check=False,
            )
            if result.returncode == 0:
                return candidate
        except (OSError, subprocess.TimeoutExpired):
            continue
    return None
