"""Medidor do áudio do player, com escala fixa em dB."""

from __future__ import annotations

import math
from time import monotonic

import numpy as np
from PySide6.QtCore import QRectF, QSize, Qt, QTimer, Slot
from PySide6.QtGui import QColor, QFont, QPainter, QPen
from PySide6.QtMultimedia import QAudioBuffer, QAudioBufferOutput, QAudioFormat, QMediaPlayer
from PySide6.QtWidgets import QLabel, QSizePolicy, QVBoxLayout, QWidget

from utils.media_preview_texts import preview_text as _t


def stereo_peak_db(buffer: QAudioBuffer) -> tuple[float, float] | None:
    """Picos das amostras originais; zero digital é −inf, ausência de dados é None."""
    if not buffer.isValid() or buffer.frameCount() <= 0:
        return None
    audio_format = buffer.format()
    channels = audio_format.channelCount()
    if channels not in (1, 2):
        return None
    sample_format = audio_format.sampleFormat()
    formats = {
        QAudioFormat.SampleFormat.UInt8: (np.uint8, 128.0),
        QAudioFormat.SampleFormat.Int16: (np.int16, 32768.0),
        QAudioFormat.SampleFormat.Int32: (np.int32, 2147483648.0),
        QAudioFormat.SampleFormat.Float: (np.float32, 1.0),
    }
    if sample_format not in formats:
        return None
    dtype, divisor = formats[sample_format]
    samples = np.frombuffer(buffer.constData(), dtype=dtype,
                            count=buffer.frameCount() * channels).reshape(-1, channels)
    samples = samples.astype(np.float64)
    if sample_format == QAudioFormat.SampleFormat.UInt8:
        samples -= 128.0
    samples /= divisor
    if not np.isfinite(samples).all():
        return None
    peaks = np.max(np.abs(samples), axis=0)
    levels = np.full(channels, -np.inf)
    nonzero = peaks > 0.0
    levels[nonzero] = 20.0 * np.log10(peaks[nonzero])
    left = float(levels[0])
    return left, float(levels[1]) if channels == 2 else left


class _MeterBars(QWidget):
    TOP_DB = 0
    FLOOR_DB = -90

    def __init__(self, parent):
        super().__init__(parent)
        self.levels = [None, None]
        self.peaks = [None, None]
        self.readings = [None, None]
        self.fg = QColor("#e7d9b8")
        self.field = QColor("#1e1e1e")
        self.setMinimumHeight(100)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def sizeHint(self):
        return QSize(140, 210)

    def fraction(self, level):
        if level is None or level == -math.inf:
            return 0.0
        return max(0.0, min(1.0, (level - self.FLOOR_DB) / (self.TOP_DB - self.FLOOR_DB)))

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        font = QFont(self.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1.0))
        painter.setFont(font)
        metrics = painter.fontMetrics()
        line = metrics.height()
        # Reserva somente a identificação L/R abaixo das duas colunas.
        bottom = self.height() - line - 6
        top = line / 2 + 2
        height = max(24.0, bottom - top)
        # As colunas permanecem próximas e centralizadas, sem régua lateral.
        bar_width = 17.0
        spacing = bar_width + 10
        group_left = max(0, (self.width() - spacing * 2) / 2)
        centers = [group_left + spacing / 2, group_left + spacing * 1.5]
        segments = max(8, int(height / 6))
        segment_height = height / segments
        for channel, center in enumerate(centers):
            x = center - bar_width / 2
            painter.fillRect(QRectF(x - 1, top - 1, bar_width + 2, height + 2), self.field)
            fraction = self.fraction(self.levels[channel])
            for index in range(segments):
                value = self.FLOOR_DB + (index + 0.5) / segments * (self.TOP_DB - self.FLOOR_DB)
                color = QColor("#e34b50" if value >= -6 else "#e4bd41" if value >= -18 else "#32cc49")
                if (index + 0.5) / segments > fraction:
                    color = color.darker(450)
                y = bottom - (index + 1) * segment_height
                painter.fillRect(QRectF(x, y, bar_width, max(1.0, segment_height - 2)), color)
            peak = self.peaks[channel]
            if peak is not None and peak > self.FLOOR_DB:
                y = bottom - self.fraction(peak) * height
                painter.setPen(QPen(self.fg, 2))
                painter.drawLine(round(x), round(y), round(x + bar_width), round(y))
            painter.setPen(self.fg)
            painter.drawText(QRectF(center - spacing / 2, bottom + 2, spacing, line),
                             Qt.AlignmentFlag.AlignCenter, "L" if channel == 0 else "R")
        painter.end()


