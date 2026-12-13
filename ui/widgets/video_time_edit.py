"""Campo de tempo editável com setas para a parte selecionada."""

import re

from PySide6.QtCore import QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QLineEdit, QToolButton, QWidget

from ui.widgets.theme_arrows import draw_theme_chevron


class TimeStepButton(QToolButton):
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
        pressed = self.isDown()
        background = self._background.darker(118) if pressed else self._background
        painter.fillRect(self.rect(), background)
        painter.setPen(QPen(self._border, 1))
        painter.drawLine(0, 0, 0, self.height())
        if self.direction > 0:
            painter.drawLine(0, self.height() - 1, self.width(), self.height() - 1)
        draw_theme_chevron(
            painter, "up" if self.direction > 0 else "down", self._arrow_color,
            QRectF((self.width() - 10) / 2, (self.height() - 10) / 2 + int(pressed), 10, 10),
        )
        painter.end()


class VideoTimeEdit(QLineEdit):
    """Mantém a edição manual; o player interpreta o passo solicitado."""

    stepRequested = Signal(int, int)
    ARROW_WIDTH = 24
    TEXT_PADDING = 18
    _ARROW_INSET = 3

    def __init__(self, parent=None, *, select_all_on_double_click=False):
        super().__init__(parent)
        self._select_all_on_double_click = select_all_on_double_click
        self._section = 3
        # As margens e a divisória herdam o cursor da coluna de setas.
        self._arrow_column = QWidget(self)
        self._arrow_column.setCursor(Qt.CursorShape.ArrowCursor)
        self.up_button = TimeStepButton(1, self._arrow_column)
        self.down_button = TimeStepButton(-1, self._arrow_column)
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
        if event.button() != Qt.MouseButton.LeftButton:
            return
        if self._select_all_on_double_click:
            # A seleção inteira move o cursor, mas as setas ainda usam a parte clicada.
            section = self._section
            self.selectAll()
            self._section = section
        else:
            self.select_section(self._section)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down) and not self.isReadOnly():
            self.stepRequested.emit(1 if event.key() == Qt.Key.Key_Up else -1, self._section)
            event.accept()
            return
        super().keyPressEvent(event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        inset = self._ARROW_INSET
        width = self.ARROW_WIDTH + inset
        self._arrow_column.setGeometry(self.width() - width, 0, width, self.height())
        height = max(0, self.height() - 2 * inset)
        self.up_button.setGeometry(0, inset, self.ARROW_WIDTH, height // 2)
        self.down_button.setGeometry(0, inset + height // 2, self.ARROW_WIDTH, height - height // 2)
