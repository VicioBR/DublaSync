"""Seletor compacto de dois estados com a paleta global dos checkboxes."""

from PySide6.QtCore import QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QCheckBox

from ui.styles import BUTTON_PRESS_OFFSET, obter_paleta_checkbox


class CompactToggle(QCheckBox):
    def __init__(self, parent=None, *, is_dark: bool = True):
        super().__init__(parent)
        self.is_dark = is_dark
        self.setFixedSize(38, 22)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)

    def hitButton(self, pos):
        return self.rect().contains(pos)

    def paintEvent(self, event):
        colors = obter_paleta_checkbox(self.is_dark)
        enabled = self.isEnabled()
        accent = QColor(colors["check"] if enabled else colors["disabled"])
        background = QColor(colors["background"])
        border = QColor(colors["border"] if enabled else colors["disabled"])
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(QPen(accent if self.isChecked() else border, 1))
            painter.setBrush(accent if self.isChecked() else background)
            painter.drawRoundedRect(QRectF(1, 1, 36, 20), 10, 10)
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(background if self.isChecked() else accent)
            offset = BUTTON_PRESS_OFFSET if self.isDown() else 0
            painter.drawEllipse(QRectF(20 if self.isChecked() else 4, 4 + offset, 14, 14))
        finally:
            painter.end()
