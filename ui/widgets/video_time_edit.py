"""Campo de tempo editável com setas para a parte selecionada."""

import re

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QLineEdit, QToolButton

from ui.widgets.theme_arrows import draw_theme_chevron


class _TimeStepButton(QToolButton):
    def __init__(self, direction, parent):
        super().__init__(parent)
        self.direction = direction
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setAutoRepeat(True)
        self.setAutoRepeatDelay(400)
        self.setAutoRepeatInterval(100)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._arrow_color = QColor("#e7d9b8")
        self._background = QColor("#252526")
        self._border = QColor("#665a43")

    def set_arrow_theme(self, color, background, border):
        self._arrow_color = QColor(color)
        self._background = QColor(background)
        self._border = QColor(border)
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.fillRect(self.rect(), self._background)
        painter.setPen(QPen(self._border, 1))
        painter.drawLine(0, 0, 0, self.height())
        if self.direction > 0:
            painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)
        draw_theme_chevron(
            painter, "up" if self.direction > 0 else "down", self._arrow_color,
            QRectF((self.width() - 10) / 2, (self.height() - 10) / 2, 10, 10),
        )
        painter.end()


class VideoTimeEdit(QLineEdit):
    """Mantém a edição manual; o player interpreta o passo solicitado."""

    stepRequested = Signal(int, int)
    ARROW_WIDTH = 24
    TEXT_PADDING = 18

    def __init__(self, parent=None):
        super().__init__(parent)
        self._section = 3
        self.up_button = _TimeStepButton(1, self)
        self.down_button = _TimeStepButton(-1, self)
        self.up_button.clicked.connect(lambda: self.stepRequested.emit(1, self._section))
        self.down_button.clicked.connect(lambda: self.stepRequested.emit(-1, self._section))
        self.cursorPositionChanged.connect(self._remember_section)
        self.setTextMargins(0, 0, self.ARROW_WIDTH, 0)

    def set_arrow_theme(self, color, background, border):
        self.up_button.set_arrow_theme(color, background, border)
        self.down_button.set_arrow_theme(color, background, border)

    def _parts(self):
        return list(re.finditer(r"\d+", self.text()))

    def _remember_section(self, old, position):
        parts = self._parts()
        for section, part in enumerate(parts):
            if position <= part.end():
                self._section = section
                return
        if parts:
            self._section = len(parts) - 1

    def select_section(self, section):
        parts = self._parts()
        if 0 <= section < len(parts):
            part = parts[section]
            self.setSelection(part.start(), part.end() - part.start())
            self._section = section

    def mousePressEvent(self, event):
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.select_section(self._section)

    def mouseDoubleClickEvent(self, event):
        super().mouseDoubleClickEvent(event)
        if event.button() == Qt.MouseButton.LeftButton:
            self.select_section(self._section)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not self.isReadOnly():
            self.stepRequested.emit(1 if event.key() == Qt.Key.Key_Up else -1, self._section)
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        height = max(0, self.height() - 6)
        x = self.width() - self.ARROW_WIDTH - 3
        self.up_button.setGeometry(x, 3, self.ARROW_WIDTH, height // 2)
        self.down_button.setGeometry(x, 3 + height // 2, self.ARROW_WIDTH, height - height // 2)
