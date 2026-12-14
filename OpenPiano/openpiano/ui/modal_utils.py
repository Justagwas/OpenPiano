from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QPushButton,
    QSlider,
    QWidget,
)

from openpiano.core.theme import ThemePalette


def message_box_stylesheet(theme: ThemePalette, scale: float = 1.0) -> str:
    body = round(11 * scale)
    action = round(10 * scale)
    return f"""
            QDialog, QMessageBox {{
                background: {theme.panel_bg};
                color: {theme.text_primary};
            }}
            QDialog, QLabel, QCheckBox, QGroupBox, QLineEdit, QAbstractSpinBox, QComboBox, QProgressBar {{
                font: 400 {body}pt "Segoe UI";
            }}
            QLabel {{
                color: {theme.text_primary};
                background: transparent;
            }}
            QCheckBox, QGroupBox {{ color: {theme.text_primary}; }}
            QLineEdit, QAbstractSpinBox, QComboBox {{
                color: {theme.text_primary};
                background: {theme.app_bg};
                selection-background-color: {theme.accent};
                selection-color: white;
            }}
            QPushButton {{
                background: {theme.app_bg};
                color: {theme.text_primary};
                border: 1px solid {theme.border};
                border-radius: 6px;
                padding: {round(4 * scale)}px {round(10 * scale)}px;
                font: 600 {action}pt "Segoe UI";
                min-height: {round(22 * scale)}px;
            }}
            QPushButton:default, QPushButton:focus {{ border-color: {theme.accent}; }}
            QPushButton:hover {{
                background: {theme.accent};
                color: white;
            }}
            QPushButton:disabled {{
                background: {theme.panel_bg};
                color: {theme.text_secondary};
                border-color: {theme.border};
            }}
        """


def apply_dialog_button_cursors(dialog: QWidget) -> None:
    interactive_types = (QPushButton, QComboBox, QSlider, QCheckBox, QAbstractItemView)
    for widget in dialog.findChildren(QWidget):
        if isinstance(widget, interactive_types):
            if widget.isEnabled():
                widget.setCursor(Qt.PointingHandCursor)
            else:
                widget.unsetCursor()
