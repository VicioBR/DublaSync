"""Diagnóstico da prévia temporal, independente do loop de eventos travado."""

from __future__ import annotations

import atexit
import ctypes
import datetime
import faulthandler
import hashlib
from importlib import metadata
import json
import os
import platform
import re
from time import monotonic, time
import sys
import threading
import weakref
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QObject, QTimer, QtMsgType, qFormatLogMessage, qInstallMessageHandler, qVersion
from shiboken6 import isValid

from utils.app_paths import sync_log_path, write_text_atomic
from utils.crash_journal import close_journal, install_journal, read_journal, record_event
from utils.native_crash_monitor import NativeMonitor, supported as native_monitor_supported
from utils.storage_manager import load_policy, prune_old_dumps


_active_capture = None
_active_monitor = None
_native_capture = None
_qt_message_handler = None
_SEPARATOR = "###############################################"


def install_qt_message_capture():
    """Persiste avisos/erros Qt sem suprimir o handler anterior nem o stderr."""
    global _qt_message_handler
    if _qt_message_handler is not None:
        return
    previous = None

    def handle(kind, context, message):
        if kind in (QtMsgType.QtWarningMsg, QtMsgType.QtCriticalMsg, QtMsgType.QtFatalMsg):
            record_event("qt.message", level=kind.name, category=context.category,
                         file=context.file, line=context.line, function=context.function,
                         message=message)
        if previous is not None:
            previous(kind, context, message)
        else:
            try:
                print(qFormatLogMessage(kind, context, message), file=sys.stderr)
            except Exception:
                pass

    _qt_message_handler = handle
    previous = qInstallMessageHandler(handle)


def _environment():
    versions = {}
    for name in ("PySide6", "shiboken6", "numpy", "scipy"):
        module = sys.modules.get(name)
        version = getattr(module, "__version__", None)
        if version is None:
            try:
                version = metadata.version(name)
            except metadata.PackageNotFoundError:
                version = "indisponível"
        versions[name] = str(version)
    root = Path(__file__).resolve().parents[1]
    fingerprints = {}
    for name in ("main.py", "requirements.txt", "workers/media_preview_worker.py"):
        try:
            fingerprints[name] = hashlib.sha256((root / name).read_bytes()).hexdigest()
        except OSError:
            pass
    return {"application": "DublaSync", "python": sys.version, "executable": sys.executable,
            "frozen": bool(getattr(sys, "frozen", False)), "platform": platform.platform(),
            "architecture": platform.machine(), "Qt": qVersion(), "versions": versions,
            "source_sha256": fingerprints}


class _NativeCrashCapture:
    """Descritor permanente, separado do arquivo que o watchdog trunca."""

    def __init__(self, log_path):
        self.path = Path(log_path).with_name(f"TemporalCrash-{os.getpid()}-{uuid4().hex}.log")
        self.context_path = self.path.with_suffix(".context")
        self.monitor = None
        self._last_context = None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.file = self.path.open("w+b", buffering=0)
        header = (
            f"[CRASH][MONITORAMENTO-NATIVO] {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n"
            f"PID: {os.getpid()}; Python: {sys.version}\n"
            f"Ambiente da sessão:\n{json.dumps(_environment(), ensure_ascii=False, indent=2)}\n\n"
        ).encode("utf-8", "replace")
        self.header_size = len(header)
        self.file.write(header)
        try:
            faulthandler.enable(file=self.file, all_threads=True)
        except Exception:
            self.file.close()
            self.path.unlink(missing_ok=True)
            raise
        try:
            install_journal(self.path.with_suffix(".events"))
        except OSError as error:
            _stderr(error)
        if native_monitor_supported():
            try:
                self.monitor = NativeMonitor(self.path)
                ready = self.monitor.wait_ready(timeout=3.)
                record_event("native_monitor.start", ready=ready, pid=self.monitor.process.pid)
            except Exception as error:
                record_event("native_monitor.error", error=str(error))
                _stderr(error)
        else:
            record_event("native_monitor.unavailable", reason="Requer Windows AMD64")

    def context(self, text):
        # A captura nativa nunca é truncada ou reaberta a cada pulso. O
        # contexto fica em um arquivo atômico para preservar a pilha fatal.
        if text != self._last_context:
            write_text_atomic(self.context_path, text)
            self._last_context = text

    def close(self):
        if self.file is None:
            return
        record_event("session.clean_exit")
        close_journal()
        monitor_closed = self.monitor is None or self.monitor.close()
        faulthandler.disable()
        self.file.close()
        self.file = None
        # faulthandler também pode imprimir uma exceção Windows que ctypes
        # tratou depois. Um encerramento limpo sem exceção nativa não é crash.
        if monitor_closed and not self.path.with_suffix(".native").exists():
            self.path.unlink(missing_ok=True)
            self.context_path.unlink(missing_ok=True)
            for suffix in (".events", ".events.1", ".monitor", ".stop"):
                self.path.with_suffix(suffix).unlink(missing_ok=True)


