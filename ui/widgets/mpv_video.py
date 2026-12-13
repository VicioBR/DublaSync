"""Vídeo opcional com uma libmpv externa, sem áudio nem dependência python-mpv.

As chamadas do cliente ficam em uma thread Qt; somente a render API usa a
thread da interface e seu contexto OpenGL. Callbacks nativos apenas emitem
sinais enfileirados. A DLL/biblioteca é carregada do caminho configurado.
"""

from __future__ import annotations

import ctypes as C
import json
import math
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, QRect, QSize, QThread, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QImage, QOpenGLContext, QPainter, QPalette, QSurfaceFormat
from PySide6.QtOpenGLWidgets import QOpenGLWidget

from utils.mpv_decoding import DecoderMonitor
from utils.mpv_settings import (load_mpv_library, validate_mpv_library,
                                ensure_mpv_runtime_available, block_mpv_runtime, mpv_restart_required,
                                MpvConfigurationError, MPV_CLIENT_OPTIONS)
from utils.crash_journal import record_event
from utils.mpv_texts import mtr


_FORMAT_FLAG = 3
_FORMAT_DOUBLE = 5
_CALLBACK = C.CFUNCTYPE(None, C.c_void_p)
_GET_PROC = C.CFUNCTYPE(C.c_void_p, C.c_void_p, C.c_char_p)
_LIVE_THREADS: set[QThread] = set()


def _frame_without_render_margins(image, display_size):
    """Separa o quadro das margens que o player criou na captura da janela."""
    if image.isNull() or display_size is None:
        return image
    try:
        width, height = int(display_size[0]), int(display_size[1])
    except (TypeError, ValueError, IndexError):
        return image
    if width <= 0 or height <= 0:
        return image
    size = QSize(width, height).scaled(image.size(), Qt.AspectRatioMode.KeepAspectRatio)
    size.setWidth(max(1, size.width()))
    size.setHeight(max(1, size.height()))
    frame = image.copy(QRect((image.width() - size.width()) // 2,
                             (image.height() - size.height()) // 2,
                             size.width(), size.height()))
    # A imagem passa a representar o vídeo, sem depender da escala da janela.
    frame.setDevicePixelRatio(1.0)
    return frame


@contextmanager
def _preserve_gl_context():
    """Devolve ao Qt o contexto, a superfície e os framebuffers anteriores."""
    previous_context = QOpenGLContext.currentContext()
    previous_surface = previous_context.surface() if previous_context is not None else None
    previous_draw_fbo = previous_read_fbo = None
    if previous_context is not None:
        functions = previous_context.functions()
        previous_draw_fbo = functions.glGetIntegerv(0x8CA6)  # GL_DRAW_FRAMEBUFFER_BINDING
        if previous_context.format().majorVersion() >= 3:
            previous_read_fbo = functions.glGetIntegerv(0x8CAA)  # GL_READ_FRAMEBUFFER_BINDING
    try:
        yield
    finally:
        current_context = QOpenGLContext.currentContext()
        if current_context is not None:
            current_context.doneCurrent()
        if previous_context is not None and previous_surface is not None:
            if previous_context.makeCurrent(previous_surface):
                # QOpenGLWidget.makeCurrent() também troca o framebuffer. Apenas
                # restaurar o contexto deixava a composição da janela no FBO do MPV.
                functions = previous_context.functions()
                if previous_read_fbo is not None:
                    functions.glBindFramebuffer(0x8CA9, previous_draw_fbo)  # GL_DRAW_FRAMEBUFFER
                    functions.glBindFramebuffer(0x8CA8, previous_read_fbo)  # GL_READ_FRAMEBUFFER
                else:
                    functions.glBindFramebuffer(0x8D40, previous_draw_fbo)  # GL_FRAMEBUFFER


def _retire_thread(thread):
    _LIVE_THREADS.discard(thread)
    thread.deleteLater()


class _Event(C.Structure):
    _fields_ = [("event_id", C.c_int), ("error", C.c_int),
                ("reply_userdata", C.c_uint64), ("data", C.c_void_p)]


class _EndFile(C.Structure):
    # Only read the original fields, available in all supported API versions.
    _fields_ = [("reason", C.c_int), ("error", C.c_int)]


class _RenderParam(C.Structure):
    _fields_ = [("type", C.c_int), ("data", C.c_void_p)]


