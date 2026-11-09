"""Forma de onda navegável do áudio de referência, sem dependências de desenho.

O widget mantém somente envelopes de amplitude; o diálogo é responsável por
decodificar o áudio em segundo plano e atender às mudanças de região visível.
Todos os tempos públicos são segundos na régua do arquivo de referência.
"""

from __future__ import annotations

import math
from collections import OrderedDict

import numpy as np
from PySide6.QtCore import QEvent, QLineF, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from ui.styles import tema_cobalto_ativo
from ui.widgets.tooltips import is_mpv_fullscreen_widget, show_preview_tooltip
from utils.media_preview_texts import preview_text as _t


class WaveformWidget(QWidget):
    """Envelope mínimo/máximo com seleção, zoom e navegação horizontal.

    ``zoom(2)`` reduz pela metade a duração visível. ``set_position`` apenas
    atualiza o cursor: ``seekRequested`` é emitido exclusivamente por interação
    do usuário, evitando ciclos de atualização com o player.
    """

    seekRequested = Signal(float)
    seekFinished = Signal()
    navigationStarted = Signal()
    viewChanged = Signal(float, float)
    chunkEvicted = Signal(float)
    footerChanged = Signal()
    loopSelectionStarted = Signal()
    loopSelectionChanged = Signal(float, float)

    MAX_CHUNKS = 12
    INITIAL_SPAN = 20.0
    MIN_SPAN = 0.05
    MAX_SPAN = 300.0
    RULER_HEIGHT = 22.0
    NEEDLE_HEAD_WIDTH = 10.0
    NEEDLE_HEAD_HEIGHT = 6.0
    NEEDLE_HEAD_HIT_PADDING = 4.0
    PREVIEW_COLOR = "#C026D3"

    def __init__(self, parent=None, is_dark: bool = True):
        super().__init__(parent)
        self.is_dark = is_dark
        self._duration = 0.0
        self._position = 0.0
        self._seek_confirmation_required = False
        self._view_start = 0.0
        self._view_end = self.INITIAL_SPAN
        self._gain = 1.0
        self._chunks: OrderedDict[float, dict] = OrderedDict()
        self._revision = 0
        self._envelope_key = None
        self._envelopes = []
        self._last_emitted_view = None
        self._drag_mode = None
        self._wheel_enabled = False
        self._press_position = QPointF()
        self._pan_x = 0.0
        self._pan_start = 0.0
        self._pan_span = self.INITIAL_SPAN
        self._message = ""
        self._selection_detail = ""
        self._audio_watermark = ""
        self._preview_highlight = False
        self._reference_marker = None
        self._footer_visible = True
        self._ruler_visible = True
        self._needle_visible = True
        self._loop_enabled = False
        self._loop_selection = None
        self._loop_anchor = 0.0
        self.setMinimumHeight(160)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName(_t("wave_name"))
        self.setToolTip(_t("wave_tip"))
        self.setProperty("customPreviewTooltip", True)
        QApplication.instance().installEventFilter(self)

    def set_duration(self, seconds: float) -> None:
        value = self._finite(seconds, 0.0)
        previous = self._duration
        self._duration = max(0.0, value)
        self._position = self._clamp_time(self._position)
        if self._loop_selection is not None:
            self._set_loop_selection(*self._loop_selection)
        span = self.INITIAL_SPAN if previous <= 0.0 else self._view_end - self._view_start
        start = self._position - span / 2.0 if previous <= 0.0 else self._view_start
        self._set_view(start, span)

    def set_position(self, seconds: float, follow: bool = True) -> None:
        value = self._clamp_time(self._finite(seconds, self._position))
        old = self._position
        self._position = value
        if follow and self._drag_mode not in ("pan", "pending", "loop") and (value < self._view_start or value > self._view_end):
            self._set_view(value - self._span() / 2.0, self._span())
        elif abs(old - value) > 1e-9:
            self.update()
        if abs(old - value) > 1e-9:
            self.footerChanged.emit()

    def set_seek_confirmation_required(self, required: bool) -> None:
        """Confirma cliques no modo quadro; o arraste acompanha o mouse."""
        self._seek_confirmation_required = bool(required)

    def is_seek_dragging(self) -> bool:
        return self._drag_mode == "seek"

    def set_selection_detail(self, text: str) -> None:
        """Exibe uma informação ao lado do tempo selecionado, na mesma linha."""
        text = str(text)
        if text != self._selection_detail:
            self._selection_detail = text
            self.update()
            self.footerChanged.emit()

    def set_audio_watermark(self, text: str) -> None:
        """Identifica visualmente o áudio selecionado sem alterar a waveform."""
        if text != self._audio_watermark:
            self._audio_watermark = text
            self.update()

    def set_preview_highlight(self, enabled: bool) -> None:
        """Destaca a prévia ajustada com uma cor comum aos três temas."""
        enabled = bool(enabled)
        if enabled != self._preview_highlight:
            self._preview_highlight = enabled
            self.update()

    def set_reference_marker(self, seconds: float | None, label: str = "", tooltip: str = "") -> None:
        """Marca visual fixa, independente da agulha e da seleção de corte."""
        time = self._finite(seconds, None)
        self._reference_marker = (None if time is None else
                                  {"time": time, "label": str(label), "tooltip": str(tooltip)})
        self._envelope_key = None
        self.update()

    def center_on(self, seconds: float, include: float | None = None) -> None:
        """Centraliza a régua no destino e inclui uma referência próxima."""
        center = self._clamp_time(self._finite(seconds, self._position))
        other = self._finite(include, center)
        span = min(self.MAX_SPAN, max(self._span(), 2.0 * abs(other - center) + 2.0))
        self._set_view(center - span / 2.0, span)


    def set_loop_enabled(self, enabled: bool) -> None:
        self._loop_enabled = bool(enabled)
        if self._drag_mode == "loop":
            self._drag_mode = None
        self.setCursor(Qt.CursorShape.CrossCursor if enabled else Qt.CursorShape.OpenHandCursor)
        self.update()

    def loop_range(self) -> tuple[float, float] | None:
        return self._loop_selection

    def _set_loop_selection(self, start: float, end: float) -> None:
        start, end = sorted((self._clamp_time(start), self._clamp_time(end)))
        selection = (start, end) if round(end * 1000) > round(start * 1000) else None
        if selection != self._loop_selection:
            self._loop_selection = selection
            self.loopSelectionChanged.emit(start, end)
        self.update()

    def set_footer_visible(self, visible: bool) -> None:
        """Permite posicionar as informações fora da área redimensionável."""
        if self._footer_visible != bool(visible):
            self._footer_visible = bool(visible)
            self._envelope_key = None
            self.update()

    def set_ruler_visible(self, visible: bool) -> None:
        """Compartilha a régua superior quando há mais de uma faixa empilhada."""
        if self._ruler_visible != bool(visible):
            self._ruler_visible = bool(visible)
            self._envelope_key = None
            self.update()

    def set_needle_visible(self, visible: bool) -> None:
        """Permite desenhar a agulha uma única vez sobre faixas empilhadas."""
        self._needle_visible = bool(visible)
        self.update()

    def add_chunk(self, chunk: dict) -> None:
        """Ajunta ``{start, end, peaks: ndarray[N, 2], step}`` ao cache limitado.

        As duas colunas contêm as amplitudes mínima e máxima de cada intervalo.
        Um trecho sem dados mantém a aparência de região pendente, não de silêncio.
        """
        try:
            start = float(chunk["start"])
            end = float(chunk["end"])
            step = float(chunk["step"])
            peaks = np.asarray(chunk["peaks"], dtype=np.float32)
        except (KeyError, TypeError, ValueError, OverflowError):
            return
        if (not all(math.isfinite(v) for v in (start, end, step))
                or start < 0.0 or end <= start or step <= 0.0
                or peaks.ndim != 2 or peaks.shape[1] != 2 or len(peaks) == 0):
            return
        peaks = np.nan_to_num(peaks, nan=0.0, posinf=1.0, neginf=-1.0)
        peaks = np.clip(peaks, -1.0, 1.0)
        peaks.sort(axis=1)
        end = min(end, start + len(peaks) * step)
        self._chunks[start] = {"start": start, "end": end, "step": step, "peaks": peaks}
        self._chunks.move_to_end(start)
        while len(self._chunks) > self.MAX_CHUNKS:
            evicted = next((key for key, item in self._chunks.items()
                            if item["end"] <= self._view_start or item["start"] >= self._view_end),
                           next(iter(self._chunks)))
            del self._chunks[evicted]
            self.chunkEvicted.emit(evicted)
        self._revision += 1
        self._envelope_key = None
        self.update()

    def clear_chunks(self) -> None:
        """Troca os dados do áudio, preservando régua, seleção e amplitude."""
        self._chunks.clear()
        self._message = ""
        self._revision += 1
        self._envelope_key = None
        self._envelopes = []
        self.update()

    def clear(self) -> None:
        self._chunks.clear()
        self._duration = 0.0
        self._position = 0.0
        self._view_start = 0.0
        self._view_end = self.INITIAL_SPAN
        self._message = ""
        self._selection_detail = ""
        self._reference_marker = None
        self._revision += 1
        self._envelope_key = None
        self._envelopes = []
        self._last_emitted_view = None
        self._loop_selection = None
        self.loopSelectionChanged.emit(0.0, 0.0)
        self._emit_view()
        self.update()

    def zoom(self, factor: float, anchor: float | None = None) -> None:
        factor = self._finite(factor, 1.0)
        if factor <= 0.0:
            return
        span = self._span()
        if anchor is None:
            anchor = self._position if self._view_start <= self._position <= self._view_end else (
                self._view_start + span / 2.0
            )
        anchor = self._clamp_time(self._finite(anchor, self._view_start + span / 2.0))
        fraction = max(0.0, min(1.0, (anchor - self._view_start) / span))
        limit = min(self._duration, self.MAX_SPAN) if self._duration > 0.0 else self.INITIAL_SPAN
        new_span = max(min(self.MIN_SPAN, limit), min(limit, span / factor))
        self._set_view(anchor - new_span * fraction, new_span)

    def set_gain(self, gain: float) -> None:
        value = max(0.05, min(32.0, self._finite(gain, self._gain)))
        if abs(value - self._gain) > 1e-9:
            self._gain = value
            self._envelope_key = None
            self.update()
            self.footerChanged.emit()

    def visible_range(self) -> tuple[float, float]:
        return self._view_start, self._view_end

    def set_visible_range(self, start: float, end: float) -> None:
        """Enquadra um intervalo na régua, respeitando os limites de zoom."""
        start = self._clamp_time(self._finite(start, self._view_start))
        end = self._clamp_time(self._finite(end, self._view_end))
        start, end = sorted((start, end))
        self._set_view(start, end - start)

    def has_chunk(self, start: float) -> bool:
        """Informa se o trecho identificado pelo início já está no cache."""
        value = self._finite(start, -1.0)
        return any(abs(key - value) < 1e-6 for key in self._chunks)

    def has_range(self, start: float, end: float) -> bool:
        """Verifica cobertura contínua, levando em conta o fim real de cada trecho."""
        start = max(0.0, self._finite(start, 0.0))
        end = max(start, self._finite(end, start))
        if self._duration > 0.0:
            start, end = min(start, self._duration), min(end, self._duration)
        cursor = start
        for chunk in sorted(self._chunks.values(), key=lambda item: item["start"]):
            if chunk["end"] < cursor - 1e-6:
                continue
            if chunk["start"] > cursor + 1e-6:
                return False
            cursor = max(cursor, chunk["end"])
            if cursor >= end - 1e-6:
                return True
        return False

    def missing_chunks(self, start: float, end: float, chunk_seconds: float = 30.0) -> list[float]:
        """Lista inícios alinhados de trechos ausentes que cruzam a região pedida."""
        start = max(0.0, self._finite(start, 0.0))
        end = max(start, self._finite(end, start))
        size = self._finite(chunk_seconds, 30.0)
        if size <= 0.0:
            size = 30.0
        if self._duration > 0.0:
            start, end = min(start, self._duration), min(end, self._duration)
        if end <= start:
            return []
        first = int(math.floor(start / size))
        last = int(math.floor(max(start, end - 1e-9) / size))
        return [i * size for i in range(first, last + 1) if not self.has_chunk(i * size)]

    def set_message(self, message: str) -> None:
        """Permite ao diálogo informar carregamento ou indisponibilidade do áudio."""
        self._message = str(message)
        self.update()

    @staticmethod
    def _finite(value, fallback: float) -> float:
        try:
            value = float(value)
            return value if math.isfinite(value) else fallback
        except (TypeError, ValueError, OverflowError):
            return fallback

    @staticmethod
    def format_time(seconds: float) -> str:
        milliseconds = max(0, round(seconds * 1000.0))
        total_seconds, ms = divmod(milliseconds, 1000)
        hours, rest = divmod(total_seconds, 3600)
        minutes, secs = divmod(rest, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}.{ms:03d}"

    def _span(self) -> float:
        return max(1e-9, self._view_end - self._view_start)

    def _clamp_time(self, value: float) -> float:
        return max(0.0, min(self._duration, value)) if self._duration > 0.0 else max(0.0, value)

    def _set_view(self, start: float, span: float) -> None:
        limit = self._duration if self._duration > 0.0 else max(self.INITIAL_SPAN, self._position)
        span = min(limit, self.MAX_SPAN, max(min(self.MIN_SPAN, limit), span))
        start = max(0.0, min(max(0.0, limit - span), start))
        self._view_start, self._view_end = start, start + span
        self._envelope_key = None
        self._emit_view()
        self.update()

    def _emit_view(self) -> None:
        view = self.visible_range()
        if view != self._last_emitted_view:
            self._last_emitted_view = view
            self.viewChanged.emit(*view)
            self.footerChanged.emit()

    def _chart_rect(self) -> QRectF:
        bottom = 30.0 if self._footer_visible else 1.0
        top = self.RULER_HEIGHT if self._ruler_visible else 0.0
        return QRectF(10.0, top, max(1.0, self.width() - 20.0),
                      max(1.0, self.height() - top - bottom))

    def _plot_rect(self) -> QRectF:
        return self._chart_rect()

    def _preview_watermark_font(self):
        font = self.font()
        font.setBold(True)
        font.setPixelSize(min(24, max(18, round(self.height() * 0.12))))
        return font

    def _time_at(self, x: float) -> float:
        rect = self._plot_rect()
        fraction = max(0.0, min(1.0, (x - rect.left()) / rect.width()))
        return self._clamp_time(self._view_start + fraction * self._span())

    def _x_at(self, seconds: float) -> float:
        rect = self._plot_rect()
        return rect.left() + (seconds - self._view_start) / self._span() * rect.width()

    def mousePressEvent(self, event) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._wheel_enabled = True
        self._press_position = event.position()
        self._pan_x = event.position().x()
        self._pan_start = self._view_start
        self._pan_span = self._span()
        if event.button() == Qt.MouseButton.MiddleButton or (
            event.button() == Qt.MouseButton.LeftButton
            and event.modifiers() & Qt.KeyboardModifier.ShiftModifier
        ):
            self._drag_mode = "pan"
            self.navigationStarted.emit()
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif event.button() == Qt.MouseButton.LeftButton:
            if (self._loop_enabled and not self._over_needle_head(event.position())
                    and 0 <= event.position().y() <= self._plot_rect().bottom()):
                self._drag_mode = "loop"
                self._loop_anchor = self._time_at(event.position().x())
                self._set_loop_selection(self._loop_anchor, self._loop_anchor)
                self.loopSelectionStarted.emit()
                self.setCursor(Qt.CursorShape.CrossCursor)
            elif self._over_needle(event.position()):
                self._drag_mode = "seek"
                self.setCursor(Qt.CursorShape.SizeHorCursor)
                self._seek_at(event.position().x())
                self.update()
            else:
                # Seleção só no clique completo: arrastar o fundo ou a régua
                # move a visualização e preserva o ponto escolhido.
                self._drag_mode = "pending"
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
        else:
            super().mousePressEvent(event)
            return
        event.accept()

    def mouseMoveEvent(self, event) -> None:
        if self._drag_mode == "pending":
            if (event.position() - self._press_position).manhattanLength() >= QApplication.startDragDistance():
                self._drag_mode = "pan"
                self.navigationStarted.emit()
        if self._drag_mode == "loop":
            self._set_loop_selection(self._loop_anchor, self._time_at(event.position().x()))
        elif self._drag_mode == "seek":
            self._seek_at(event.position().x())
        elif self._drag_mode == "pan":
            self._pan_to(event.position().x())
        elif self._drag_mode == "pending":
            pass
        else:
            self._update_pointer(event.position())
            super().mouseMoveEvent(event)
            return
        event.accept()

    def mouseReleaseEvent(self, event) -> None:
        if self._drag_mode:
            seek_finished = self._drag_mode in ("pending", "seek")
            if self._drag_mode == "loop":
                self._set_loop_selection(self._loop_anchor, self._time_at(event.position().x()))
            elif self._drag_mode in ("pending", "seek"):
                self._seek_at(event.position().x())
            elif self._drag_mode == "pan":
                self._pan_to(event.position().x())
            self._drag_mode = None
            self._update_pointer(event.position())
            self.update()
            if seek_finished:
                self.seekFinished.emit()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def _needle_head_rect(self) -> QRectF:
        return QRectF(self._x_at(self._position) - self.NEEDLE_HEAD_WIDTH / 2,
                      self._plot_rect().top() - 2.0,
                      self.NEEDLE_HEAD_WIDTH, self.NEEDLE_HEAD_HEIGHT)

    def _over_needle_head(self, point: QPointF) -> bool:
        padding = self.NEEDLE_HEAD_HIT_PADDING
        return (self._ruler_visible and self._view_start <= self._position <= self._view_end
                and self._needle_head_rect().adjusted(-padding, -padding, padding, padding).contains(point))

    def _over_needle(self, point: QPointF) -> bool:
        rect = self._plot_rect()
        return (self._view_start <= self._position <= self._view_end
                and (self._over_needle_head(point)
                     or rect.top() - 8 <= point.y() <= rect.bottom()
                     and abs(point.x() - self._x_at(self._position)) <= 6))

    def _update_pointer(self, point: QPointF) -> None:
        self.setCursor(Qt.CursorShape.SizeHorCursor if self._over_needle_head(point)
                       else Qt.CursorShape.CrossCursor if self._loop_enabled
                       else Qt.CursorShape.SizeHorCursor if self._over_needle(point)
                       else Qt.CursorShape.OpenHandCursor)

    def _pan_to(self, x: float) -> None:
        offset = (self._pan_x - x) / self._plot_rect().width() * self._pan_span
        self._set_view(self._pan_start + offset, self._pan_span)

    def _seek_at(self, x: float) -> None:
        seconds = self._time_at(x)
        if self.is_seek_dragging() or not self._seek_confirmation_required:
            self.set_position(seconds, follow=False)
        self.seekRequested.emit(seconds)

    def focusOutEvent(self, event) -> None:
        self._wheel_enabled = False
        super().focusOutEvent(event)

    def eventFilter(self, watched, event) -> bool:
        # Um clique fora também desativa a roda quando o alvo (por exemplo
        # um rótulo) não recebe foco e a waveform continua com o foco do Qt.
        if self._wheel_enabled and event.type() == QEvent.Type.MouseButtonPress:
            if watched is not self and (not isinstance(watched, QWidget)
                                        or not self.isAncestorOf(watched)):
                self._wheel_enabled = False
        return super().eventFilter(watched, event)

    def event(self, event) -> bool:
        if (event.type() == QEvent.Type.ToolTip
                and self._over_needle_head(QPointF(event.pos()))):
            padding = self.NEEDLE_HEAD_HIT_PADDING
            head = self._needle_head_rect().adjusted(-padding, -padding, padding, padding)
            show_preview_tooltip(
                event.globalPos(), self.format_time(self._position), self, head.toAlignedRect(),
            )
            event.accept()
            return True
        marker = getattr(self, "_reference_marker", None)
        if (event.type() == QEvent.Type.ToolTip and marker is not None
                and self._view_start <= marker["time"] <= self._view_end):
            point = QPointF(event.pos())
            rect = self._plot_rect()
            over_line = (rect.top() <= point.y() <= rect.bottom()
                         and abs(point.x() - self._x_at(marker["time"])) <= 6.0)
            if marker["tooltip"] and (over_line or self._reference_label_rect().contains(point)):
                show_preview_tooltip(event.globalPos(), marker["tooltip"], self)
                event.accept()
                return True
        if event.type() == QEvent.Type.ToolTip and is_mpv_fullscreen_widget(self) and self.toolTip():
            show_preview_tooltip(event.globalPos(), self.toolTip(), self)
            event.accept()
            return True
        return super().event(event)

    def wheelEvent(self, event) -> None:
        if not self._wheel_enabled or not self.hasFocus():
            event.ignore()
            return
        delta = event.angleDelta().y() or event.angleDelta().x()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            if delta:
                self.navigationStarted.emit()
                self.zoom(1.25 ** (max(-1200, min(1200, delta)) / 120.0), self._time_at(event.position().x()))
        else:
            pixel_delta = event.pixelDelta().x() or event.pixelDelta().y()
            if pixel_delta:
                # Scroll vertical para cima avança no tempo; o movimento
                # horizontal mantém o sentido usado pela navegação lateral.
                direction = -1.0 if event.pixelDelta().x() else 1.0
                offset = direction * pixel_delta / self._plot_rect().width() * self._span()
            else:
                direction = 1.0 if event.angleDelta().y() else -1.0
                offset = direction * delta / 120.0 * self._span() * 0.15
            if offset:
                self.navigationStarted.emit()
            self._set_view(self._view_start + offset, self._span())
        event.accept()

    def resizeEvent(self, event) -> None:
        self._envelope_key = None
        super().resizeEvent(event)
        QTimer.singleShot(0, self._emit_view)

    def _palette(self) -> dict[str, str]:
        colors = self._theme_palette()
        if self._preview_highlight:
            colors.update(wave=self.PREVIEW_COLOR, fill=self.PREVIEW_COLOR)
        return colors

    def _theme_palette(self) -> dict[str, str]:
        if self.is_dark and tema_cobalto_ativo():
            return {"background": "#101826", "plot": "#0d1522", "grid": "#29364a",
                    "text": "#9aa8ba", "dim": "#9aa8ba", "wave": "#38bdf8",
                    "fill": "#197397", "cursor": "#ff6666", "mark": "#facc15",
                    "missing": "#283447", "loop_mark": "#22c55e"}
        if self.is_dark:
            return {"background": "#1e1e1e", "plot": "#242426", "grid": "#46413b",
                    "text": "#e7d9b8", "dim": "#b5a78c", "wave": "#a99573",
                    "fill": "#8f7c5f", "cursor": "#f06b60", "mark": "#e8bf66",
                    "missing": "#383635"}
        return {"background": "#fffdf8", "plot": "#f4efe5", "grid": "#d5cabb",
                "text": "#443b32", "dim": "#786b5c", "wave": "#0069b4",
                "fill": "#72b0d9", "cursor": "#c8372d", "mark": "#ad7900",
                "missing": "#ded6c8"}

    def _visible_chunks(self) -> list[dict]:
        return sorted(
            (chunk for chunk in self._chunks.values()
             if chunk["end"] > self._view_start and chunk["start"] < self._view_end),
            key=lambda chunk: chunk["start"],
        )

    def _build_envelopes(self, rect: QRectF, chunks: list[dict]) -> list[tuple[list[QLineF], QPolygonF]]:
        """Colunas de um pixel físico, sem interpolar os extremos entre picos."""
        pixel_ratio = self.devicePixelRatioF()
        key = (self._revision, self.visible_range(), rect.width(), rect.height(), self._gain, pixel_ratio)
        if key == self._envelope_key:
            return self._envelopes
        envelopes = []
        half_height = max(1.0, rect.height() / 2.0 - 3.0)
        center = rect.center().y()
        seconds_per_pixel = self._span() / rect.width()
        for chunk in chunks:
            start, end, step, peaks = chunk["start"], chunk["end"], chunk["step"], chunk["peaks"]
            left = max(rect.left(), self._x_at(start))
            right = min(rect.right(), self._x_at(end))
            columns, tips = [], []
            for pixel in range(math.floor(left * pixel_ratio), math.ceil(right * pixel_ratio)):
                pixel_left = max(left, pixel / pixel_ratio)
                pixel_right = min(right, (pixel + 1) / pixel_ratio)
                if pixel_right <= pixel_left:
                    continue
                time_left = self._view_start + (pixel_left - rect.left()) * seconds_per_pixel
                time_right = self._view_start + (pixel_right - rect.left()) * seconds_per_pixel
                first = max(0, min(len(peaks) - 1, int(math.floor((time_left - start) / step))))
                stop = max(first + 1, min(len(peaks), int(math.ceil((time_right - start) / step))))
                minimum = max(-1.0, min(1.0, float(peaks[first:stop, 0].min()) * self._gain))
                maximum = max(-1.0, min(1.0, float(peaks[first:stop, 1].max()) * self._gain))
                x = (pixel_left + pixel_right) / 2.0
                upper = QPointF(x, center - maximum * half_height)
                lower = QPointF(x, center - minimum * half_height)
                columns.append(QLineF(upper, lower))
                tips.extend((upper, lower))
            if columns:
                envelopes.append((columns, QPolygonF(tips)))
        self._envelope_key, self._envelopes = key, envelopes
        return envelopes

    def _missing_ranges(self, chunks: list[dict]) -> list[tuple[float, float]]:
        result = []
        cursor = self._view_start
        for chunk in chunks:
            if chunk["start"] > cursor:
                result.append((cursor, min(chunk["start"], self._view_end)))
            cursor = max(cursor, chunk["end"])
        if cursor < self._view_end:
            result.append((cursor, self._view_end))
        return result

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        try:
            self._draw(painter)
        finally:
            painter.end()

    def _draw(self, painter: QPainter) -> None:
        colors = self._palette()
        rect = self._plot_rect()
        chart = self._chart_rect()
        painter.fillRect(self.rect(), QColor(colors["background"]))
        painter.fillRect(chart, QColor(colors["plot"]))
        painter.fillRect(rect, QBrush(QColor(colors["missing"]), Qt.BrushStyle.BDiagPattern))
        chunks = self._visible_chunks()
        for chunk in chunks:
            left = max(rect.left(), self._x_at(chunk["start"]))
            right = min(rect.right(), self._x_at(chunk["end"]))
            painter.fillRect(QRectF(left, rect.top(), right - left, rect.height()), QColor(colors["plot"]))
        font = painter.font()
        font.setPointSize(8)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        label_width = metrics.horizontalAdvance(self.format_time(self._view_end)) + 18
        desired = self._span() * label_width / rect.width()
        intervals = (0.001, 0.002, 0.005, 0.01, 0.02, 0.05, 0.1, 0.2, 0.5,
                     1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200)
        major = next((value for value in intervals if value >= desired), 7200.0)
        while major < desired:
            major *= 2.0
        minor = major / 5.0
        first = int(math.ceil(self._view_start / minor - 1e-8))
        last = int(math.floor(self._view_end / minor + 1e-8))
        last_label_right = -math.inf
        for index in range(first, last + 1):
            timestamp = index * minor
            x = self._x_at(timestamp)
            is_major = index % 5 == 0
            painter.setPen(QPen(QColor(colors["grid"]), 1))
            if is_major:
                painter.drawLine(QPointF(x, chart.top()), QPointF(x, chart.bottom()))
                label = self.format_time(timestamp)
                width = metrics.horizontalAdvance(label)
                text_x = max(2.0, min(self.width() - width - 2.0, x - width / 2.0))
                if self._ruler_visible and text_x >= last_label_right + 8.0:
                    painter.setPen(QColor(colors["dim"]))
                    painter.drawText(QPointF(text_x, rect.top() - 9.0), label)
                    last_label_right = text_x + width
            elif self._ruler_visible and minor / self._span() * rect.width() >= 6.0:
                painter.drawLine(QPointF(x, rect.top() - 5.0), QPointF(x, rect.top()))
        painter.setPen(QPen(QColor(colors["grid"]), 1, Qt.PenStyle.DotLine))
        for fraction in (0.25, 0.5, 0.75):
            y = rect.top() + rect.height() * fraction
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
        painter.save()
        painter.setClipRect(rect)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, False)
        column_pen = QPen(QColor(colors["wave"]), 0)
        column_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        # A linha de zero acompanha somente regiões já carregadas, sem
        # apresentar lacunas ainda não decodificadas como silêncio.
        painter.setPen(QPen(QColor(colors["wave"]), 0))
        for chunk in chunks:
            left = max(rect.left(), self._x_at(chunk["start"]))
            right = min(rect.right(), self._x_at(chunk["end"]))
            painter.drawLine(QPointF(left, rect.center().y()), QPointF(right, rect.center().y()))
        tip_pen = QPen(QColor(colors["wave"]), 0)
        tip_pen.setCapStyle(Qt.PenCapStyle.SquareCap)
        for columns, tips in self._build_envelopes(rect, chunks):
            painter.setPen(column_pen)
            painter.drawLines(columns)
            painter.setPen(tip_pen)
            painter.drawPoints(tips)
        painter.restore()
        painter.setPen(QColor(colors["dim"]))
        message = self._message or _t("wave_loading")
        for start, end in self._missing_ranges(chunks):
            left, right = self._x_at(start), self._x_at(end)
            if right - left >= metrics.horizontalAdvance(message) + 24:
                painter.drawText(QRectF(left + 8, rect.top(), right - left - 16, rect.height()),
                                 Qt.AlignmentFlag.AlignCenter, message)
        painter.setPen(QPen(QColor(colors["grid"]), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(chart)
        if self._loop_enabled and self._loop_selection is not None:
            self._draw_loop_selection(painter, rect, colors)
        self._draw_audio_watermark(painter, rect, colors)
        self._draw_reference_marker(painter, rect, colors)
        if self._needle_visible and self._view_start <= self._position <= self._view_end:
            self._draw_needle(painter, rect, colors)
        if self._footer_visible:
            self._draw_footer(painter, self.width(), self.height())

    def _draw_needle(self, painter: QPainter, rect: QRectF, colors: dict[str, str], *, dragging=None):
        x = self._x_at(self._position)
        # Caneta cosmética: um pixel físico também em telas com escala.
        painter.setPen(QPen(QColor(colors["cursor"]), 0))
        painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(colors["mark"]))
        head = self._needle_head_rect()
        painter.drawPolygon(QPolygonF([
            head.topLeft(), head.topRight(), QPointF(x, head.bottom()),
        ]))
        is_dragging = self._drag_mode == "seek" if dragging is None else dragging
        if is_dragging:
            self._draw_needle_time(painter, rect, x, colors)

    def _reference_label_rect(self) -> QRectF:
        marker = self._reference_marker
        rect = self._plot_rect()
        width = min(self.fontMetrics().horizontalAdvance(marker["label"]) + 8.0,
                    max(1.0, rect.width() - 4.0))
        x = self._x_at(marker["time"])
        left = x + 6.0
        if left + width > rect.right() - 2.0:
            left = x - width - 6.0
        left = max(rect.left() + 2.0, min(left, rect.right() - width - 2.0))
        height = self.fontMetrics().height()
        top = max(rect.top(), rect.bottom() - height - 4.0)
        return QRectF(left, top, width, height)

    def _draw_reference_marker(self, painter: QPainter, rect: QRectF, colors: dict[str, str]) -> None:
        marker = self._reference_marker
        if marker is None or not self._view_start <= marker["time"] <= self._view_end:
            return
        painter.save()
        x = self._x_at(marker["time"])
        # Quando os pontos coincidem, o tracejado continua visível dos lados
        # da agulha sólida, sem deslocar o horário representado.
        width = 3.0 if abs(x - self._x_at(self._position)) <= 1.5 else 1.0
        marker_color = QColor(colors["mark"] if self.is_dark else "#a61b58")
        painter.setPen(QPen(marker_color, width, Qt.PenStyle.DashLine))
        painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        painter.setFont(self.font())
        painter.setPen(marker_color)
        painter.drawText(self._reference_label_rect(),
                         Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, marker["label"])
        painter.restore()


    def _draw_audio_watermark(self, painter: QPainter, rect: QRectF,
                              colors: dict[str, str]) -> None:
        if not self._audio_watermark:
            return
        painter.save()
        painter.setClipRect(rect)
        font = self.font()
        font.setBold(True)
        if self._preview_highlight:
            painter.setOpacity(0.30)
            painter.setPen(QColor(colors["wave"]))
            font = self._preview_watermark_font()
        else:
            painter.setOpacity(0.25)
            painter.setPen(QColor(colors["text"]))
            font.setPixelSize(18)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        width = min(metrics.horizontalAdvance(self._audio_watermark) + 8,
                    max(1.0, rect.width() - 24))
        height = metrics.height() + 4
        center_x = rect.center().x() + rect.width() * 0.18
        left = max(rect.left() + 12, min(rect.right() - width - 12, center_x - width / 2))
        center_y = rect.top() + rect.height() * 0.78
        top = max(rect.top() + 4, min(rect.bottom() - height - 4, center_y - height / 2))
        target = QRectF(left, top, width, height)
        painter.drawText(target, Qt.AlignmentFlag.AlignCenter, self._audio_watermark)
        painter.restore()

    def _draw_loop_selection(self, painter: QPainter, rect: QRectF, colors: dict[str, str]) -> None:
        start, end = self._loop_selection
        if end < self._view_start or start > self._view_end:
            return
        painter.save()
        painter.setClipRect(rect)
        selection_color = QColor(colors.get("loop_mark", colors["mark"]))
        tint = QColor(selection_color)
        tint.setAlpha(45)
        left, right = max(rect.left(), self._x_at(start)), min(rect.right(), self._x_at(end))
        painter.fillRect(QRectF(left, rect.top(), right - left, rect.height()), tint)
        painter.setPen(QPen(selection_color, 1))
        for label, time in (("A", start), ("B", end)):
            if self._view_start <= time <= self._view_end:
                x = self._x_at(time)
                painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
                text_x = max(rect.left() + 3, min(x + 4, rect.right() - 14))
                painter.drawText(QPointF(text_x, rect.top() + painter.fontMetrics().ascent() + 4), label)
        painter.restore()

    def _draw_needle_time(self, painter: QPainter, rect: QRectF, x: float,
                          colors: dict[str, str]) -> None:
        """Horário junto da agulha enquanto ela é segurada ou arrastada."""
        painter.save()
        text = self.format_time(self._position)
        metrics = painter.fontMetrics()
        width = min(metrics.horizontalAdvance(text) + 12.0, max(1.0, rect.width() - 4.0))
        height = metrics.height() + 6.0
        left = max(rect.left() + 2.0, min(x - width / 2.0, rect.right() - width - 2.0))
        label = QRectF(left, max(rect.top(), rect.bottom() - height - 7.0), width, height)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(QPen(QColor(colors.get("loop_mark", colors["mark"])), 1))
        painter.setBrush(QColor(colors["background"]))
        painter.drawRoundedRect(label, 3.0, 3.0)
        painter.setPen(QColor(colors["text"]))
        painter.drawText(label, Qt.AlignmentFlag.AlignCenter, text)
        painter.restore()

    def _draw_footer(self, painter: QPainter, width: int, height: int) -> None:
        colors = self._palette()
        metrics = painter.fontMetrics()
        left, right = 10.0, width - 10.0
        baseline = height - 9.0
        painter.setPen(QColor(colors["text"]))
        selected = _t("wave_selected", time=self.format_time(self._position))
        painter.drawText(QPointF(left, baseline), selected)
        selection_right = left + metrics.horizontalAdvance(selected)
        if self._selection_detail:
            detail_x = selection_right + 20
            selection_detail = metrics.elidedText(self._selection_detail, Qt.TextElideMode.ElideRight,
                                                 max(0, int(right - detail_x)))
            painter.drawText(QPointF(detail_x, baseline), selection_detail)
            selection_right = detail_x + metrics.horizontalAdvance(selection_detail)
        detail = _t("wave_scale",
            seconds=f"{self._span():.3f}".rstrip("0").rstrip("."),
            gain=f"{self._gain:.1f}",
        )
        detail_width = metrics.horizontalAdvance(detail)
        if right - selection_right > detail_width + 20:
            painter.setPen(QColor(colors["dim"]))
            painter.drawText(QPointF(right - detail_width, baseline), detail)


class WaveformFooterWidget(QWidget):
    """A mesma linha de informações da waveform, abaixo da alça de tamanho."""

    def __init__(self, waveform: WaveformWidget, parent=None):
        super().__init__(parent)
        self._waveform = waveform
        self.setFixedHeight(30)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        waveform.footerChanged.connect(self.update)

    def paintEvent(self, event) -> None:
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(self._waveform._palette()["background"]))
        self._waveform._draw_footer(painter, self.width(), self.height())
