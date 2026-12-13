"""Forma de onda navegável do áudio de referência, sem dependências de desenho.

O widget mantém somente envelopes de amplitude; o diálogo é responsável por
decodificar o áudio em segundo plano e atender às mudanças de região visível.
Todos os tempos públicos são segundos na régua do arquivo de referência.
"""

from __future__ import annotations

import math
from collections import OrderedDict
from time import monotonic

import numpy as np
from shiboken6 import isValid
from PySide6.QtCore import QElapsedTimer, QEvent, QLineF, QObject, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QPainter, QPen, QPolygonF
from PySide6.QtWidgets import QApplication, QSizePolicy, QWidget

from ui.styles import tema_cobalto_ativo
from ui.widgets.tooltips import is_mpv_fullscreen_widget, show_preview_tooltip
from utils.media_preview_texts import preview_text as _t
from utils.number_format import format_milliseconds
from utils.waveform_memory import peak_chunk_bytes
from utils.waveform_overview import overview_gaps
from utils.waveform_notice import WaveformNotice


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
    zoomInteraction = Signal(bool)  # True: comando de zoom; False: restauração/limpeza.
    resolutionChanged = Signal()
    chunkEvicted = Signal(float)
    footerChanged = Signal()
    loopSelectionStarted = Signal()
    loopSelectionChanged = Signal(float, float)

    MAX_CHUNKS = 12
    INITIAL_SPAN = 20.0
    MIN_SPAN = 0.05
    MAX_SPAN = 300.0
    RULER_HEIGHT = 22.0
    CHART_SIDE_MARGIN = 10
    HANDLE_RADIUS = 4.0
    NEEDLE_HEAD_HIT_PADDING = 4.0
    PREVIEW_COLOR = "#C026D3"
    ZOOM_DURATION_MS = 140
    ZOOM_FRAME_MS = 16
    RESIZE_HOVER_MS = 150

    def __init__(self, parent=None, is_dark: bool = True, *, loading_text_key: str = "wave_loading"):
        super().__init__(parent)
        self.is_dark = is_dark
        self._duration = 0.0
        self._position = 0.0
        self._seek_confirmation_required = False
        self._view_start = 0.0
        self._view_end = self.INITIAL_SPAN
        self._gain = 1.0
        self._chunks: OrderedDict[float, dict] = OrderedDict()
        self._overview_chunks = {}
        self.chunk_limit = self.MAX_CHUNKS
        self.chunk_keep_range = (0., math.inf)
        self.chunk_keep_points = frozenset()
        self.chunk_byte_limit = None
        self._peak_detail = None
        self._revision = 0
        self._envelope_key = None
        self._envelopes = []
        self._last_emitted_view = None
        self._drag_mode = None
        self._wheel_enabled = False
        self._wheel_peer: WaveformWidget | None = None
        self._zoom_target = None
        self._zoom_origin = None
        self._zoom_started_ms = 0
        self._zoom_deadline_ms = 0
        self._zoom_last_frame_ms = 0
        self._zoom_clock = QElapsedTimer()
        self._zoom_timer = QTimer(self)
        self._zoom_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._zoom_timer.setInterval(self.ZOOM_FRAME_MS)
        self._zoom_timer.timeout.connect(self._advance_zoom)
        self._press_position = QPointF()
        self._pan_x = 0.0
        self._pan_start = 0.0
        self._pan_span = self.INITIAL_SPAN
        self._message = ""
        self._loading_text_key = loading_text_key
        self._loading_notice = None
        self._loading_stage = None
        self._loading_suppressed = False
        self._loading_after_edit = False
        self._loading_timer = QTimer(self)
        self._loading_timer.setSingleShot(True)
        self._loading_timer.timeout.connect(self.update)
        self._selection_detail = ""
        self._audio_watermark = ""
        self._original_watermark = False
        self._initial_delay_text = ""
        self._preview_highlight = False
        self._reference_marker = None
        self._footer_visible = True
        self._ruler_visible = True
        self._needle_visible = True
        self._loop_enabled = False
        self._loop_selection = None
        self._loop_anchor = 0.0
        self._loop_drag_part = None
        self._loop_drag_range = None
        self._resize_hover_target = None
        self._resize_hover_position = QPointF()
        self._resize_hover_timer = QTimer(self)
        self._resize_hover_timer.setSingleShot(True)
        self._resize_hover_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._resize_hover_timer.setInterval(self.RESIZE_HOVER_MS)
        self._resize_hover_timer.timeout.connect(self._finish_resize_hover)
        self.setMinimumHeight(160)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.setCursor(Qt.CursorShape.OpenHandCursor)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setAccessibleName(_t("wave_name"))
        self.setProperty("customPreviewTooltip", True)

    def set_duration(self, seconds: float) -> None:
        duration = max(0.0, self._finite(seconds, 0.0))
        previous = self._duration
        previous_maximum_span = self._maximum_span()
        self._duration = duration
        self._position = self._clamp_time(self._position)
        if self._loop_selection is not None:
            self._set_loop_selection(*self._loop_selection)
        if (previous <= 0.0 or
                (previous_maximum_span != self._maximum_span()
                 and math.isclose(self._span(), previous_maximum_span))):
            self.reset_zoom()
        else:
            self._set_view(self._view_start, self._span())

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

    def set_audio_watermark(self, text: str, *, original: bool = False) -> None:
        """Identifica visualmente a faixa, independentemente do idioma do rótulo."""
        if (text, original) != (self._audio_watermark, self._original_watermark):
            self._audio_watermark = text
            self._original_watermark = original
            self.update()

    def set_preview_highlight(self, enabled: bool) -> None:
        """Destaca a prévia ajustada com uma cor comum aos três temas."""
        enabled = bool(enabled)
        if enabled != self._preview_highlight:
            self._preview_highlight = enabled
            self.update()

    def set_initial_delay(self, seconds: float | None, *, uncertain: bool = False) -> None:
        value = self._finite(seconds, None)
        key = "initial_delay_uncertain" if uncertain else "initial_delay"
        text = (_t(key, value=format_milliseconds(value * 1000, always_sign=True))
                if value is not None else "")
        if text != self._initial_delay_text:
            self._initial_delay_text = text
            self.update()

    def set_reference_marker(self, seconds: float | None, label: str = "", tooltip: str = "") -> None:
        """Marca visual fixa, independente da agulha e da seleção de corte."""
        time = self._finite(seconds, None)
        self._reference_marker = (None if time is None else
                                  {"time": time, "label": str(label), "tooltip": str(tooltip)})
        self._envelope_key = None
        self.update()

    def center_on(self, seconds: float, include: float | None = None, *, keep_span: bool = False) -> None:
        """Centraliza no destino, com a opção de manter a duração visível."""
        center = self._clamp_time(self._finite(seconds, self._position))
        span = self._span()
        if not keep_span:
            other = self._finite(include, center)
            span = min(self.MAX_SPAN, max(span, 2.0 * abs(other - center) + 2.0))
        self._set_view(center - span / 2.0, span)


    def set_loop_enabled(self, enabled: bool) -> None:
        self._loop_enabled = bool(enabled)
        if self._drag_mode == "loop":
            self._drag_mode = None
            self._loop_drag_range = None
        self._clear_resize_hover()
        self.setCursor(Qt.CursorShape.OpenHandCursor)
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

    @staticmethod
    def _peak_chunk(chunk):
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
        np.clip(peaks, -1.0, 1.0, out=peaks)
        peaks.sort(axis=1)
        end = min(end, start + len(peaks) * step)
        return {"start": start, "end": end, "step": step, "peaks": peaks}

    def add_chunk(self, chunk: dict) -> None:
        """Guarda os extremos mínimo e máximo da faixa no intervalo informado."""
        chunk = self._peak_chunk(chunk)
        if chunk is None:
            return
        self.store_peak_chunk(chunk)

    def store_peak_chunk(self, chunk: dict) -> None:
        """Insere um bloco já validado, inclusive ao restaurar o histórico."""
        start = chunk["start"]
        self._chunks[start] = chunk
        self._chunks.move_to_end(start)
        redraw = chunk["end"] > self._view_start and start < self._view_end
        redraw |= self.trim_peak_chunks()
        if redraw:
            self._peaks_changed()

    def trim_peak_chunks(self) -> bool:
        redraw = False
        byte_limit = self.chunk_byte_limit
        used = sum(map(peak_chunk_bytes, self._chunks.values())) if byte_limit is not None else 0
        while (len(self._chunks) > self.chunk_limit
               or byte_limit is not None and used > byte_limit):
            center = (self._view_start + self._view_end) / 2
            keep_start, keep_end = self.chunk_keep_range
            evicted = max(self._chunks, key=lambda key: (
                byte_limit is not None and not (
                    key < self._view_end and self._view_start < self._chunks[key]["end"]),
                key not in self.chunk_keep_points,
                not keep_start <= key < keep_end,
                abs((key + self._chunks[key]["end"]) / 2 - center)))
            old = self._chunks.pop(evicted)
            used -= peak_chunk_bytes(old)
            redraw |= old["end"] > self._view_start and evicted < self._view_end
            self.chunkEvicted.emit(evicted)
        return redraw

    def _peaks_changed(self):
        self._revision += 1
        self._envelope_key = None
        self.update()

    def detail_range(self):
        """Pede amostras individuais quando o pixel físico cobre menos de 1 ms."""
        if self._span() >= .001 * self._plot_rect().width() * self.devicePixelRatioF():
            return None
        start = float(max(0, math.floor(self._view_start - .25)))
        end = min(self._duration, math.ceil(self._view_end + .25))
        if end > start:
            return start, end

    def set_peak_detail(self, chunk):
        if chunk is None and self._peak_detail is None:
            return
        self._peak_detail = None if chunk is None else self._peak_chunk(chunk)
        self._peaks_changed()

    def clear_overview(self):
        if self._overview_chunks:
            self._overview_chunks.clear()
            self._peaks_changed()

    def add_overview_chunk(self, chunk):
        chunk = self._peak_chunk(chunk)
        if chunk is not None:
            self._overview_chunks[chunk["start"]] = chunk
            if chunk["end"] > self._view_start and chunk["start"] < self._view_end:
                self._peaks_changed()

    def clear_chunks(self) -> None:
        """Troca os dados do áudio, preservando régua, seleção e amplitude."""
        self._chunks.clear()
        self._overview_chunks.clear()
        self._peak_detail = None
        self._message = ""
        self._reset_loading_notice(clear_stage=True)
        self._revision += 1
        self._envelope_key = None
        self._envelopes = []
        self.update()

    def clear(self) -> None:
        self.zoomInteraction.emit(False)
        self.stop_zoom_animation()
        self._initial_delay_text = ""
        self._chunks.clear()
        self._overview_chunks.clear()
        self._peak_detail = None
        self._duration = 0.0
        self._position = 0.0
        self._view_start = 0.0
        self._view_end = self.INITIAL_SPAN
        self._message = ""
        self._reset_loading_notice(clear_stage=True)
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

    def _maximum_span(self) -> float:
        return min(self._duration, self.MAX_SPAN) if self._duration > 0.0 else self.INITIAL_SPAN

    def reset_zoom(self) -> None:
        """Exibe o maior intervalo permitido ao redor da agulha."""
        self.zoomInteraction.emit(False)
        span = self._maximum_span()
        self._set_view(self._position - span / 2.0, span)

    def zoom(self, factor: float, anchor: float | None = None, *, smooth=False, center_anchor=False) -> None:
        factor = self._finite(factor, 1.0)
        if factor <= 0.0:
            return
        span = self._span()
        if anchor is None:
            anchor = self._position if self._view_start <= self._position <= self._view_end else (
                self._view_start + span / 2.0
            )
        anchor = self._clamp_time(self._finite(anchor, self._view_start + span / 2.0))
        fraction = .5 if center_anchor else max(0.0, min(1.0, (anchor - self._view_start) / span))
        limit = self._maximum_span()
        driver = self._view_animation_driver()
        target_span = driver._zoom_target[1] if smooth and driver._zoom_target is not None else span
        new_span = max(min(self.MIN_SPAN, limit), min(limit, target_span / factor))
        start, new_span = self._bounded_view(anchor - new_span * fraction, new_span)
        if not smooth or (abs(start - self._view_start) < 1e-12 and abs(new_span - span) < 1e-12):
            self._set_view(start, new_span)
        else:
            driver._animate_view((self._view_start, span), (start, new_span))
        self.zoomInteraction.emit(True)

    def _view_animation_driver(self) -> WaveformWidget:
        peer = self._wheel_peer
        if self._zoom_target is None and peer is not None and peer._zoom_target is not None:
            return peer
        return self

    def _animate_view(self, origin: tuple[float, float], target: tuple[float, float]) -> None:
        if self._zoom_target is None:
            self._zoom_clock.start()
            self._zoom_last_frame_ms = 0
            now = 0
        else:
            now = self._zoom_clock.elapsed()
        self._zoom_origin = origin
        self._zoom_target = target
        # Mede a próxima transição a partir do último frame apresentado.
        # Assim, eventos entre dois frames não zeram todo o avanço visual.
        self._zoom_started_ms = self._zoom_last_frame_ms
        self._zoom_deadline_ms = now + self.ZOOM_DURATION_MS
        # Preserva a cadência do par: reiniciar o timer em cada evento faria
        # a animação esperar a roda parar em dispositivos de alta frequência.
        if not self._zoom_timer.isActive():
            self._zoom_timer.start()

    def _pan_with_wheel(self, offset: float) -> None:
        driver = self._view_animation_driver()
        start, span = self._view_start, self._span()
        pending = driver._zoom_target
        if pending is not None and driver._zoom_origin[1] == pending[1]:
            # Uma navegação lateral acumula posição com a mesma largura.
            # Ao trocar do zoom para Ctrl + roda, use o intervalo já exibido.
            start, span = pending
        target = self._bounded_view(start + offset, span)
        if abs(target[0] - self._view_start) < 1e-12:
            self.stop_zoom_animation()
        elif target != pending:
            driver._animate_view((self._view_start, span), target)

    def stop_zoom_animation(self) -> None:
        """Interrompe no intervalo visível, sem mudar seleção ou áudio."""
        for waveform in (self, self._wheel_peer):
            if waveform is not None:
                waveform._zoom_timer.stop()
                waveform._zoom_target = None
                waveform._zoom_origin = None

    def _advance_zoom(self) -> None:
        if self._zoom_target is None:
            return
        elapsed = self._zoom_clock.elapsed()
        progress = max(0.0, min(1.0, (elapsed - self._zoom_started_ms) /
                               max(1, self._zoom_deadline_ms - self._zoom_started_ms)))
        self._zoom_last_frame_ms = elapsed
        eased = 1.0 - (1.0 - progress) ** 3  # Ease Out cúbico.
        start, span = self._zoom_origin
        target_start, target_span = self._zoom_target
        if progress >= 1.0:
            self.stop_zoom_animation()
            self._set_view(target_start, target_span, preserve_zoom=True)
        else:
            self._set_view(start + (target_start - start) * eased,
                           span + (target_span - span) * eased, preserve_zoom=True)

    def set_gain(self, gain: float) -> None:
        value = max(0.05, min(32.0, self._finite(gain, self._gain)))
        if abs(value - self._gain) > 1e-9:
            self._gain = value
            self._envelope_key = None
            self.update()
            self.footerChanged.emit()

    def visible_range(self) -> tuple[float, float]:
        return self._view_start, self._view_end

    def set_visible_range(self, start: float, end: float, *, preserve_zoom=False) -> None:
        """Enquadra um intervalo na régua, respeitando os limites de zoom."""
        start = self._clamp_time(self._finite(start, self._view_start))
        end = self._clamp_time(self._finite(end, self._view_end))
        start, end = sorted((start, end))
        self._set_view(start, end - start, preserve_zoom=preserve_zoom)

    def has_chunk(self, start: float) -> bool:
        """Informa se o trecho identificado pelo início já está no cache."""
        value = self._finite(start, -1.0)
        return value in self._chunks or any(abs(key - value) < 1e-6 for key in self._chunks)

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
        message = str(message)
        if message != self._message:
            self._message = message
            self.update()

    def enable_stable_loading(self):
        self._loading_notice = WaveformNotice()
        self.update()

    def _reset_loading_notice(self, *, clear_stage=False):
        if self._loading_notice is not None:
            self._loading_notice.reset()
        self._loading_timer.stop()
        if clear_stage:
            self._loading_stage = None
            self._loading_after_edit = False

    def set_loading_stage(self, stage):
        if stage != self._loading_stage:
            self._loading_stage = stage
            self.update()

    def set_loading_suppressed(self, suppressed, *, editing=False):
        if suppressed == self._loading_suppressed:
            return
        if editing:
            self._loading_after_edit = True
        self._loading_suppressed = suppressed
        self._reset_loading_notice()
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

    def _bounded_view(self, start: float, span: float) -> tuple[float, float]:
        limit = self._duration if self._duration > 0.0 else max(self.INITIAL_SPAN, self._position)
        span = min(limit, self.MAX_SPAN, max(min(self.MIN_SPAN, limit), span))
        start = max(0.0, min(max(0.0, limit - span), start))
        return start, span

    def _set_view(self, start: float, span: float, *, preserve_zoom=False) -> None:
        if not preserve_zoom:
            self.stop_zoom_animation()
        start, span = self._bounded_view(start, span)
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
        return QRectF(self.CHART_SIDE_MARGIN, top, max(1.0, self.width() - 2 * self.CHART_SIDE_MARGIN),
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

    def _loop_part_at(self, point: QPointF) -> str | None:
        if self._loop_selection is None or not self._plot_rect().contains(point):
            return None
        start, end = self._loop_selection
        x = point.x()
        left, right = self._x_at(start), self._x_at(end)
        left_distance = abs(x - left) if self._view_start <= start <= self._view_end else float("inf")
        right_distance = abs(x - right) if self._view_start <= end <= self._view_end else float("inf")
        if min(left_distance, right_distance) <= 6:
            return "left" if left_distance <= right_distance else "right"
        return "body" if left < x < right else None

    def _drag_loop_to(self, x: float) -> None:
        if self._loop_drag_range is None:
            self._set_loop_selection(self._loop_anchor, self._time_at(x))
            return
        start, end = self._loop_drag_range
        delta = (x - self._press_position.x()) / self._plot_rect().width() * self._pan_span
        if self._loop_drag_part == "body":
            delta = max(-start, min(delta, self._duration - end))
            self._set_loop_selection(start + delta, end + delta)
        else:
            minimum = min(0.001, end - start)
            if self._loop_drag_part == "left":
                self._set_loop_selection(min(start + delta, end - minimum), end)
            else:
                self._set_loop_selection(start, max(end + delta, start + minimum))

    def mousePressEvent(self, event) -> None:
        self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._set_wheel_enabled(True)
        self._press_position = event.position()
        self._pan_x = event.position().x()
        self._pan_start = self._view_start
        self._pan_span = self._span()
        if event.button() == Qt.MouseButton.MiddleButton:
            self._drag_mode = "middle_pending"
            self.setCursor(Qt.CursorShape.ClosedHandCursor)
        elif (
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
                self._loop_drag_part = self._loop_part_at(event.position())
                self._loop_drag_range = self._loop_selection if self._loop_drag_part else None
                if self._loop_drag_part is None:
                    self._loop_anchor = self._time_at(event.position().x())
                    self._set_loop_selection(self._loop_anchor, self._loop_anchor)
                self.loopSelectionStarted.emit()
                self.setCursor(Qt.CursorShape.ClosedHandCursor if self._loop_drag_part == "body"
                               else Qt.CursorShape.SplitHCursor)
            elif self._over_needle(event.position()):
                self._drag_mode = "seek"
                self.setCursor(Qt.CursorShape.SplitHCursor)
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
        if self._drag_mode in ("pending", "middle_pending"):
            if (event.position() - self._press_position).manhattanLength() >= QApplication.startDragDistance():
                self._drag_mode = "pan"
                self.navigationStarted.emit()
        if self._drag_mode == "loop":
            self._drag_loop_to(event.position().x())
        elif self._drag_mode == "seek":
            self._seek_at(event.position().x())
        elif self._drag_mode == "pan":
            self._pan_to(event.position().x())
        elif self._drag_mode in ("pending", "middle_pending"):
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
                if event.button() != Qt.MouseButton.LeftButton:
                    event.ignore()
                    return
                self._drag_loop_to(event.position().x())
                self._loop_drag_range = None
            elif self._drag_mode in ("pending", "seek"):
                self._seek_at(event.position().x())
            elif self._drag_mode == "middle_pending":
                if event.button() != Qt.MouseButton.MiddleButton:
                    event.ignore()
                    return
                self.navigationStarted.emit()
                if (event.position() - self._press_position).manhattanLength() >= QApplication.startDragDistance():
                    self._pan_to(event.position().x())
                else:
                    self.reset_zoom()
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
        return QRectF(self._x_at(self._position) - self.HANDLE_RADIUS,
                      self._plot_rect().top() - 2.0,
                      2 * self.HANDLE_RADIUS, 2 * self.HANDLE_RADIUS)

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
        if self._over_needle_head(point):
            target = "needle"
        elif self._loop_enabled:
            part = self._loop_part_at(point)
            target = ("loop", part) if part in ("left", "right") else None
        else:
            target = "needle" if self._over_needle(point) else None
        if target is None:
            self._clear_resize_hover()
            self.setCursor(Qt.CursorShape.OpenHandCursor)
        else:
            self._wait_for_resize_hover(target, point)

    def _wait_for_resize_hover(self, target, point: QPointF) -> None:
        self._resize_hover_position = QPointF(point)
        if target != self._resize_hover_target:
            self._resize_hover_target = target
            if self.cursor().shape() == Qt.CursorShape.SplitHCursor:
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            self._resize_hover_timer.start()
        elif not self._resize_hover_timer.isActive():
            self.setCursor(Qt.CursorShape.SplitHCursor)

    def _finish_resize_hover(self) -> None:
        if self._resize_hover_target is not None and self._drag_mode is None:
            self._update_pointer(self._resize_hover_position)

    def _clear_resize_hover(self) -> None:
        self._resize_hover_timer.stop()
        self._resize_hover_target = None

    def _pan_to(self, x: float) -> None:
        offset = (self._pan_x - x) / self._plot_rect().width() * self._pan_span
        self._set_view(self._pan_start + offset, self._pan_span)

    def _seek_at(self, x: float) -> None:
        seconds = self._time_at(x)
        if self.is_seek_dragging() or not self._seek_confirmation_required:
            self.set_position(seconds, follow=False)
        self.seekRequested.emit(seconds)

    def pair_wheel_with(self, peer: WaveformWidget) -> None:
        self._wheel_peer = peer
        peer._wheel_peer = self

    def _set_wheel_enabled(self, enabled: bool) -> None:
        for waveform in (self, self._wheel_peer):
            if waveform is not None and isValid(waveform):
                if waveform._wheel_enabled != enabled:
                    waveform._wheel_enabled = enabled
                    app = QApplication.instance()
                    if app is not None:
                        if enabled:
                            app.installEventFilter(waveform)
                        else:
                            app.removeEventFilter(waveform)
                waveform.setProperty("checkpointLocalWheel", enabled)

    def focusOutEvent(self, event) -> None:
        self._set_wheel_enabled(False)
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self._reset_loading_notice()
        self._set_wheel_enabled(False)
        super().hideEvent(event)

    def eventFilter(self, watched, event) -> bool:
        if not isinstance(watched, QObject) or not isValid(watched):
            return False
        # Um clique fora também desativa a roda quando o alvo (por exemplo
        # um rótulo) não recebe foco e a waveform continua com o foco do Qt.
        if self._wheel_enabled and event.type() == QEvent.Type.MouseButtonPress:
            if not isinstance(watched, QWidget) or not any(
                watched is waveform or waveform.isAncestorOf(watched)
                for waveform in (self, self._wheel_peer)
                if waveform is not None and isValid(waveform)
            ):
                self._set_wheel_enabled(False)
        # Filtro global: nunca encaminhar objetos alheios ao filtro nativo de QWidget.
        return False

    def event(self, event) -> bool:
        event_type = event.type()
        if event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.Hide):
            self.stop_zoom_animation()
        if event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                          QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.WindowDeactivate):
            self._clear_resize_hover()
            if self._drag_mode is None and self.cursor().shape() == Qt.CursorShape.SplitHCursor:
                self.setCursor(Qt.CursorShape.OpenHandCursor)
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
                x = self._x_at(marker["time"])
                line = QRectF(x - 6, rect.top(), 12, rect.height())
                area = line if over_line else self._reference_label_rect()
                show_preview_tooltip(event.globalPos(), marker["tooltip"], self, area.toAlignedRect())
                event.accept()
                return True
        if event.type() == QEvent.Type.ToolTip and is_mpv_fullscreen_widget(self) and self.toolTip():
            show_preview_tooltip(event.globalPos(), self.toolTip(), self)
            event.accept()
            return True
        return super().event(event)

    def wheelEvent(self, event) -> None:
        if not self._wheel_enabled or not (
            self.hasFocus() or self._wheel_peer is not None and self._wheel_peer.hasFocus()
        ):
            event.ignore()
            return
        delta = event.angleDelta().y() or event.angleDelta().x()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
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
                self._pan_with_wheel(offset)
        else:
            zoom_delta = event.angleDelta().y() or event.pixelDelta().y()
            if zoom_delta:
                self.navigationStarted.emit()
                self.zoom(1.25 ** (max(-1200, min(1200, zoom_delta)) / 120.0),
                          self._time_at(event.position().x()), smooth=True)
        event.accept()

    def resizeEvent(self, event) -> None:
        self._envelope_key = None
        super().resizeEvent(event)
        self.resolutionChanged.emit()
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

    def _display_chunks(self, chunks):
        if not self._overview_chunks:
            return chunks
        # A visão geral serve apenas para pintura, não para has_range, PCM,
        # validação de emendas ou a confirmação de uma leitura de edição.
        gaps = self._missing_ranges(chunks)
        provisional = overview_gaps(self._overview_chunks.values(), gaps, self.visible_range())
        return sorted([*chunks, *provisional], key=lambda chunk: chunk["start"])

    def _visible_peak_detail(self):
        return self._peak_detail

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
        detail = self._visible_peak_detail() if seconds_per_pixel / pixel_ratio < .001 else None
        for chunk in chunks:
            start, end, step, peaks = chunk["start"], chunk["end"], chunk["step"], chunk["peaks"]
            left = max(rect.left(), self._x_at(start))
            right = min(rect.right(), self._x_at(end))
            if right <= left or len(peaks) == 0:
                continue
            pixels = np.arange(math.floor(left * pixel_ratio), math.ceil(right * pixel_ratio))
            pixel_left = np.maximum(left, pixels / pixel_ratio)
            pixel_right = np.minimum(right, (pixels + 1) / pixel_ratio)
            valid = pixel_right > pixel_left
            pixel_left, pixel_right = pixel_left[valid], pixel_right[valid]
            time_left = self._view_start + (pixel_left - rect.left()) * seconds_per_pixel
            time_right = self._view_start + (pixel_right - rect.left()) * seconds_per_pixel
            minimum, maximum = self._pixel_extrema(time_left, time_right, start, step, peaks)
            if detail is not None:
                fine = (detail["start"] <= time_left) & (time_right <= detail["end"])
                minimum[fine], maximum[fine] = self._pixel_extrema(
                    time_left[fine], time_right[fine], detail["start"], detail["step"], detail["peaks"])
            low = center - np.clip(minimum.astype(float) * self._gain, -1., 1.) * half_height
            high = center - np.clip(maximum.astype(float) * self._gain, -1., 1.) * half_height
            columns, tips = [], []
            for x, y_top, y_bottom in zip((pixel_left + pixel_right) / 2, high, low):
                upper = QPointF(x, y_top)
                lower = QPointF(x, y_bottom)
                columns.append(QLineF(upper, lower))
                tips.extend((upper, lower))
            if columns:
                envelopes.append((columns, QPolygonF(tips)))
        self._envelope_key, self._envelopes = key, envelopes
        return envelopes

    @staticmethod
    def _pixel_extrema(left, right, start, step, peaks):
        if not len(left):
            return peaks[:0, 0], peaks[:0, 1]
        last_bin = len(peaks) - 1
        first = np.clip(np.floor((left - start) / step).astype(np.intp), 0, last_bin)
        last = np.maximum(first, np.clip(np.ceil((right - start) / step).astype(np.intp) - 1, 0, last_bin))
        # reduceat usa a borda direita exclusiva. Inclua o último bin à parte
        # para que todos os índices usados pela redução sejam válidos.
        indices = np.column_stack((first, last)).ravel()
        minimum = np.minimum(np.minimum.reduceat(peaks[:, 0], indices)[::2], peaks[last, 0])
        maximum = np.maximum(np.maximum.reduceat(peaks[:, 1], indices)[::2], peaks[last, 1])
        return minimum, maximum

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

    def _gap_message(self, has_gap=None):
        if self._loading_notice is None:
            return self._message or _t(self._loading_text_key)
        if has_gap is None:
            has_gap = bool(self._missing_ranges(self._display_chunks(self._visible_chunks())))
        if self._loading_suppressed:
            self._reset_loading_notice()
            return ""
        if not has_gap:
            self._loading_after_edit = False
            self._reset_loading_notice()
            return ""
        # Erros e indisponibilidade são informações, não etapas de geração.
        if self._message:
            self._reset_loading_notice()
            return self._message
        requested = ("wave_updating" if self._loading_after_edit else
                     self._loading_stage or "wave_generating")
        visible, delay = self._loading_notice.resolve(monotonic(), requested)
        if delay is None:
            self._loading_timer.stop()
        elif not self._loading_timer.isActive() or self._loading_timer.remainingTime() > delay:
            self._loading_timer.start(delay)
        return _t(visible) if visible else ""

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
        chunks = self._display_chunks(self._visible_chunks())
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
        # A linha de zero acompanha somente regiões já carregadas, sem
        # apresentar lacunas ainda não decodificadas como silêncio.
        painter.setPen(QPen(QColor(colors["wave"]), 0))
        for chunk in chunks:
            left = max(rect.left(), self._x_at(chunk["start"]))
            right = min(rect.right(), self._x_at(chunk["end"]))
            painter.drawLine(QPointF(left, rect.center().y()), QPointF(right, rect.center().y()))
        self._draw_envelopes(painter, rect, self._build_envelopes(rect, chunks), QColor(colors["wave"]))
        painter.restore()
        painter.setPen(QColor(colors["dim"]))
        gaps = self._missing_ranges(chunks)
        message = self._gap_message(bool(gaps))
        if self._loading_notice is not None and gaps:
            # Um único aviso por faixa, mesmo com várias lacunas.
            gaps = [max(gaps, key=lambda gap: gap[1] - gap[0])]
        for start, end in gaps:
            left, right = self._x_at(start), self._x_at(end)
            if message and right - left >= metrics.horizontalAdvance(message) + 24:
                painter.drawText(QRectF(left + 8, rect.top(), right - left - 16, rect.height()),
                                 Qt.AlignmentFlag.AlignCenter, message)
        painter.setPen(QPen(QColor(colors["grid"]), 1))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRect(chart)
        if self._loop_enabled and self._loop_selection is not None:
            self._draw_loop_selection(painter, rect, colors)
        self._draw_audio_watermark(painter, rect, colors)
        self._draw_initial_delay(painter, rect, colors)
        self._draw_reference_marker(painter, rect, colors)
        if self._needle_visible and self._view_start <= self._position <= self._view_end:
            self._draw_needle(painter, rect, colors)
        if self._footer_visible:
            self._draw_footer(painter, self.width(), self.height())

    def _draw_envelopes(self, painter, rect, envelopes, color):
        column_pen = QPen(color, 0)
        column_pen.setCapStyle(Qt.PenCapStyle.FlatCap)
        tip_pen = QPen(color, 0)
        tip_pen.setCapStyle(Qt.PenCapStyle.SquareCap)
        for columns, tips in envelopes:
            painter.setPen(column_pen)
            painter.drawLines(columns)
            painter.setPen(tip_pen)
            painter.drawPoints(tips)

    def _draw_needle(self, painter: QPainter, rect: QRectF, colors: dict[str, str], *, dragging=None):
        x = self._x_at(self._position)
        # Caneta cosmética: um pixel físico também em telas com escala.
        painter.setPen(QPen(QColor(colors["cursor"]), 0))
        painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
        self._draw_round_handle(painter, self._needle_head_rect().center())
        is_dragging = self._drag_mode == "seek" if dragging is None else dragging
        if is_dragging:
            self._draw_needle_time(painter, rect, x, colors)

    def _draw_round_handle(self, painter, center):
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor("#ff6666" if self.is_dark else "#a71e2b"))
        painter.drawEllipse(center, self.HANDLE_RADIUS, self.HANDLE_RADIUS)
        painter.restore()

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


    def _audio_watermark_appearance(self, colors):
        """Compartilha a cor e a opacidade da identificação visual da faixa."""
        if self._preview_highlight:
            return QColor(colors["wave"]), 0.30
        use_wave_color = self._original_watermark and (not self.is_dark or tema_cobalto_ativo())
        return QColor(colors["wave"] if use_wave_color else colors["text"]), 0.30

    def _draw_audio_watermark(self, painter: QPainter, rect: QRectF,
                              colors: dict[str, str]) -> None:
        if not self._audio_watermark:
            return
        painter.save()
        painter.setClipRect(rect)
        font = self.font()
        font.setBold(True)
        color, opacity = self._audio_watermark_appearance(colors)
        painter.setOpacity(opacity)
        painter.setPen(color)
        if self._preview_highlight:
            font = self._preview_watermark_font()
        else:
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

    def _draw_initial_delay(self, painter: QPainter, rect: QRectF, colors: dict[str, str]) -> None:
        if not self._initial_delay_text:
            return
        painter.save()
        try:
            painter.setClipRect(rect, Qt.ClipOperation.IntersectClip)
            painter.setOpacity(1.0)
            painter.setPen(QColor(colors["wave"] if self._preview_highlight else colors["text"]))
            font = self.font()
            font.setBold(False)
            font.setPointSize(8)
            painter.setFont(font)
            target = self._initial_delay_rect(painter, rect)
            painter.drawText(target, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                             self._initial_delay_text)
        finally:
            painter.restore()

    def _initial_delay_rect(self, painter, rect):
        metrics = painter.fontMetrics()
        width = min(metrics.horizontalAdvance(self._initial_delay_text), max(0., rect.width() - 12))
        return QRectF(rect.left() + 6, max(rect.top(), rect.bottom() - metrics.height() - 4),
                      width, metrics.height())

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
        detail = _t("wave_scale", seconds=f"{self._span():.3f}".rstrip("0").rstrip("."))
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
        try:
            painter.fillRect(self.rect(), QColor(self._waveform._palette()["background"]))
            self._waveform._draw_footer(painter, self.width(), self.height())
        finally:
            painter.end()
