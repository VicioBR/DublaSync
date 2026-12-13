"""Player Qt e seleção precisa para os checkpoints temporais.

O player lê a mídia original. Os workers só decodificam a imagem selecionada
e pequenos trechos do áudio de referência; nenhum vídeo é recodificado.
"""

from __future__ import annotations

import math
import os
import sys
import weakref

from collections import OrderedDict
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRect, QSettings, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QColor, QImage, QKeySequence, QPainter, QPalette, QPixmap, QValidator, QWindow
from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaMetaData, QMediaPlayer, QVideoFrame
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QAbstractScrollArea, QApplication, QCheckBox, QComboBox, QDialog, QFrame, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QPushButton, QSizePolicy, QSlider, QSplitter, QStackedWidget, QStyle, QStyleOptionSlider,
    QVBoxLayout, QWidget,
)

from ui.dialogs.temporal_analysis_dialogs import TemporalPointSelectionDialog, _parse_time_text
from ui.styles import (
    configurar_cor_slider_preview, obter_estilo_botoes_global,
    obter_estilo_pressao_botao, obter_estilo_sliders_preview, tema_cobalto_ativo,
)
from ui.widgets.audio_level_meter import AudioLevelMeter
from ui.widgets.alignment_waveform import AlignmentWaveformWidget
from ui.widgets.dual_waveform import DualWaveformController
from ui.widgets.compact_preview import CompactPreviewLayout
from ui.widgets.growing_splitter import GrowingSplitter
from ui.widgets.preview_controls import (
    PREVIEW_BUTTON_HEIGHT, PreviewComboBox, PreviewControlButton, PreviewControlIcon,
)
from ui.widgets.video_time_edit import VideoTimeEdit
from ui.widgets.tooltips import set_mpv_tooltip_window, show_preview_tooltip
from ui.widgets.waveform import WaveformFooterWidget, WaveformWidget
from utils.translations import tr
from utils.frame_timecode import (
    format_frame_input, format_frame_time, frame_digits, nominal_frame_rate,
    parse_frame_rate, parse_frame_time,
)
from utils.media_preview_texts import preview_text as _t
from utils.mpv_settings import (
    configured_backend, configured_library_path, restore_default_if_mpv_missing,
)
from utils.mpv_texts import mpv_text
from utils.mpv_navigation import frame_confirmation_tolerance
from utils.mpv_decoding import normalize_decoder, player_label
from utils.qt_media_logging import configure_qt_media_logging
from utils.playback_audio_sync import PlaybackAudioSync
from utils.windows_audio_session import restore_windows_audio_session
from utils.temporal_diagnostics import report_temporal_failure, report_player_decoding
from utils.crash_journal import record_event
from workers.media_preview_worker import (
    AlignedWaveformPreviewWorker, AudioPreviewInfoWorker, ChapterPreviewInfoWorker,
    FramePreviewWorker, FramePrefetchWorker, ThumbnailPreviewWorker, WaveformPreviewWorker,
)
from workers.timeline_thumbnail_reader import TimelineThumbnailReader
from workers.mpv_frame_worker import MpvFrameInfoWorker


# Threads não pertencem ao diálogo: ao fechar, são canceladas e continuam
# vivas até terminar, sem bloquear a interface nem destruir QThreads ativos.
_LIVE_WORKERS = set()


def _retain_worker(worker):
    _LIVE_WORKERS.add(worker)

    def finished():
        _LIVE_WORKERS.discard(worker)
        worker.deleteLater()

    worker.finished.connect(finished)


def display_time(seconds: float) -> str:
    return WaveformWidget.format_time(float(seconds))


def display_timeline_time(seconds: float, duration: float) -> str:
    """Horário compacto da barra; a duração define se as horas aparecem."""
    total_seconds = max(0, int(float(seconds)))
    minutes, secs = divmod(total_seconds, 60)
    if duration > 3600.0:
        hours, minutes = divmod(minutes, 60)
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


class _PreviewStatusLabel(QLabel):
    """Reserva somente a altura do texto na largura disponível do player."""

    def setText(self, text):
        super().setText(text)
        self._fit_height()

    def _fit_height(self):
        # Retira o mínimo anterior para permitir encolher após textos longos.
        self.setMinimumHeight(0)
        self.setFixedHeight(max(0, self.heightForWidth(self.width())) if self.text() else 0)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if event.size().width() != event.oldSize().width():
            self._fit_height()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._fit_height()


class _VideoTimeValidator(QValidator):
    """Aplica o formato do player e aceita tempos anteriores ao trocar de modo."""

    def __init__(self, preview, parent=None):
        super().__init__(parent)
        self._preview = weakref.ref(preview)

    def validate(self, text, position):
        preview = self._preview()
        if preview is None:
            return QValidator.State.Intermediate, text, position
        frames = preview._frame_timecode_enabled() or text.count(":") == 3
        if frames and preview._frame_rate is not None and not any(char in text for char in ".,"):
            formatted = format_frame_input(text, preview._frame_rate)
        else:
            formatted = TemporalPointSelectionDialog._auto_format_time(text)
        if formatted != text:
            digits_before_cursor = sum(char.isdigit() for char in text[:position])
            position = 0
            remaining = digits_before_cursor
            for index, char in enumerate(formatted):
                if char.isdigit():
                    remaining -= 1
                if remaining <= 0:
                    position = index + 1 if digits_before_cursor else 0
                    break
            else:
                position = len(formatted)
        state = QValidator.State.Acceptable if formatted else QValidator.State.Intermediate
        return state, formatted, position


class _FrameView(QVideoWidget):
    """Uma única superfície Qt para reprodução e quadros precisos pausados."""

    playbackFramePresented = Signal(float)
    playbackFrameReceived = Signal(QVideoFrame)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._image = QImage()
        self._display_frame = QVideoFrame()
        self._setting_frame = False
        self._showing_image = False
        self.accept_playback_frames = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(320, 180)
        self.videoSink().videoFrameChanged.connect(self._on_video_frame)

    def set_image(self, image):
        if self._showing_image and self._image.cacheKey() == image.cacheKey():
            return
        self._image = image
        self._showing_image = True
        self._display_frame = QVideoFrame(image)
        self._publish_frame(self._display_frame)

    def _publish_frame(self, frame):
        self._setting_frame = True
        try:
            self.videoSink().setVideoFrame(frame)
        finally:
            self._setting_frame = False

    @Slot(QVideoFrame)
    def _on_video_frame(self, frame):
        if self._setting_frame:
            return
        if frame.isValid():
            self.playbackFrameReceived.emit(frame)
        if self.accept_playback_frames and frame.isValid():
            self._showing_image = False
            self._display_frame = QVideoFrame(frame)
            if frame.startTime() >= 0:
                self.playbackFramePresented.emit(frame.startTime() / 1000000.0)
        elif self._display_frame.isValid():
            # Um seek pode limpar a saída ou entregar um quadro atrasado.
            # Mantém a última imagem até o novo quadro válido ficar pronto.
            self._publish_frame(self._display_frame)

    def release_frame(self):
        self._image = QImage()
        self._showing_image = False
        self._display_frame = QVideoFrame()


class _SeekSlider(QSlider):
    """Clique vai diretamente ao tempo; arrastar acompanha o cursor."""

    hovered = Signal(int, int)
    hoverLeft = Signal()

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.setMouseTracking(True)
        self._chapters = []
        self._chapter_color = QColor(self.palette().text().color())

    def set_chapters(self, chapters):
        self._chapters = list(chapters)
        self.update()

    def set_chapter_color(self, color):
        self._chapter_color = QColor(color)
        self.update()

    def _chapter_x(self, chapter):
        # Usa a mesma régua do clique e do arraste já existentes.
        value = chapter["time"] * 1000
        fraction = (value - self.minimum()) / max(1, self.maximum() - self.minimum())
        return round(fraction * max(1, self.width() - 1))

    def chapter_at(self, x):
        visible = [chapter for chapter in self._chapters
                   if self.minimum() <= chapter["time"] * 1000 <= self.maximum()]
        if not visible:
            return None
        chapter = min(visible, key=lambda item: abs(self._chapter_x(item) - x))
        return chapter if abs(self._chapter_x(chapter) - x) <= 6 else None

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.maximum() <= self.minimum():
            return
        painter = QPainter(self)
        painter.setPen(self._chapter_color)
        for chapter in self._chapters:
            if self.minimum() <= chapter["time"] * 1000 <= self.maximum():
                x = max(1, min(self.width() - 2, self._chapter_x(chapter)))
                painter.fillRect(x - 1, self.height() // 2 - 5, 2, 11, self._chapter_color)
        painter.end()

    def _value_at(self, event):
        fraction = event.position().x() / max(1, self.width() - 1)
        return round(self.minimum() + min(1.0, max(0.0, fraction)) * (self.maximum() - self.minimum()))

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.setSliderDown(True)
            self.hovered.emit(self._value_at(event), round(event.position().x()))
            value = self._value_at(event)
            self.setValue(value)
            self.sliderMoved.emit(value)
            event.accept()
        else:
            super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        self.hovered.emit(self._value_at(event), round(event.position().x()))
        if self.isSliderDown():
            value = self._value_at(event)
            self.setValue(value)
            self.sliderMoved.emit(value)
            event.accept()
        else:
            super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.isSliderDown():
            self.setSliderDown(False)
            if not self.rect().contains(event.position().toPoint()):
                self.hoverLeft.emit()
            event.accept()
        else:
            super().mouseReleaseEvent(event)

    def leaveEvent(self, event):
        self.hoverLeft.emit()
        super().leaveEvent(event)


class _TimelinePreview(QFrame):
    """Balão de prévia sem foco e sem interceptar os controles abaixo."""

    def __init__(self, parent, *, bg, fg, field, border):
        # O QVideoWindow nativo cobre widgets comuns, mesmo após raise_().
        # Uma janela de tooltip fica acima dele sem ativar ou capturar o mouse.
        super().__init__(parent, Qt.WindowType.ToolTip | Qt.WindowType.FramelessWindowHint
                         | Qt.WindowType.WindowDoesNotAcceptFocus
                         | Qt.WindowType.WindowTransparentForInput)
        self._popup_flags = self.windowFlags()
        self.setObjectName("timelineHoverPreview")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.set_colors(bg=bg, fg=fg, field=field, border=border)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(6, 6, 6, 6)
        layout.setSpacing(4)
        self.image = QLabel()
        self.image.setObjectName("timelineThumbnail")
        self.image.setFixedSize(ThumbnailPreviewWorker.WIDTH, ThumbnailPreviewWorker.HEIGHT)
        self.image.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.image.setWordWrap(True)
        layout.addWidget(self.image)
        self.time = QLabel()
        self.time.setObjectName("timelineHoverTime")
        self.time.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.time)
        self.chapter = QLabel()
        self.chapter.setTextFormat(Qt.TextFormat.PlainText)
        self.chapter.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.chapter.setWordWrap(True)
        self.chapter.setFixedWidth(ThumbnailPreviewWorker.WIDTH)
        layout.addWidget(self.chapter)
        self.chapter.hide()
        self.setFixedSize(self.sizeHint())
        self.hide()

    def set_chapter(self, chapter, number, duration):
        if chapter is None:
            self.chapter.hide()
        else:
            title = chapter["title"] or _t("chapter_default", number=number)
            time = display_timeline_time(chapter["time"], duration)
            self.chapter.setText(f"{title}\n{_t('chapter_time', time=time)}")
            self.chapter.show()
        # O nome pode ocupar mais de uma linha; o balão cresce sem cortar texto.
        self.setFixedSize(self.sizeHint())

    def set_colors(self, *, bg, fg, field, border):
        self.setStyleSheet(
            f"QFrame#timelineHoverPreview {{background:{bg}; border:1px solid {border};"
            " border-radius:5px;}"
            f"QFrame#timelineHoverPreview QLabel {{color:{fg}; border:0;}}"
            f"QLabel#timelineThumbnail {{background:{field};}}"
        )

    def set_image(self, image):
        self.image.setPixmap(QPixmap.fromImage(image).scaled(
            self.image.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation))

    def set_pending(self):
        # Mantém a última miniatura até a nova ficar pronta, sem mensagem
        # de carregamento nem um piscar de fundo entre duas regiões.
        if self.image.pixmap().isNull():
            self.image.clear()

    def set_unavailable(self):
        if self.image.pixmap().isNull():
            self.image.setText(_t("thumbnail_unavailable"))


class _PreviewActionButton(PreviewControlButton):
    """Mantém a aparência durante uma espera curta, sem mudar os bloqueios."""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self._pending_appearance = None

    def event(self, event):
        if event.type() == QEvent.Type.ToolTip and not self.isEnabled() and self.toolTip():
            show_preview_tooltip(event.globalPos(), self.toolTip(), self)
            event.accept()
            return True
        return super().event(event)

    def set_pending_appearance(self, pending):
        if pending:
            if self._pending_appearance is None and self.isEnabled() and self.isVisible():
                self._pending_appearance = self.grab()
        elif self._pending_appearance is not None:
            self._pending_appearance = None
            self.update()

    def paintEvent(self, event):
        if self._pending_appearance is not None and not self.isEnabled():
            painter = QPainter(self)
            try:
                painter.drawPixmap(self.rect(), self._pending_appearance)
            finally:
                painter.end()
        else:
            super().paintEvent(event)


