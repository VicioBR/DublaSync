"""Divisa fina e agulha contínua para duas waveforms encostadas."""

import math

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, Qt, QTimer
from PySide6.QtGui import QColor, QFontMetricsF, QPainter, QPen
from PySide6.QtWidgets import QSplitter, QSplitterHandle, QWidget

from ui.widgets.growing_splitter import GrowingSplitter, _GrowingSplitterHandle
from utils.number_format import format_milliseconds


class _WaveformDivider(QSplitterHandle):
    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self.setCursor(Qt.CursorShape.SplitVCursor)

    def paintEvent(self, event):
        splitter = self.splitter()
        waveform = splitter.upper_waveform
        chart = waveform._plot_rect()
        offset = waveform.mapTo(splitter, QPoint()).x() - self.x()
        y = self.height() // 2
        painter = QPainter(self)
        painter.setPen(QPen(QColor(splitter.divider_color), 0))
        painter.drawLine(QPointF(offset + chart.left(), y), QPointF(offset + chart.right(), y))
        painter.end()


class _GrowingWaveformDivider(_GrowingSplitterHandle):
    paintEvent = _WaveformDivider.paintEvent


class JoinedWaveformSplitter(GrowingSplitter):
    def __init__(self, upper_waveform, parent=None, *, independent=False):
        super().__init__(parent)
        self.upper_waveform = upper_waveform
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
    """Sobreposição da agulha e do zoom; não captura gestos nem altera o layout."""

    ZOOM_NOTICE_MS = 1200

    def __init__(self, parent, upper, lower):
        super().__init__(parent)
        self.upper = upper
        self.lower = lower
        self._zoom_notice_timer = QTimer(self)
        self._zoom_notice_timer.setSingleShot(True)
        self._zoom_notice_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._zoom_notice_timer.setInterval(self.ZOOM_NOTICE_MS)
        self._zoom_notice_timer.timeout.connect(self.clear_zoom_notice)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, True)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        for widget in (parent, upper, lower):
            widget.installEventFilter(self)
        for waveform in (upper, lower):
            waveform.footerChanged.connect(self.update)
            waveform.viewChanged.connect(self._on_view_changed)
            waveform.zoomInteraction.connect(self._on_zoom_interaction)
        self.setGeometry(parent.rect())
        self.raise_()

    def _on_zoom_interaction(self, active):
        if not active or not self.isVisible() or self.upper._duration <= 0.:
            self.clear_zoom_notice()
            return
        driver = self.upper._view_animation_driver()
        if (math.isclose(self.upper._span(), self.upper._maximum_span())
                and driver._zoom_target is None):
            self.clear_zoom_notice()
            return
        self._zoom_notice_timer.start()
        self.update()

    def clear_zoom_notice(self):
        self._zoom_notice_timer.stop()
        self.update()

    def _on_view_changed(self, *args):
        # Oculta imediatamente no mínimo, mas conserva o comando cujo primeiro
        # frame ainda está a caminho. Pan e enquadramento não iniciam o aviso.
        driver = self.upper._view_animation_driver()
        if (self._zoom_notice_timer.isActive()
                and math.isclose(self.upper._span(), self.upper._maximum_span())
                and driver._zoom_target is None):
            self.clear_zoom_notice()
        self.update()

    def zoom_notice_text(self):
        if not self._zoom_notice_timer.isActive() or self.upper._duration <= 0.:
            return None
        span = self.upper._span()
        maximum = self.upper._maximum_span()
        minimum = min(self.upper.MIN_SPAN, maximum)
        if maximum <= minimum or math.isclose(span, maximum):
            return None
        percent = (100 if math.isclose(span, minimum) else
                   max(1, min(99, round(100 * math.log(maximum / span) /
                                        math.log(maximum / minimum)))))
        duration = (f"{format_milliseconds(span * 1000)} ms" if span < 1. else
                    f"{format_milliseconds(span, 2)} s")
        return f"Zoom: {percent}%", duration

    def _zoom_notice_rects(self, fonts):
        upper, lower = (wave._plot_rect().translated(
            QPointF(self.mapFromGlobal(wave.mapToGlobal(QPoint()))))
            for wave in (self.upper, self.lower))
        left, right = max(upper.left(), lower.left()), min(upper.right(), lower.right())
        center = (upper.bottom() + lower.top()) / 2.
        width = .60 * max(0., right - left)
        h1, h2 = (QFontMetricsF(font).height() + 2 for font in fonts)
        return (QRectF(left, center - 2 - h1, width, h1),
                QRectF(left, center + 2, width, h2))

    def _draw_zoom_notice(self, painter):
        lines = self.zoom_notice_text()
        if lines is None:
            return
        fonts = self.upper.font(), self.lower.font()
        fonts[0].setBold(True)
        fonts[0].setPixelSize(18)
        fonts[1].setBold(False)
        fonts[1].setPixelSize(14)
        painter.save()
        try:
            for wave, font, rect, label in zip((self.upper, self.lower), fonts,
                                               self._zoom_notice_rects(fonts), lines):
                color, opacity = wave._audio_watermark_appearance(wave._palette())
                painter.setPen(color)
                painter.setOpacity(opacity)
                painter.setFont(font)
                painter.drawText(rect, Qt.AlignmentFlag.AlignCenter, label)
        finally:
            painter.restore()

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
        elif event.type() == QEvent.Type.Hide:
            self.clear_zoom_notice()
        elif event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseMove,
                              QEvent.Type.MouseButtonRelease):
            self.update()
        return super().eventFilter(watched, event)

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            self._draw_zoom_notice(painter)
            if self.upper._view_start <= self.upper._position <= self.upper._view_end:
                origin = self.mapFromGlobal(self.upper.mapToGlobal(QPoint(0, 0)))
                rect = self.upper._plot_rect()
                rect.setBottom(self.line_rect().bottom() - origin.y())
                painter.translate(origin)
                self.upper._draw_needle(painter, rect, self.upper._palette(),
                                        dragging=self.upper.is_seek_dragging() or self.lower.is_seek_dragging())
        finally:
            painter.end()