class _GLInit(C.Structure):
    _fields_ = [("get_proc_address", _GET_PROC), ("get_proc_address_ctx", C.c_void_p)]


class _FBO(C.Structure):
    _fields_ = [("fbo", C.c_int), ("w", C.c_int), ("h", C.c_int),
                ("internal_format", C.c_int)]


def _ptr(value):
    return C.cast(C.pointer(value), C.c_void_p)


class _API:
    """Small binding to the public client.h / render.h / render_gl.h ABI."""

    def __init__(self, library):
        self.lib = library
        signatures = {
            "mpv_create": (C.c_void_p, []),
            "mpv_initialize": (C.c_int, [C.c_void_p]),
            "mpv_set_option_string": (C.c_int, [C.c_void_p, C.c_char_p, C.c_char_p]),
            "mpv_set_property_string": (C.c_int, [C.c_void_p, C.c_char_p, C.c_char_p]),
            "mpv_get_property": (C.c_int, [C.c_void_p, C.c_char_p, C.c_int, C.c_void_p]),
            "mpv_get_property_string": (C.c_void_p, [C.c_void_p, C.c_char_p]),
            "mpv_command": (C.c_int, [C.c_void_p, C.POINTER(C.c_char_p)]),
            "mpv_wait_event": (C.POINTER(_Event), [C.c_void_p, C.c_double]),
            "mpv_set_wakeup_callback": (None, [C.c_void_p, _CALLBACK, C.c_void_p]),
            "mpv_error_string": (C.c_char_p, [C.c_int]),
            "mpv_free": (None, [C.c_void_p]),
            "mpv_terminate_destroy": (None, [C.c_void_p]),
            "mpv_render_context_create": (C.c_int, [C.POINTER(C.c_void_p), C.c_void_p,
                                                     C.POINTER(_RenderParam)]),
            "mpv_render_context_set_update_callback": (None, [C.c_void_p, _CALLBACK, C.c_void_p]),
            "mpv_render_context_update": (C.c_uint64, [C.c_void_p]),
            "mpv_render_context_render": (C.c_int, [C.c_void_p, C.POINTER(_RenderParam)]),
            "mpv_render_context_report_swap": (None, [C.c_void_p]),
            "mpv_render_context_free": (None, [C.c_void_p]),
        }
        for name, (result, arguments) in signatures.items():
            function = getattr(library, name)
            function.restype, function.argtypes = result, arguments

    def check(self, result):
        if result < 0:
            message = self.lib.mpv_error_string(result)
            raise RuntimeError(message.decode("utf-8", "replace") if message else str(result))
        return result

    def command(self, handle, *arguments):
        encoded = [str(value).encode("utf-8") for value in arguments]
        values = (C.c_char_p * (len(encoded) + 1))(*encoded, None)
        self.check(self.lib.mpv_command(handle, values))

    def string(self, handle, property_name):
        address = self.lib.mpv_get_property_string(handle, property_name.encode("ascii"))
        if not address:
            return None
        try:
            return C.string_at(address).decode("utf-8", "replace")
        finally:
            self.lib.mpv_free(address)

    def value(self, handle, name, format_, type_):
        result = type_()
        error = self.lib.mpv_get_property(handle, name.encode("ascii"), format_, C.byref(result))
        return result.value if error >= 0 else None


