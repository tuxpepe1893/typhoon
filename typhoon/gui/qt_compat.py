"""Compatibility shim supporting both PySide6 and PyQt6 on KDE / Qt6."""

try:
    from PySide6 import QtCore, QtGui, QtWidgets  # type: ignore[import-not-found]
    from PySide6.QtCore import Signal  # type: ignore[import-not-found]
    QT_BINDING = "PySide6"
except ImportError:
    from PyQt6 import QtCore, QtGui, QtWidgets  # type: ignore[import-not-found]
    from PyQt6.QtCore import pyqtSignal as Signal  # type: ignore[import-not-found]
    QT_BINDING = "PyQt6"

__all__ = ["QT_BINDING", "QtCore", "QtGui", "QtWidgets", "Signal"]
