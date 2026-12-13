"""Qt presentation surface for the isolated Windows Direct3D 11 libmpv host."""
from __future__ import annotations

import json
import math
import mmap
import sys
from pathlib import Path
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import QProcess, QRect, QTimer, Qt, Signal, Slot
from PySide6.QtGui import QImage, QPainter
from PySide6.QtNetwork import QHostAddress, QTcpServer
from PySide6.QtWidgets import QApplication, QWidget

from ui.widgets.mpv_video import _FrameRequest, _frame_without_render_margins
from utils.mpv_d3d11 import WIDTH, HEIGHT, FRAME_BYTES
from utils.crash_journal import record_event
from utils.mpv_texts import mtr


class D3D11VideoWidget(QWidget):
    failed = Signal(str)
    ready = Signal()
    decoderChanged = Signal(str)
    playbackFramePresented = Signal(float)
    playbackEnded = Signal()
    transportSuspended = Signal(bool)
    frameReady = Signal(int, float, QImage)
    frameUnavailable = Signal(int, str)
    _pauseRequested = Signal(bool)
    _seekRequested = Signal(float, int)
    _previewSeekRequested = Signal(float, int)
    _trackRequested = Signal(int)
    _sampleRequested = Signal(int, int)

    def __init__(self, library_path, file_path, parent=None, *, force_cpu=False):
        super().__init__(parent)
        self.library_path = library_path
        self.auto_decoder = not force_cpu
        self.setMinimumSize(320, 180)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self._closed = self._failed = self._loaded = self._playing = False
        self._seek_token = self._seek_render_after = self._render_serial = 0
        self._has_video_frame = False
        self._last_pts = self._transport_pts = self._transport_started_at = None
        self._transport_clock_paused = self._transport_suspended = False
        self._transport_frozen = self._request = self._preview_seek_token = None
        self._sample_inflight = self._eof_reported = False
        self._last_track = 0
        self._paused_image = QImage()
        self._live_image = QImage()
        self._image_serial = 0
        self._token = uuid4().hex
        self._tag = 'DublaSync-mpv-' + self._token
        self._memory = mmap.mmap(-1, FRAME_BYTES, tagname=self._tag)
        self._server = QTcpServer(self)
        self._socket = None
        self._authenticated = False
        self._buffer = b''
        self._queued = []
        self._frame_timeout = self._timer(8000, self._frame_timed_out)
        self._startup_timeout = self._timer(20000, self._startup_failed)
        self._sample_timeout = self._timer(10000, self._client_unresponsive)
        self._sample_timer = self._timer(30, self._request_sample, single=False)
        self._disconnect_timer = self._timer(150, self._connection_lost)
        self._pauseRequested.connect(lambda paused: self._send('pause', paused=paused))
        self._seekRequested.connect(lambda target, token: self._send('seek', target=target, token=token, exact=True))
        self._previewSeekRequested.connect(lambda target, token: self._send('seek', target=target, token=token, exact=False))
        self._trackRequested.connect(lambda index: self._send('track', index=index))
        self._sampleRequested.connect(lambda serial, token: self._send('sample', token=token))
        if not self._server.listen(QHostAddress(QHostAddress.SpecialAddress.LocalHost), 0):
            self._memory.close()
            raise RuntimeError('D3D11 control socket unavailable')
        self._server.newConnection.connect(self._accept)
        # Retain the QProcess independently of the preview widget until reaped.
        self._process = QProcess(QApplication.instance())
        self._process.setStandardOutputFile(QProcess.nullDevice())
        self._process.setStandardErrorFile(QProcess.nullDevice())
        self._process.finished.connect(self._process_finished)
        self._process.finished.connect(self._process.deleteLater)
        self._process.errorOccurred.connect(self._process_error)
        args = [] if getattr(sys, 'frozen', False) else [str(Path(__file__).resolve().parents[2] / 'main.py')]
        args += ['--mpv-d3d11-host', str(self._server.serverPort()), self._token, self._tag,
                 str(library_path), str(file_path)]
        if force_cpu:
            args.append("software")
        self._startup_timeout.start()
        self._process.start(sys.executable, args)

    def _timer(self, interval, callback, single=True):
        timer = QTimer(self); timer.setInterval(interval); timer.setSingleShot(single)
        timer.timeout.connect(callback)
        return timer

    def _accept(self):
        while self._server.hasPendingConnections():
            sock = self._server.nextPendingConnection()
            if self._socket is not None or self._closed:
                sock.abort(); sock.deleteLater(); continue
            self._socket = sock
            sock.readyRead.connect(self._read)
            sock.disconnected.connect(self._disconnected)
            if sock.bytesAvailable(): self._read()

    def _send(self, op, **values):
        if self._closed or self._failed: return
        data = json.dumps(dict(op=op, **values), allow_nan=False).encode() + b'\n'
        if not self._authenticated:
            if len(self._queued) >= 256:
                self._fail('D3D11 startup command queue overflow'); return
            self._queued.append(data)
        elif self._socket.write(data) < 0:
            self._fail('D3D11 control socket write failed')

    def _read(self):
        if self._closed or self._failed: return
        self._buffer += bytes(self._socket.readAll())
        try:
            if len(self._buffer) > 65536: raise ValueError('control buffer limit')
            while b'\n' in self._buffer and not self._closed and not self._failed:
                line, self._buffer = self._buffer.split(b'\n', 1)
                self._message(json.loads(line))
        except Exception as error:
            self._fail(str(error))

    def _message(self, data):
        event = data['event']
        if not self._authenticated:
            if event != 'hello' or data.get('token') != self._token:
                raise ValueError('invalid D3D11 host authentication')
            self._authenticated = True
            self._server.close()
            for message in self._queued: self._socket.write(message)
            self._queued.clear()
            return
        if event == 'renderer':
            if data.get('backend') != 'd3d11': raise ValueError('unexpected renderer')
            record_event('mpv.render.d3d11.ready')
        elif event == 'decoder':
            self.decoderChanged.emit(str(data.get('method') or ''))
        elif event == 'loaded':
            self._file_loaded()
        elif event == 'error':
            self._fail(data.get('error', 'D3D11 host error'))
        elif event == 'sample':
            serial, token = int(data['serial']), int(data['token'])
            valid = (token == self._seek_token and not data['seeking']
                     and data['ready_token'] == token and serial > self._seek_render_after)
            if valid and serial != self._image_serial:
                self._memory.seek(0)
                pixels = self._memory.read(FRAME_BYTES)
                self._live_image = QImage(pixels, WIDTH, HEIGHT, WIDTH * 4,
                                          QImage.Format.Format_RGB32).copy()
                self._image_serial = serial
                self.update()
            if valid: self._render_serial = serial
            self._sample_ready(serial, token, data['pts'], data['paused'], data['seeking'],
                               data['ready_token'], data['eof'], data['cache_paused'])
        else:
            raise ValueError('unknown D3D11 host message')

    def _disconnected(self):
        # Give QProcess a chance to report the native exit code first.
        if not self._closed:
            self._disconnect_timer.start()

    def _connection_lost(self):
        if not self._closed: self._fail('D3D11 host disconnected')

    def _process_finished(self, code, status):
        if not self._closed:
            self._fail(f'D3D11 host exited ({code}, {status}; 0x{code & 0xffffffff:08X})')

    def _process_error(self, error):
        # CrashExit is handled by finished, which includes the native code.
        if not self._closed and error != QProcess.ProcessError.Crashed:
            self._fail(f'D3D11 host process error: {error}')

    def _startup_failed(self):
        self._fail('D3D11 host startup timeout')

    def _client_unresponsive(self):
        if self._sample_inflight: self._fail('D3D11 host sample timeout')

    def paintEvent(self, event):
        painter = QPainter(self)
        try:
            painter.fillRect(self.rect(), Qt.GlobalColor.black)
            image = self._paused_image if not self._paused_image.isNull() else self._live_image
            if not image.isNull():
                size = image.size().scaled(self.size(), Qt.AspectRatioMode.KeepAspectRatio)
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
                painter.drawImage(QRect((self.width()-size.width())//2, (self.height()-size.height())//2,
                                        size.width(), size.height()), image)
        finally:
            painter.end()

    def shutdown(self):
        if self._closed: return
        self._closed = True
        for timer in (self._frame_timeout, self._startup_timeout, self._sample_timeout, self._sample_timer, self._disconnect_timer):
            timer.stop()
        self._server.close()
        if self._socket is not None:
            self._socket.abort()
        process = self._process
        # Native shutdown can itself block. Do not wait on the GUI thread.
        if process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
        self._memory.close()

    def closeEvent(self, event):
        self.shutdown()
        super().closeEvent(event)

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


    def _request_sample(self):
        if self._closed or not self._loaded or self._sample_inflight:
            return
        self._sample_inflight = True
        self._sample_timeout.start()
        self._sampleRequested.emit(self._render_serial, self._seek_token)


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
        image = self._live_image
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