class AudioLevelMeter(QWidget):
    """Observa apenas a fonte selecionada, sem comandar a reprodução ou o volume."""

    def __init__(self, parent=None, *, bg, fg, field, border):
        super().__init__(parent)
        self.setObjectName("audioLevelMeter")
        self.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self._player = None
        self._output = None
        self._connections = []
        self._last_buffer_time = None
        self._buffer_timeout = 0.5
        self._pending = None
        self._peak_until = [0.0, 0.0]
        self._last_update = monotonic()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(8, 8, 8, 8)
        layout.setSpacing(3)
        title = QLabel(_t("meter_title"))
        font = QFont(title.font())
        font.setBold(True)
        title.setFont(font)
        title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(title)
        unit = QLabel("dB")
        unit.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(unit)
        self.bars = _MeterBars(self)
        layout.addWidget(self.bars, 1)
        self.setToolTip(_t("meter_tip"))
        label_width = max(label.fontMetrics().horizontalAdvance(label.text())
                          for label in (title, unit))
        self.setFixedWidth(max(120, label_width + 18))
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
        self._timer = QTimer(self)
        self._timer.setInterval(33)
        self._timer.timeout.connect(self._refresh)
        self.set_colors(bg=bg, fg=fg, field=field, border=border)

    def set_colors(self, *, bg, fg, field, border):
        self.setStyleSheet(
            f"QWidget#audioLevelMeter {{background:{bg}; border:1px solid {border}; "
            "border-radius:3px; margin-top:3px;}"
            f"QWidget#audioLevelMeter QLabel {{color:{fg}; border:0;}}")
        self.bars.fg = QColor(fg)
        self.bars.field = QColor(field)
        self.bars.update()

    def set_player(self, player):
        """Muda somente a saída de observação; a saída audível pertence ao diálogo."""
        if player is self._player:
            self.reset()
            return
        self.shutdown()
        self._player = player
        if player is None:
            return
        # O Qt faz o downmix de faixas mono/multicanal para o par L/R observado.
        # Esta saída de buffers não substitui o QAudioOutput usado para ouvir.
        audio_format = QAudioFormat()
        audio_format.setSampleRate(48000)
        audio_format.setChannelCount(2)
        audio_format.setSampleFormat(QAudioFormat.SampleFormat.Float)
        self._output = QAudioBufferOutput(audio_format, self)
        self._connections = [
            (self._output.audioBufferReceived, self._on_audio_buffer),
            (player.playbackStateChanged, self._on_player_state),
            (player.mediaStatusChanged, self._on_media_status),
            (player.activeTracksChanged, self.reset),
            (player.errorOccurred, self._on_error),
        ]
        for signal, slot in self._connections:
            signal.connect(slot)
        player.setAudioBufferOutput(self._output)
        self._on_player_state(player.playbackState())

    @Slot(QAudioBuffer)
    def _on_audio_buffer(self, buffer):
        if (self._player is None or self.sender() is not self._output
                or self._player.playbackState() != QMediaPlayer.PlaybackState.PlayingState):
            return
        try:
            levels = stereo_peak_db(buffer)
        except (ValueError, TypeError, BufferError):
            levels = None
        if levels is None:
            self.reset()
            return
        self.bars.readings = list(levels)
        self._pending = (levels if self._pending is None else
                         tuple(max(old, new) for old, new in zip(self._pending, levels)))
        self._last_buffer_time = monotonic()
        self._buffer_timeout = max(0.5, buffer.duration() / 1000000.0 * 2 + 0.1)

    @Slot(QMediaPlayer.PlaybackState)
    def _on_player_state(self, state):
        self.reset()
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._last_update = monotonic()
            self._timer.start()
        else:
            self._timer.stop()

    @Slot(QMediaPlayer.MediaStatus)
    def _on_media_status(self, status):
        if status in (QMediaPlayer.MediaStatus.NoMedia, QMediaPlayer.MediaStatus.LoadingMedia,
                      QMediaPlayer.MediaStatus.EndOfMedia, QMediaPlayer.MediaStatus.InvalidMedia):
            self.reset()

    @Slot(QMediaPlayer.Error, str)
    def _on_error(self, error, message):
        self.reset()

    @Slot()
    def reset(self):
        self._last_buffer_time = None
        self._pending = None
        self._peak_until = [0.0, 0.0]
        self.bars.levels = [None, None]
        self.bars.peaks = [None, None]
        self.bars.readings = [None, None]
        self.bars.update()

    @Slot()
    def _refresh(self):
        now = monotonic()
        elapsed = min(0.1, max(0.0, now - self._last_update))
        self._last_update = now
        if self._last_buffer_time is None:
            return
        if now - self._last_buffer_time > self._buffer_timeout:
            # Falta de buffers não deve ser apresentada como silêncio medido.
            self.reset()
            return
        if self._pending is not None:
            for channel, level in enumerate(self._pending):
                previous = self.bars.levels[channel]
                self.bars.levels[channel] = (level if previous is None or level == -math.inf
                                             else max(level, previous - elapsed * 48.0))
                peak = self.bars.peaks[channel]
                if peak is None or level >= peak or now >= self._peak_until[channel]:
                    self.bars.peaks[channel] = level
                    self._peak_until[channel] = now + 0.8
            self._pending = None
        for channel in range(2):
            if now >= self._peak_until[channel]:
                self.bars.peaks[channel] = self.bars.levels[channel]
        self.bars.update()

    def shutdown(self):
        self._timer.stop()
        for signal, slot in self._connections:
            signal.disconnect(slot)
        self._connections.clear()
        if self._player is not None:
            self._player.setAudioBufferOutput(None)
        if self._output is not None:
            self._output.deleteLater()
        self._player = None
        self._output = None
        self.reset()

    def release_player(self, player):
        """Desconecta somente o player que está sendo encerrado."""
        if self._player is player:
            self.shutdown()