class _Client(QObject):
    initialized = Signal(object, object)
    loaded = Signal()
    decoderChanged = Signal(str)
    restarted = Signal(int)
    sampled = Signal(int, int, object, bool, bool, int, bool, bool)
    failed = Signal(str)
    finished = Signal()
    _wakeup = Signal()

    def __init__(self, library_path, file_path):
        super().__init__()
        self.library_path, self.file_path = library_path, file_path
        self.api = None
        self.handle = None
        self._closed = False
        self._loaded = False
        self._decoder = DecoderMonitor()
        self._seek_token = 0
        self._ready_token = -1
        self._seek_started_token = None
        self._video_track = 0
        self._desired_pause = True
        self._deferred_seek = None
        self._wake_callback = _CALLBACK(self._native_wakeup)
        self._wakeup.connect(self.poll, Qt.ConnectionType.QueuedConnection)

    def _native_wakeup(self, _context):
        try:
            self._wakeup.emit()
        except RuntimeError:
            pass

    @Slot()
    def initialize(self):
        try:
            ensure_mpv_runtime_available()
            # Probe in the client thread, before importing native code into this process.
            validate_mpv_library(self.library_path)
            ensure_mpv_runtime_available()
            record_event("mpv.client.initialize.begin", library=self.library_path, file=self.file_path)
            self.api = _API(load_mpv_library(self.library_path))
            record_event("mpv.client.create.begin", library=self.library_path)
            self.handle = self.api.lib.mpv_create()
            if not self.handle:
                raise RuntimeError("mpv_create")
            # No user mpv config/scripts, external window, subtitles or audio.
            for name, value in MPV_CLIENT_OPTIONS.items():
                self.api.check(self.api.lib.mpv_set_option_string(
                    self.handle, name.encode("ascii"), value.encode("ascii")))
            record_event("mpv.client.options.end", library=self.library_path)
            self.api.check(self.api.lib.mpv_initialize(self.handle))
            self.api.lib.mpv_set_wakeup_callback(self.handle, self._wake_callback, None)
            record_event("mpv.client.initialize.end", library=self.library_path)
            self.initialized.emit(self.api, self.handle)
        except Exception as error:
            if self.api is not None:
                block_mpv_runtime("native client initialization failed")
            self.failed.emit(mtr("runtime_init_error", error=str(error)))
            self.shutdown()

    @Slot()
    def load(self):
        if self._closed or not self.handle:
            return
        try:
            record_event("mpv.file.load.begin", file=self.file_path)
            self.api.command(self.handle, "loadfile", self.file_path, "replace")
            record_event("mpv.file.load.end", file=self.file_path)
        except Exception as error:
            self.failed.emit(mtr("runtime_file_error", error=str(error)))

    @Slot()
    def poll(self):
        if self._closed or not self.handle:
            return
        # Each event's data belongs to mpv and expires on the next wait_event.
        for _ in range(256):
            pointer = self.api.lib.mpv_wait_event(self.handle, 0)
            if not pointer:
                break
            event = pointer.contents
            if event.event_id == 0:
                break
            if event.event_id == 8:  # MPV_EVENT_FILE_LOADED
                self._loaded = True
                self._apply_track()
                self.loaded.emit()
                if self._deferred_seek is not None:
                    target, token = self._deferred_seek
                    self._deferred_seek = None
                    self.seek(target, token)
                self.set_paused(self._desired_pause)
            elif event.event_id == 20:  # MPV_EVENT_SEEK
                self._seek_started_token = self._seek_token
            elif event.event_id == 21:  # MPV_EVENT_PLAYBACK_RESTART
                if self._seek_token == 0 or self._seek_started_token == self._seek_token:
                    self._ready_token = self._seek_token
                    self.restarted.emit(self._ready_token)
            elif event.event_id == 7 and event.data:
                end = C.cast(event.data, C.POINTER(_EndFile)).contents
                if end.reason == 4:
                    message = self.api.lib.mpv_error_string(end.error)
                    self.failed.emit(mtr("runtime_file_error", error=(
                        message.decode("utf-8", "replace") if message else str(end.error))))
            elif event.event_id == 1:
                self.failed.emit(mtr("runtime_file_error", error="mpv shutdown"))
                break
        else:
            self._wakeup.emit()

    @Slot(bool)
    def set_paused(self, paused):
        self._desired_pause = bool(paused)
        if self._closed or not self.handle:
            return
        try:
            self.api.check(self.api.lib.mpv_set_property_string(
                self.handle, b"pause", b"yes" if paused else b"no"))
        except Exception as error:
            self.failed.emit(mtr("runtime_file_error", error=str(error)))

    @Slot(float, int)
    def seek(self, seconds, token, *, exact=True):
        if self._closed or not self.handle:
            return
        if not self._loaded:
            self._deferred_seek = (seconds, token)
            return
        try:
            # Drain events belonging to the previous command before changing
            # its token. A restart without a subsequent SEEK is not completion
            # of this new request.
            self.poll()
            self._seek_token, self._ready_token = token, -1
            self._seek_started_token = None
            self.api.command(self.handle, "seek", f"{max(0.0, seconds):.9f}",
                             "absolute+exact" if exact else "absolute+keyframes")
        except Exception as error:
            self.failed.emit(mtr("runtime_file_error", error=str(error)))

    @Slot(float, int)
    def preview_seek(self, seconds, token):
        # Preview is only requested after FILE_LOADED. Never defer an
        # approximate seek over a subsequently queued exact request.
        if self._loaded:
            self.seek(seconds, token, exact=False)

    @Slot(int)
    def select_track(self, index):
        self._video_track = max(0, int(index))
        if self._loaded:
            self._apply_track()

    def _apply_track(self):
        try:
            tracks = json.loads(self.api.string(self.handle, "track-list") or "[]")
            videos = [track for track in tracks if track.get("type") == "video"]
            if self._video_track >= len(videos):
                raise ValueError(mtr("runtime_video_track_error"))
            self.api.check(self.api.lib.mpv_set_property_string(
                self.handle, b"vid", str(videos[self._video_track]["id"]).encode("ascii")))
        except Exception as error:
            self.failed.emit(mtr("runtime_file_error", error=str(error)))

    @Slot(int, int)
    def sample(self, render_serial, seek_token):
        if self._closed or not self.handle:
            return
        # mpv has no public video-pts property. With aid=no, time-pos is the
        # video's playback_pts after PLAYBACK_RESTART, not the queued seek time.
        pts = self.api.value(self.handle, "time-pos", _FORMAT_DOUBLE, C.c_double)
        paused = self.api.value(self.handle, "pause", _FORMAT_FLAG, C.c_int)
        seeking = self.api.value(self.handle, "seeking", _FORMAT_FLAG, C.c_int)
        eof = self.api.value(self.handle, "eof-reached", _FORMAT_FLAG, C.c_int)
        cache_paused = self.api.value(self.handle, "paused-for-cache", _FORMAT_FLAG, C.c_int)
        self._decoder.poll(lambda: self.api.string(self.handle, "hwdec-current"),
                           self.decoderChanged.emit)
        self.sampled.emit(render_serial, seek_token, pts, bool(paused),
                          seeking is None or bool(seeking), self._ready_token,
                          bool(eof), bool(cache_paused))

    @Slot()
    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        if self.handle:
            self.api.lib.mpv_set_wakeup_callback(self.handle, _CALLBACK(), None)
            # The widget frees the OpenGL render context before queuing this.
            record_event("mpv.client.shutdown.begin", library=self.library_path)
            self.api.lib.mpv_terminate_destroy(self.handle)
            self.handle = None
            record_event("mpv.client.shutdown.end", library=self.library_path)
        self.finished.emit()