def install_native_crash_capture(log_path):
    """Captura falhas nativas que não passam pelos excepthooks Python."""
    global _native_capture
    if _native_capture is not None:
        return
    try:
        _native_capture = _NativeCrashCapture(log_path)
    except Exception as error:
        _stderr(error)


def _close_native_capture():
    global _native_capture
    capture, _native_capture = _native_capture, None
    if capture is not None:
        try:
            capture.close()
        except OSError as error:
            _stderr(error)


atexit.register(_close_native_capture)


def _crash_session_running(path):
    try:
        pid = int(path.stem.split("-")[1])
    except (ValueError, IndexError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        # os.kill não serve como consulta de existência no Windows. Usa
        # apenas acesso de leitura e fecha o handle mesmo se a consulta falhar.
        from ctypes import wintypes
        kernel = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel.OpenProcess.restype = wintypes.HANDLE
        kernel.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel.GetExitCodeProcess.restype = wintypes.BOOL
        kernel.CloseHandle.argtypes = [wintypes.HANDLE]
        kernel.CloseHandle.restype = wintypes.BOOL
        handle = kernel.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return ctypes.get_last_error() != 87  # ERROR_INVALID_PARAMETER: PID encerrado
        try:
            code = wintypes.DWORD()
            return not kernel.GetExitCodeProcess(handle, ctypes.byref(code)) or code.value == 259  # STILL_ACTIVE
        finally:
            kernel.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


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


def _deliver(widget, message, *, immediate=True) -> bool:
    # O fluxo normal passa pelo Log de Eventos, cuja persistência já é feita
    # pelo controlador. Gravar diretamente no SyncLog perderia o conteúdo
    # quando o controlador substituísse o arquivo com a sessão em memória.
    while widget is not None:
        logger = getattr(widget, "log_message", None)
        if callable(logger):
            try:
                logger(message)
                controller = getattr(widget, "controller", None)
                flush = getattr(controller, "flush_synclog", None)
                if immediate and callable(flush):
                    flush()
                return True
            except Exception as error:
                _stderr(error)
                return False
        widget = widget.parentWidget()
    return False


def report_player_decoding(preview, backend, method):
    """Use the normal batched SyncLog path, not a new diagnostic file."""
    try:
        _deliver(preview, f"[PLAYER] {backend}: {method}", immediate=False)
    except Exception as error:
        _stderr(error)


def report_initial_delay_reviewed(review):
    """Preserva o diagnóstico histórico e registra a intervenção confirmada."""
    from ui.widgets.window_layout import analysis_reference_window
    from utils.media_preview_texts import preview_text

    try:
        message = preview_text("initial_delay_reviewed_log")
        if not _deliver(review, message, immediate=False):
            host = analysis_reference_window(review.window())
            if host is not None and host is not review:
                _deliver(host, message, immediate=False)
    except Exception as error:
        _stderr(error)


def report_smart_sync(review, message):
    try:
        _deliver(review, f"[SmartSync] {message}", immediate=False)
    except Exception as error:
        _stderr(error)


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
                    *log_path.parent.glob("TemporalError-*.log"),
                    *log_path.parent.glob("TemporalCrash-*.log")))
    if not files:
        prune_old_dumps(log_path.parent)
        return
    try:
        history = log_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        history = ""
    consumed = []
    changed = False
    for path in files:
        if _active_capture is not None and path == _active_capture.path:
            continue
        native = path.name.startswith("TemporalCrash-")
        if native and _crash_session_running(path):
            continue
        content = path.read_text(encoding="utf-8", errors="replace")
        if path.name.startswith("TemporalFreeze-"):
            owner = re.search(r"^PID: (\d+)", content[:512], re.MULTILINE)
            if owner and _crash_session_running(Path(f"TemporalCrash-{owner[1]}-owner.log")):
                continue
        fatal_trace = any(line.startswith(("Fatal Python error:", "Windows fatal exception:"))
                          for line in content.splitlines())
        fatal_python = any(line.startswith("Fatal Python error:") for line in content.splitlines())
        if path.name.startswith("TemporalFreeze-") and "Timeout (" not in content:
            # Uma sessão encerrada pode deixar somente o cabeçalho. Não é falha.
            hours = load_policy().temporary_hours
            if owner and hours and path.stat().st_mtime < time() - hours * 3600:
                consumed.append(path)
            continue
        marker = f"[TEMPORAL-DIAGNOSTICO {path.stem}]"
        context_path = path.with_suffix(".context")
        if native:
            if context_path.exists():
                context = context_path.read_text(encoding="utf-8", errors="replace")
                content = f"{content}\nÚltimo estado observado da prévia:\n{context}"
            native_path = path.with_suffix(".native")
            native_report = native_path.read_text(encoding="utf-8", errors="replace") if native_path.exists() else ""
            if native_report:
                content += f"\n\n[CRASH][NATIVO-WINDOWS]\n{native_report}"
                content += "\nO módulo identifica onde a falha se manifestou; não prova sozinho sua causa."
            monitor_path = path.with_suffix(".monitor")
            monitor_finished = False
            if monitor_path.exists():
                status_text = monitor_path.read_text(encoding="utf-8", errors="replace")
                content += "\n\nMonitor nativo / código de saída:\n" + status_text
                try:
                    monitor_finished = json.loads(status_text).get("status") == "exited"
                except (ValueError, AttributeError):
                    pass
            journal = read_journal(path.with_suffix(".events"))
            if journal:
                content += "\n\nHistórico recente de operações (JSON por linha):\n" + journal
            dump = path.with_suffix(".dmp")
            if dump.exists():
                content += (f"\nDump nativo preservado: {dump}\nTamanho: {dump.stat().st_size} bytes\n"
                            "Somente o dump concluído mais recente é mantido.\n")
            # O faulthandler pode registrar uma SEH que foi tratada depois.
            # Consulte o encerramento e o monitor externo antes de chamá-la fatal.
            clean_exit = any('"event": "session.clean_exit"' in line for line in journal.splitlines())
            if clean_exit and not native_report and not dump.exists():
                consumed.extend([path, context_path, *(path.with_suffix(suffix) for suffix in (
                    ".events", ".events.1", ".monitor", ".native", ".stop"))])
                continue
            if not native_report and (not fatal_trace or (monitor_finished and not fatal_python)):
                content = (
                    "[CRASH][SESSAO-INTERROMPIDA] O processo anterior terminou sem fechar o monitor.\n"
                    "Não foi capturada uma pilha fatal; a causa do encerramento não foi determinada.\n"
                    + content
                )
                if fatal_trace:
                    content += (
                        "\nO monitor não confirmou uma exceção nativa sem tratamento. "
                        "A pilha do faulthandler pode corresponder a uma exceção tratada antes do encerramento."
                    )
        if marker not in history:
            changed = True
            history = f"{_report(path, content)}\n\n{_SEPARATOR}\n\n{history}".strip()
        consumed.append(path)
        if native:
            consumed.append(context_path)
            consumed.extend(path.with_suffix(suffix) for suffix in (
                ".events", ".events.1", ".monitor", ".native", ".stop"))
    if consumed:
        if changed:
            write_text_atomic(log_path, history)
        # Remova primeiro os sidecars; o .log é a âncora de recuperação.
        for path in sorted(set(consumed), key=lambda p: p.suffix == ".log"):
            path.unlink(missing_ok=True)
    prune_old_dumps(log_path.parent)


