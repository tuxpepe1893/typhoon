"""Entry point for Typhoon's Linux GUI (GTK4/Libadwaita on GNOME, Qt6 on KDE)."""

import argparse
import json
import os
from pathlib import Path
import sys

from .backend import resolve_backend_command
from .desktop import (
    VALID_TOOLKITS,
    find_python_for_toolkit,
    resolve_toolkit,
    toolkit_available_in_current_python,
)


def _install_hint(toolkit: str) -> str:
    if toolkit == "gtk":
        return (
            "GTK4 + Libadwaita Python bindings (PyGObject) are not installed.\n"
            "Install them with your distribution package manager, for example:\n"
            "  Fedora: sudo dnf install python3-gobject gtk4 libadwaita\n"
            "  Debian/Ubuntu: sudo apt install python3-gi gir1.2-gtk-4.0 gir1.2-adw-1\n"
            "  Arch: sudo pacman -S python-gobject gtk4 libadwaita"
        )
    return (
        "Qt6 Python bindings (PySide6 or PyQt6) are not installed.\n"
        "Install them with your distribution package manager or pip, for example:\n"
        "  Fedora: sudo dnf install python3-pyside6  (or python3-pyqt6)\n"
        "  Debian/Ubuntu: sudo apt install python3-pyside6.qtwidgets  (or python3-pyqt6)\n"
        "  Arch: sudo pacman -S pyside6  (or python-pyqt6)\n"
        "  uv/pip: uv pip install PySide6"
    )


def _reexec_with_python(python_exe: str, toolkit: str, background: bool) -> int:
    env = dict(os.environ)
    env["TYPHOON_REEXEC"] = "1"
    if "TYPHOON_BACKEND_CMD" not in env:
        env["TYPHOON_BACKEND_CMD"] = json.dumps(resolve_backend_command())
    package_parent = str(Path(__file__).resolve().parents[2])
    existing_pythonpath = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{package_parent}{os.pathsep}{existing_pythonpath}" if existing_pythonpath else package_parent
    argv = [python_exe, "-m", "typhoon.gui.launcher", "--toolkit", toolkit]
    if background:
        argv.append("--background")
    os.execvpe(python_exe, argv, env)
    return 0


def launch(*, toolkit: str = "auto", background: bool = False) -> int:
    if sys.platform == "darwin":
        print("On macOS, open Typhoon.app instead of the Linux GUI launcher.", file=sys.stderr)
        return 1

    preferred = resolve_toolkit(toolkit)
    candidates = [preferred]
    override = os.environ.get("TYPHOON_GUI_BACKEND", "").strip().lower()
    if toolkit == "auto" and override not in VALID_TOOLKITS:
        candidates.append("qt" if preferred == "gtk" else "gtk")

    for selected in candidates:
        if toolkit_available_in_current_python(selected):
            break
        if os.environ.get("TYPHOON_REEXEC") != "1":
            system_python = find_python_for_toolkit(selected)
            if system_python:
                return _reexec_with_python(system_python, selected, background)
    else:
        print(_install_hint(preferred), file=sys.stderr)
        return 1

    if selected == "gtk":
        from .gtk_app import run_gtk_app
        return run_gtk_app(background=background)
    from .qt_app import run_qt_app
    return run_qt_app(background=background)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Typhoon desktop app for Linux (GTK on GNOME, Qt on KDE).")
    parser.add_argument(
        "--toolkit",
        choices=["auto", "gtk", "qt"],
        default="auto",
        help="GUI toolkit to use (default: auto — GTK on GNOME, Qt on KDE)",
    )
    parser.add_argument(
        "--background",
        action="store_true",
        help="Start hidden/minimized if supported",
    )
    args = parser.parse_args(argv)
    return launch(toolkit=args.toolkit, background=args.background)


if __name__ == "__main__":
    sys.exit(main())
