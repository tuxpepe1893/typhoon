"""Desktop environment detection and toolkit selection for Linux."""

from collections.abc import Mapping
import os
from pathlib import Path
import subprocess
import sys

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


def _desktop_tokens(env: Mapping[str, str]) -> set[str]:
    tokens: set[str] = set()
    for key in ("XDG_CURRENT_DESKTOP", "XDG_SESSION_DESKTOP", "DESKTOP_SESSION"):
        raw = env.get(key, "")
        for part in raw.replace(":", " ").replace(";", " ").replace(",", " ").split():
            cleaned = part.strip().lower()
            if cleaned:
                tokens.add(cleaned)
    return tokens


def detect_desktop(env: Mapping[str, str] | None = None) -> str:
    """Return 'gnome', 'kde', or 'other' based on standard Linux desktop env vars."""
    env = os.environ if env is None else env
    tokens = _desktop_tokens(env)
    if env.get("KDE_FULL_SESSION", "").lower() in {"true", "1", "yes"} or any(
        token == "kde" or token.startswith("plasma") or "kde" in token for token in tokens
    ):
        return "kde"
    if any(token == "gnome" or "gnome" in token for token in tokens):
        return "gnome"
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
    current = str(Path(sys.executable).resolve()) if sys.executable else ""
    candidates = ["/usr/bin/python3", "/usr/local/bin/python3"]
    for candidate in candidates:
        path = Path(candidate)
        if not path.is_file() or not os.access(path, os.X_OK):
            continue
        if str(path.resolve()) == current:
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
