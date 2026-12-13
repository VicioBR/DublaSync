"""Escala horizontal dos gráficos de sincronia."""

from shiboken6 import isValid
from PySide6.QtCore import QElapsedTimer, QEvent, QObject, QTimer, Qt
from PySide6.QtWidgets import QApplication, QWidget

from ui.styles import tema_cobalto_ativo
from ui.widgets.preview_controls import PreviewControlButton
from utils.media_preview_texts import preview_text
from utils.shortcut_manager import ShortcutManager


def zoom_time_range(start, span, duration, cursor_fraction, wheel_delta, *, target_span=None):
    """Centraliza o intervalo analisado quando ele cabe por inteiro na escala."""
    factor = 1.25 ** (max(-1200, min(1200, wheel_delta)) / 120.0)
    scale_span = span if target_span is None else target_span
    new_span = max(1.0, min(2.0 * duration, scale_span / factor))
    if new_span >= duration:
        return (duration - new_span) / 2, new_span

    cursor_time = start + cursor_fraction * span
    new_start = cursor_time - cursor_fraction * new_span
    return max(0.0, min(duration - new_span, new_start)), new_span


class ZoomableChart(QWidget):
    ZOOM_DURATION_MS = 140
    ZOOM_BUTTON_GAP = 4

    def __init__(self, parent, is_dark):
        super().__init__(parent)
        self._wheel_enabled = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setProperty("checkpointLocalWheel", False)
        self._zoom_clock = QElapsedTimer()
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setInterval(16)
        self._zoom_timer.timeout.connect(self._advance_zoom)
        self._zoom_target = None
        self.btn_zoom_in = PreviewControlButton(parent=self)
        self.btn_zoom_out = PreviewControlButton(parent=self)
        shortcuts = ShortcutManager(self, focus_only=True)
        for action, button, delta in (("zoom_in", self.btn_zoom_in, 120),
                                      ("zoom_out", self.btn_zoom_out, -120)):
            button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
            button.setAutoDefault(False)
            button.clicked.connect(lambda _checked=False, step=delta: self._zoom_from_center(step))
            shortcuts.button(action, button)
        self.set_zoom_available(False)
        self.set_theme(is_dark)

    def set_theme(self, is_dark):
        self.is_dark = bool(is_dark)
        cobalt = self.is_dark and tema_cobalto_ativo()
        normal = "#9aa8ba" if cobalt else "#e7d9b8" if self.is_dark else "#443b32"
        disabled = "#64748b" if cobalt else "#666666" if self.is_dark else "#a39483"
        hover = normal if self.is_dark else "#ffffff"
        for action, button in (("zoom_in", self.btn_zoom_in), ("zoom_out", self.btn_zoom_out)):
            button.configure_icons(normal, hover, disabled)
            button.set_control_action(action, preview_text(action))
        self.update()

    def set_zoom_available(self, available):
        self.stop_zoom_animation()
        self.btn_zoom_in.setEnabled(available)
        self.btn_zoom_out.setEnabled(available)

    def zoom_header_width(self):
        return self.btn_zoom_in.width() + self.btn_zoom_out.width() + self.ZOOM_BUTTON_GAP + 8

    def resizeEvent(self, event):
        right = self.width() - 14
        self.btn_zoom_out.move(right - self.btn_zoom_out.width(), 3)
        self.btn_zoom_in.move(self.btn_zoom_out.x() - self.ZOOM_BUTTON_GAP - self.btn_zoom_in.width(), 3)
        super().resizeEvent(event)

    def _zoom_from_center(self, delta):
        if not self._plot_rect.isValid() or self._pan_origin is not None:
            return
        self.setFocus(Qt.FocusReason.OtherFocusReason)
        self._set_wheel_enabled(True)
        self._animate_zoom(.5, delta)

    def wheelEvent(self, event):
        if (not self._wheel_enabled or not self.hasFocus()
                or not self._plot_rect.contains(event.position())):
            event.ignore()
            return
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if not delta:
            event.ignore()
            return
        if self._pan_origin is None:
            fraction = (event.position().x() - self._plot_rect.left()) / self._plot_rect.width()
            self._animate_zoom(fraction, delta)
        event.accept()

    def _animate_zoom(self, fraction, delta):
        current = self._view_start, self._view_span
        pending = self._zoom_target
        target = zoom_time_range(*current, self._duration, fraction, delta,
                                 target_span=pending[1] if pending is not None else None)
        if target == pending or (pending is None and target == current):
            return
        if pending is None:
            self._zoom_clock.start()
            self._zoom_last_frame = 0
        self._zoom_origin = current
        self._zoom_start_ms = self._zoom_last_frame
        self._zoom_end_ms = self._zoom_clock.elapsed() + self.ZOOM_DURATION_MS
        self._zoom_target = target
        self.setCursor(Qt.CursorShape.ArrowCursor)
        if not self._zoom_timer.isActive():
            self._zoom_timer.start()

    def _advance_zoom(self):
        target = self._zoom_target
        if target is None:
            return
        elapsed = self._zoom_clock.elapsed()
        self._zoom_last_frame = elapsed
        if elapsed >= self._zoom_end_ms:
            self._view_start, self._view_span = target
            self.stop_zoom_animation()
        else:
            progress = (elapsed - self._zoom_start_ms) / (self._zoom_end_ms - self._zoom_start_ms)
            eased = 1.0 - (1.0 - progress) ** 3
            start, span = self._zoom_origin
            self._view_start = start + (target[0] - start) * eased
            self._view_span = span + (target[1] - span) * eased
        self._clear_chart_hits()
        self.update()

    def stop_zoom_animation(self):
        self._zoom_target = None
        self._zoom_timer.stop()

    def _set_wheel_enabled(self, enabled):
        enabled = bool(enabled)
        if self._wheel_enabled != enabled:
            self._wheel_enabled = enabled
            app = QApplication.instance()
            if app is not None:
                if enabled:
                    app.installEventFilter(self)
                else:
                    app.removeEventFilter(self)
        self.setProperty("checkpointLocalWheel", self._wheel_enabled)

    def focusOutEvent(self, event):
        self._set_wheel_enabled(False)
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self._set_wheel_enabled(False)
        self.stop_zoom_animation()
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if (self._wheel_enabled and isinstance(watched, QObject) and isValid(watched)
                and event.type() == QEvent.Type.MouseButtonPress):
            if watched is not self and (not isinstance(watched, QWidget) or not self.isAncestorOf(watched)):
                self._set_wheel_enabled(False)
                self.clearFocus()
        return False