@dataclass
class _FrameRequest:
    generation: int
    target: float
    tolerance: float
    seek_token: int
    render_after: int
    display_size: tuple[int, int] | None = None


class MpvVideoWidget(QOpenGLWidget):
    failed = Signal(str)
    ready = Signal()
    decoderChanged = Signal(str)
    playbackFramePresented = Signal(float)
    playbackEnded = Signal()
    transportSuspended = Signal(bool)
    frameReady = Signal(int, float, QImage)
    frameUnavailable = Signal(int, str)
    _loadRequested = Signal()
    _pauseRequested = Signal(bool)
    _seekRequested = Signal(float, int)
    _previewSeekRequested = Signal(float, int)
    _trackRequested = Signal(int)
    _sampleRequested = Signal(int, int)
    _shutdownRequested = Signal()
    _renderUpdate = Signal()

    def __init__(self, library_path: str | Path, file_path: str, parent=None):
        ensure_mpv_runtime_available()
        if mpv_restart_required(library_path):
            raise MpvConfigurationError(mtr("runtime_restart_required"))
        if parent is not None:
            # Associa o OpenGL à janela da prévia antes de criar o widget.
            # Sem esse handle, o Qt pode recriar a janela principal já visível.
            parent.window().winId()
        super().__init__(parent)
        # O fundo nativo também precisa ser preto antes da primeira composição GL.
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, Qt.GlobalColor.black)
        self.setPalette(palette)
        self.setAutoFillBackground(True)
        self.setAttribute(Qt.WidgetAttribute.WA_NoSystemBackground, False)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMinimumSize(320, 180)
        format_ = QSurfaceFormat()
        format_.setVersion(3, 2)
        format_.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
        # A composição da janela inteira também usa este intervalo.
        format_.setSwapInterval(1)
        self.setFormat(format_)
        self._api = None
        self._handle = None
        self._render_context = C.c_void_p()
        self._closed = False
        self._failed = False
        self._loaded = False
        self._playing = False
        self._gl_ready = False
        self._seek_token = 0
        self._seek_render_after = 0
        self._render_serial = 0
        self._has_video_frame = False
        self._last_pts = None
        self._transport_pts = None
        self._transport_started_at = None
        self._transport_clock_paused = False
        self._transport_frozen = None
        self._transport_suspended = False
        self._request = None
        self._preview_seek_token = None
        self._sample_inflight = False
        self._capturing = False
        self._paused_image = QImage()
        self._last_track = 0
        self._eof_reported = False
        self._proc_callback = _GET_PROC(self._get_proc_address)
        self._update_callback = _CALLBACK(self._native_update)
        self._renderUpdate.connect(self._schedule_render, Qt.ConnectionType.QueuedConnection)
        self.frameSwapped.connect(self._frame_swapped)
        self._frame_timeout = QTimer(self)
        self._frame_timeout.setSingleShot(True)
        self._frame_timeout.setInterval(8000)
        self._frame_timeout.timeout.connect(self._frame_timed_out)
        self._startup_timeout = QTimer(self)
        self._startup_timeout.setSingleShot(True)
        self._startup_timeout.setInterval(15000)
        self._startup_timeout.timeout.connect(self._startup_failed)
        # A stuck synchronous client call cannot answer a sample request. The
        # GUI watchdog must not wait for the worker or enqueue more samples.
        self._sample_timeout = QTimer(self)
        self._sample_timeout.setSingleShot(True)
        self._sample_timeout.setInterval(10000)
        self._sample_timeout.timeout.connect(self._client_unresponsive)
        self._sample_timer = QTimer(self)
        self._sample_timer.setInterval(30)
        self._sample_timer.timeout.connect(self._request_sample)

        self._thread = QThread()
        self._client = _Client(str(library_path), str(file_path))
        self._client.moveToThread(self._thread)
        self._thread.started.connect(self._client.initialize)
        self._client.initialized.connect(self._client_initialized)
        self._client.loaded.connect(self._file_loaded)
        self._client.decoderChanged.connect(self.decoderChanged)
        self._client.restarted.connect(self._playback_restarted)
        self._client.sampled.connect(self._sample_ready)
        self._client.failed.connect(self._fail)
        self._loadRequested.connect(self._client.load)
        self._pauseRequested.connect(self._client.set_paused)
        self._seekRequested.connect(self._client.seek)
        self._previewSeekRequested.connect(self._client.preview_seek)
        self._trackRequested.connect(self._client.select_track)
        self._sampleRequested.connect(self._client.sample)
        self._shutdownRequested.connect(self._client.shutdown)
        self._client.finished.connect(self._thread.quit, Qt.ConnectionType.DirectConnection)
        self._thread.finished.connect(self._client.deleteLater)
        # Retain unparented threads until native shutdown completes, even when
        # the preview dialog has already been deleted. No GUI thread wait().
        self._thread._mpv_client = self._client
        _LIVE_THREADS.add(self._thread)
        self._thread.finished.connect(lambda thread=self._thread: _retire_thread(thread))
        self._thread.start()
        self._startup_timeout.start()

    @Slot(object, object)
    def _client_initialized(self, api, handle):
        if self._closed:
            return
        self._api, self._handle = api, handle
        self._startup_timeout.start()  # independent budget after the isolated probe
        if self._gl_ready:
            with _preserve_gl_context():
                self.makeCurrent()
                self._create_renderer()
        self.update()

    def initializeGL(self):
        self._gl_ready = True
        # O framebuffer ainda não existe aqui; a limpeza acontece em paintGL.
        self.context().functions().glClearColor(0.0, 0.0, 0.0, 1.0)
        self.context().aboutToBeDestroyed.connect(self._context_destroying,
                                                  Qt.ConnectionType.DirectConnection)
        if self._api and not self._closed:
            self._create_renderer()

    def _get_proc_address(self, _context, name):
        try:
            return int(self.context().getProcAddress(name)) or None
        except (TypeError, ValueError, RuntimeError):
            return None

    def _create_renderer(self):
        if self._render_context.value or self._closed:
            return
        try:
            api_name = C.create_string_buffer(b"opengl")
            init = _GLInit(self._proc_callback, None)
            params = (_RenderParam * 3)(
                _RenderParam(1, C.cast(api_name, C.c_void_p)),
                _RenderParam(2, _ptr(init)), _RenderParam(0, None))
            record_event("mpv.render.create.begin")
            self._api.check(self._api.lib.mpv_render_context_create(
                C.byref(self._render_context), self._handle, params))
            self._api.lib.mpv_render_context_set_update_callback(
                self._render_context, self._update_callback, None)
            record_event("mpv.render.create.end")
            self._loadRequested.emit()
        except Exception as error:
            QTimer.singleShot(0, lambda detail=str(error): self._fail(
                mtr("runtime_render_error", error=detail)))

    def _native_update(self, _context):
        try:
            self._renderUpdate.emit()
        except RuntimeError:
            pass

    @Slot()
    def _schedule_render(self):
        if not self._closed:
            self.update()

    def paintGL(self):
        painter = QPainter(self)
        try:
            if not self._closed and not self._capturing and not self._paused_image.isNull():
                # Quadros já confirmados, inclusive do cache, usam a mesma
                # superfície da reprodução sem expor o QVideoWindow do Qt.
                painter.fillRect(self.rect(), Qt.GlobalColor.black)
                size = self._paused_image.size().scaled(
                    self.size(), Qt.AspectRatioMode.KeepAspectRatio)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(QRect((self.width() - size.width()) // 2,
                                        (self.height() - size.height()) // 2,
                                        size.width(), size.height()), self._paused_image)
                return
            painter.beginNativePainting()
            try:
                self._paint_mpv_frame()
            finally:
                painter.endNativePainting()
        finally:
            painter.end()

    def set_paused_image(self, image):
        """Exibe o quadro confirmado sem alterar tempo, busca ou reprodução."""
        if self._closed or image.isNull():
            return
        self._paused_image = QImage(image)
        self.update()

    def _clear_paused_image(self):
        if not self._paused_image.isNull():
            self._paused_image = QImage()
            self.update()

    def _paint_mpv_frame(self):
        if self._closed or not self._render_context.value or not self._has_video_frame:
            # Um renderizador criado ainda pode não ter imagem para desenhar.
            # Mantém o preto até a primeira amostra de um quadro apresentado.
            functions = self.context().functions()
            functions.glClearColor(0.0, 0.0, 0.0, 1.0)
            functions.glClear(0x00004000)
        if self._closed or not self._render_context.value:
            return
        try:
            ratio = self.devicePixelRatioF()
            target = _FBO(self.defaultFramebufferObject(),
                          max(1, round(self.width() * ratio)),
                          max(1, round(self.height() * ratio)), 0)
            flip = C.c_int(1)
            block = C.c_int(0)
            params = (_RenderParam * 4)(
                _RenderParam(3, _ptr(target)), _RenderParam(4, _ptr(flip)),
                _RenderParam(12, _ptr(block)), _RenderParam(0, None))
            self._api.lib.mpv_render_context_update(self._render_context)
            self._api.check(self._api.lib.mpv_render_context_render(self._render_context, params))
            if not self._capturing:
                self._render_serial += 1
        except Exception as error:
            QTimer.singleShot(0, lambda detail=str(error): self._fail(
                mtr("runtime_render_error", error=detail)))

    @Slot()
    def _frame_swapped(self):
        if self._closed or not self._render_context.value:
            return
        # O sinal é emitido enquanto o Qt ainda usa seu contexto de composição.
        # A render API exige o contexto do MPV; devolve o anterior ao Qt depois.
        try:
            with _preserve_gl_context():
                self.makeCurrent()
                self._api.lib.mpv_render_context_report_swap(self._render_context)
        except Exception as error:
            QTimer.singleShot(0, lambda detail=str(error): self._fail(
                mtr("runtime_render_error", error=detail)))
            return
        self._request_sample()

    @Slot()
    def _file_loaded(self):
        if self._closed:
            return
        self._loaded = True
        # Startup and exact-frame navigation are different operations. The
        # initial request may have been queued during the isolated probe.
        self._startup_timeout.stop()
        if self._request is not None:
            self._frame_timeout.start()
        self.ready.emit()
        self._sample_timer.start()

    @Slot(int)
    def _playback_restarted(self, token):
        if not self._closed and token == self._seek_token:
            # Rendering an old frame during the seek cannot confirm the new
            # timestamp. Require another render after mpv completes its seek.
            self._seek_render_after = self._render_serial
            self.update()
            self._request_sample()

    def _request_sample(self):
        if self._closed or not self._loaded or self._sample_inflight:
            return
        self._sample_inflight = True
        self._sample_timeout.start()
        self._sampleRequested.emit(self._render_serial, self._seek_token)

    @Slot(int, int, object, bool, bool, int, bool, bool)
    def _sample_ready(self, serial, token, pts, paused, seeking, ready_token,
                      eof=False, cache_paused=False):
        self._sample_timeout.stop()
        self._sample_inflight = False
        if (self._closed or token != self._seek_token or seeking or ready_token != token
                or serial <= self._seek_render_after):
            return
        if pts is not None and math.isfinite(float(pts)):
            pts = float(pts)
            self._has_video_frame = True
            if getattr(self, "_preview_seek_token", None) == token:
                self._preview_seek_token = None
            self._startup_timeout.stop()
            frame_changed = self._last_pts != pts or self._transport_started_at is None
            self._last_pts = pts
            now = monotonic()
            clock_paused = bool(paused or cache_paused)
            if frame_changed:
                self._transport_pts = pts
                self._transport_started_at = now
                self._transport_frozen = pts if clock_paused else None
            elif clock_paused and not self._transport_clock_paused:
                self._transport_frozen = self.transport_time()
            elif not clock_paused and self._transport_clock_paused:
                # Resume from the frozen transport position even if the same
                # long VFR frame is still displayed after cache buffering.
                self._transport_pts = (self._transport_frozen
                                       if self._transport_frozen is not None else pts)
                self._transport_started_at = now
                self._transport_frozen = None
            self._transport_clock_paused = clock_paused
            suspended = self._playing and clock_paused
            if self._playing and suspended != self._transport_suspended:
                self._transport_suspended = suspended
                self.transportSuspended.emit(suspended)
                if self._closed or token != self._seek_token:
                    return
            if self._playing:
                self.playbackFramePresented.emit(pts)
                # A loop boundary can synchronously start another seek from
                # the receiving slot. Do not let this old sample finish it.
                if self._closed or token != self._seek_token:
                    return
        else:
            pts = None
        if eof and self._playing and not self._eof_reported:
            self._eof_reported = True
            self._playing = False
            self.playbackEnded.emit()
            if self._closed or token != self._seek_token:
                return
        request = self._request
        if (request is None or pts is None or not paused or ready_token != request.seek_token
                or serial != self._render_serial or serial <= request.render_after
                or abs(pts - request.target) > request.tolerance):
            return
        self._capturing = True
        try:
            with _preserve_gl_context():
                image = self.grabFramebuffer()
        finally:
            self._capturing = False
        if image.isNull():
            self.cancel_frame_request()
            self.frameUnavailable.emit(request.generation, mtr("runtime_render_error", error="framebuffer"))
            return
        image = _frame_without_render_margins(image, request.display_size)
        image = image.scaled(960, 540, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.SmoothTransformation)
        # The request can only be accepted after its seek, completed render and
        # a matching actual PTS. The requested timestamp is never substituted.
        self._request = None
        self._frame_timeout.stop()
        self.frameReady.emit(request.generation, pts, image)

    def play(self):
        if self._closed:
            return
        self._clear_paused_image()
        self.cancel_frame_request()
        if not self._playing and self._transport_pts is not None:
            self._transport_started_at = monotonic()
        if not self._playing:
            self._transport_suspended = False
        self._playing = True
        self._eof_reported = False
        self._pauseRequested.emit(False)

    def pause(self):
        if not self._closed and self._playing:
            self._playing = False
            self._transport_suspended = False
            self._pauseRequested.emit(True)

    def seek(self, seconds):
        if self._closed:
            return
        self._clear_paused_image()
        self.cancel_frame_request()
        self._seek_token += 1
        self._seek_render_after = self._render_serial
        self._eof_reported = False
        self._last_pts = None
        self._transport_pts = None
        self._transport_started_at = None
        self._transport_clock_paused = False
        self._transport_frozen = None
        self._seekRequested.emit(max(0.0, float(seconds)), self._seek_token)

    def preview_seek_pending(self):
        return self._preview_seek_token is not None

    def preview_seek(self, seconds):
        """At most one approximate seek in flight, with no frame capture."""
        if (self._closed or self._failed or not self._loaded or self._playing
                or self._preview_seek_token is not None):
            return False
        self.cancel_frame_request()
        self._clear_paused_image()
        self._seek_token += 1
        self._seek_render_after = self._render_serial
        self._last_pts = None
        self._preview_seek_token = self._seek_token
        self._previewSeekRequested.emit(max(0.0, float(seconds)), self._seek_token)
        return True

    def current_time(self):
        """Confirmed video PTS; None during a seek or before the first frame."""
        return self._last_pts

    def transport_time(self):
        """Continuous playback clock; never used to identify a selected frame.

        A VFR frame can remain visible for seconds. Identical PTS samples keep
        the same monotonic anchor so audio and loop timing can keep advancing.
        """
        if self._last_pts is None:
            return None
        if (not self._playing or self._transport_pts is None
                or self._transport_started_at is None):
            return self._last_pts
        if self._transport_clock_paused:
            return (self._transport_frozen if self._transport_frozen is not None
                    else self._transport_pts)
        return self._transport_pts + max(0.0, monotonic() - self._transport_started_at)

    def sync_to(self, seconds, playing, force=False):
        if self._closed:
            return
        seconds = max(0.0, float(seconds))
        changed = bool(playing) != self._playing
        if force or changed or self._last_pts is None or abs(self._last_pts - seconds) > 0.18:
            self.seek(seconds)
        if changed:
            self.play() if playing else self.pause()

    def select_video_track(self, zero_based_video_index):
        index = max(0, int(zero_based_video_index))
        if not self._closed and index != self._last_track:
            self.cancel_frame_request()
            self._last_track = index
            self._trackRequested.emit(index)

    def request_frame(self, seconds, generation, tolerance=1e-5, *, display_size=None):
        if self._closed:
            return
        self._clear_paused_image()
        self.cancel_frame_request()
        self.pause()
        self._seek_token += 1
        self._seek_render_after = self._render_serial
        self._eof_reported = False
        self._last_pts = None
        self._transport_pts = None
        self._transport_started_at = None
        self._transport_clock_paused = False
        self._transport_frozen = None
        self._transport_suspended = False
        self._request = _FrameRequest(int(generation), max(0.0, float(seconds)),
                                      max(1e-7, float(tolerance)), self._seek_token,
                                      self._render_serial, display_size)
        self._seekRequested.emit(self._request.target, self._seek_token)
        if self._loaded:
            self._frame_timeout.start()

    def cancel_frame_request(self):
        self._preview_seek_token = None
        self._request = None
        self._frame_timeout.stop()

    @Slot()
    def _frame_timed_out(self):
        request = self._request
        if self._closed or self._failed or request is None:
            return
        record_event("mpv.frame.timeout", generation=request.generation,
                     target=request.target, seek_token=request.seek_token, last_pts=self._last_pts)
        self.cancel_frame_request()
        # A healthy client may fail to confirm a single exact PTS. Do not
        # destroy the video backend for this recoverable navigation failure.
        self.frameUnavailable.emit(request.generation, mtr("runtime_frame_timeout"))

    @Slot()
    def _startup_failed(self):
        if self._api is None:
            block_mpv_runtime("client initialization timeout")
        self._fail(mtr("runtime_frame_timeout"))

    @Slot()
    def _client_unresponsive(self):
        if self._closed or self._failed or not self._sample_inflight:
            return
        block_mpv_runtime("client sample timeout")
        self._fail(mtr("runtime_client_timeout"))

    @Slot(str)
    def _fail(self, error):
        if self._closed or self._failed:
            return
        self._failed = True
        record_event("mpv.preview.failed", error=str(error))
        self._sample_timeout.stop()
        self._sample_timer.stop()
        self.cancel_frame_request()
        self._startup_timeout.stop()
        self.failed.emit(str(error))

    @Slot()
    def _context_destroying(self):
        # QOpenGLWidget can recreate its context when moved to another window.
        # Fall back rather than retain an mpv context tied to destroyed GL state.
        if not self._closed:
            self._fail(mtr("runtime_render_error", error="OpenGL context"))
            self.shutdown()

    def shutdown(self):
        if self._closed:
            return
        self._closed = True
        self.cancel_frame_request()
        self._startup_timeout.stop()
        self._sample_timer.stop()
        self._sample_timeout.stop()
        if self._render_context.value:
            with _preserve_gl_context():
                self.makeCurrent()
                self._api.lib.mpv_render_context_set_update_callback(
                    self._render_context, _CALLBACK(), None)
                record_event("mpv.render.free.begin")
                self._api.lib.mpv_render_context_free(self._render_context)
                record_event("mpv.render.free.end")
                self._render_context = C.c_void_p()
        self._shutdownRequested.emit()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)
