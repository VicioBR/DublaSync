"""Divisa fina e agulha contínua para duas waveforms encostadas."""

from PySide6.QtCore import QEvent, QPoint, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QSplitter, QSplitterHandle, QWidget

from ui.widgets.growing_splitter import GrowingSplitter, _GrowingSplitterHandle


class _WaveformDivider(QSplitterHandle):
    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self.setCursor(Qt.CursorShape.SplitVCursor)

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(QPen(QColor(self.splitter().divider_color), 0))
        painter.drawLine(0, self.height() // 2, self.width(), self.height() // 2)
        painter.end()


class _GrowingWaveformDivider(_GrowingSplitterHandle):
    paintEvent = _WaveformDivider.paintEvent


class JoinedWaveformSplitter(GrowingSplitter):
    def __init__(self, parent=None, *, independent=False):
        super().__init__(parent)
        self._independent = independent
        self.divider_color = "#46413b"
        # O Qt amplia a captura sobre os filhos quando a alça tem 1 pixel.
        # A pintura fica restrita à divisa, sem o puxador tracejado nativo.
        self.setHandleWidth(1)

    def createHandle(self):
        handle = _GrowingWaveformDivider if self._independent else _WaveformDivider
        return handle(self.orientation(), self)

    def setSizes(self, sizes):
        if self._independent:
            super().setSizes(sizes)
        else:
            QSplitter.setSizes(self, sizes)

    def set_divider_color(self, color):
        self.divider_color = color
        if self.count() > 1:
            self.handle(1).update()


class SharedWaveformNeedle(QWidget):
    """Desenha uma agulha; os gestos continuam nos widgets de onda e na divisa."""

    def __init__(self, parent, upper, lower):
        super().__init__(parent)
        self.upper = upper
        self.lower = lower
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for widget in (parent, upper, lower):
            widget.installEventFilter(self)
        for waveform in (upper, lower):
            waveform.footerChanged.connect(self.update)
            waveform.viewChanged.connect(lambda *args: self.update())
        self.setGeometry(parent.rect())
        self.raise_()

    def line_rect(self):
        upper_origin = self.mapFromGlobal(self.upper.mapToGlobal(QPoint(0, 0)))
        lower_origin = self.mapFromGlobal(self.lower.mapToGlobal(QPoint(0, 0)))
        top = upper_origin.y() + self.upper._plot_rect().top()
        bottom = lower_origin.y() + self.lower._plot_rect().bottom()
        x = upper_origin.x() + self.upper._x_at(self.upper._position)
        return QRectF(x, top, 0., max(0., bottom - top))

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Show):
            self.setGeometry(self.parentWidget().rect())
            self.raise_()
            self.update()
        elif event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove,
                              QEvent.Type.MouseButtonRelease):
            self.update()
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        if not self.upper._view_start <= self.upper._position <= self.upper._view_end:
            return
        origin = self.mapFromGlobal(self.upper.mapToGlobal(QPoint(0, 0)))
        rect = self.upper._plot_rect()
        rect.setBottom(self.line_rect().bottom() - origin.y())
        painter = QPainter(self)
        painter.translate(origin)
        self.upper._draw_needle(painter, rect, self.upper._palette(),
                                dragging=self.upper.is_seek_dragging() or self.lower.is_seek_dragging())
        painter.end()
