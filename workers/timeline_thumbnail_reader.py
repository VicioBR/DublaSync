"""Leitor Qt persistente e silencioso, exclusivo das miniaturas da barra."""

from utils.translations import tr
from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot
from PySide6.QtGui import QImage, QTransform
from PySide6.QtMultimedia import QMediaPlayer, QVideoFrame, QVideoSink


class TimelineThumbnailReader(QObject):
    ready = Signal(int, QImage)
    failed = Signal(int)

    WIDTH = 160
    HEIGHT = 90

    def __init__(self, file_path, duration, parent=None):
        super().__init__(parent)
        self.enabled = True
        self.last_error = ""
        self._closed = False
        self._loaded = False
        self._duration_ms = max(0, round(duration * 1000))
        self._requested_ms = None
        self._target_ms = 0
        self._player = QMediaPlayer(self)
        self._sink = QVideoSink(self)
        self._player.setVideoSink(self._sink)
        # Sem saída de áudio; nenhuma busca altera o player principal.
        self._player.mediaStatusChanged.connect(self._on_status)
        self._player.errorOccurred.connect(self._on_error)
        self._sink.videoFrameChanged.connect(self._on_frame)
        self._timeout = QTimer(self)
        self._timeout.setSingleShot(True)
        self._timeout.setInterval(5000)
        self._timeout.timeout.connect(self._disable)
        self._player.setSource(QUrl.fromLocalFile(file_path))

    @property
    def busy(self):
        return self._requested_ms is not None

    def request(self, milliseconds):
        if self._closed or not self.enabled:
            return
        self._requested_ms = milliseconds
        # Evita buscar depois do último quadro, inclusive em contêineres
        # cuja duração informada pelo Qt inclui o timestamp inicial.
        duration = self._duration_ms or self._player.duration()
        self._target_ms = max(0, min(milliseconds, max(0, duration - 50))) if duration else milliseconds
        self._timeout.start(5000)
        if self._loaded:
            self._seek()

    def cancel(self):
        # Mantém arquivo e decodificador abertos. Um quadro atrasado é
        # ignorado; a próxima busca pode substituir imediatamente a antiga.
        self._requested_ms = None
        self._timeout.stop()

    @Slot(QMediaPlayer.MediaStatus)
    def _on_status(self, status):
        if self._closed or not self.enabled:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia and not self._loaded:
            self._loaded = True
            self._player.setActiveAudioTrack(-1)
            self._player.setActiveSubtitleTrack(-1)
            self._player.pause()
            if self.busy:
                self._seek()
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._disable()

    def _seek(self):
        # O mesmo quadro pode atender duas posições, especialmente no fim.
        # Reutilizá-lo também evita esperar um sinal que o Qt não emitiria
        # ao receber setPosition() com a posição já selecionada.
        frame = self._sink.videoFrame()
        if self._matches(frame):
            self._on_frame(frame)
        else:
            self._player.setPosition(self._target_ms)
            self._player.pause()

    def _matches(self, frame):
        if not frame.isValid() or frame.startTime() < 0:
            return False
        target = self._target_ms * 1000
        start, end = frame.startTime(), frame.endTime()
        # Alguns backends entregam o quadro imediatamente anterior quando
        # o seek coincide com o limite; não aceite quadros de outra região.
        if end > start:
            return start - 1000 <= target <= end + 1000
        return abs(start - target) <= 1000

    @Slot(QVideoFrame)
    def _on_frame(self, frame):
        if self._closed or not self.enabled or not self.busy:
            return
        if not self._matches(frame):
            # Certos vídeos VFR informam durações de quadro que não cobrem
            # os intervalos de apresentação. Se o Qt não entregar uma
            # imagem verificável, recorra ao FFmpeg sem esperar 5 segundos.
            # Uma imagem atrasada ainda dá tempo para a busca atual terminar.
            if frame.isValid() and self._timeout.remainingTime() > 150:
                self._timeout.start(150)
            return
        image = frame.toImage()
        if image.isNull():
            self._disable()
            return
        # toImage() já aplica a transformação da superfície, mas não a
        # rotação/espelhamento de apresentação do quadro. Redimensione
        # primeiro para transformar apenas os poucos pixels da miniatura.
        rotation = frame.rotation().value
        width, height = (self.HEIGHT, self.WIDTH) if rotation % 180 else (self.WIDTH, self.HEIGHT)
        image = image.scaled(width, height, Qt.AspectRatioMode.KeepAspectRatio,
                             Qt.TransformationMode.FastTransformation)
        if rotation:
            image = image.transformed(QTransform().rotate(rotation))
        if frame.mirrored():
            image = image.mirrored(True, False)
        milliseconds = self._requested_ms
        self.cancel()
        self.ready.emit(milliseconds, image)

    @Slot(QMediaPlayer.Error, str)
    def _on_error(self, error, message):
        if error != QMediaPlayer.Error.NoError:
            self.last_error = f"{error}: {message}"
            self._disable()

    def _disable(self):
        if self._closed or not self.enabled:
            return
        if not self.last_error:
            self.last_error = tr("preview_qt_thumbnail_timeout")
        milliseconds = self._requested_ms
        self.enabled = False
        self.cancel()
        self._player.stop()
        self._player.setSource(QUrl())
        self.failed.emit(milliseconds if milliseconds is not None else -1)

    def close(self):
        self._closed = True
        self.enabled = False
        self.cancel()
        self._player.stop()
        self._player.setVideoSink(None)
        self._sink.setVideoFrame(QVideoFrame())
        self._player.setSource(QUrl())
