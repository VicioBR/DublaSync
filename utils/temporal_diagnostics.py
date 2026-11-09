"""Diagnóstico da prévia temporal, independente do loop de eventos travado."""

from __future__ import annotations

import atexit
import datetime
import faulthandler
import os
import sys
import threading
import weakref
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer
from shiboken6 import isValid

from utils.app_paths import sync_log_path, write_text_atomic


_active_capture = None
_active_monitor = None
_SEPARATOR = "###############################################"


def temporal_context(preview, *, position=None) -> str:
    """Lê somente o estado Python; não consulta o backend do player."""
    selected = preview._selected_time if position is None else position
    return (
        f"Referência: {preview.file_path!r}\n"
        f"Dublagem: {preview.dubbed_path!r}\n"
        f"Posição do vídeo: {selected:.6f} s\n"
        f"Busca pendente: {preview._pending_seek_time!r}\n"
        f"Última ação: {getattr(preview, '_diagnostic_action', 'Prévia temporal')}\n"
        f"Reproduzindo: {preview._playing}; arrastando agulha: {preview.waveform.is_seek_dragging()}\n"
        f"Faixa de referência: {preview.audio_index}; faixa de dublagem: {preview.dubbed_audio_index}\n"
        f"Leituras ativas: quadro={preview._frame_worker is not None}, "
        f"waveform={preview._wave_worker is not None}, prefetch={preview._prefetch_worker is not None}"
    )


def _stderr(error):
    try:
        print(f"Não foi possível registrar o diagnóstico temporal: {error}", file=sys.stderr)
    except Exception:
        pass


def _deliver(widget, message) -> bool:
    # O fluxo normal passa pelo Log de Eventos, cuja persistência já é feita
    # pelo controlador. Gravar diretamente no SyncLog perderia o conteúdo
    # quando o controlador substituísse o arquivo com a sessão em memória.
    while widget is not None:
        logger = getattr(widget, "log_message", None)
        if callable(logger):
            try:
                logger(message)
                return True
            except Exception as error:
                _stderr(error)
                return False
        widget = widget.parentWidget()
    return False


def report_temporal_failure(preview, operation, error, *, position=None):
    try:
        message = (
            f"[TEMPORAL][ERRO] {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"Operação: {operation}\n{temporal_context(preview, position=position)}\n"
            f"Erro: {error}"
        )
        if not _deliver(preview, message):
            # Também atende a prévia aberta sem a janela principal.
            path = sync_log_path().with_name(f"TemporalError-{uuid4().hex}.log")
            write_text_atomic(path, message)
    except Exception as failure:
        # Diagnóstico nunca transforma uma falha recuperável em outro erro.
        _stderr(failure)


def _report(path, content):
    return f"[TEMPORAL-DIAGNOSTICO {path.stem}]\n{content.strip()}"


def _deliver_capture(widget, capture):
    if capture is None:
        return
    path, report = capture
    if _deliver(widget, report):
        try:
            # Mantém o arquivo auxiliar se a gravação do controlador falhou.
            # Quando já persistido, evita recuperar um registro que o usuário
            # tenha posteriormente apagado pela opção de limpar os logs.
            marker = f"[TEMPORAL-DIAGNOSTICO {path.stem}]"
            if marker in sync_log_path().read_text(encoding="utf-8"):
                path.unlink(missing_ok=True)
        except OSError:
            pass


def import_temporal_diagnostics(log_path: Path):
    """Recupera capturas após reiniciar; só apaga depois de persistir o SyncLog."""
    log_path = Path(log_path)
    files = sorted((*log_path.parent.glob("TemporalFreeze-*.log"),
                    *log_path.parent.glob("TemporalError-*.log")))
    if not files:
        return
    try:
        history = log_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        history = ""
    consumed = []
    for path in files:
        if _active_capture is not None and path == _active_capture.path:
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        if path.name.startswith("TemporalFreeze-") and "Timeout (" not in content:
            continue
        marker = f"[TEMPORAL-DIAGNOSTICO {path.stem}]"
        if marker not in history:
            history = f"{_report(path, content)}\n\n{_SEPARATOR}\n\n{history}".strip()
        consumed.append(path)
    if consumed:
        write_text_atomic(log_path, history)
        for path in consumed:
            path.unlink(missing_ok=True)