class VideoRefinementDialog(QDialog):
    CENTER_EMBEDDED_TRANSPORT = False
    pointSelected = Signal(float, float)
    selectionEdited = Signal()
    WAVE_CHUNK_SECONDS = 30.0
    WAVE_DEBOUNCE_MS = 160
    WAVEFORM_SETTING = "segmented_preview/waveform_visible"
    PAUSE_MAGNET_SETTING = "segmented_preview/pause_magnet"
    SELECTION_MODE_SETTING = "segmented_preview/selection_mode"
    MAX_CACHED_FRAMES = 48
    MAX_FRAME_CACHE_BYTES = 64 * 1024 * 1024
    MAX_CACHED_THUMBNAILS = 96
    # Mesmo recuo horizontal usado pelo desenho da waveform e de seu rodapé.
    CONTENT_MARGIN = 10

    def __init__(self, file_path: str, initial_time: float, duration: float,
                 audio_index: int, to_audio_cut, validate_cut, parent=None,
                 is_dark: bool = True, checkpoint_number: int = 1,
                 dubbed_path: str | None = None, dubbed_audio_index: int = 0,
                 dubbed_duration: float = 0.0, embedded: bool = False, reference_has_video: bool = True):
        super().__init__(parent)
        self._embedded = bool(embedded)
        self._reference_has_video = reference_has_video
        self.setWindowTitle(f"{_t('title')} - {_t('point', number=checkpoint_number)}")
        flags = (self.windowFlags() | Qt.WindowType.WindowMaximizeButtonHint
                 | Qt.WindowType.WindowMinimizeButtonHint | Qt.WindowType.WindowCloseButtonHint
                 | Qt.WindowType.WindowSystemMenuHint)
        # Inverta o valor inteiro: a inversão do enum PySide pode limitar
        # a máscara e apagar também WindowCloseButtonHint (um bit mais alto).
        self.setWindowFlags(Qt.WindowType(flags.value & ~Qt.WindowType.WindowContextHelpButtonHint.value))
        self.setWindowModality(Qt.WindowModality.WindowModal)
        if self._embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
            self.setWindowModality(Qt.WindowModality.NonModal)
        self._fullscreen_was_maximized = False
        self._fullscreen_transition_pending = False
        self._fullscreen_target = None
        self.setMinimumSize(720, 540)
        self.resize(980, 740)
        screen = self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            self.resize(min(self.width(), available.width() - 40),
                        min(self.height(), available.height() - 60))
        self.file_path = file_path
        self.audio_index = int(audio_index)
        self._duration = max(0.0, float(duration))
        self._to_audio_cut = to_audio_cut
        self._validate_cut = validate_cut
        self._cut_error_handler = None
        self.dubbed_path = dubbed_path
        self.dubbed_audio_index = int(dubbed_audio_index)
        self._dubbed_duration = max(0.0, float(dubbed_duration))
        self._dubbed_offset = -float(to_audio_cut(0.0)) if dubbed_path else 0.0
        self._preview_audio_offset = None
        self._dubbed_player = None
        self._dubbed_seek_target = None
        self._reference_audio_sync = PlaybackAudioSync()
        self._dubbed_audio_sync = PlaybackAudioSync()
        self._dubbed_ready = False
        self._dubbed_info_worker = None
        self._chapter_worker = None
        self._chapters = []
        self._dubbed_bounds_ready = False
        self._selected_time = min(self._duration, max(0.0, float(initial_time)))
        self._checkpoint_zoom_target = None
        self.selectionEdited.connect(self._clear_checkpoint_zoom)
        self._pending_seek_time = None
        self._timeline_active = False
        self._timeline_target = None
        self._timeline_last_sent = None
        self._timeline_wait_frame = False
        self._timeline_dispatch_target = None
        self._wave_seek_target = None
        self._mpv_scrubbing = False
        self._last_scrub_target = None
        self._preview_frame_time = None
        self.audio_cut = None
        self._selection_ready = False
        self._use_button_allowed = True
        self._closed = False
        self._playing = False
        self._pause_requests = set()
        self._loop_restarting = False
        self._loop_seek_bounds = None
        self._loop_seek_confirmed = False
        self._frame_worker = None
        self._frame_reader_workers = set()
        self._pending_frame_request = None
        self._frame_generation = 0
        self._frame_direction = 0
        self._frame_cache = OrderedDict()
        self._thumbnail_cache = OrderedDict()
        self._thumbnail_worker = None
        self._thumbnail_requested_ms = None
        self._thumbnail_queue = []
        self._thumbnail_direction = 1
        self._thumbnail_failed_at = None
        self._timeline_hover_ms = None
        self._timeline_hover_x = 0
        self._prefetch_worker = None
        self._prefetch_failed_at = None
        self._pending_cache_step = None
        self._video_click_targets = set()
        self._video_press_position = None
        self._pending_frame_step = 0
        self._wave_worker = None
        self._wave_reader_worker = None
        self._wave_start = None
        self._wave_failed_starts = set()
        self._wave_errors = {}
        self._accept_after_seek = False
        self._pause_selection_pending = False
        self._qt_ready = False
        self._qt_error = False
        self._time_edit_dirty = False
        self._wave_auto_follow = True
        self._video_index = None
        self._frame_rate = None
        self._frame_rate_from_probe = False
        self._settings = QSettings("Vicio", "DublaSync")
        self._mpv_video = None
        self._mpv_cpu_retry = False
        self._mpv_decoder = ""
        self._player_fallback_error = ""
        self._mpv_pending_frame = None
        self._mpv_notice = ""
        self._mpv_clock_target = self._selected_time
        self._mpv_audio_suspended = False
        self._mpv_suspended_players = []

        self.set_theme(is_dark)
        layout = QVBoxLayout(self)
        hint = QLabel(_t("hint"))
        self._preview_hint = hint
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.preview_splitter = (GrowingSplitter() if self._embedded
                                 else QSplitter(Qt.Orientation.Vertical))
        if self._embedded:
            # A waveform cresce para baixo. Preserva a região do vídeo
            # tanto no splitter quanto no widget que o contém.
            self.setAttribute(Qt.WidgetAttribute.WA_StaticContents)
            self.preview_splitter.setAttribute(Qt.WidgetAttribute.WA_StaticContents)
        self.preview_splitter.setObjectName("videoWaveformSplitter")
        self.preview_splitter.setChildrenCollapsible(False)
        self.preview_splitter.setHandleWidth(8)
        self.preview_splitter.setOpaqueResize(True)
        layout.addWidget(self.preview_splitter, 1)
        configure_qt_media_logging()
        self.video_stack = QStackedWidget()
        # Cobre a transição entre a criação da superfície e sua primeira imagem.
        video_palette = self.video_stack.palette()
        video_palette.setColor(QPalette.ColorRole.Window, Qt.GlobalColor.black)
        self.video_stack.setPalette(video_palette)
        self.video_stack.setAutoFillBackground(True)
        self.frame_view = _FrameView()
        self.video = self.frame_view
        self.video_stack.addWidget(self.video)
        self._install_video_click_filters()
        self.video_panel = QWidget()
        video_layout = QHBoxLayout(self.video_panel)
        video_layout.setContentsMargins(0, 0, 0, 0)
        video_layout.setSpacing(6)
        video_layout.addWidget(self.video_stack, 1)
        self.audio_meter = AudioLevelMeter(self.video_panel, **self._theme_colors)
        video_layout.addWidget(self.audio_meter)
        self.preview_splitter.addWidget(self.video_panel)
        self.wave_region = QWidget()
        preview_layout = QVBoxLayout(self.wave_region)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_splitter.addWidget(self.wave_region)
        self.control_panel = QWidget()
        self.control_panel.setObjectName("previewControlPanel")
        self.control_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        controls_layout = QVBoxLayout(self.control_panel)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_splitter.addWidget(self.control_panel)
        self.preview_splitter.setStretchFactor(0, 3)
        self.preview_splitter.setStretchFactor(1, 2)
        self.preview_splitter.setStretchFactor(2, 0)
        self._waveform_split_sizes = None
        self._wave_region_max_height = self.wave_region.maximumHeight()
        for index in (1, 2):
            self.preview_splitter.handle(index).setCursor(Qt.CursorShape.SplitVCursor)
        self.preview_splitter.handle(1).setToolTip(
            _t("resize_video_collapse" if self._embedded else "resize_video"))
        self.preview_splitter.handle(2).setToolTip(_t("resize_waveform"))
        if self._embedded:
            self.preview_splitter.handle(1).widen_mouse_area()
            self.preview_splitter.setCollapsible(0, True)
            self.preview_splitter.set_theme(is_dark)

        self.timeline = _SeekSlider(Qt.Orientation.Horizontal)
        self.timeline.setObjectName("videoTimeline")
        self.timeline.setRange(0, max(1, round(self._duration * 1000)))
        self.timeline.sliderMoved.connect(self._on_timeline_moved)
        self.timeline.sliderReleased.connect(self._on_timeline_released)
        self.timeline_time = QLabel()
        self.timeline_time.setObjectName("videoTimelineTime")
        self.timeline_time.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.active_player_label = QLabel(_t("player_ffmpeg"))
        self.active_player_label.setObjectName("videoPlayerBackend")
        timeline_row = QHBoxLayout()
        timeline_row.addWidget(self.timeline, 1)
        timeline_row.addWidget(self.active_player_label)
        timeline_row.addSpacing(6)
        timeline_row.addWidget(self.timeline_time)
        preview_layout.addLayout(timeline_row)
        self.timeline_preview = _TimelinePreview(self, **self._theme_colors)
        self.destroyed.connect(self.timeline_preview.deleteLater)
        self.timeline.set_chapter_color(self._theme_colors["fg"])
        self._thumbnail_timer = QTimer(self)
        self._thumbnail_timer.setSingleShot(True)
        self._thumbnail_timer.setInterval(0)
        self._thumbnail_timer.timeout.connect(self._load_timeline_thumbnail)
        self.timeline.hovered.connect(self._show_timeline_preview)
        self.timeline.hoverLeft.connect(self._hide_timeline_preview)

        center_transport = self._embedded and self.CENTER_EMBEDDED_TRANSPORT
        transport = QHBoxLayout()
        self._transport_layout = transport
        transport.setSpacing(4)
        if not center_transport:
            transport.addStretch()
        self.btn_play = _PreviewActionButton(_t("play"))
        self.btn_play.configure_icons(*self._control_icon_colors)
        self.btn_play.set_control_action("play", _t("play"))
        self.btn_play.setEnabled(False)
        self.btn_play.clicked.connect(self._toggle_play)
        transport.addWidget(self.btn_play)
        self.btn_loop = PreviewControlButton()
        self.btn_loop.setObjectName("previewLoop")
        self.btn_loop.configure_icons(*self._control_icon_colors)
        self.btn_loop.set_control_action("loop", _t("loop"), _t("loop_tip"))
        self.btn_loop.setCheckable(True)
        self.btn_loop.toggled.connect(self._on_loop_toggled)
        # Mantém os controles ativos; step_frame preserva os limites do vídeo
        # e impede solicitações concorrentes durante a preparação de quadros.
        self.btn_previous = PreviewControlButton()
        self.btn_next = PreviewControlButton()
        for button in (self.btn_previous, self.btn_next):
            button.configure_icons(*self._control_icon_colors)
        self.btn_previous.clicked.connect(lambda: self.step_selection(-1))
        self.btn_next.clicked.connect(lambda: self.step_selection(1))
        transport.addWidget(self.btn_previous)
        transport.addWidget(self.btn_next)
        transport.addWidget(self.btn_loop)
        self.btn_zoom_out = PreviewControlButton()
        self.btn_zoom_in = PreviewControlButton()
        self.btn_zoom_out.clicked.connect(lambda: self._zoom_at_selection(.5))
        self.btn_zoom_in.clicked.connect(lambda: self._zoom_at_selection(2.))
        for button, action in ((self.btn_zoom_out, "zoom_out"), (self.btn_zoom_in, "zoom_in")):
            button.configure_icons(*self._control_icon_colors)
            button.set_control_action(action, _t(action))
        transport.addWidget(self.btn_zoom_in)
        transport.addWidget(self.btn_zoom_out)
        self.jump_buttons = {}
        for amount in (-1, 1):
            button = PreviewControlButton()
            button.configure_icons(*self._control_icon_colors)
            button.set_control_action(f"jump_{amount}",
                                      _t("jump_backward_tip" if amount < 0 else "jump_forward_tip",
                                         seconds=abs(amount)))
            button.setObjectName(f"jumpSeconds{amount:+d}")
            button.clicked.connect(lambda checked=False, delta=amount: self.jump_seconds(delta))
            self.jump_buttons[amount] = button
            transport.addWidget(button)
        if center_transport:
            transport_row = QGridLayout()
            transport_row.setSpacing(0)
            # As colunas laterais dividem o espaço, respeitando o mínimo da esquerda.
            transport_row.setColumnStretch(0, 1)
            transport_row.setColumnStretch(2, 1)
            transport_row.addLayout(transport, 0, 1)
        else:
            transport.addStretch()
            transport_row = transport
        preview_layout.addLayout(transport_row)

        self.show_waveform = QCheckBox(_t("waveform"))
        self.show_waveform.setObjectName("showWaveform")
        self.volume = QSlider(Qt.Orientation.Horizontal)
        self.volume.setObjectName("previewVolume")
        self.volume.installEventFilter(self)
        self.volume.setRange(0, 100)
        self.volume.setValue(80)
        configurar_cor_slider_preview(self.volume)
        self.volume.setMaximumWidth(90)
        self._volume_tip_timer = QTimer(self)
        self._volume_tip_timer.setSingleShot(True)
        self._volume_tip_timer.setInterval(0)
        self._volume_tip_timer.timeout.connect(
            lambda: self._display_volume_value(self.volume.sliderPosition()))
        self.volume.sliderMoved.connect(self._show_volume_value)
        self.volume.actionTriggered.connect(self._show_volume_value)
        self.btn_fullscreen = PreviewControlButton()
        self.btn_fullscreen.configure_icons(*self._control_icon_colors)
        self.btn_fullscreen.setObjectName("togglePreviewFullscreen")
        self._update_fullscreen_button(False)
        self.btn_fullscreen.clicked.connect(self._toggle_fullscreen)
        self.btn_pause_magnet = None
        if self._embedded:
            self.btn_pause_magnet = PreviewControlButton()
            self.btn_pause_magnet.setObjectName("previewPauseMagnet")
            self.btn_pause_magnet.configure_icons(*self._control_icon_colors)
            self.btn_pause_magnet.setCheckable(True)
            self.btn_pause_magnet.setChecked(self._settings.value(self.PAUSE_MAGNET_SETTING, False, type=bool))
            self._update_pause_magnet_button(self.btn_pause_magnet.isChecked())
        self.wave_panel = QWidget()
        wave_layout = QVBoxLayout(self.wave_panel)
        wave_layout.setContentsMargins(0, 0, 0, 0)
        self.waveform = AlignmentWaveformWidget(is_dark=is_dark)
        # Permite trocar altura com o vídeo pela alça superior, preservando
        # a régua e uma área legível para o gráfico mesmo no limite menor.
        self.waveform.setMinimumHeight(96)
        self.waveform.setObjectName("referenceWaveform")
        # O gráfico termina na alça; a linha de tempos fica no painel abaixo.
        self.waveform.set_footer_visible(False)
        self.waveform.set_duration(self._duration)
        self.waveform.set_position(self._selected_time)
        self.waveform.seekRequested.connect(self._on_wave_seek_requested)
        self.waveform.seekFinished.connect(self._on_wave_seek_finished)
        self.waveform.loopSelectionStarted.connect(self._on_loop_selection_started)
        self.waveform.loopSelectionChanged.connect(self._update_loop_ui)
        self.waveform.navigationStarted.connect(self._on_wave_navigation)
        self.waveform.viewChanged.connect(self._queue_waveform)
        wave_layout.addWidget(self.waveform, 1)
        preview_layout.addWidget(self.wave_panel, 1)
        self.wave_footer = WaveformFooterWidget(self.waveform)
        controls_layout.addWidget(self.wave_footer)
        wave_controls = QHBoxLayout()
        self._wave_controls_layout = wave_controls
        if not self._embedded:
            wave_controls.addWidget(self.show_waveform)
        self.audio_source = PreviewComboBox()
        self.audio_source.setObjectName("previewAudioSource")
        self.audio_source.set_popup_theme(*self._popup_theme_colors)
        self.audio_source.installEventFilter(self)
        self.audio_source.addItem(_t("audio_original"))
        self.audio_source.addItem(_t("audio_dubbed"))
        self.waveform.set_audio_watermark(_t("audio_original_short"), original=True)
        self.audio_source.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.audio_source.setToolTip(_t("audio_source_tip"))
        self.audio_source.model().item(1).setEnabled(bool(dubbed_path and Path(dubbed_path).is_file()))
        if not self._embedded:
            wave_controls.addWidget(self.audio_source)
        wave_controls.addSpacing(12)
        self._volume_label = PreviewControlIcon("volume", _t("volume"))
        self._volume_label.setBuddy(self.volume)
        self.volume.setToolTip(_t("volume"))
        wave_controls.addWidget(self._volume_label)
        wave_controls.addWidget(self.volume)
        wave_controls.addStretch()
        controls_layout.addLayout(wave_controls)
        self.wave_status = QLabel(_t("wave_hint"), self)
        self.wave_status.setWordWrap(True)
        self.wave_status.setMinimumHeight(self.wave_status.fontMetrics().lineSpacing() * 2)
        controls_layout.addWidget(self.wave_status)

        time_row = QHBoxLayout()
        self._time_row_layout = time_row
        self.time_edit = VideoTimeEdit(self, select_all_on_double_click=True)
        self.time_edit.setAccessibleName(_t("video_time"))
        self.time_edit.set_arrow_theme(*self._time_arrow_palette)
        self.time_edit.setObjectName("selectedVideoTime")
        self.time_edit.setValidator(_VideoTimeValidator(self, self.time_edit))
        self.time_edit.ensurePolished()
        self.time_edit.setFixedHeight(
            PREVIEW_BUTTON_HEIGHT if self._embedded else
            max(PREVIEW_BUTTON_HEIGHT, self.time_edit.fontMetrics().height() + 8))
        # Espaço para HH:MM:SS.mmm, margens e setas, sem esticar com a janela.
        timestamp_width = self.time_edit.fontMetrics().horizontalAdvance(display_time(self._duration))
        self.time_edit.setFixedWidth(timestamp_width + VideoTimeEdit.TEXT_PADDING + VideoTimeEdit.ARROW_WIDTH)
        self.time_edit.returnPressed.connect(self._go_to_time)
        self.time_edit.textEdited.connect(self._on_time_edited)
        self.time_edit.stepRequested.connect(self._step_time_input)
        time_row.addWidget(self.time_edit)
        go = QPushButton(_t("go"), self.control_panel)
        go.setObjectName("previewGoToTime")
        go.ensurePolished()
        go.setFixedWidth(go.fontMetrics().horizontalAdvance(go.text()) + 30)
        go.clicked.connect(self._go_to_time)
        time_row.addWidget(go)
        self.selection_mode = PreviewComboBox()
        self.selection_mode.setObjectName("previewSelectionMode")
        self.selection_mode.set_popup_theme(*self._popup_theme_colors)
        self.selection_mode.installEventFilter(self)
        self.selection_mode.addItem(_t("frame_mode"))
        self.selection_mode.addItem(_t("timestamp_mode"))
        saved_mode = self._settings.value(self.SELECTION_MODE_SETTING, "frame")
        self.selection_mode.setCurrentIndex(1 if not self._reference_has_video or saved_mode == "timestamp" else 0)
        self.selection_mode.currentIndexChanged.connect(self._on_selection_mode_changed)
        time_row.addWidget(self.selection_mode)
        if self._embedded:
            time_row.addWidget(self.audio_source)
            time_row.setSpacing(4)
            if center_transport:
                time_row.setContentsMargins(0, 0, transport.spacing(), 0)
                time_row.addStretch(1)
                transport_row.addLayout(time_row, 0, 0)
            else:
                transport.insertLayout(0, time_row)
        else:
            time_row.addStretch()
            controls_layout.addLayout(time_row)
        self.status = _PreviewStatusLabel(self)
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.status.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Minimum)
        if self._embedded:
            # Avisos transitórios não devem deslocar a tabela de checkpoints.
            self.status.hide()
        else:
            controls_layout.addWidget(self.status)
            controls_layout.addStretch(1)
        self.btn_use = _PreviewActionButton(_t("use"))
        self.btn_use.setObjectName("useVideoPoint")
        self.btn_use.clicked.connect(self._use_point)
        # Enter no campo de tempo navega; não confirma o diálogo por acidente.
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        if self._embedded:
            # Monte os botões diretamente na barra. Descartar uma linha de
            # layout ainda preenchida pode deixar registros obsoletos no PySide.
            hint.hide()
            layout.setContentsMargins(0, 0, 0, 0)
            for row_layout in (timeline_row, transport_row, wave_controls):
                row_layout.setContentsMargins(self.CONTENT_MARGIN, 0, self.CONTENT_MARGIN, 0)
            last_button = transport.count() if center_transport else transport.count() - 1
            transport.insertWidget(last_button, self.btn_pause_magnet)
            transport.insertWidget(last_button + 1, self.btn_fullscreen)
            transport.addWidget(self.btn_use)
            self.wave_status.hide()
            # Na composição unificada, só vídeo e waveform dividem a alça.
            # O painel de comandos conserva sua altura abaixo das duas áreas.
            self.control_panel.setParent(self)
            layout.addWidget(self.control_panel)
        else:
            buttons = QHBoxLayout()
            self._buttons_layout = buttons
            controls_layout.addLayout(buttons)
            buttons.addWidget(self.btn_fullscreen)
            buttons.addStretch()
            cancel = QPushButton(_t("cancel"))
            cancel.clicked.connect(self.reject)
            buttons.addWidget(cancel)
            buttons.addWidget(self.btn_use)
        for button in self.findChildren(QPushButton):
            button.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
        for selector in self.findChildren(QComboBox):
            selector.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
        self._update_navigation_mode()

        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.8)
        self.player.setAudioOutput(self.audio_output)
        self.audio_meter.set_player(self.player)
        self._media_devices = QMediaDevices(self)
        self._audio_output_unavailable = self.audio_output.device().isNull()
        self._media_devices.audioOutputsChanged.connect(self._follow_default_audio_output)
        self._audio_session_timer = QTimer(self)
        self._audio_session_timer.setInterval(150)
        self._audio_session_timer.timeout.connect(self._restore_audio_session)
        self.player.setVideoOutput(self.video)
        self.volume.valueChanged.connect(lambda value: self.audio_output.setVolume(value / 100.0))
        self.player.positionChanged.connect(self._on_player_position)
        self.frame_view.playbackFramePresented.connect(self._on_playback_frame)
        self.frame_view.playbackFrameReceived.connect(self._on_qt_decoding_frame)
        self.player.activeTracksChanged.connect(self._reset_qt_decoding_label)
        self.player.sourceChanged.connect(self._reset_qt_decoding_label)
        self.player.durationChanged.connect(self._on_duration)
        self.player.mediaStatusChanged.connect(self._on_media_status)
        self.player.errorOccurred.connect(self._on_player_error)
        self.player.tracksChanged.connect(self._select_audio_track)
        self.player.tracksChanged.connect(self._on_video_metadata_changed)
        self.player.metaDataChanged.connect(self._on_video_metadata_changed)
        self.player.playbackStateChanged.connect(self._on_playback_state)
        self.audio_source.currentIndexChanged.connect(self._on_audio_source_changed)
        self._loop_timer = QTimer(self)
        self._loop_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._loop_timer.setInterval(20)
        self._loop_timer.timeout.connect(self._check_loop_boundary)
        self._loop_restart_timer = QTimer(self)
        self._loop_restart_timer.setSingleShot(True)
        self._loop_restart_timer.setInterval(1)
        self._loop_restart_timer.timeout.connect(self._restart_loop)

        self._seek_timer = QTimer(self)
        self._seek_timer.setSingleShot(True)
        self._seek_timer.setInterval(130)
        self._seek_timer.timeout.connect(self._seek_now)
        self._timeline_seek_timer = QTimer(self)
        self._timeline_seek_timer.setSingleShot(True)
        self._timeline_seek_timer.setInterval(100)
        self._timeline_seek_timer.timeout.connect(self._flush_timeline_seek)
        self._mpv_sync_timer = QTimer(self)
        self._mpv_sync_timer.setInterval(80)
        self._mpv_sync_timer.timeout.connect(self._sync_mpv_playback)
        self._prefetch_timer = QTimer(self)
        self._prefetch_timer.setSingleShot(True)
        self._prefetch_timer.setInterval(40)
        self._prefetch_timer.timeout.connect(self._prefetch_frames)
        self._wave_timer = QTimer(self)
        self._wave_timer.setSingleShot(True)
        self._wave_timer.setInterval(self.WAVE_DEBOUNCE_MS)
        self._wave_timer.timeout.connect(self._load_next_wave_chunk)
        self.dual_waveform = DualWaveformController(self, _retain_worker)
        for track in (self.waveform, self.dual_waveform.lower):
            track.navigationStarted.connect(self._clear_checkpoint_zoom)
        if self.btn_pause_magnet is not None:
            self.btn_pause_magnet.toggled.connect(self._toggle_pause_magnet)
        from ui.dialogs.analysis_shortcuts import install_preview_shortcuts
        install_preview_shortcuts(self)
        self._applying_layout_waveform_visibility = False
        visible = self.preferred_waveform_visibility()
        self.show_waveform.setChecked(visible)
        self.show_waveform.toggled.connect(self._toggle_waveform)
        self._set_waveform_layout_visible(visible, remember_sizes=False)
        # A composição unificada cresce com as prévias; a janela individual
        # mantém a divisão de espaço e a folga de seus controles.
        self.preview_splitter.setSizes(
            [360, 300] if self._embedded else
            [360, 300, self.control_panel.minimumSizeHint().height() + 32]
        )
        self._display_position()
        self._follow_default_audio_output()
        self._thumbnail_reader = None
        if self._reference_has_video:
            self._thumbnail_reader = TimelineThumbnailReader(file_path, self._duration, self)
            self._thumbnail_reader.ready.connect(self._on_thumbnail_reader_ready)
            self._thumbnail_reader.failed.connect(self._on_thumbnail_reader_failed)
            self._setup_optional_mpv()
        else:
            self.timeline_preview.image.hide()
            self.video_panel.hide()
            self.selection_mode.setCurrentIndex(1)
            self.selection_mode.hide()
        self.player.setSource(QUrl.fromLocalFile(file_path))
        self._chapter_worker = ChapterPreviewInfoWorker(file_path)
        _retain_worker(self._chapter_worker)
        self._chapter_worker.ready.connect(self._on_chapters_ready)
        self._chapter_worker.failed.connect(self._on_chapters_error)
        self._chapter_worker.finished.connect(self._on_chapters_finished)
        self._chapter_worker.start()
        QTimer.singleShot(0, self._seek_now)
        if visible:
            self._queue_waveform()
        self._update_minimum_size()
        if not self._embedded and hasattr(parent, "theme_changed"):
            parent.theme_changed.connect(self.set_theme)
        if not self._embedded:
            self.compact_layout = CompactPreviewLayout(self)
            self.compact_mode = self.compact_layout.checkbox
            buttons.insertWidget(0, self.compact_mode)
            self.compact_layout.apply_saved_mode()

    def _set_player_label(self, backend, decoding=""):
        label = player_label(_t(backend), decoding == "HW")
        if self.active_player_label.text() != label:
            self.active_player_label.setText(label)
        if backend == "player_ffmpeg":
            tip = _t("player_decode_qt_hw" if decoding == "HW" else "player_decode_unknown")
            if os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == ",":
                tip = _t("player_decode_sw")
            else:
                tip += "\n" + _t("player_decode_auto")
            if self._player_fallback_error:
                tip += "\n" + self._player_fallback_error
            if self.active_player_label.toolTip() != tip:
                self.active_player_label.setToolTip(tip)

    @Slot(str)
    def _on_mpv_decoder_changed(self, method):
        if self._closed or self._mpv_video is None:
            return
        method = normalize_decoder(method)
        self._set_player_label("player_mpv", "HW" if method and method != "no" else "")
        tip = (_t("player_decode_sw") if method == "no" else
               _t("player_decode_hw", method=method) if method else _t("player_decode_unknown"))
        tip += "\n" + _t("player_decode_renderer", renderer="Direct3D 11" if os.name == "nt" else "OpenGL")
        tip += "\n" + _t("player_decode_retry" if self._mpv_cpu_retry else "player_decode_auto")
        self.active_player_label.setToolTip(tip)
        if method and method != self._mpv_decoder:
            self._mpv_decoder = method
            record_event("mpv.decoder.changed", method=method, recovery=self._mpv_cpu_retry)
            report_player_decoding(self, "MPV", method)

    def _reset_qt_decoding_label(self):
        if self._mpv_video is None:
            self._set_player_label("player_ffmpeg")

    @Slot(QVideoFrame)
    def _on_qt_decoding_frame(self, frame):
        if self._closed or self._mpv_video is not None:
            return
        # Qt pode entregar quadros decodificados em hardware sem uma textura RHI.
        if os.environ.get("QT_FFMPEG_DECODING_HW_DEVICE_TYPES") == ",":
            self._set_player_label("player_ffmpeg")
        elif frame.handleType() == QVideoFrame.HandleType.RhiTextureHandle:
            self._set_player_label("player_ffmpeg", "HW")

    def _setup_optional_mpv(self):
        """Usa somente a biblioteca externa escolhida nas configurações."""
        restore_default_if_mpv_missing(self._settings)
        if configured_backend(self._settings) != "mpv":
            self._set_player_label("player_ffmpeg")
            return
        try:
            library = configured_library_path(self._settings)
            if library is None:
                raise RuntimeError(tr("preview_libmpv_missing"))
            if os.name == "nt":
                from ui.widgets.mpv_d3d11_video import D3D11VideoWidget as MpvVideoWidget
            else:
                from ui.widgets.mpv_video import MpvVideoWidget
            video = MpvVideoWidget(library, self.file_path, self.video_stack)
            self._attach_mpv_video(video)
        except Exception as error:
            self._on_mpv_failure(str(error))

    def _attach_mpv_video(self, video):
        self._mpv_video = video
        set_mpv_tooltip_window(self.window(), True)
        self._update_timeline_preview_surface()
        self.video_stack.addWidget(video)
        video.failed.connect(self._on_mpv_failure)
        video.frameReady.connect(self._on_mpv_frame_ready)
        video.frameUnavailable.connect(self._on_mpv_frame_unavailable)
        video.playbackFramePresented.connect(self._on_playback_frame)
        video.playbackEnded.connect(self._on_mpv_playback_ended)
        video.transportSuspended.connect(self._on_mpv_transport_suspended)
        video.ready.connect(self._on_mpv_ready)
        video.decoderChanged.connect(self._on_mpv_decoder_changed)
        self.video_stack.setCurrentWidget(video)
        self._mpv_decoder = ""
        self._on_mpv_decoder_changed("")
        self.player.setVideoOutput(None)
        self._install_video_click_filters()

    def _retry_mpv_software(self, video, error):
        # Only the Windows isolated host can be safely restarted after a native
        # crash. Never retry a hung in-process OpenGL client or loop indefinitely.
        if (os.name != "nt" or video is None or self._mpv_cpu_retry
                or not getattr(video, "auto_decoder", False)):
            return False
        self._mpv_cpu_retry = True
        from ui.widgets.mpv_d3d11_video import D3D11VideoWidget
        try:
            replacement = D3D11VideoWidget(video.library_path, self.file_path,
                                           self.video_stack, force_cpu=True)
        except Exception as retry_error:
            record_event("mpv.decoder.retry_failed", error=str(retry_error))
            return False
        record_event("mpv.decoder.retry_software", error=str(error))
        report_player_decoding(self, "MPV", "HW/auto -> CPU: " + str(error))
        if self._playing:
            self._mpv_clock_target = self._playback_position_ms() / 1000.0
            if not self._mpv_audio_suspended:
                self._on_mpv_transport_suspended(True)
        self._video_click_targets.discard(video)
        video.shutdown()
        self.video_stack.removeWidget(video)
        video.deleteLater()
        self._attach_mpv_video(replacement)
        if self._video_index is not None:
            replacement.select_video_track(self._video_index)
        # _on_mpv_ready restores transport and audio from the saved clock.
        if not self._playing and self._mpv_pending_frame is not None:
            generation, result = self._mpv_pending_frame
            if generation == self._frame_generation:
                self._on_mpv_frame_info(generation, result)
        elif not self._playing and self._selection_ready:
            cached = self._cached_frame(self._preview_frame_time, 0)
            if cached is not None:
                replacement.set_paused_image(cached["image"])
        return True

    def _on_mpv_ready(self):
        if not self._closed and self._mpv_video is not None:
            self._select_audio_track()
            if self._playing:
                self._sync_mpv_playback(force=True)
                self.player.setPosition(round(self._mpv_clock_target * 1000))
                if self._mpv_audio_suspended:
                    self._on_mpv_transport_suspended(False)
                else:
                    self.player.play()

    def _on_mpv_transport_suspended(self, suspended):
        if self._closed or self._mpv_video is None or not self._playing:
            return
        self._mpv_audio_suspended = bool(suspended)
        self._reference_audio_sync.reset()
        self._dubbed_audio_sync.reset()
        if suspended:
            self._mpv_suspended_players = [
                player for player in (self.player, self._dubbed_player)
                if player is not None
                and player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
            ]
            for player in self._mpv_suspended_players:
                self._pause_media_player(player, assume_playing=True)
        else:
            players = self._mpv_suspended_players
            self._mpv_suspended_players = []
            for player in players:
                self._pause_requests.discard(player)
                player.play()
            self._sync_reference_audio(force=True)
            self._sync_dubbed_audio(force=True)

    def _sync_mpv_playback(self, *, force=False, position=None):
        if self._closed or self._mpv_video is None or not self._playing:
            return
        if force:
            self._reference_audio_sync.reset()
            target = self._playback_position_ms() / 1000.0 if position is None else position
            self._mpv_clock_target = target
            self._mpv_video.sync_to(target, True, force=True)
            return
        # O MPV mantém o relógio do vídeo, inclusive após o fim de um áudio
        # mais curto. Corrige apenas o áudio Qt, sem interromper o decodificador.
        if self._mpv_audio_suspended:
            return
        actual_time = self._mpv_video.transport_time()
        if actual_time is None or not math.isfinite(actual_time):
            return
        self._sync_reference_audio()
        self._sync_dubbed_audio()

    def _sync_reference_audio(self, *, force=False):
        if (self._closed or not self._playing or self._mpv_video is None
                or self._mpv_audio_suspended or self.audio_source.currentIndex() != 0
                or self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
                or not self.player.audioTracks()):
            return
        actual_time = self._mpv_video.transport_time()
        if actual_time is None or not math.isfinite(actual_time):
            return
        target = round(actual_time * 1000)
        if self._reference_audio_sync.should_seek(
                target, self.player.position(), playing=True, force=force):
            self.player.setPosition(target)

    def _playback_position_ms(self):
        dispatch_target = getattr(self, "_timeline_dispatch_target", None)
        if dispatch_target is not None:
            return dispatch_target * 1000
        if self._mpv_video is not None and self._playing:
            actual_time = self._mpv_video.transport_time()
            if actual_time is not None and math.isfinite(actual_time):
                return actual_time * 1000
            return self._mpv_clock_target * 1000
        return self.player.position()

    def _on_mpv_playback_ended(self):
        if self._closed or not self._playing or self._mpv_video is None:
            return
        if self._loop_bounds() is not None and self._loop_seek_bounds is None:
            self._loop_restart_timer.start()
            return
        if self._loop_seek_bounds is not None:
            return
        self.seek_to(self._playback_position_ms() / 1000.0, from_playback=True)

    def _on_mpv_frame_info(self, generation, result):
        if self._closed or generation != self._frame_generation:
            return
        if self._mpv_video is None:
            target = self._pending_seek_time if self._pending_seek_time is not None else self._selected_time
            self._start_frame_request(target, 0)
            return
        self._frame_worker = None
        self._mpv_pending_frame = (generation, result)
        self.video_stack.setCurrentWidget(self._mpv_video)
        self._mpv_video.select_video_track(result["video_index"])
        self._mpv_video.request_frame(
            result["time"], generation,
            tolerance=frame_confirmation_tolerance(result),
            display_size=result.get("display_size"),
        )

    def _on_mpv_frame_ready(self, generation, actual_time, image):
        pending = self._mpv_pending_frame
        if (self._closed or self._mpv_video is None or pending is None
                or generation != self._frame_generation or generation != pending[0]):
            return
        result = pending[1]
        tolerance = frame_confirmation_tolerance(result)
        if (not math.isfinite(actual_time) or abs(actual_time - result["time"]) > tolerance
                or image.isNull()):
            self._on_mpv_frame_unavailable(generation, tr("preview_mpv_frame_unconfirmed"))
            return
        self._mpv_pending_frame = None
        self._on_frame_ready(generation, dict(result, image=image))

    def _on_mpv_frame_unavailable(self, generation, error):
        pending = self._mpv_pending_frame
        if (self._closed or self._playing or self._mpv_video is None or pending is None
                or generation != self._frame_generation or generation != pending[0]):
            return
        self._mpv_video.cancel_frame_request()
        self._mpv_pending_frame = None
        expected = pending[1]
        record_event("mpv.frame.recover", error=str(error), position=expected["time"])
        # Use the existing exact decoder for this still image only. Keep the
        # MPV widget/client and playback clock; never change the saved backend.
        self._pending_frame_request = (generation, expected["time"], 0, expected)
        self._launch_pending_frame_request()

    def _on_recovered_mpv_frame(self, generation, expected, result):
        if self._closed or generation != self._frame_generation:
            return
        image = result.get("image")
        tolerance = max(1e-6, expected.get("epsilon", 1e-7) * 2)
        if (image is None or image.isNull() or not math.isfinite(result["time"])
                or abs(result["time"] - expected["time"]) > tolerance
                or result.get("video_index") != expected.get("video_index")
                or result.get("pts") != expected.get("pts")):
            self._on_frame_error(generation, tr("preview_mpv_frame_unconfirmed"))
            return
        self._on_frame_ready(generation, result)

    def _on_mpv_failure(self, error):
        if self._closed:
            return
        video = self._mpv_video
        if self._retry_mpv_software(video, error):
            return
        pending = self._mpv_pending_frame
        retry_time = (pending[1]["time"]
                      if pending is not None and pending[0] == self._frame_generation
                      else self._pending_seek_time if self._pending_seek_time is not None
                      else self._selected_time)
        playback_time = self._playback_position_ms() if self._playing else None
        self._mpv_video = None
        self._mpv_scrubbing = False
        self._last_scrub_target = None
        suspended_players = self._mpv_suspended_players
        set_mpv_tooltip_window(self.window(), False)
        self._update_timeline_preview_surface()
        self._mpv_audio_suspended = False
        self._mpv_suspended_players = []
        self._mpv_sync_timer.stop()
        self._mpv_pending_frame = None
        record_event("mpv.preview.fallback", error=str(error), position=retry_time, playing=self._playing)
        report_temporal_failure(self, "Player MPV opcional", str(error))
        self._mpv_notice = mpv_text("fallback")
        self.status.setText(self._mpv_notice)
        self.video_stack.setCurrentWidget(self.frame_view)
        self._player_fallback_error = str(error)
        self._set_player_label("player_ffmpeg")
        self.player.setVideoOutput(self.frame_view)
        if self.player.videoTracks():
            index = self._video_index if self._video_index is not None else 0
            self.player.setActiveVideoTrack(index)
        if video is not None:
            self._video_click_targets.discard(video)
            video.shutdown()
            self.video_stack.removeWidget(video)
            video.deleteLater()
            if self._playing:
                self.frame_view.accept_playback_frames = True
                self.player.setLoops(QMediaPlayer.Loops.Infinite if self._loop_bounds() is not None
                                     else QMediaPlayer.Loops.Once)
                self.player.setPosition(round(playback_time))
                self._pause_requests.discard(self.player)
                self.player.play()
                for player in suspended_players:
                    if player is not self.player:
                        self._pause_requests.discard(player)
                        player.play()
                self._reference_audio_sync.reset()
                self._dubbed_audio_sync.reset()
                self._sync_dubbed_audio(force=True)
                self._update_loop_ui()
            elif not self._selection_ready:
                self._start_frame_request(retry_time, 0)

    def set_theme(self, is_dark: bool):
        """Atualiza as cores sem reiniciar o player ou a seleção do ponto."""
        self.is_dark = bool(is_dark)
        cobalt = is_dark and tema_cobalto_ativo()
        bg = "#101826" if cobalt else "#252526" if is_dark else "#fffdf8"
        fg = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        field = "#182233" if cobalt else "#1e1e1e" if is_dark else "#ffffff"
        border = "#334155" if cobalt else "#665a43" if is_dark else "#e0d3c0"
        accent = "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc"
        selected_text = "#080c12" if cobalt else "#1e1e1e" if is_dark else "#ffffff"
        selector_bg = "#243247" if cobalt else "#343434" if is_dark else "#eee5d3"
        self._theme_colors = dict(bg=bg, fg=fg, field=field, border=border)
        self._popup_theme_colors = (field, fg, border, accent, selected_text)
        self._control_icon_colors = (
            fg, fg if is_dark else "#ffffff",
            "#64748b" if cobalt else "#666666" if is_dark else "#a39483")
        time_font_size = 15 if self._embedded else 18
        # Descarta somente a imagem visual em cache, que pertence ao tema antigo.
        for name in ("btn_play", "btn_use"):
            button = getattr(self, name, None)
            if button is not None:
                button.set_pending_appearance(False)
        self.setStyleSheet(
            f"QDialog {{background:{bg}; color:{fg};}} QLabel, QCheckBox {{color:{fg};}}"
            f"QWidget#previewControlPanel, QWidget#previewCompactSettings, "
            f"QWidget#compactSectionBody, QWidget#dualWaveformPanel "
            f"{{background:{bg};}}"
            f"QLineEdit, QComboBox {{background:{field}; color:{fg}; padding:5px;}}"
            f"QLineEdit#selectedVideoTime {{color:{fg}; background:{field}; "
              f"font-size:{time_font_size}px; font-weight:bold; padding:3px 5px; "
              f"border:1px solid {border}; border-radius:3px;}}"
            + obter_estilo_botoes_global(is_dark, padding_vertical=3)
            + obter_estilo_sliders_preview(is_dark)
            + "QComboBox {padding:3px 5px;}"
            + f"QComboBox#previewAudioSource, QComboBox#previewSelectionMode, "
              "QComboBox#waveformUpperSource, QComboBox#checkpointFillMode "
              f"{{background:{field}; color:{fg}; padding:3px 5px; "
              f"border:1px solid {border}; border-radius:3px;}}"
            + "QComboBox#previewAudioSource::drop-down, QComboBox#previewSelectionMode::drop-down, "
              "QComboBox#waveformUpperSource::drop-down, QComboBox#checkpointFillMode::drop-down "
              f"{{subcontrol-origin:padding; subcontrol-position:top right; width:24px; "
              f"background:{field}; border:none; border-left:1px solid {border}; "
              "border-top-right-radius:3px; border-bottom-right-radius:3px;}"
            + f"QToolButton {{background:{field}; color:{fg}; padding:3px 5px; "
              f"border:1px solid {border}; border-radius:3px;}}"
            + f"QToolButton#previewSettingsToggle {{background:{field}; color:{fg}; padding:3px 5px; "
              f"border:1px solid {border}; border-radius:3px;}}"
            + obter_estilo_pressao_botao("QToolButton", "QToolButton#previewSettingsToggle", padding_vertical=3)
            + "QToolButton#previewSettingsToggle::menu-button "
              f"{{subcontrol-origin:padding; subcontrol-position:center right; width:18px; "
              f"background:{selector_bg}; border:none; border-left:1px solid {border}; "
              "border-top-right-radius:2px; border-bottom-right-radius:2px;}"
            + "QToolButton#previewSettingsToggle::menu-arrow {image:none;}"
            + (f"QPushButton:enabled, QPushButton:enabled:hover, QPushButton:enabled:pressed, "
               f"QPushButton#previewLoop:checked:enabled {{color:{fg};}}"
               if cobalt else "")
        )
        for name in ("audio_source", "selection_mode"):
            selector = getattr(self, name, None)
            if selector is not None:
                selector.set_popup_theme(*self._popup_theme_colors)
        self._time_arrow_palette = (fg, field, border)
        if hasattr(self, "time_edit"):
            self.time_edit.set_arrow_theme(*self._time_arrow_palette)
        for button in self.findChildren(PreviewControlButton):
            action = button._control_action
            description, tooltip = button.accessibleName(), button.toolTip()
            if action is not None:
                button.configure_icons(*self._control_icon_colors)
                button.set_control_action(action, description, tooltip)
        if hasattr(self, "waveform"):
            self.waveform.is_dark = self.is_dark
            self.waveform.update()
            self.wave_footer.update()
            self._update_loop_ui()
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.set_theme()
        if hasattr(self, "timeline_preview"):
            self.timeline_preview.set_colors(**self._theme_colors)
            self.timeline.set_chapter_color(fg)
        if hasattr(self, "audio_meter"):
            self.audio_meter.set_colors(**self._theme_colors)
        if hasattr(self, "preview_splitter") and self._embedded:
            self.preview_splitter.set_theme(is_dark)

    @Slot(object)
    def _on_chapters_ready(self, chapters):
        if self._closed:
            return
        self._chapters = chapters
        self.timeline.set_chapters(chapters)
        if self._timeline_hover_ms is not None:
            self._show_timeline_preview(self._timeline_hover_ms, self._timeline_hover_x)

    @Slot()
    def _on_chapters_finished(self):
        self._chapter_worker = None

    @Slot(str)
    def _on_chapters_error(self, error):
        if not self._closed:
            report_temporal_failure(self, "Leitura dos capítulos", error)

    def _update_timeline_time(self):
        self.timeline_time.setText(
            f"{display_timeline_time(self._selected_time, self._duration)} / "
            f"{display_timeline_time(self._duration, self._duration)}")

    def _update_timeline_preview_surface(self):
        if not hasattr(self, "timeline_preview"):
            return
        preview = self.timeline_preview
        embedded = self._mpv_video is not None and self.window().isFullScreen()
        if embedded and preview.isWindow():
            preview.hide()
            preview.setParent(self.window(), Qt.WindowType.Widget)
        elif not embedded and not preview.isWindow():
            preview.hide()
            preview.setParent(self, preview._popup_flags)

    def _position_timeline_preview(self):
        anchor = self.timeline.mapToGlobal(QPoint(self._timeline_hover_x, 0))
        preview = self.timeline_preview
        bounds = QRect(self.mapToGlobal(QPoint(0, 0)), self.size()).adjusted(6, 6, -6, -6)
        screen = QApplication.screenAt(anchor) or self.screen()
        if screen is not None:
            available = screen.availableGeometry().adjusted(6, 6, -6, -6)
            bounds = bounds.intersected(available)
            if bounds.isEmpty():
                bounds = available
        x = max(bounds.left(), min(anchor.x() - preview.width() // 2,
                                   bounds.right() - preview.width() + 1))
        if self.preview_splitter.sizes()[0] == 0:
            # A borda inferior da barra é o limite superior do balão.
            y = anchor.y() + self.timeline.height() + 8
        else:
            y = max(bounds.top(), min(anchor.y() - preview.height() - 8,
                                      bounds.bottom() - preview.height() + 1))
        position = QPoint(x, y)
        if not preview.isWindow():
            position = preview.parentWidget().mapFromGlobal(position)
        preview.move(position)

    @staticmethod
    def _thumbnail_key(milliseconds):
        # Uma prévia por segundo permite reaproveitar a imagem durante o
        # movimento do mouse, mantendo o tempo do cursor independente.
        return milliseconds // 1000 * 1000

    def _queue_nearby_thumbnails(self, key):
        step = max(1, round(self._duration / max(1, self.timeline.width()))) * 1000
        direction = self._thumbnail_direction
        self._thumbnail_queue = [candidate for candidate in
                                 (key + direction * step, key + direction * 2 * step, key - direction * step)
                                 if 0 <= candidate <= round(self._duration * 1000)
                                 and candidate not in self._thumbnail_cache]

    def _show_timeline_preview(self, milliseconds, x):
        if self._closed or self._duration <= 0 or self.timeline.isSliderDown():
            return
        self._update_timeline_preview_surface()
        milliseconds = max(0, min(milliseconds, round(self._duration * 1000)))
        if not self._reference_has_video:
            self._timeline_hover_ms = milliseconds
            self._timeline_hover_x = x
            self.timeline_preview.time.setText(display_timeline_time(milliseconds / 1000.0, self._duration))
            chapter = self.timeline.chapter_at(x)
            number = self._chapters.index(chapter) + 1 if chapter is not None else 0
            self.timeline_preview.set_chapter(chapter, number, self._duration)
            self._position_timeline_preview()
            self.timeline_preview.show()
            self.timeline_preview.raise_()
            return
        previous = self._timeline_hover_ms
        key = self._thumbnail_key(milliseconds)
        changed = previous is None or self._thumbnail_key(previous) != key
        if previous is not None and milliseconds != previous:
            self._thumbnail_direction = 1 if milliseconds > previous else -1
        if changed and self._thumbnail_requested_ms != key:
            # Uma região antiga não deve atrasar a imagem sob o cursor atual.
            self._thumbnail_reader.cancel()
            if self._thumbnail_worker is not None:
                self._thumbnail_worker.cancel()
            self._thumbnail_requested_ms = None
        self._timeline_hover_ms = milliseconds
        self._timeline_hover_x = x
        self.timeline_preview.time.setText(display_timeline_time(milliseconds / 1000.0, self._duration))
        chapter = self.timeline.chapter_at(x)
        number = self._chapters.index(chapter) + 1 if chapter is not None else 0
        self.timeline_preview.set_chapter(chapter, number, self._duration)
        if key in self._thumbnail_cache:
            self._thumbnail_cache.move_to_end(key)
            self.timeline_preview.set_image(self._thumbnail_cache[key])
            if changed:
                self._queue_nearby_thumbnails(key)
            if self._thumbnail_queue and self._thumbnail_worker is None:
                self._thumbnail_timer.start(0)
        elif changed:
            # No primeiro hover, já pode haver um quadro do checkpoint.
            # Nas trocas seguintes a imagem anterior continua visível.
            if self.timeline_preview.image.pixmap().isNull() and self._thumbnail_cache:
                nearest = min(self._thumbnail_cache, key=lambda cached: abs(cached - key))
                self.timeline_preview.set_image(self._thumbnail_cache[nearest])
            self.timeline_preview.set_pending()
            self._thumbnail_queue.clear()
            self._thumbnail_failed_at = None
            self._thumbnail_timer.start(0)
        self._position_timeline_preview()
        self.timeline_preview.show()
        self.timeline_preview.raise_()

    def _hide_timeline_preview(self):
        self._timeline_hover_ms = None
        self._thumbnail_queue.clear()
        self._thumbnail_timer.stop()
        self.timeline_preview.hide()
        if getattr(self, "_thumbnail_reader", None) is not None:
            self._thumbnail_reader.cancel()
        self._thumbnail_requested_ms = None
        if self._thumbnail_worker is not None:
            self._thumbnail_worker.cancel()
        # Só libera a referência ao terminar: no máximo um leitor da barra.

    def _load_timeline_thumbnail(self):
        self._thumbnail_timer.stop()
        if (self._closed or self._timeline_hover_ms is None or self._thumbnail_worker is not None
                or self._thumbnail_reader is None or self._thumbnail_reader.busy):
            return
        milliseconds = self._thumbnail_key(self._timeline_hover_ms)
        if milliseconds not in self._thumbnail_cache:
            if self._thumbnail_failed_at == milliseconds:
                return
        else:
            while self._thumbnail_queue and self._thumbnail_queue[0] in self._thumbnail_cache:
                self._thumbnail_queue.pop(0)
            if not self._thumbnail_queue:
                return
            milliseconds = self._thumbnail_queue.pop(0)
        self._thumbnail_requested_ms = milliseconds
        if self._thumbnail_reader.enabled:
            self._thumbnail_reader.request(milliseconds)
            return
        self._start_thumbnail_worker(milliseconds)

    def _start_thumbnail_worker(self, milliseconds):
        # Preserva a leitura FFmpeg como alternativa para formatos que o
        # backend Qt não consegue decodificar ou buscar.
        worker = ThumbnailPreviewWorker(self.file_path, milliseconds / 1000.0)
        self._thumbnail_worker = worker
        self._thumbnail_requested_ms = milliseconds
        worker.ready.connect(lambda result: self._on_thumbnail_ready(worker, milliseconds, result))
        worker.failed.connect(lambda error: self._on_thumbnail_failed(worker, milliseconds, error))
        # Libera a referência do diálogo antes de agendar deleteLater().
        # O slot tem o diálogo como receptor, sem depender da vida do leitor.
        worker.finished.connect(self._on_thumbnail_finished)
        _retain_worker(worker)
        worker.start()

    @Slot(int, QImage)
    def _on_thumbnail_reader_ready(self, milliseconds, image):
        if self._closed or self._thumbnail_requested_ms != milliseconds:
            return
        self._thumbnail_requested_ms = None
        self._cache_timeline_thumbnail(milliseconds, image)
        if (self._timeline_hover_ms is not None
                and self._thumbnail_key(self._timeline_hover_ms) == milliseconds):
            self._queue_nearby_thumbnails(milliseconds)
        self._schedule_thumbnail_read()

    @Slot(int)
    def _on_thumbnail_reader_failed(self, milliseconds):
        if not self._closed:
            report_temporal_failure(self, "Leitura da miniatura (Qt)",
                                    getattr(self._thumbnail_reader, "last_error", "Falha do leitor Qt"),
                                    position=milliseconds / 1000.0 if milliseconds >= 0 else None)
        if self._closed or self._thumbnail_requested_ms != milliseconds:
            return
        if self._timeline_hover_ms is not None:
            self._start_thumbnail_worker(milliseconds)

    def _on_thumbnail_ready(self, worker, milliseconds, result):
        if self._closed or self._thumbnail_worker is not worker:
            return
        self._cache_timeline_thumbnail(milliseconds, result["image"])
        if (self._timeline_hover_ms is not None
                and self._thumbnail_key(self._timeline_hover_ms) == milliseconds):
            self._queue_nearby_thumbnails(milliseconds)

    def _cache_timeline_thumbnail(self, milliseconds, image):
        self._thumbnail_cache[milliseconds] = image
        self._thumbnail_cache.move_to_end(milliseconds)
        while len(self._thumbnail_cache) > self.MAX_CACHED_THUMBNAILS:
            self._thumbnail_cache.popitem(last=False)
        if (self._timeline_hover_ms is not None
                and self._thumbnail_key(self._timeline_hover_ms) == milliseconds):
            self.timeline_preview.set_image(image)

    def _on_thumbnail_failed(self, worker, milliseconds, error="Falha na leitura da miniatura"):
        if not self._closed and self._thumbnail_worker is worker:
            report_temporal_failure(self, "Leitura da miniatura (FFmpeg)", error,
                                    position=milliseconds / 1000.0)
        if (not self._closed and self._thumbnail_worker is worker
                and self._timeline_hover_ms is not None
                and self._thumbnail_key(self._timeline_hover_ms) == milliseconds):
            self._thumbnail_failed_at = milliseconds
            self._thumbnail_timer.stop()
            self.timeline_preview.set_unavailable()

    @Slot()
    def _on_thumbnail_finished(self):
        worker = self.sender()
        if self._thumbnail_worker is not worker:
            return
        self._thumbnail_worker = None
        self._thumbnail_requested_ms = None
        self._schedule_thumbnail_read()

    def _schedule_thumbnail_read(self):
        if (not self._reference_has_video or self._closed or self._timeline_hover_ms is None
                or self._thumbnail_timer.isActive()):
            return
        key = self._thumbnail_key(self._timeline_hover_ms)
        if ((key not in self._thumbnail_cache and key != self._thumbnail_failed_at)
                or key in self._thumbnail_cache and self._thumbnail_queue):
            self._thumbnail_timer.start(0)

    def hideEvent(self, event):
        if hasattr(self, "timeline_preview"):
            self._hide_timeline_preview()
        super().hideEvent(event)

    def event(self, event):
        if event.type() == QEvent.Type.WindowDeactivate and hasattr(self, "timeline_preview"):
            self._hide_timeline_preview()
        return super().event(event)

    def moveEvent(self, event):
        super().moveEvent(event)
        if hasattr(self, "timeline_preview") and self.timeline_preview.isVisible():
            self._position_timeline_preview()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "timeline_preview") and self.timeline_preview.isVisible():
            self._position_timeline_preview()

    def _update_minimum_size(self):
        # O mínimo explícito não pode ser menor que os filhos: isso faria
        # a waveform invadir seus controles em janelas de pouca altura.
        self.layout().invalidate()
        self.layout().activate()
        required = self.layout().minimumSize()
        self.setMinimumSize(max(720, required.width()),
                            max(0 if self._embedded else 540, required.height()))

    def set_checkpoint(self, initial_time, to_audio_cut, validate_cut, *, preview_audio_offset=None,
                       show_seek_target=False, follow_waveform=True):
        """Troca a régua do checkpoint sem recriar a mídia nem seus caches."""
        self.dual_waveform.focus_checkpoint(initial_time)
        if not follow_waveform:
            self._wave_auto_follow = False
        self.set_cut_mapping(to_audio_cut, validate_cut, preview_audio_offset=preview_audio_offset)
        self.audio_cut = None
        self.seek_to(initial_time, mark_edited=False, from_waveform=show_seek_target,
                     follow_waveform=follow_waveform)

    def set_cut_mapping(self, to_audio_cut, validate_cut, *, preview_audio_offset=None):
        previous_offset = self._dubbed_waveform_offset()
        self._to_audio_cut = to_audio_cut
        self._validate_cut = validate_cut
        self._preview_audio_offset = preview_audio_offset
        self._dubbed_offset = -float(to_audio_cut(0.0)) if self.dubbed_path else 0.0
        if self.dubbed_path and preview_audio_offset is not None:
            # A revisão de Quebras escuta o trecho com o delay total editado;
            # a posição de corte continua na régua do início da emenda.
            self._dubbed_offset = float(preview_audio_offset)
        if (self.audio_source.currentIndex() == 1
                and abs(previous_offset - self._dubbed_waveform_offset()) > 1e-9):
            self._on_audio_source_changed(1)
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.refresh()
            self.dual_waveform.queue()
        self._display_position()

    def _selection_audio_cut(self, video_time):
        return float(self._to_audio_cut(video_time))

    def _dubbed_waveform_offset(self):
        return self._dubbed_offset

    def _selection_checkpoint_time(self, video_time):
        return video_time

    def _selection_cut_error(self, cut, video_time):
        return self._validate_cut(cut)

    def request_point(self):
        """Confirma também um seek pendente usando a validação precisa existente."""
        if getattr(self, "_timeline_active", False):
            return False
        if self._time_edit_dirty:
            self._go_to_time()
            if self._time_edit_dirty:
                return False
        if not self._playing and not self._selection_ready:
            if (self._mpv_scrubbing or self._mpv_pending_frame is not None
                    or self._seek_timer.isActive() or self._frame_worker is not None
                    or self._pending_cache_step is not None or self._pending_frame_request is not None):
                self._accept_after_seek = True
                return True
            self.status.setText(_t("selecting"))
            return False
        try:
            cut = self._selection_audio_cut(self._selected_time)
            error = self._selection_cut_error(cut, self._selected_time)
        except (ValueError, TypeError, KeyError):
            error = _t("changed_selection")
        if error and not self._playing:
            self._show_cut_error(error, confirmed=True)
            return False
        self._use_point()
        return True

    def _show_cut_error(self, error, *, confirmed=False):
        if self._cut_error_handler is not None and self._cut_error_handler(error, confirmed):
            return
        self.status.setText(error)

    def set_use_button_allowed(self, allowed):
        """Habilita a ação conforme o estado da revisão que contém o player."""
        self._use_button_allowed = bool(allowed)
        if not self._use_button_allowed:
            self.btn_use.set_pending_appearance(False)
        self._update_use_button_state()

    def _update_use_button_state(self, available=False, error=None):
        if self._embedded:
            enabled = self._use_button_allowed and not self._closed
        else:
            enabled = (self._use_button_allowed and available and not error
                       and not self._closed and not self._time_edit_dirty)
        if self.btn_use.isEnabled() != bool(enabled):
            self.btn_use.setEnabled(bool(enabled))

    @property
    def selected_time(self):
        return self._selected_time

    def _toggle_fullscreen(self):
        if self._fullscreen_transition_pending:
            return
        target = self.window()
        set_mpv_tooltip_window(target, self._mpv_video is not None)
        if self._mpv_video is not None:
            # A composição OpenGL pode deixar a janela sem o estado ativo.
            # Esta opção pertence à janela principal, inclusive na prévia embutida.
            target.setAttribute(Qt.WidgetAttribute.WA_AlwaysShowToolTips, True)
        self._hide_timeline_preview()
        self._fullscreen_transition_pending = True
        self._fullscreen_target = target
        try:
            if target.isFullScreen():
                if self._fullscreen_was_maximized:
                    target.showMaximized()
                else:
                    target.showNormal()
            else:
                self._fullscreen_was_maximized = target.isMaximized()
                target.showFullScreen()
            # Ajusta o layout após a geometria final sem interromper a composição GL.
            QTimer.singleShot(0, self, self._prepare_fullscreen_layout)
        except Exception:
            self._finish_fullscreen_transition()
            raise

    def _prepare_fullscreen_layout(self):
        if not self._fullscreen_transition_pending:
            return
        if self._closed:
            self._finish_fullscreen_transition()
            return
        target = self._fullscreen_target
        try:
            if target.layout() is not None:
                target.layout().activate()
            workspace = self.parentWidget()
            while workspace is not None and workspace.window() is target:
                if hasattr(workspace, "_fit_workspace_to_window"):
                    workspace.layout().activate()
                    workspace._fitting_columns.fit(allow_hidden=True)
                    workspace._fit_workspace_to_window(allow_hidden=True)
                    workspace._update_footer_margins()
                    break
                workspace = workspace.parentWidget()
            self._update_fullscreen_button(target.isFullScreen())
            self._update_timeline_preview_surface()
        finally:
            # Conclui a transição depois dos eventos de layout restantes.
            QTimer.singleShot(0, self, self._finish_fullscreen_transition)

    def _finish_fullscreen_transition(self):
        if not self._fullscreen_transition_pending:
            return
        self._fullscreen_target = None
        self._fullscreen_transition_pending = False

    def _update_fullscreen_button(self, fullscreen):
        action = "exit_fullscreen" if fullscreen else "fullscreen"
        self.btn_fullscreen.set_control_action(action, _t(action),
                                               _t(action) + "\n" + _t("fullscreen_tip"))

    def _update_pause_magnet_button(self, enabled):
        state = _t("pause_magnet_on" if enabled else "pause_magnet_off")
        self.btn_pause_magnet.set_control_action("magnet", state, state + "\n" + _t("pause_magnet_tip"))

    def _toggle_pause_magnet(self, enabled):
        self._settings.setValue(self.PAUSE_MAGNET_SETTING, enabled)
        self._update_pause_magnet_button(enabled)
        if enabled:
            self.dual_waveform.refresh_splices()
        else:
            self.dual_waveform.cancel_pause_search()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "btn_fullscreen"):
            self._update_fullscreen_button(self.isFullScreen())
            self._hide_timeline_preview()

    def keyPressEvent(self, event):
        if self._embedded and event.key() == Qt.Key.Key_Escape:
            self.window().keyPressEvent(event)
            return
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self._toggle_fullscreen()
            event.accept()
            return
        super().keyPressEvent(event)

    def jump_seconds(self, delta):
        position = self._playback_position_ms() / 1000.0 if self._playing else self._selected_time
        self.seek_to(position + delta)

    def _install_video_click_filters(self):
        if self._closed:
            return
        surfaces = [self.frame_view, self.video]
        if self._mpv_video is not None:
            surfaces.append(self._mpv_video)
        surfaces.extend(self.video.findChildren(QWidget))
        surfaces.extend(self.video.findChildren(QWindow))
        dialog_window = self.windowHandle()
        if dialog_window is not None:
            for window in QApplication.allWindows():
                if window.metaObject().className() != "QVideoWindow":
                    continue
                ancestor = window.parent()
                while ancestor is not None:
                    if ancestor is dialog_window:
                        surfaces.append(window)
                        break
                    ancestor = ancestor.parent()
        for surface in surfaces:
            if surface not in self._video_click_targets:
                self._video_click_targets.add(surface)
                surface.installEventFilter(self)

    def _show_volume_value(self, _value):
        # O Qt fecha tooltips ao processar cliques e teclas. Mostra o valor
        # depois desse evento para que a dica permaneça pelo tempo definido.
        self._volume_tip_timer.start()

    def _display_volume_value(self, value):
        if self._closed or not self.volume.isVisible():
            return
        option = QStyleOptionSlider()
        self.volume.initStyleOption(option)
        handle = self.volume.style().subControlRect(
            QStyle.ComplexControl.CC_Slider, option, QStyle.SubControl.SC_SliderHandle,
            self.volume)
        position = self.volume.mapToGlobal(handle.topRight() + QPoint(6, 0))
        show_preview_tooltip(position, f"{value}%", self.volume, QRect(), 1000)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.Wheel
                and (watched in (getattr(self, "volume", None), getattr(self, "selection_mode", None),
                                 getattr(self, "audio_source", None))
                     or isinstance(watched, QSlider) and watched.objectName() == "previewWaveGain")):
            # A roda pode rolar a janela; os ajustes só mudam pelos controles.
            event.ignore()
            parent = watched.parentWidget()
            while parent is not None:
                if isinstance(parent, QAbstractScrollArea):
                    QApplication.sendEvent(parent.viewport(), event)
                    break
                parent = parent.parentWidget()
            return True
        if watched in self._video_click_targets:
            if event.type() == QEvent.Type.ChildAdded:
                QTimer.singleShot(0, self._install_video_click_filters)
            if event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
                if event.button() == Qt.MouseButton.LeftButton:
                    self._video_press_position = event.globalPosition()
                    self.video_stack.currentWidget().setFocus(Qt.FocusReason.MouseFocusReason)
                    event.accept()
                    return True
            if event.type() == QEvent.Type.MouseButtonRelease and event.button() == Qt.MouseButton.LeftButton:
                pressed = self._video_press_position
                self._video_press_position = None
                if pressed is not None and (event.globalPosition() - pressed).manhattanLength() < QApplication.startDragDistance():
                    self._toggle_play()
                event.accept()
                return True
        return super().eventFilter(watched, event)

    def _cache_frame(self, result):
        key = float(result["time"])
        if result.get("image") is None:
            previous = self._frame_cache.get(key)
            if previous is None:
                return
            result = dict(result, image=previous["image"])
        self._frame_cache[key] = result
        self._frame_cache.move_to_end(key)
        while (len(self._frame_cache) > self.MAX_CACHED_FRAMES
               or sum(frame["image"].sizeInBytes() for frame in self._frame_cache.values()) > self.MAX_FRAME_CACHE_BYTES):
            furthest = max(self._frame_cache, key=lambda time: abs(time - self._selected_time))
            self._frame_cache.pop(furthest)
        # Reaproveita imagens já decodificadas sem mudar o cache preciso nem
        # solicitar outra leitura para a primeira prévia perto da seleção.
        thumbnail_key = self._thumbnail_key(int(key * 1000))
        if thumbnail_key not in self._thumbnail_cache:
            image = result["image"].scaled(
                ThumbnailPreviewWorker.WIDTH, ThumbnailPreviewWorker.HEIGHT,
                Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.FastTransformation)
            self._cache_timeline_thumbnail(thumbnail_key, image)

    def _cached_frame(self, position, direction):
        if direction:
            reference = self._frame_cache.get(position)
            if reference is None:
                return None
            next_time = reference.get("previous_time" if direction < 0 else "next_time")
            if next_time is None:
                return reference if reference.get("first" if direction < 0 else "last") else None
            return self._frame_cache.get(next_time)
        exact = self._frame_cache.get(position)
        if exact is not None:
            return exact
        for time, frame in reversed(self._frame_cache.items()):
            epsilon = frame.get("epsilon", 1e-7)
            following = frame.get("next_time")
            if (time <= position + epsilon and
                    (following is not None and position < following - epsilon
                     or following is None and frame.get("last"))):
                return frame
            if frame.get("first") and position < time:
                return frame
        return None

    def _needs_frame_prefetch(self, reference):
        for field, edge, count in (("previous_time", "first", 6), ("next_time", "last", 10)):
            frame = reference
            for _ in range(count):
                if frame.get(edge):
                    break
                frame = self._frame_cache.get(frame.get(field))
                if frame is None:
                    return True
        return False

    def _track_frame_reader(self, worker):
        self._frame_reader_workers.add(worker)
        worker.finished.connect(self._on_frame_reader_finished)
        _retain_worker(worker)

    @Slot()
    def _on_frame_reader_finished(self):
        worker = self.sender()
        self._frame_reader_workers.discard(worker)
        if self._frame_worker is worker:
            self._frame_worker = None
        if self._prefetch_worker is worker:
            self._prefetch_worker = None
        if self._closed:
            return
        if self._pending_frame_request is not None:
            self._launch_pending_frame_request()
        elif self._selection_ready and not self._playing and not self._is_wave_seek_dragging():
            self._prefetch_timer.start()

    def _cancel_frame_request(self):
        self._pending_frame_request = None
        self._mpv_pending_frame = None
        if self._mpv_video is not None:
            self._mpv_video.cancel_frame_request()
        if self._frame_worker is not None:
            self._frame_worker.cancel()
            self._frame_worker = None

    def _prefetch_frames(self):
        if self._mpv_video is not None:
            # O MPV conserva o decodificador; não abre FFmpeg em paralelo.
            return
        if (self._closed or self._playing or self._frame_worker is not None
                or self._prefetch_worker is not None or self._seek_timer.isActive()
                or self._frame_reader_workers or self._pending_frame_request is not None
                or self._is_wave_seek_dragging()):
            return
        reference = self._frame_cache.get(self._preview_frame_time)
        if reference is None or not self._needs_frame_prefetch(reference):
            return
        if self._prefetch_failed_at is not None and abs(reference["time"] - self._prefetch_failed_at) < 0.5:
            return
        worker = FramePrefetchWorker(self.file_path, reference, tuple(self._frame_cache))
        self._prefetch_worker = worker
        self._track_frame_reader(worker)
        worker.ready.connect(lambda result: self._on_prefetch_ready(worker, result))
        worker.failed.connect(lambda error: self._on_prefetch_failed(worker, error))
        worker.start()

    def _on_prefetch_ready(self, worker, result):
        if self._closed or self._prefetch_worker is not worker:
            return
        self._prefetch_worker = None
        for frame in result["frames"]:
            self._cache_frame(frame)
        pending = self._pending_cache_step
        self._pending_cache_step = None
        if pending is not None:
            if self._cached_frame(*pending) is None:
                self._prefetch_failed_at = worker.position
            self._start_frame_request(*pending)
            return
        reference = self._frame_cache.get(self._preview_frame_time)
        if (reference is not None and self._needs_frame_prefetch(reference)
                and not any(frame.get("image") is not None for frame in result["frames"])):
            self._prefetch_failed_at = worker.position
        self._prefetch_timer.start()

    def _on_prefetch_failed(self, worker, error="Falha ao preparar os quadros próximos"):
        if self._closed or self._prefetch_worker is not worker:
            return
        report_temporal_failure(self, "Preparação dos quadros próximos", error,
                                position=worker.position)
        self._prefetch_worker = None
        self._prefetch_failed_at = worker.position
        pending = self._pending_cache_step
        self._pending_cache_step = None
        if pending is not None:
            self._start_frame_request(*pending)

    def _cancel_prefetch(self):
        self._prefetch_timer.stop()
        self._pending_cache_step = None
        if self._prefetch_worker is not None:
            self._prefetch_worker.cancel()
            self._prefetch_worker = None

    def set_checkpoint_zoom_target(self, seconds):
        self._checkpoint_zoom_target = seconds

    def _clear_checkpoint_zoom(self):
        self._checkpoint_zoom_target = None

    def _zoom_at_selection(self, factor):
        checkpoint = self._checkpoint_zoom_target
        anchor = self._waveform_time() if checkpoint is None else checkpoint
        self.waveform.zoom(factor, anchor, smooth=True, center_anchor=checkpoint is not None)

    def _on_wave_navigation(self):
        # Navegar pela waveform não muda o tempo do vídeo; durante reprodução,
        # o cursor também não deve trazer a região arrastada de volta.
        self._wave_auto_follow = False

    def _set_navigation_pending_appearance(self, pending):
        pending = pending and self._preview_frame_time is not None
        for button in (self.btn_play, self.btn_use):
            button.set_pending_appearance(pending)

    def _frame_timecode_enabled(self):
        mode = getattr(self, "selection_mode", None)
        return mode is not None and mode.currentIndex() == 0 and self._frame_rate is not None

    def _format_player_time(self, seconds):
        if self._frame_timecode_enabled():
            return format_frame_time(seconds, self._frame_rate)
        return display_time(seconds)

    def _parse_player_time(self, text):
        if text.count(":") != 3:
            return _parse_time_text(text)
        seconds = parse_frame_time(text, self._frame_rate)
        if seconds is None:
            return None
        canonical = format_frame_time(seconds, self._frame_rate)
        if self._selection_ready and format_frame_time(self._selected_time, self._frame_rate) == canonical:
            return self._selected_time
        matches = [time for time in self._frame_cache
                   if format_frame_time(time, self._frame_rate) == canonical]
        if matches:
            return min(matches, key=lambda time: abs(time - seconds))
        if self.selection_mode.currentIndex() == 0 and seconds <= self._duration:
            # Aponta para dentro do quadro pedido; o worker confirma seu PTS
            # real, inclusive quando o contêiner arredonda sua base de tempo.
            return min(self._duration, seconds + 0.25 / float(self._frame_rate))
        return seconds

    def _update_time_input_hint(self):
        if self._frame_timecode_enabled():
            width = frame_digits(self._frame_rate)
            self.time_edit.setToolTip(_t("frame_time_input", frames="Q" * width,
                                        maximum=f"{nominal_frame_rate(self._frame_rate) - 1:0{width}d}"))
        else:
            self.time_edit.setToolTip("HH:MM:SS.mmm")
        text_width = self.time_edit.fontMetrics().horizontalAdvance(self._format_player_time(self._duration))
        self.time_edit.setFixedWidth(text_width + VideoTimeEdit.TEXT_PADDING + VideoTimeEdit.ARROW_WIDTH)

    def _on_video_metadata_changed(self):
        if self._closed or self._frame_rate_from_probe:
            return
        tracks = self.player.videoTracks()
        index = self._video_index if self._video_index is not None else self.player.activeVideoTrack()
        metadata = tracks[index] if 0 <= index < len(tracks) else self.player.metaData()
        rate = parse_frame_rate(metadata.value(QMediaMetaData.Key.VideoFrameRate))
        if rate is None or rate == self._frame_rate:
            return
        self._frame_rate = rate
        self._update_time_input_hint()
        self._display_position()

    def _waveform_time(self):
        # A agulha conserva o destino pendente com a rolagem automática desativada.
        if self._embedded and self._pending_seek_time is not None and not getattr(self, "_timeline_active", False):
            return self._pending_seek_time
        return self._wave_seek_target if self._wave_seek_target is not None else self._selected_time

    def _display_position(self):
        # O mouse controla a posição visual no clique ou arraste e até a
        # confirmação final. O tempo do corte continua sendo o quadro preciso.
        position = self._wave_seek_target if self._wave_seek_target is not None else self._selected_time
        self._update_timeline_time()
        if not self.time_edit.hasFocus() and not self._time_edit_dirty:
            text = self._format_player_time(position)
            if self.time_edit.text() != text:
                self.time_edit.setText(text)
        if not self.timeline.isSliderDown():
            # Mantém o destino visível enquanto o quadro preciso é carregado.
            timeline_position = (self._pending_seek_time if self._pending_seek_time is not None
                                 else self._selected_time)
            self.timeline.setValue(round(timeline_position * 1000))
        wave_position = self._waveform_time()
        self.waveform.set_position(wave_position, follow=self._wave_auto_follow)
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.set_position(wave_position)
        try:
            cut = self._selection_audio_cut(position)
            error = self._selection_cut_error(cut, position)
            cut_text = display_time(cut) if cut >= 0 else "-"
        except (TypeError, ValueError, KeyError):
            error = _t("changed_selection")
            cut_text = "-"
        self.waveform.set_selection_detail(f"{_t('audio_cut')}: {cut_text}")
        if not self._playing:
            self._sync_dubbed_audio()
        available = (self._selection_ready or
                     (not self._qt_error and (self._playing or self._pause_selection_pending)))
        self._update_use_button_state(available, error)
        if error:
            self.btn_use.set_pending_appearance(False)
            self._show_cut_error(error)

    def _timeline_can_keep_playing(self, target):
        """Keep the transport only if the current audio/loop can follow it."""
        return self._playing and self._loop_bounds() is None

    def _cancel_timeline_seek(self):
        self._timeline_seek_timer.stop()
        self._timeline_active = False
        self._timeline_target = None
        self._timeline_last_sent = None
        self._timeline_wait_frame = False

    def _begin_timeline_seek(self, target):
        self.selectionEdited.emit()
        if not self._timeline_can_keep_playing(target):
            self._pause_player()
        self._hide_timeline_preview()
        self._seek_timer.stop()
        self._mpv_scrubbing = False
        self._last_scrub_target = None
        self._accept_after_seek = False
        self._pause_selection_pending = False
        self._time_edit_dirty = False
        self._pending_frame_step = 0
        self._pending_seek_time = None
        self._wave_seek_target = None
        self._wave_auto_follow = True
        self._frame_generation += 1
        self._cancel_frame_request()
        self._cancel_prefetch()
        self._selection_ready = False
        self._timeline_active = True
        self._timeline_last_sent = None
        self._set_navigation_pending_appearance(not self._playing)

    def _on_timeline_moved(self, milliseconds):
        """Only the green player bar uses native preview/transport seeks."""
        if self._closed:
            return
        target = max(0.0, min(milliseconds / 1000.0, self._duration))
        if not self.timeline.isSliderDown():
            # Programmatic/keyboard moves retain the established precise path.
            self.seek_to(target)
            return
        if not self._timeline_active:
            self._begin_timeline_seek(target)
        elif self._playing and not self._timeline_can_keep_playing(target):
            # A jump outside the prepared adjusted audio or loop cannot play
            # the wrong audio. Switch to a paused preview and exact release.
            self._pause_player()
            self._begin_timeline_seek(target)
        self._timeline_target = target
        if not self._playing:
            self._pending_seek_time = target
            self._display_position()
        if not self._timeline_seek_timer.isActive():
            self._flush_timeline_seek()

    def _flush_timeline_seek(self):
        """Coalesce rapid movements; never run the precise frame worker here."""
        target = self._timeline_target
        if (self._closed or not self._timeline_active or target is None
                or target == self._timeline_last_sent):
            return
        if self._playing:
            self._timeline_last_sent = target
            self._timeline_wait_frame = True
            self._reference_audio_sync.reset()
            self._dubbed_audio_sync.reset()
            # MPV already tags seek generations and rejects stale samples.
            # Qt's native transport seek needs no separate FFprobe process.
            self._timeline_dispatch_target = target
            try:
                if self._mpv_video is not None:
                    self._sync_mpv_playback(force=True, position=target)
                self.player.setPosition(round(target * 1000))
                if self._playing:
                    self._sync_dubbed_audio(force=True)
            finally:
                self._timeline_dispatch_target = None
        elif self._mpv_video is not None:
            if self._video_index is not None and self._mpv_video.preview_seek(target):
                self._timeline_last_sent = target
        elif self._qt_ready and not self._qt_error:
            self._timeline_last_sent = target
            # Native Qt frame is a visual preview only. It never enters the
            # exact frame cache or changes _selection_ready.
            self.frame_view.accept_playback_frames = True
            self.player.setPosition(round(target * 1000))
        if self._timeline_active and self.timeline.isSliderDown():
            self._timeline_seek_timer.start()

    def _on_timeline_released(self):
        if self._closed or not self._timeline_active:
            return
        target = self._timeline_target
        if self._playing:
            self._flush_timeline_seek()
            # Keep waiting for the actual playback frame, not the requested
            # slider position, before updating the timestamp/needle.
            waiting = self._timeline_wait_frame and self._playing
            self._cancel_timeline_seek()
            self._timeline_wait_frame = waiting
            return
        self._cancel_timeline_seek()
        if target is not None:
            # Existing exact selection pipeline, including VFR PTS checks.
            self.seek_to(target)
            if self._seek_timer.isActive():
                self._seek_now()

    def _on_wave_seek_requested(self, seconds):
        self.seek_to(seconds, from_waveform=True)

    def _is_wave_seek_dragging(self):
        return (self.waveform.is_seek_dragging()
                or hasattr(self, "dual_waveform") and self.dual_waveform.lower.is_seek_dragging())

    def _on_wave_seek_finished(self):
        if self._closed:
            return
        if self._mpv_scrubbing:
            self._mpv_scrubbing = False
            self._last_scrub_target = None
            self._seek_now()
            return
        if self._selection_ready:
            self._wave_seek_target = None
            self._display_position()
            self._update_minimum_size()
            self._prefetch_timer.start()
        else:
            self._seek_now()

    def seek_to(self, seconds, *, from_playback=False, mark_edited=True, from_waveform=False,
                follow_waveform=True):
        if self._closed:
            return
        scrubbing = (from_waveform and self._mpv_video is not None
                     and self._is_wave_seek_dragging())
        if scrubbing and self._mpv_scrubbing:
            # Coalesce motion events: do not cancel workers, pause audio or
            # write diagnostic events for every pixel of the same gesture.
            target = max(0.0, min(float(seconds), self._duration))
            self._pending_seek_time = self._wave_seek_target = target
            if self.selection_mode.currentIndex() == 1:
                self._selected_time = target
            self._display_position()
            if not self._seek_timer.isActive():
                self._seek_timer.start(100)
            return
        self._mpv_scrubbing = scrubbing
        self._last_scrub_target = None
        self._diagnostic_action = f"Busca {'pela waveform' if from_waveform else 'no vídeo'}: {seconds!r} s"
        record_event("preview.seek", target=seconds, from_waveform=from_waveform,
                     file_path=self.file_path, dubbed_path=self.dubbed_path)
        if mark_edited:
            self.selectionEdited.emit()
        self._set_navigation_pending_appearance(True)
        self._pause_player()
        self._pause_selection_pending = from_playback
        self._wave_auto_follow = follow_waveform
        self._accept_after_seek = False
        self._time_edit_dirty = False
        self._pending_frame_step = 0
        self._pending_cache_step = None
        self._frame_generation += 1
        self._cancel_frame_request()
        self._cancel_prefetch()
        self._pending_seek_time = max(0.0, min(float(seconds), self._duration))
        # Mostra o destino imediatamente; o corte só muda após confirmar o quadro.
        self._wave_seek_target = self._pending_seek_time if from_waveform else None
        if self.selection_mode.currentIndex() == 1:
            self._selected_time = self._pending_seek_time
        self._selection_ready = False
        self._seek_timer.stop()
        if scrubbing:
            self._display_position()
            self._show_initial_frame_loading()
            self._seek_timer.start(100)
            return
        if self._cached_frame(self._pending_seek_time, 0) is not None:
            self._seek_now()
            return
        self._display_position()
        self._show_initial_frame_loading()
        if not self._is_wave_seek_dragging():
            self._update_minimum_size()
        self._seek_timer.start(130)

    def _seek_now(self):
        if self._closed:
            return
        self._seek_timer.stop()
        if self._mpv_scrubbing and self._mpv_video is not None and self._is_wave_seek_dragging():
            target = self._pending_seek_time
            if target is not None and target != self._last_scrub_target:
                cached = self._cached_frame(target, 0)
                if cached is not None and not self._mpv_video.preview_seek_pending():
                    # Display only; no selected timestamp or confirmation.
                    self._mpv_video.set_paused_image(cached["image"])
                    self._last_scrub_target = target
                elif self._video_index is None:
                    # A primeira seleção exata ainda precisa identificar a faixa de vídeo.
                    return
                elif self._mpv_video.preview_seek(target):
                    self._last_scrub_target = target
                else:
                    # The previous native seek is still in flight. Retain
                    # just the latest target until it can accept another.
                    self._seek_timer.start(100)
            return
        self._mpv_scrubbing = False
        self._last_scrub_target = None
        if self._selection_ready and self._pending_seek_time is None:
            return
        target = self._pending_seek_time if self._pending_seek_time is not None else self._selected_time
        if not getattr(self, "_reference_has_video", True):
            self._selected_time = target
            self._pending_seek_time = self._wave_seek_target = None
            self._selection_ready = True
            self._pause_selection_pending = False
            self._select_audio_track()
            self.player.setPosition(round(target * 1000))
            self._set_navigation_pending_appearance(False)
            self._display_position()
            if self._accept_after_seek:
                self._accept_after_seek = False
                self._use_point()
            return
        self._start_frame_request(target, 0)

    def _start_frame_request(self, position, direction):
        self._diagnostic_action = f"Leitura do quadro: {position!r} s; direção: {direction}"
        record_event("preview.frame", position=position, direction=direction)
        self._pause_player()
        self._cancel_frame_request()
        self._frame_generation += 1
        generation = self._frame_generation
        self._frame_direction = direction
        cached = self._cached_frame(position, direction)
        if cached is not None:
            self._on_frame_ready(generation, cached)
            return
        self._set_navigation_pending_appearance(True)
        self._selection_ready = False
        self._display_position()
        self._show_initial_frame_loading()
        if not self._is_wave_seek_dragging():
            self._update_minimum_size()
        if direction and position in self._frame_cache:
            # Um passo solicitado durante a preparação usa o mesmo lote em
            # andamento, em vez de cancelá-lo e reiniciar a decodificação.
            self._prefetch_frames()
            if self._prefetch_worker is not None:
                self._pending_cache_step = (position, direction)
                return
        self._cancel_prefetch()
        self._pending_frame_request = (generation, position, direction, None)
        self._launch_pending_frame_request()

    def _launch_pending_frame_request(self):
        # Uma leitura cancelada ainda pode estar encerrando o FFmpeg e suas
        # pipes. finished libera a fila; nunca espera pela thread na interface.
        if (self._closed or self._playing or self._time_edit_dirty
                or self._frame_reader_workers or self._seek_timer.isActive()
                or self._pending_frame_request is None):
            return
        generation, position, direction, expected = self._pending_frame_request
        self._pending_frame_request = None
        if generation != self._frame_generation:
            return
        use_mpv = self._mpv_video is not None and expected is None
        worker_class = MpvFrameInfoWorker if use_mpv else FramePreviewWorker
        worker = worker_class(self.file_path, position, direction)
        self._frame_worker = worker
        self._track_frame_reader(worker)
        if expected is not None:
            worker.ready.connect(lambda result: self._on_recovered_mpv_frame(generation, expected, result))
        else:
            callback = self._on_mpv_frame_info if use_mpv else self._on_frame_ready
            worker.ready.connect(lambda result: callback(generation, result))
        worker.failed.connect(lambda error: self._on_frame_error(generation, error))
        worker.start()

    def _on_frame_ready(self, generation, result):
        if self._closed or generation != self._frame_generation:
            return
        self._frame_worker = None
        self._cache_frame(result)
        self._preview_frame_time = float(result["time"])
        self._video_index = result.get("video_index", self._video_index)
        rate = parse_frame_rate(result.get("frame_rate"))
        if rate is not None:
            self._frame_rate = rate
            self._frame_rate_from_probe = True
            self._update_time_input_hint()
        self._select_audio_track()
        if self._pending_frame_step:
            direction = self._pending_frame_step
            self._pending_frame_step = 0
            if not result.get("first" if direction < 0 else "last", False):
                # Resolve o quadro atual apenas como referência interna; mostra
                # uma única posição quando o quadro anterior/próximo estiver pronto.
                self._start_frame_request(self._preview_frame_time, direction)
                return
        self._pending_seek_time = None
        if not self._is_wave_seek_dragging():
            self._wave_seek_target = None
        if self.selection_mode.currentIndex() == 0:
            self._selected_time = self._preview_frame_time
        self.frame_view.set_image(result["image"])
        if self._mpv_video is not None:
            self._mpv_video.set_paused_image(result["image"])
            self.video_stack.setCurrentWidget(self._mpv_video)
        else:
            self.video_stack.setCurrentWidget(self.frame_view)
        self._selection_ready = True
        self._pause_selection_pending = False
        self._time_edit_dirty = False
        self.btn_play.setEnabled(self._qt_ready and not self._qt_error)
        self.time_edit.setText(self._format_player_time(self._selected_time))
        self.status.setText(self._mpv_notice)
        self._display_position()
        if not self._is_wave_seek_dragging():
            self._update_minimum_size()
        if self._accept_after_seek:
            self._accept_after_seek = False
            self._use_point()
        self._set_navigation_pending_appearance(False)
        if not self._closed and not self._is_wave_seek_dragging():
            self._prefetch_timer.start()

    def _on_frame_error(self, generation, error):
        if self._closed or generation != self._frame_generation:
            return
        report_temporal_failure(self, "Leitura do quadro", error,
                                position=self._pending_seek_time)
        self._frame_worker = None
        self._pause_selection_pending = False
        self._accept_after_seek = False
        self._pending_frame_step = 0
        self.status.setText(_t("frame_error", error=error))
        self._selection_ready = False
        self._pending_seek_time = None
        self._wave_seek_target = None
        self._update_use_button_state()
        self._set_navigation_pending_appearance(False)
        self._update_minimum_size()

    def _show_initial_frame_loading(self):
        # Depois da primeira imagem, mantém a descrição do quadro ainda
        # exibido até o próximo ficar pronto, sem alternar avisos a cada seek.
        if self._preview_frame_time is None:
            self.status.setText(_t("selecting"))

    def step_selection(self, direction):
        """Cada passo segue o modo escolhido, sem trocar a seleção de modo."""
        if self.selection_mode.currentIndex() == 0:
            self.step_frame(direction)
            return
        if self._closed or self._time_edit_dirty:
            return
        position = self._playback_position_ms() / 1000.0 if self._playing else self._selected_time
        target = max(0.0, min(self._duration, position + (0.001 if direction > 0 else -0.001)))
        cached = self._cached_frame(target, 0)
        self.seek_to(target)
        if cached is not None:
            # Dentro do mesmo quadro, atualizar o tempo não exige decodificar.
            self._seek_now()

    def step_frame(self, direction):
        if (self._closed or getattr(self, "_timeline_active", False)
                or self._mpv_scrubbing or self._mpv_pending_frame is not None
                or self._frame_worker is not None or self._seek_timer.isActive()
                or self._pending_cache_step is not None or self._pending_frame_request is not None):
            return
        self.selectionEdited.emit()
        was_playing = self._playing
        self._wave_auto_follow = True
        position = self._playback_position_ms() / 1000.0 if was_playing else self._selected_time
        self._pause_player()
        if was_playing:
            self._pending_frame_step = direction
            self._start_frame_request(position, 0)
        else:
            reference = self._preview_frame_time if self._preview_frame_time is not None else self._selected_time
            self._start_frame_request(reference, direction)

    def _step_time_input(self, direction, section):
        """As setas editam o campo; Ir/Enter conserva a navegação existente."""
        if self._closed or not 0 <= section <= 3:
            return
        seconds = self._parse_player_time(self.time_edit.text())
        if seconds is None or not math.isfinite(seconds):
            self.status.setText(_t("invalid_frame_time") if self._frame_timecode_enabled()
                                else _t("invalid_time"))
            return
        if self._frame_timecode_enabled():
            rate = self._frame_rate
            nominal = nominal_frame_rate(rate)
            units = round(seconds * float(rate))
            step = (3600 * nominal, 60 * nominal, nominal, 1)[section]
            maximum = math.floor(self._duration * float(rate))
            target = max(0, min(maximum, units + direction * step))
            text = format_frame_time(target / rate, rate)
        else:
            units = round(seconds * 1000)
            step = (3600000, 60000, 1000, 1)[section]
            maximum = math.floor(self._duration * 1000)
            target = max(0, min(maximum, units + direction * step))
            text = display_time(target / 1000)
        if text != self.time_edit.text():
            self.time_edit.setText(text)
            self.time_edit.textEdited.emit(text)
        self.time_edit.setFocus(Qt.FocusReason.OtherFocusReason)
        self.time_edit.select_section(section)

    def _go_to_time(self):
        # A formatação exibida não arredonda a posição real de um quadro
        # quando a pessoa apenas confirma o tempo que já está no campo.
        seconds = (self._selected_time
                   if not self._time_edit_dirty and self.time_edit.text() == self._format_player_time(self._selected_time)
                   else self._parse_player_time(self.time_edit.text()))
        if seconds is None or not math.isfinite(seconds):
            self.status.setText(_t("invalid_frame_time") if self._frame_timecode_enabled()
                                else _t("invalid_time"))
            return
        if seconds < 0 or seconds > self._duration:
            self.status.setText(_t("outside_video"))
            return
        self.seek_to(seconds)

    def _on_selection_mode_changed(self, index):
        self._settings.setValue(self.SELECTION_MODE_SETTING,
                                "timestamp" if index == 1 else "frame")
        target = self._pending_seek_time if self._pending_seek_time is not None else self._selected_time
        self._update_navigation_mode()
        if self._time_edit_dirty:
            self._go_to_time()
        else:
            self.seek_to(target)

    def _update_navigation_mode(self):
        timestamp = self.selection_mode.currentIndex() == 1
        self.selection_mode.setToolTip(_t("timestamp_hint" if timestamp else "frame_hint"))
        self._update_time_input_hint()
        self.waveform.set_seek_confirmation_required(not timestamp)
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.lower.set_seek_confirmation_required(not timestamp)
        for button, action in ((self.btn_previous, "previous"), (self.btn_next, "next")):
            button.set_control_action(action + "_timestamp" if timestamp else action,
                                      _t(action + ("_timestamp_tip" if timestamp else "_frame_tip")))
        if self.wave_status.text() in (_t("wave_hint"), _t("wave_hint_timestamp")):
            self.wave_status.setText(_t("wave_hint_timestamp" if timestamp else "wave_hint"))

    def _loop_bounds(self):
        if not self.btn_loop.isChecked():
            return None
        selection = self.waveform.loop_range()
        if selection is None:
            return None
        start, end = (round(time * 1000) for time in selection)
        return (start, end) if end > start else None

    def _on_loop_toggled(self, enabled):
        self._loop_seek_bounds = None
        self.waveform.set_loop_enabled(enabled)
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.lower.set_loop_enabled(enabled)
        if enabled:
            self.show_waveform.setChecked(True)
        elif self._playing:
            # Reinicia a reprodução na mesma posição para descartar os ciclos
            # que o backend preparou enquanto a repetição nativa estava ativa.
            position = self._playback_position_ms()
            self._loop_restarting = True
            try:
                self.player.stop()
                self.player.setLoops(QMediaPlayer.Loops.Once)
                self.player.setPosition(round(position))
                self.player.play()
                self._sync_mpv_playback(force=True, position=position / 1000.0)
                self._sync_dubbed_audio(force=True)
            finally:
                self._loop_restarting = False
        self._update_loop_ui()

    def _update_loop_ui(self, *args):
        enabled = self.btn_loop.isChecked()
        selection = self.waveform.loop_range() if enabled else None
        description = (_t("loop_range", start=display_time(selection[0]), end=display_time(selection[1]))
                       if selection is not None else _t("loop_hint"))
        self.btn_loop.setToolTip(_t("loop_tip") + ("\n" + description if enabled else ""))
        self.btn_loop.setAccessibleName(description if enabled else _t("loop"))
        if enabled or self.wave_status.text().startswith(_t("loop") + ":"):
            self.wave_status.setText(description if enabled else
                                     _t("wave_hint_timestamp" if self.selection_mode.currentIndex() == 1 else "wave_hint"))
        self.player.setLoops(QMediaPlayer.Loops.Infinite if self._mpv_video is None and self._loop_bounds() is not None
                             else QMediaPlayer.Loops.Once)
        if self._playing and self._loop_bounds() is not None:
            self._loop_timer.start()
        else:
            self._loop_timer.stop()
            self._loop_restart_timer.stop()

    def _on_loop_selection_started(self):
        if self._playing:
            self.seek_to(self._playback_position_ms() / 1000.0, from_playback=True, mark_edited=False)

    def _loop_seek_is_pending(self):
        bounds = self._loop_seek_bounds
        if bounds is None:
            return False
        if bounds != self._loop_bounds():
            self._loop_seek_bounds = None
            return False
        # A posição anterior pode continuar sendo informada enquanto o backend
        # busca A. Repetir o seek a cada tick interrompe essa preparação.
        if self._mpv_video is not None:
            # O MPV zera esse relógio durante o seek. Uma amostra nova confirma
            # a busca mesmo se um loop muito curto já chegou ao ponto B.
            position = self._mpv_video.transport_time()
            if position is None or not math.isfinite(position):
                return True
        elif (not self._loop_seek_confirmed
              and not bounds[0] <= self.player.position() < bounds[1]):
            return True
        self._loop_seek_bounds = None
        return False

    def _check_loop_boundary(self):
        if self._closed or not self._playing or self._loop_restarting:
            return False
        if self._loop_restart_timer.isActive():
            return True
        if self._loop_seek_is_pending():
            return True
        bounds = self._loop_bounds()
        if bounds is not None and not bounds[0] <= self._playback_position_ms() < bounds[1]:
            self._loop_restart_timer.start()
            return True
        return False

    def _restart_loop(self):
        bounds = self._loop_bounds()
        if (self._closed or not self._playing or self._loop_restarting or bounds is None
                or self._loop_seek_is_pending()):
            return
        self._loop_restarting = True
        try:
            self._selected_time = bounds[0] / 1000.0
            if (self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia
                    or self.player.playbackState() == QMediaPlayer.PlaybackState.StoppedState):
                self.player.stop()
            self._loop_seek_bounds = bounds
            self._loop_seek_confirmed = False
            self.player.setPosition(bounds[0])
            self._pause_requests.discard(self.player)
            self.player.play()
            self._sync_mpv_playback(force=True, position=bounds[0] / 1000.0)
            self._sync_dubbed_audio(force=True)
            self._display_position()
        finally:
            self._loop_restarting = False

    def _on_time_edited(self, text):
        self._mpv_scrubbing = False
        self._last_scrub_target = None
        self.selectionEdited.emit()
        self._set_navigation_pending_appearance(False)
        self._pause_player()
        self._cancel_prefetch()
        self._pause_selection_pending = False
        self._accept_after_seek = False
        self._time_edit_dirty = True
        self._pending_frame_step = 0
        self._pending_seek_time = None
        self._wave_seek_target = None
        self._selection_ready = False
        self._seek_timer.stop()
        self._frame_generation += 1
        self._cancel_frame_request()
        self._update_use_button_state()
        self.btn_play.setEnabled(False)

    def _pause_media_player(self, player, *, assume_playing=False):
        if (player not in self._pause_requests and
                (assume_playing or player.playbackState() == QMediaPlayer.PlaybackState.PlayingState)):
            # A confirmação do backend pode vir depois do próximo movimento.
            # Uma pausa já solicitada não precisa ser enviada novamente.
            self._pause_requests.add(player)
            player.pause()

    def _pause_player(self):
        if hasattr(self, "_timeline_seek_timer"):
            self._cancel_timeline_seek()
        self._reference_audio_sync.reset()
        self._dubbed_audio_sync.reset()
        was_playing = self._playing
        self._playing = False
        self._loop_seek_bounds = None
        self._mpv_audio_suspended = False
        self._mpv_suspended_players = []
        self._loop_timer.stop()
        self._loop_restart_timer.stop()
        self._mpv_sync_timer.stop()
        self._audio_session_timer.stop()
        if self._mpv_video is not None:
            self._mpv_video.pause()
        self.frame_view.accept_playback_frames = False
        self._pause_media_player(self.player, assume_playing=was_playing)
        if self._dubbed_player is not None:
            self._pause_media_player(self._dubbed_player, assume_playing=was_playing)
        if was_playing:
            self._dubbed_seek_target = None
            self.dual_waveform.queue(continuing=True)
        self.btn_play.set_control_action("play", _t("play"))

    def _toggle_play(self):
        record_event("preview.play.toggle", playing=self._playing, position=self._selected_time)
        if self._closed or not self._qt_ready or self._qt_error or self._time_edit_dirty:
            return
        self.selectionEdited.emit()
        if self._playing:
            position = self._playback_position_ms() / 1000.0
            self.seek_to(position, from_playback=True)
            return
        play_target = self._pending_seek_time if self._pending_seek_time is not None else self._selected_time
        self._cancel_timeline_seek()
        self._mpv_scrubbing = False
        self._last_scrub_target = None
        self._wave_auto_follow = True
        self._set_navigation_pending_appearance(False)
        self._cancel_prefetch()
        self._accept_after_seek = False
        self._pending_frame_step = 0
        self._pending_seek_time = None
        self._wave_seek_target = None
        self._seek_timer.stop()
        self._frame_generation += 1
        self._cancel_frame_request()
        self._selection_ready = False
        self._pause_selection_pending = False
        self._install_video_click_filters()
        self.frame_view.accept_playback_frames = True
        bounds = self._loop_bounds()
        if bounds is not None:
            self._selected_time = bounds[0] / 1000.0
            play_target = self._selected_time
            # Descarta os ciclos nativos preparados para a seleção anterior.
            # Pausar e mudar a posição conserva esses buffers em alguns players.
            self.player.stop()
        self.player.setLoops(QMediaPlayer.Loops.Infinite if self._mpv_video is None and bounds is not None
                             else QMediaPlayer.Loops.Once)
        self._loop_seek_bounds = bounds
        self._loop_seek_confirmed = False
        self.player.setPosition(round(play_target * 1000))
        self._select_audio_track()
        self._playing = True
        self.dual_waveform.stop_background()
        self._pause_requests.discard(self.player)
        self.player.play()
        if self._mpv_video is not None:
            self.video_stack.setCurrentWidget(self._mpv_video)
            self._sync_mpv_playback(force=True, position=play_target)
            self._mpv_sync_timer.start()
        if bounds is not None:
            self._loop_timer.start()
        self._sync_dubbed_audio(force=True)
        self._schedule_audio_session_restore()
        self.btn_play.set_control_action("pause", _t("pause"))
        self._display_position()

    def _on_player_position(self, milliseconds):
        if getattr(self, "_timeline_dispatch_target", None) is not None:
            return
        if (self._loop_seek_bounds is not None
                and self._loop_seek_bounds[0] <= milliseconds < self._loop_seek_bounds[1]):
            self._loop_seek_confirmed = True
        if not self._playing or self._closed:
            return
        if self._mpv_video is not None:
            return
        if self._check_loop_boundary():
            return
        if getattr(self, "_timeline_wait_frame", False):
            return
        self._sync_dubbed_audio()
        if self.selection_mode.currentIndex() == 0:
            return
        bounds = self._loop_bounds()
        if bounds is not None and not bounds[0] <= milliseconds < bounds[1]:
            return
        self._selected_time = min(self._duration, max(0.0, milliseconds / 1000.0))
        self.status.setText(self._mpv_notice)
        self._display_position()

    def _on_playback_frame(self, seconds):
        if getattr(self, "_timeline_dispatch_target", None) is not None:
            return
        if (self._closed or not self._playing
                or (self._mpv_video is None and self.selection_mode.currentIndex() != 0
                    and not getattr(self, "_timeline_wait_frame", False))):
            return
        if self._check_loop_boundary():
            return
        if self._mpv_video is not None:
            self._sync_dubbed_audio()
        bounds = self._loop_bounds()
        if bounds is not None and not bounds[0] / 1000.0 <= seconds < bounds[1] / 1000.0:
            return
        position = (self._playback_position_ms() / 1000.0
                    if self._mpv_video is not None and self.selection_mode.currentIndex() == 1
                    else seconds)
        self._timeline_wait_frame = False
        self._selected_time = min(self._duration, max(0.0, position))
        self.status.setText(self._mpv_notice)
        self._display_position()

    def _on_playback_state(self, state):
        if state != QMediaPlayer.PlaybackState.PlayingState:
            self._pause_requests.discard(self.player)
        if (self._closed or self._loop_restarting or self._loop_restart_timer.isActive()
                or self._loop_seek_bounds is not None):
            return
        if (self._mpv_video is not None and self._playing
                and (state == QMediaPlayer.PlaybackState.StoppedState
                     or self._mpv_audio_suspended)):
            # O fim da faixa de áudio Qt não determina o fim do vídeo MPV.
            return
        if state != QMediaPlayer.PlaybackState.PlayingState and self._playing:
            bounds = self._loop_bounds()
            if (state == QMediaPlayer.PlaybackState.StoppedState and bounds is not None
                    and (self.player.mediaStatus() == QMediaPlayer.MediaStatus.EndOfMedia
                         or self._playback_position_ms() >= bounds[1] - 1)):
                # O backend ainda pode emitir Stopped/EndOfMedia nesta rodada.
                # Reinicia depois deles, evitando que uma notificação antiga pause o loop.
                self._loop_restart_timer.start()
                return
            self.seek_to(self._playback_position_ms() / 1000.0, from_playback=True)

    def _on_duration(self, milliseconds):
        if self._closed or milliseconds <= 0:
            return
        # Alguns contêineres somam start_time à duração informada pelo probe.
        # O player fornece a duração navegável na régua relativa da reprodução.
        self._duration = milliseconds / 1000.0
        self._update_timeline_time()
        self.timeline.setRange(0, milliseconds)
        self.waveform.set_duration(self._duration)
        self.dual_waveform.lower.set_duration(self._duration)
        if self._selected_time > self._duration:
            self.seek_to(self._duration)

    def _on_media_status(self, status):
        if self._closed:
            return
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._qt_ready = True
            self.btn_play.setEnabled(not self._qt_error and not self._time_edit_dirty)
            self._select_audio_track()
        elif status == QMediaPlayer.MediaStatus.EndOfMedia and self._playing:
            if self._mpv_video is not None:
                return
            if (self._loop_bounds() is not None and not self._loop_restarting
                    and self._loop_seek_bounds is None):
                self._loop_restart_timer.start()

    def _on_player_error(self, error, message):
        if self._closed:
            return
        report_temporal_failure(self, "Player de referência", f"{error}: {message}")
        self._qt_error = True
        self._cancel_timeline_seek()
        self._playing = False
        self._loop_seek_bounds = None
        self._loop_timer.stop()
        self._loop_restart_timer.stop()
        self._mpv_sync_timer.stop()
        self._audio_session_timer.stop()
        if self._mpv_video is not None:
            self._mpv_video.pause()
        if self._dubbed_player is not None:
            self._dubbed_player.pause()
        self._pause_selection_pending = False
        self.frame_view.accept_playback_frames = False
        self.btn_play.setEnabled(False)
        self.btn_play.set_control_action("play", _t("play"))
        self.status.setText(_t("player_error", error=message))
        self._set_navigation_pending_appearance(False)
        self._display_position()
        self._update_minimum_size()

    @Slot()
    def _follow_default_audio_output(self):
        """Segue a saída padrão com as mesmas APIs Qt em todos os sistemas."""
        if self._closed:
            return
        device = QMediaDevices.defaultAudioOutput()
        if device.isNull():
            # A remoção de um fone pode deixar o sistema sem saída por um
            # instante. Aguarda a próxima notificação sem parar o vídeo.
            self._audio_output_unavailable = True
            self._audio_session_timer.stop()
            return
        output = self.audio_output
        if output.device().id() != device.id():
            output.setDevice(device)
        elif self._audio_output_unavailable:
            # Ao reconectar o mesmo dispositivo, setDevice pode não emitir
            # deviceChanged. Reabre somente o áudio, mantendo volume e mute.
            active_player = self._active_audio_player()
            active_player.setAudioOutput(None)
            replacement = QAudioOutput(device, self)
            replacement.setVolume(output.volume())
            replacement.setMuted(output.isMuted())
            self.audio_output = replacement
            active_player.setAudioOutput(replacement)
            output.deleteLater()
        else:
            return
        self._audio_output_unavailable = False
        self._schedule_audio_session_restore()

    def _schedule_audio_session_restore(self):
        if sys.platform == "win32" and self._playing and not self._audio_output_unavailable:
            self._audio_session_timer.start()

    @Slot()
    def _restore_audio_session(self):
        # O Qt pode começar a tocar antes de o mixer criar a sessão da saída.
        if self._closed or not self._playing or self._audio_output_unavailable:
            self._audio_session_timer.stop()
            return
        output = self.audio_output
        if (self._active_audio_player().audioOutput() is output
                and restore_windows_audio_session(bytes(output.device().id()))):
            self._audio_session_timer.stop()

    def _select_audio_track(self):
        if not self._closed and self._mpv_video is not None:
            # O áudio Qt conserva volume, medidor e seleção de dublagem.
            # Desliga a decodificação de vídeo duplicada neste backend.
            if self.player.activeVideoTrack() != -1:
                self.player.setActiveVideoTrack(-1)
            if self._video_index is not None:
                self._mpv_video.select_video_track(self._video_index)
        elif (not self._closed and self._video_index is not None
                and len(self.player.videoTracks()) > self._video_index
                and self.player.activeVideoTrack() != self._video_index):
            self.player.setActiveVideoTrack(self._video_index)
        if (not self._closed and len(self.player.audioTracks()) > self.audio_index
                and self.player.activeAudioTrack() != self.audio_index):
            self.player.setActiveAudioTrack(self.audio_index)

    def _active_audio_player(self):
        if self.audio_source.currentIndex() == 1 and self._dubbed_player is not None:
            return self._dubbed_player
        return self.player

    def _ensure_dubbed_player(self):
        if self._dubbed_player is None:
            self._dubbed_player = QMediaPlayer(self)
            self._dubbed_player.tracksChanged.connect(self._select_dubbed_track)
            self._dubbed_player.mediaStatusChanged.connect(self._on_dubbed_media_status)
            self._dubbed_player.durationChanged.connect(self._on_dubbed_duration)
            self._dubbed_player.errorOccurred.connect(self._on_dubbed_player_error)
        if not self._dubbed_bounds_ready and self._dubbed_info_worker is None:
            worker = AudioPreviewInfoWorker(self.dubbed_path, self.dubbed_audio_index)
            self._dubbed_info_worker = worker
            _retain_worker(worker)
            worker.ready.connect(lambda result: self._on_dubbed_info_ready(worker, result))
            worker.failed.connect(lambda error: self._on_dubbed_info_error(worker, error))
            worker.start()
        return self._dubbed_player

    def _on_dubbed_info_ready(self, worker, result):
        if self._closed or self._dubbed_info_worker is not worker:
            return
        self._dubbed_info_worker = None
        if result["duration"] > 0:
            self._dubbed_duration = float(result["duration"])
        self._dubbed_bounds_ready = True
        self._sync_dubbed_audio(force=True)

    def _on_dubbed_info_error(self, worker, error):
        if self._closed or self._dubbed_info_worker is not worker:
            return
        self._dubbed_info_worker = None
        self._on_dubbed_player_error(None, error, operation="Leitura das informações da dublagem")

    def _select_dubbed_track(self):
        if self._closed or self._dubbed_player is None:
            return
        # O arquivo da dublagem pode conter vídeo; somente seu áudio é usado.
        self._dubbed_player.setActiveVideoTrack(-1)
        if len(self._dubbed_player.audioTracks()) > self.dubbed_audio_index:
            self._dubbed_player.setActiveAudioTrack(self.dubbed_audio_index)

    def _on_dubbed_duration(self, milliseconds):
        if (not self._closed and not self._dubbed_bounds_ready
                and self._dubbed_duration <= 0 and milliseconds > 0):
            self._dubbed_duration = milliseconds / 1000.0

    def _on_dubbed_media_status(self, status):
        if self._closed:
            return
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            was_ready = self._dubbed_ready
            self._dubbed_ready = True
            self._select_dubbed_track()
            self._sync_dubbed_audio(force=not was_ready)

    def _on_dubbed_player_error(self, error, message, *, operation="Player da dublagem"):
        if not self._closed:
            report_temporal_failure(self, operation, f"{error}: {message}")
        if not self._closed and self.audio_source.currentIndex() == 1:
            self._dubbed_ready = False
            self.status.setText(_t("dubbed_player_error", error=message))

    def _sync_dubbed_audio(self, *, force=False):
        if self._mpv_video is not None and self._mpv_audio_suspended:
            return
        if (self._closed or self.audio_source.currentIndex() != 1
                or self._dubbed_player is None or not self._dubbed_ready or not self._dubbed_bounds_ready):
            return
        if (not force and not self._playing
                and (self._is_wave_seek_dragging() or not self._selection_ready)):
            return
        if self._loop_seek_bounds is not None:
            if not force:
                return
            video_time = self._loop_seek_bounds[0] / 1000.0
        else:
            video_time = self._playback_position_ms() / 1000.0 if self._playing else self._selected_time
        source_time = video_time - self._dubbed_waveform_offset()
        target = round(max(0.0, min(self._dubbed_duration, source_time)) * 1000)
        player = self._dubbed_player
        if ((force or self._playing or target != self._dubbed_seek_target)
                and self._dubbed_audio_sync.should_seek(
                    target, player.position(), playing=self._playing, force=force)):
            self._dubbed_seek_target = target
            player.setPosition(target)
        if self._playing and 0.0 <= source_time < self._dubbed_duration:
            if player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
                self._pause_requests.discard(player)
                player.play()
        elif player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._pause_media_player(player)

    def _on_audio_source_changed(self, index):
        if self._closed:
            return
        record_event("preview.audio_source", index=index)
        self._dubbed_seek_target = None
        self._reference_audio_sync.reset()
        self._dubbed_audio_sync.reset()
        if index == 1:
            dubbed_player = self._ensure_dubbed_player()
            self.audio_meter.set_player(dubbed_player)
            self.player.setAudioOutput(None)
            dubbed_player.setAudioOutput(self.audio_output)
            if dubbed_player.source().isEmpty():
                dubbed_player.setSource(QUrl.fromLocalFile(self.dubbed_path))
            self._sync_dubbed_audio(force=True)
        else:
            self.audio_meter.set_player(self.player)
            if self._dubbed_player is not None:
                self._dubbed_player.stop()
                self._dubbed_player.setAudioOutput(None)
            self.player.setAudioOutput(self.audio_output)
            self._sync_reference_audio(force=True)
        self._schedule_audio_session_restore()
        self.dual_waveform.refresh()
        self.wave_status.setText(_t("wave_hint_timestamp"
                                    if self.selection_mode.currentIndex() == 1 else "wave_hint"))
        self._update_navigation_mode()
        self._queue_waveform()

    def _set_waveform_layout_visible(self, visible, *, remember_sizes=True):
        sizes = self.preview_splitter.sizes()
        if not visible and remember_sizes:
            self._waveform_split_sizes = list(sizes)
        self.wave_panel.setVisible(visible)
        for control in (self.wave_footer, self.wave_status):
            control.setVisible(visible and not (self._embedded and control is self.wave_status))
        for button in (self.btn_zoom_out, self.btn_zoom_in):
            button.show()
            button.setEnabled(visible)
        if self.btn_pause_magnet is not None:
            self.btn_pause_magnet.setEnabled(visible)
        self.wave_region.layout().invalidate()
        self.wave_region.layout().activate()
        if visible:
            self.wave_region.setMaximumHeight(self._wave_region_max_height)
            if self._waveform_split_sizes:
                restored = list(self._waveform_split_sizes)
                if self._embedded:
                    restored[0] = sizes[0]
                self.preview_splitter.setSizes(restored)
        else:
            # Sem waveform, esta seção conserva apenas os controles de
            # reprodução. A janela individual devolve a folga ao vídeo.
            height = self.wave_region.minimumSizeHint().height()
            self.wave_region.setMaximumHeight(height)
            if not self._embedded:
                sizes = self.preview_splitter.sizes()
                sizes[0] += max(0, sizes[1] - height)
            sizes[1] = height
            self.preview_splitter.setSizes(sizes)

    def preferred_waveform_visibility(self):
        return str(self._settings.value(self.WAVEFORM_SETTING, True)).lower() in ("true", "1", "yes")

    def set_layout_waveform_visibility(self, visible):
        self._applying_layout_waveform_visibility = True
        try:
            self.show_waveform.setChecked(visible)
        finally:
            self._applying_layout_waveform_visibility = False

    def _toggle_waveform(self, visible):
        self._set_waveform_layout_visible(visible)
        if not self._applying_layout_waveform_visibility:
            self._settings.setValue(self.WAVEFORM_SETTING, visible)
        if visible:
            self._wave_failed_starts.clear()
            self._wave_errors.clear()
            for lane in self.dual_waveform.lanes:
                lane.retry()
            self.dual_waveform.refresh_splices()
            self._queue_waveform()
        else:
            self._wave_timer.stop()
            self._cancel_wave_request()
        self._update_minimum_size()

    def _queue_waveform(self, *args):
        if not self._closed and self.show_waveform.isChecked():
            self._wave_timer.start(self.WAVE_DEBOUNCE_MS)

    def prepare_initial_waveform(self):
        """Inicia a leitura inicial em segundo plano, sem esperar o debounce."""
        if self._closed or not self.show_waveform.isChecked():
            return
        self._wave_timer.stop()
        self._load_next_wave_chunk()

    def _cancel_wave_request(self):
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.cancel()
        if self._wave_worker is not None:
            self._wave_worker.cancel()
            self._wave_worker = None
        self._wave_start = None

    @Slot()
    def _on_wave_reader_finished(self):
        worker = self.sender()
        if self._wave_reader_worker is not worker:
            return
        self._wave_reader_worker = None
        if self._wave_worker is worker:
            self._wave_worker = None
            self._wave_start = None
        if not self._closed and self.show_waveform.isChecked():
            self._wave_timer.start()

    def _load_next_wave_chunk(self):
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.load()
            return
        if self._closed or not self.show_waveform.isChecked():
            return
        start, end = self.waveform.visible_range()
        missing = self.waveform.missing_chunks(start, end, self.WAVE_CHUNK_SECONDS)
        needed = [value for value in missing if value not in self._wave_failed_starts]
        if self._wave_worker is not None:
            if self._wave_start in needed:
                return
            self._cancel_wave_request()
        if self._wave_reader_worker is not None:
            return
        if not needed:
            failed = next((value for value in missing if value in self._wave_errors), None)
            if failed is not None:
                message = _t("wave_error", error=self._wave_errors[failed])
                self.wave_status.setText(message)
                self.waveform.set_message(message)
            else:
                self.wave_status.setText(_t("wave_hint_timestamp"
                                            if self.selection_mode.currentIndex() == 1 else "wave_hint"))
                self.waveform.set_message("")
            self._update_minimum_size()
            return
        chunk_start = min(needed, key=lambda value: abs(value + self.WAVE_CHUNK_SECONDS / 2 - self._selected_time))
        duration = min(self.WAVE_CHUNK_SECONDS, self._duration - chunk_start)
        if duration <= 0:
            return
        worker = self._create_waveform_worker(chunk_start, duration)
        if worker is None:
            return
        self._wave_worker = worker
        self._wave_reader_worker = worker
        self._wave_start = chunk_start
        # A região sem dados já mostra o carregamento dentro da waveform.
        # As instruções abaixo permanecem estáveis durante a preparação.
        worker.finished.connect(self._on_wave_reader_finished)
        _retain_worker(worker)
        worker.ready.connect(lambda result: self._on_wave_ready(worker, result))
        worker.failed.connect(lambda error: self._on_wave_error(worker, chunk_start, error))
        worker.start()

    def _create_waveform_worker(self, chunk_start, duration):
        if self.audio_source.currentIndex() == 1:
            return AlignedWaveformPreviewWorker(
                self.dubbed_path, self.dubbed_audio_index, chunk_start, duration,
                self._dubbed_waveform_offset(),
            )
        return WaveformPreviewWorker(self.file_path, self.audio_index, chunk_start, duration)

    def _on_wave_ready(self, worker, result):
        if self._closed or self._wave_worker is not worker or not self.show_waveform.isChecked():
            return
        self._wave_worker = None
        self._wave_start = None
        self.waveform.add_chunk(result)
        self._wave_timer.start()

    def _on_wave_error(self, worker, start, error):
        if self._closed or self._wave_worker is not worker:
            return
        report_temporal_failure(self, "Leitura da waveform", error, position=start)
        self._wave_worker = None
        self._wave_start = None
        self._wave_failed_starts.add(start)
        self._wave_errors[start] = error
        self.wave_status.setText(_t("wave_error", error=error))
        self._update_minimum_size()
        self._wave_timer.start()

    def _use_point(self):
        if getattr(self, "_timeline_active", False):
            return
        if self._playing:
            position = self._playback_position_ms() / 1000.0
            self.seek_to(position, from_playback=True)
            self._accept_after_seek = True
            return
        if self._pause_selection_pending and not self._selection_ready and not self._time_edit_dirty:
            # O botão continua estável ao pausar. A confirmação aguarda
            # o mesmo quadro preciso e a mesma validação já usados no corte.
            self._accept_after_seek = True
            return
        if not self._selection_ready or self._time_edit_dirty:
            return
        cut = self._selection_audio_cut(self._selected_time)
        error = self._selection_cut_error(cut, self._selected_time)
        if error:
            self._show_cut_error(error, confirmed=True)
            return
        self.audio_cut = cut
        if self._embedded:
            self.pointSelected.emit(cut, self._selection_checkpoint_time(self._selected_time))
        else:
            self.accept()

    def done(self, result):
        record_event("preview.close", result=result, file_path=self.file_path)
        self._finish_fullscreen_transition()
        if not self._closed:
            self._closed = True
            self._cancel_timeline_seek()
            self.audio_source.setCurrentIndex(0)
            self.audio_meter.shutdown()
            self._volume_tip_timer.stop()
            self._loop_timer.stop()
            self._loop_restart_timer.stop()
            self._mpv_sync_timer.stop()
            self._audio_session_timer.stop()
            if self._mpv_video is not None:
                self._mpv_video.shutdown()
                self._mpv_video = None
            set_mpv_tooltip_window(self.window(), False)
            self._mpv_pending_frame = None
            self._hide_timeline_preview()
            if self._thumbnail_reader is not None:
                self._thumbnail_reader.close()
            self._thumbnail_cache.clear()
            self._set_navigation_pending_appearance(False)
            self._media_devices.audioOutputsChanged.disconnect(self._follow_default_audio_output)
            self.frame_view.accept_playback_frames = False
            self.frame_view.release_frame()
            self._seek_timer.stop()
            self._wave_timer.stop()
            self.dual_waveform.cancel()
            self._pending_frame_request = None
            self._cancel_prefetch()
            self.player.stop()
            self.player.setAudioOutput(None)
            self.player.setSource(QUrl())
            if self._dubbed_player is not None:
                self._dubbed_player.stop()
                self._dubbed_player.setAudioOutput(None)
                self._dubbed_player.setSource(QUrl())
            for worker in (self._frame_worker, self._wave_worker, self._dubbed_info_worker,
                           self._chapter_worker):
                if worker is not None:
                    worker.cancel()
            self._frame_worker = None
            self._wave_worker = None
            self._wave_reader_worker = None
            self._frame_reader_workers.clear()
            self._dubbed_info_worker = None
            self._frame_cache.clear()
        super().done(result)