class _FreezeCapture:
    """Mantém um descritor estável para o watchdog nativo do faulthandler."""

    def __init__(self, log_path, timeout):
        self.log_path = Path(log_path)
        self.timeout = timeout
        self.file = None
        self.path = None
        self._snapshot_time = None
        self._snapshot_context = None
        self._header_size = 0

    @staticmethod
    def _context_key(context):
        # Posição e busca mudam continuamente durante a reprodução. Mudanças
        # de ação, mídia, faixa e estado de reprodução continuam imediatas.
        return "\n".join(line for line in context.splitlines()
                         if not line.startswith(("Posição do vídeo:", "Busca pendente:", "Leituras ativas:")))

    def refresh(self, context):
        global _active_capture
        if _active_capture is not None and _active_capture is not self:
            _active_capture.close()
        _active_capture = self
        # O watchdog continua sendo rearmado a cada pulso (1 s), mesmo sem I/O.
        faulthandler.cancel_dump_traceback_later()
        report = None
        if self.file is not None and os.fstat(self.file.fileno()).st_size > self._header_size:
            content = self.path.read_text(encoding="utf-8", errors="replace")
            if "Timeout (" in content:
                report = (self.path, _report(self.path, content))
                self.file.close()
                self.file = None
        new_file = self.file is None
        if new_file:
            self.path = self.log_path.with_name(f"TemporalFreeze-{uuid4().hex}.log")
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.file = self.path.open("w+b", buffering=0)
        now = monotonic()
        snapshot = (new_file or (context != self._snapshot_context and (
            self._snapshot_time is None or now - self._snapshot_time >= 10.0
            or self._context_key(context) != self._context_key(self._snapshot_context))))
        if snapshot:
            self.file.seek(0)
            self.file.truncate()
            header = (
                f"[TEMPORAL][CONGELAMENTO] Monitoramento em {datetime.datetime.now():%Y-%m-%d %H:%M:%S}\n"
                f"PID: {os.getpid()}; thread da interface: {threading.get_ident():#x}\n"
                f"Limite sem resposta: {self.timeout:g} s\n"
                f"Último estado persistido da prévia (posição periódica):\n{context}\n\n"
            ).encode("utf-8", "replace")
            self.file.write(header)
            self._header_size = len(header)
            self._snapshot_time = now
            self._snapshot_context = context
            record_event("preview.state", context=context)
            if _native_capture is not None:
                try:
                    _native_capture.context(context)
                except OSError as error:
                    _stderr(error)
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