class _FreezeCapture:
    """Mantém um descritor estável para o watchdog nativo do faulthandler."""

    def __init__(self, log_path, timeout):
        self.log_path = Path(log_path)
        self.timeout = timeout
        self.file = None
        self.path = None

    def refresh(self, context):
        global _active_capture
        if _active_capture is not None and _active_capture is not self:
            _active_capture.close()
        _active_capture = self
        # Cancela e aguarda o watchdog antes de ler/truncar/fechar o descritor.
        faulthandler.cancel_dump_traceback_later()
        report = None
        if self.file is not None:
            content = self.path.read_text(encoding="utf-8", errors="replace")
            if "Timeout (" in content:
                report = (self.path, _report(self.path, content))
                self.file.close()
                self.file = None  # Preserva a captura para a próxima abertura.
        if self.file is None:
            self.path = self.log_path.with_name(f"TemporalFreeze-{uuid4().hex}.log")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.file = self.path.open("w+b", buffering=0)
        else:
            self.file.seek(0)
            self.file.truncate()
        self.file.write((
            f"[TEMPORAL][CONGELAMENTO] Monitoramento em {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"PID: {os.getpid()}; thread da interface: {threading.get_ident():#x}\n"
            f"Limite sem resposta: {self.timeout:g} s\n"
            f"Último estado observado (até 1 s antes da falta de resposta):\n{context}\n\n"
        ).encode("utf-8", "replace"))
        # exit=False apenas registra. O watchdog C funciona inclusive se uma
        # chamada nativa prender o GIL; não depende de outra thread Python.
        faulthandler.dump_traceback_later(self.timeout, file=self.file, repeat=False, exit=False)
        return report

    def close(self):
        global _active_capture
        if _active_capture is self:
            faulthandler.cancel_dump_traceback_later()
            _active_capture = None
        report = None
        if self.file is not None:
            self.file.close()
            self.file = None
            content = self.path.read_text(encoding="utf-8", errors="replace")
            if "Timeout (" in content:
                report = (self.path, _report(self.path, content))
            else:
                self.path.unlink(missing_ok=True)
        return report


def _close_active_capture():
    if _active_capture is not None:
        try:
            _active_capture.close()
        except OSError as error:
            _stderr(error)


atexit.register(_close_active_capture)


class TemporalFreezeMonitor(QObject):
    """Pulso da interface: 10 s sem eventos geram uma única captura por episódio."""

    def __init__(self, dialog, timeout=10.0):
        super().__init__(dialog)
        self._dialog = weakref.ref(dialog)
        self.timeout = timeout
        self.capture = None
        self.timer = QTimer(self)
        self.timer.setInterval(1000)
        self.timer.timeout.connect(self._pulse)

    @property
    def dialog(self):
        return self._dialog()

    def start(self):
        global _active_monitor
        if self.capture is not None:
            return
        previous = _active_monitor() if _active_monitor is not None else None
        if previous is not None and previous is not self and isValid(previous):
            previous.stop()
        _active_monitor = weakref.ref(self)
        try:
            self.capture = _FreezeCapture(sync_log_path(), self.timeout)
            # O fechamento do descritor não usa widgets que podem já ter sido
            # destruídos pelo Qt, inclusive ao fechar a janela principal.
            self.dialog.destroyed.connect(self.capture.close)
            self._pulse()
            if self.capture is not None:
                self.timer.start()
        except Exception as error:
            self.stop()
            _stderr(error)

    def _pulse(self):
        if self.capture is None:
            return
        try:
            report = self.capture.refresh(temporal_context(self.dialog.preview))
            _deliver_capture(self.dialog, report)
        except Exception as error:
            self.stop()
            _stderr(error)

    def stop(self):
        if isValid(self.timer):
            self.timer.stop()
        capture, self.capture = self.capture, None
        if capture is None:
            return
        report = None
        try:
            report = capture.close()
            if self.dialog is not None and isValid(self.dialog):
                self.dialog.destroyed.disconnect(capture.close)
                _deliver_capture(self.dialog, report)
        except Exception as error:
            _stderr(error)
