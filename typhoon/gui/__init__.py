"""Native Linux desktop frontends for Typhoon (GTK4/Libadwaita on GNOME, Qt6 on KDE)."""

from .desktop import detect_toolkit, resolve_toolkit

__all__ = ["detect_toolkit", "resolve_toolkit"]
