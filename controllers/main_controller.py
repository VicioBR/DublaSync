import os
import re
import datetime
import time
import subprocess
import json
from pathlib import Path
from PySide6.QtCore import QObject, Qt, QTimer, QPoint, QSettings, QUrl, QThread, Slot
from shiboken6 import isValid
from PySide6.QtGui import (QAction, QColor, QPen, QPainter, QPixmap, QPolygon,
                           QDesktopServices)
from PySide6.QtWidgets import (QMessageBox, QPushButton, QHBoxLayout, QDialog, QVBoxLayout,
                               QTextEdit, QRadioButton)
from ui.main_window import MainWindow
from ui.components import TrackSelectionDialog, FFmpegInstallerDialog
from ui.dialogs.analysis_message import active_analysis_window, analysis_message_box
from ui.styles import (
    obter_estilo_btn_analyze,
    obter_estilo_btn_cancel,
    obter_estilo_btn_mux,
    obter_estilo_btn_segmented,
    obter_estilo_btn_temporal,
    obter_estilo_btn_sync_audio,
    obter_estilo_btn_utilitario,
    obter_paleta_linha_comando,
    tema_cobalto_ativo,
)
from utils.core_logic import (get_file_info, parse_file_info, format_time, check_dependencies,
                              check_rubberband_available, get_ffmpeg_audio_encoders,
                              )
from utils import ffmpeg_tools as ft
from utils import mkvtoolnix_handler as mth
from utils.audio_sync_texts import _as_tr
from utils.audio_encoding import normalize_audio_props, output_params, reencode_output
from controllers.features.analysis_project import AnalysisProjectController
from utils.number_format import format_milliseconds
from utils.subtitles import SubtitleManager, SubtitleTrack, is_subtitle_path
from utils.translations import tr
from utils.auxiliary_audio_reference import AuxiliaryReference
from utils.subtitle_evidence import SubtitleSource, SubtitleSources
from utils.audio_track_language import audio_track_language
from utils.segmented_texts import tr as tr_trechos
from utils.output_directory import OutputDirectoryError, output_path_for
from utils.output_files import safe_output_destination
from utils.export_errors import export_disk_full, is_export_disk_full_notice
from utils.fps_catalog import FPS_CONVERSIONS
from utils.app_paths import sync_log_path, write_text_atomic
from utils.storage_manager import (synclog_guard, load_policy, retain_log,
                                   SessionLogSnapshot, clear_shared_log, read_log_clear_epoch)
from utils.temporal_diagnostics import import_temporal_diagnostics
from utils.media_commands import build_audio_filter_command, build_ffmpeg_mux_command, build_speed_filter, temporary_audio_path
from utils.qt_worker_lifecycle import retire_worker, retiring_workers_pending
from workers.tasks import SyncWorker, FFmpegWorker
from workers.media_metadata import MediaMetadataWorker
from workers.installer_worker import FFmpegVerifier, FFmpegInstaller


# ====================== HELPERS VISUAIS ======================
def _output_folder_for_file(file_path: str | os.PathLike[str]) -> Path:
    """Retorna a pasta absoluta do mesmo arquivo informado ao diálogo."""
    path = Path(file_path).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve(strict=False).parent


def _criar_icone_mensagem(tipo: str, tamanho: int = 32) -> QPixmap:
    if tipo == "aviso":
        tamanho = int(tamanho * 0.72)
    cores = {
        "erro": "#e74c3c",
        "sucesso": "#2ecc71",
        "aviso": "#f1c40f",
        "info": "#007acc"
    }
    pix = QPixmap(tamanho, tamanho)
    pix.fill(Qt.GlobalColor.transparent)
    p = QPainter(pix)
    p.setRenderHint(QPainter.RenderHint.Antialiasing)
    if tipo == "aviso":
        amarelo, escuro = QColor(cores["aviso"]), QColor("#2b2b2b")
        margem = int(tamanho * 0.16)
        p.setPen(QPen(
            amarelo,
            tamanho * 0.16,
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap,
            Qt.PenJoinStyle.RoundJoin
        ))
        p.setBrush(amarelo)
        p.drawPolygon(QPolygon([
            QPoint(tamanho // 2, margem),
            QPoint(tamanho - margem, tamanho - margem),
            QPoint(margem, tamanho - margem)
        ]))
        p.setPen(QPen(
            escuro,
            max(2, tamanho // 9),
            Qt.PenStyle.SolidLine,
            Qt.PenCapStyle.RoundCap
        ))
        p.drawLine(
            tamanho // 2,
            int(tamanho * 0.34),
            tamanho // 2,
            int(tamanho * 0.62)
        )
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(escuro)
        p.drawEllipse(tamanho // 2 - 2, int(tamanho * 0.68), 4, 4)
    else:
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QColor(cores.get(tipo, "#007acc")))
        p.drawEllipse(0, 0, tamanho, tamanho)
        branco, traco = QColor("#ffffff"), QPen(QColor("#ffffff"), max(2, tamanho // 10))
        traco.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(traco)
        if tipo == "erro":
            m = int(tamanho * 0.30)
            p.drawLine(m, m, tamanho - m, tamanho - m)
            p.drawLine(tamanho - m, m, m, tamanho - m)
        elif tipo == "sucesso":
            p.drawLine(int(tamanho * 0.27), int(tamanho * 0.53), int(tamanho * 0.44), int(tamanho * 0.70))
            p.drawLine(int(tamanho * 0.44), int(tamanho * 0.70), int(tamanho * 0.75), int(tamanho * 0.32))
        else:
            p.setPen(Qt.PenStyle.NoPen)
            p.setBrush(branco)
            p.drawEllipse(tamanho // 2 - 2, int(tamanho * 0.22), 4, 4)
            p.setPen(traco)
            p.drawLine(
                tamanho // 2,
                int(tamanho * 0.42),
                tamanho // 2,
                int(tamanho * 0.76)
            )
    p.end()
    return pix


# Componentes extraídos do controlador para manter responsabilidades isoladas.
from controllers.features.analysis import AnalysisMixin
from controllers.features.audio_sync import AudioSyncMixin
from controllers.features.temporal_sync_controller import TemporalSyncMixin
from controllers.features.batch_sync import BatchSyncController
from controllers.features.extraction import ExtractionController
from controllers.models import SpeedCorrectionResult
        # ====================== CONTROLLER PRINCIPAL ======================
class MainMediaMetadataWorker(QThread):
    """Validate a dropped media file and parse metadata without touching Qt widgets."""

    def __init__(self, path, role, subtitles=()):
        super().__init__()
        self.path = path
        self.role = role
        self.subtitles = tuple(subtitles or ())
        self.result = None
        self.failure = None

    def cancel(self):
        self.requestInterruption()

    def run(self):
        try:
            if self.isInterruptionRequested():
                return
            if not os.path.exists(self.path):
                self.failure = ("reject", tr("media_file_not_found"))
                return
            command = ['ffprobe', '-v', 'error', '-print_format', 'json',
                       '-show_format', '-show_streams', self.path]
            result = ft.run_ffmpeg_subprocess(command, timeout=15, check=False,
                                              cancel_check=self.isInterruptionRequested)
            if result.returncode:
                self.failure = ("inspect", result.stderr.strip() or tr("media_ffprobe_unknown_error"))
                return
            data = json.loads(result.stdout)
            if not any(stream.get('codec_type') == 'audio' for stream in data.get('streams', [])):
                self.failure = ("reject", tr("media_audio_track_invalid"))
                return
        except InterruptedError:
            return
        except Exception as error:
            detail = tr("media_timeout") if isinstance(error, subprocess.TimeoutExpired) else tr(
                "media_unexpected_error").format(value0=str(error))
            self.failure = ("inspect", detail)
            return
        try:
            if not self.isInterruptionRequested():
                self.result = parse_file_info(data)
        except Exception as error:
            self.failure = ("read", error)


class MainController(AnalysisMixin, AudioSyncMixin, TemporalSyncMixin, QObject):
    SYNCLOG_CLEANUP_CHECK_MS = 60 * 60 * 1000
    MAIN_METADATA_CANCEL_DELAY_MS = 350
    EMOJI_PATTERN = re.compile(
        "[\U0001F000-\U0001FAFF\U00002700-\U000027BF\U0000FE0F\U0000200D]"
    )

    def __init__(self, view: MainWindow):
        super().__init__()
        self.view = view
        self.view.controller = self
        self._synclog_history = ""
        self._carregar_synclog()
        self._synclog_flush_timer = QTimer(self)
        self._synclog_flush_timer.setSingleShot(True)
        self._synclog_flush_timer.setInterval(2000)
        self._synclog_flush_timer.timeout.connect(self.flush_synclog)
        self.view.event_log_changed.connect(self._agendar_synclog)
        self._synclog_cleanup_timer = QTimer(self)
        self._synclog_cleanup_timer.timeout.connect(self._limpar_synclog_expirado)
        self._synclog_cleanup_timer.start(self.SYNCLOG_CLEANUP_CHECK_MS)
        self.view.destroyed.connect(self._synclog_flush_timer.stop)
        self.view.destroyed.connect(self._synclog_cleanup_timer.stop)
        self.guide_path = self.dubbed_path = None
        self.guide_dur = self.dubbed_dur = 0
        self.guide_fps = 0.0
        self.guide_audio_idx = 0
        self.guide_has_video = False
        self.audio_info = self.analysis_result = {}
        self._guide_metadata = self._dubbed_metadata = None
        self._auxiliary_enabled = False
        self._auxiliary_selection = -1
        self._auxiliary_reference = None
        self._auxiliary_status = "aux_unavailable"
        self.subtitle_tracks: list[SubtitleTrack] = []
        self.guide_subtitle_tracks: list[SubtitleTrack] = []
        self._pending_audio_subtitle_request = None
        self._corrected_audio = self._process_start_time = self._last_completed_type = self._last_completed_time = None
        self._temporal_audio = None
        self._temporal_global_offset = 0.0
        self._temporal_result = None
        self._temporal_applied_transitions = []
        self._temporal_initial_offset = 0.0
        self._temporal_baked = True
        self._temporal_hybrid_active = False
        self._temporal_full_reencode = None
        self._analysis_done = False
        self._console_last_pct = -10
        self._sync_audio_corrected = None
        self._speed_correction_state = None
        self._operation_generation = 0
        self._preserve_audio_only_on_cancel = False
        self.temporal_worker = None
        self.temporal_ff_worker = None
        self.temporal_dialog = None
        self._temporal_point_dialog = None
        self._segmented_panel = None
        self._segmented_previous_visibility = {}
        self._normal_analysis_after_segmented = False
        self._complete_analysis_start_time = None
        self._analyze_hidden_after_click = False
        self._temporal_hidden_after_click = False
        self._segmented_hidden_after_click = False
        self.audio_sync_worker = None
        self.mkvmerge_worker = None
        self._retiring_workers = []
        self._closing_main = False
        self._closing_application = False
        self._main_close_timer = QTimer(self)
        self._main_close_timer.setInterval(50)
        self._main_close_timer.timeout.connect(self.view.close)
        self.view.destroyed.connect(self._main_close_timer.stop)
        self._main_metadata_worker = None
        self._main_metadata_actions = None
        self._main_metadata_cancel_timer = QTimer(self)
        self._main_metadata_cancel_timer.setSingleShot(True)
        self._main_metadata_cancel_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._main_metadata_cancel_timer.setInterval(self.MAIN_METADATA_CANCEL_DELAY_MS)
        self._main_metadata_cancel_timer.timeout.connect(self._show_main_metadata_cancel)
        self.view.destroyed.connect(self._main_metadata_cancel_timer.stop)
        self._main_metadata_pending = {}
        self._main_metadata_retiring = []
        self._segmented_metadata_worker = None
        self._segmented_metadata_context = None
        ft.refresh_path()
        try:
            check_dependencies()
            if not check_rubberband_available():
                self.view.log_message(tr("log_rubberband_nao_encontrado"))
        except Exception:
            self.view.log_message(tr("log_ffmpeg_nao_encontrado"))
        self.setup_cli_button()
        self.setup_mux_button()
        self.setup_sync_audio_button()
        self.setup_temporal_button()
        self.setup_segmented_button()
        self.view.contextual_help.associate_sync_outputs(self)
        self.analysis_projects = AnalysisProjectController(self)
        self.connect_signals()
        self._setup_ffmpeg_menu_action()
        self._setup_mkvtoolnix_menu_action()
        self.view.settings_page.bind_controller(self)
        self.batch_sync_controller = BatchSyncController(self.view)
        self.extraction_controller = ExtractionController(
            self.view, self._check_and_get_output_path
        )
        self._initialize_empty_session()

    def _initialize_empty_session(self) -> None:
        """Garante que arquivos e resultados anteriores não cheguem à nova execução."""
        self.handle_guide_cleared()
        self.handle_dubbed_cleared()
        self.view.console_text.clear()
        self.view.tab_batch.reset_session()
        self.batch_sync_controller.reset_session()

    def _is_dark(self) -> bool:
        return getattr(self.view, 'is_dark', True)

    def _carregar_synclog(self) -> None:
        """Prepara o histórico persistente sem preencher o Log de Eventos."""
        self._synclog_path = sync_log_path()
        self._synclog_write_error = ""
        self._synclog_snapshot = SessionLogSnapshot()
        self._synclog_last_flush = None
        try:
            with synclog_guard(self._synclog_path):
                sync_log_path(migrate_legacy=True)
                self._synclog_snapshot = SessionLogSnapshot(epoch=read_log_clear_epoch(self._synclog_path))
                # Date legacy records before importing crash reports changes file mtime.
                if self._synclog_path.is_file():
                    original = self._synclog_path.read_text(encoding="utf-8", errors="replace")
                    retained = retain_log(original, fallback=datetime.datetime.fromtimestamp(
                        self._synclog_path.stat().st_mtime))
                    if retained != original.strip():
                        write_text_atomic(self._synclog_path, retained)
                try:
                    import_temporal_diagnostics(self._synclog_path)
                except OSError as error:
                    self._synclog_write_error = str(error)
                if self._synclog_path.is_file():
                    original = self._synclog_path.read_text(encoding="utf-8", errors="replace")
                    history = retain_log(self._sanitizar_log_arquivo(original),
                        fallback=datetime.datetime.fromtimestamp(self._synclog_path.stat().st_mtime))
                    if history != original.strip():
                        write_text_atomic(self._synclog_path, history)
        except OSError as error:
            self._synclog_write_error = str(error)
        self._atualizar_status_synclog()

    def _atualizar_status_synclog(self) -> None:
        if hasattr(self.view, "set_synclog_status"):
            path = str(getattr(self, "_synclog_path", sync_log_path()))
            try:
                has_history = os.path.getsize(path) > 0
            except OSError:
                has_history = False
            self.view.set_synclog_status(
                path,
                has_history,
                getattr(self, "_synclog_write_error", ""),
            )

    def limpar_logs(self) -> None:
        """Limpa o histórico salvo e os logs da sessão após a seleção do usuário."""
        # Grava primeiro: uma falha mantém os logs visíveis e em memória.
        with synclog_guard(self._synclog_path):
            epoch = clear_shared_log(self._synclog_path)
        self._synclog_snapshot = SessionLogSnapshot(epoch=epoch)
        self._synclog_last_flush = None
        self._synclog_flush_timer.stop()
        self._synclog_retry_delay = 2000
        self._synclog_flush_timer.setInterval(2000)
        self._synclog_history = ""
        self._synclog_write_error = ""
        self.view.set_event_log_content("")
        self.view.console_text.clear()
        self._atualizar_status_synclog()

    def _agendar_synclog(self, content: str) -> None:
        """Agrupa eventos normais em uma janela fixa, sem adiar indefinidamente."""
        if not self._synclog_flush_timer.isActive():
            self._synclog_flush_timer.start()

    def flush_synclog(self, *, wait=False) -> None:
        """Persiste o estado atual antes de abrir o histórico ou sair."""
        self._synclog_flush_timer.stop()
        if isinstance(self.view, QObject) and not isValid(self.view):
            return
        log_text = self.view.log_text
        if isinstance(log_text, QObject) and not isValid(log_text):
            return
        if wait:
            self._sincronizar_synclog(log_text.toPlainText(), wait=True)
        else:
            self._sincronizar_synclog(log_text.toPlainText())

    def _sincronizar_synclog(self, content: str, *, wait=False) -> None:
        """Acrescenta a sessão atual ao histórico persistente do SyncLog."""
        current_log = self._sanitizar_log_arquivo(content).strip()
        try:
            with synclog_guard(self._synclog_path, timeout=1.0 if wait else 0):
                policy = load_policy()
                epoch = read_log_clear_epoch(self._synclog_path)
                def fingerprint():
                    try:
                        stat = self._synclog_path.stat()
                        return (stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns)
                    except FileNotFoundError:
                        return None
                now = time.monotonic()
                cached = getattr(self, "_synclog_last_flush", None)
                stamp = fingerprint()
                if (cached is not None and cached[:4] == (current_log, policy, stamp, epoch)
                        and now - cached[4] < 60 and not self._synclog_write_error):
                    return
                try:
                    persisted = self._synclog_path.read_text(encoding="utf-8", errors="replace")
                except FileNotFoundError:
                    persisted = ""
                snapshot = getattr(self, "_synclog_snapshot", SessionLogSnapshot(epoch=epoch))
                retained, next_snapshot = snapshot.prepare(current_log, persisted, epoch, policy)
                if retained != persisted:
                    write_text_atomic(self._synclog_path, retained)
                self._synclog_snapshot = next_snapshot
                self._synclog_last_flush = (current_log, policy, fingerprint(), epoch, now)
            self._synclog_write_error = ""
            self._synclog_retry_delay = 2000
            self._synclog_flush_timer.setInterval(2000)
            self._atualizar_status_synclog()
        except OSError as error:
            error_text = str(error)
            if error_text != self._synclog_write_error:
                self._synclog_write_error = error_text
                try:
                    has_history = self._synclog_path.stat().st_size > 0
                except OSError:
                    has_history = False
                self.view.set_synclog_status(str(self._synclog_path), has_history, error_text)
            # A failed write does not advance the published snapshot. Retry
            # even if no further events arrive; avoid spinning on a busy file.
            if not wait:
                delay = getattr(self, "_synclog_retry_delay", 2000)
                self._synclog_flush_timer.start(delay)
                self._synclog_retry_delay = min(delay * 2, 30000)

    @classmethod
    def _sanitizar_log_arquivo(cls, content: str) -> str:
        """Mantém os logs em texto simples, sem emoticons ou emojis."""
        return cls.EMOJI_PATTERN.sub("", content)

    def _limpar_synclog_expirado(self) -> None:
        """Reaplica retenção individual sem apagar toda a sessão."""
        self._synclog_last_flush = None
        self.flush_synclog()

    def _iniciar_grupo_log_atual(self) -> None:
        """Mantém no topo o bloco referente ao arquivo atualmente processado."""
        source_path = self.guide_path or self.dubbed_path
        if source_path and hasattr(self.view, "start_log_group"):
            self.view.start_log_group(source_path)

    # ====================== CONSOLE ======================
    def _console_start(self):
        self._console_last_pct = -10
        if hasattr(self.view, "console_start"):
            self.view.console_start()

    def _console_line(self, kind: str, text: str):
        if kind == "tech" and text.lower().startswith("ffmpeg "):
            if hasattr(self.view, "log_technical_message"):
                self.view.log_technical_message(text)
        if hasattr(self.view, "console_line"):
            self.view.console_line(kind, text)

    def _console_progress(self, text: str, percent: float):
        pct = int(percent)
        if pct >= 100 or (pct - self._console_last_pct) >= 5:
            self._console_last_pct = pct
            self._console_line("progress", text)

    def _console_end(self):
        if hasattr(self.view, "console_end"):
            self.view.console_end()

    def _registrar_conversao_audio(self, contexto: str) -> None:
        """Registra cada recodificação de áudio que o fluxo realmente inicia."""
        self.view.log_message(tr("audio_conversion_start").format(value0=contexto))

    # ====================== HELPERS DE ESTADO E FFmpeg ======================
    def _resetar_estado_processo(self):
        # Invalida callbacks enfileirados de workers pertencentes à operação
        # anterior. Isso evita que uma análise cancelada altere a UI depois que
        # a pessoa já carregou outros arquivos.
        self._cancel_segmented_metadata()
        self._operation_generation += 1
        self._preserve_audio_only_on_cancel = False
        self._process_start_time = None
        self._complete_analysis_start_time = None
        self._last_completed_type = None
        self._last_completed_time = None

    def _callback_da_operacao_atual(self, callback):
        """Retorna um slot que ignora sinais de uma geração já encerrada."""
        generation = self._operation_generation

        def guarded_callback(*args):
            if generation == self._operation_generation:
                callback(*args)

        return guarded_callback

    def _clear_temporal_state(self):
        self._temporal_video_output = None
        self._temporal_video_mux_active = False
        # A prévia deve parar antes que o resultado usado a cada quadro suma.
        self._close_temporal_point_selection()
        self._temporal_audio = None
        self._temporal_global_offset = 0.0
        self._temporal_result = None
        self._temporal_applied_transitions = []
        self._temporal_initial_offset = 0.0
        self._temporal_baked = True

    def _cancel_temporal_workers(self):
        for attr in ('temporal_worker', 'temporal_ff_worker'):
            w = getattr(self, attr, None)
            if w and w.isRunning():
                w.cancel()

    def _get_audio_encoding_info(self):
        encoder, extension, options = self._get_audio_output()
        return encoder, extension, "-b:a" in options

    def _get_audio_output(self):
        return reencode_output(self.audio_info, get_ffmpeg_audio_encoders())

    def _build_audio_ffmpeg_cmd(self, input_path: str, output_path: str, filter_str: str) -> list:
        enc, _, encoder_opts = self._get_audio_output()
        audio_idx = self.audio_info.get('index', 0)
        return build_audio_filter_command(
            input_path, output_path, audio_idx, enc,
            encoder_opts + output_params(self.audio_info), filter_str,
        )

    @staticmethod
    def _build_speed_filter(selected_filter: str, tempo_str: str) -> str:
        """Monta o filtro de velocidade usado por todos os fluxos de correção."""
        return build_speed_filter(selected_filter, tempo_str)

    def _create_speed_correction_temp_path(self, prefix: str) -> str:
        """Reserva um nome temporário exclusivo; o chamador continua dono da limpeza."""
        _, ext, _ = self._get_audio_encoding_info()
        return temporary_audio_path(f"{prefix}_", ext)

    def _start_speed_correction_pipeline(
        self,
        *,
        selected_filter: str,
        tempo_str: str,
        temporary_path: str,
        on_complete,
    ) -> None:
        """Executa a parte comum: corrigir velocidade e recalcular o offset.

        O callback recebe ``SpeedCorrectionResult``. Ele decide se o áudio será
        salvo isoladamente ou encaminhado ao mux e, portanto, também preserva a
        responsabilidade pela limpeza do temporário.
        """
        filter_str = self._build_speed_filter(selected_filter, tempo_str)
        cmd = self._build_audio_ffmpeg_cmd(self.dubbed_path, temporary_path, filter_str)
        self._registrar_conversao_audio(
            "correção de velocidade em arquivo temporário"
        )
        self._speed_correction_state = {
            "temporary_path": temporary_path,
            "selected_filter": selected_filter,
            "tempo_str": tempo_str,
            "on_complete": on_complete,
        }
        self._console_line("tech", " ".join(cmd))
        self.ff_worker = FFmpegWorker(
            cmd,
            self.dubbed_dur,
            temporary_path,
            tr("mkv_corrigindo")
        )
        self.ff_worker.progress.connect(self._callback_da_operacao_atual(self.update_progress))
        self.ff_worker.finished.connect(self._callback_da_operacao_atual(self._on_speed_correction_encoded))
        self.ff_worker.error.connect(self._callback_da_operacao_atual(self._on_speed_correction_error))
        self.ff_worker.start()

    def _on_speed_correction_encoded(self, corrected_path: str) -> None:
        self._retire_worker("ff_worker")
        state = getattr(self, "_speed_correction_state", None)
        if not state:
            self.operation_error(tr("speed_context_missing"))
            return
        state["corrected_audio_path"] = corrected_path
        self.view.log_message(tr("mkv_analise2"))
        self._worker2 = SyncWorker(
            self.guide_path,
            corrected_path,
            self.guide_dur,
            None,  # SyncWorker probes the corrected duration off the UI thread.
            self.guide_audio_idx,
            0
        )
        self._worker2.progress.connect(self._callback_da_operacao_atual(self.update_progress))
        self._worker2.finished.connect(self._callback_da_operacao_atual(self._on_speed_correction_reanalysed))
        self._worker2.error.connect(self._callback_da_operacao_atual(self._on_speed_correction_error))
        self._worker2.start()

    def _on_speed_correction_reanalysed(self, analysis: dict) -> None:
        self._retire_worker("_worker2")
        state = getattr(self, "_speed_correction_state", None)
        if not state:
            self.operation_error(tr("speed_reanalysis_context_missing"))
            return

        result = SpeedCorrectionResult(
            corrected_audio_path=state["corrected_audio_path"],
            final_offset=float(analysis.get("offset", 0.0)),
            analysis=analysis,
            selected_filter=state["selected_filter"],
            tempo_str=state["tempo_str"],
        )
        on_complete = state["on_complete"]
        self._speed_correction_state = None
        try:
            on_complete(result)
        except Exception as e:
            self.operation_error(str(e))

    def _on_speed_correction_error(self, error: str) -> None:
        self._retire_worker("ff_worker")
        self._retire_worker("_worker2")
        self._speed_correction_state = None
        self.operation_error(error)

    def _apresentar_segunda_analise_velocidade(self, result: dict) -> None:
        """Atualiza diagnóstico e logs compartilhados pelos dois destinos finais."""
        texto_final, bloco_log, _ = self._montar_relatorio(result)
        self.save_analysis_log(bloco_log)
        self._console_line("step", tr("mkv_analise2"))
        self.view.result_label.setText(
            f"<html><body style='margin: 0;'>{texto_final.replace(chr(10), '<br>')}</body></html>"
        )
        if hasattr(self.view, 'log_diagnostic_top'):
            self.view.log_diagnostic_top(bloco_log)
        else:
            self.view.log_message(bloco_log)

    def _formatar_delay_html(self, offset_A: float) -> str:
        delay_ms_assinado = round(offset_A * 1000)
        delay_formatado = format_milliseconds(delay_ms_assinado, always_sign=True)
        delay_ms = abs(delay_ms_assinado)

        # Mantém o resultado do diagnóstico nas mesmas faixas visuais da
        # tabela profissional da aba Lip-Sync.
        if delay_ms <= 40:
            cor = "#2ecc71"  # verde: perfeita/excelente
        elif delay_ms <= 60:
            cor = "#f1c40f"  # amarelo: pode merecer ajuste fino
        elif delay_ms <= 100:
            cor = "#e67e22"  # laranja: assincronia evidente
        else:
            cor = "#e74c3c"  # vermelho: ajuste recomendado

        return (
            f"<span style='color: {cor}; font-weight: bold;'>"
            f"{delay_formatado} ms"
            "</span>"
        )

    def _encontrar_fps_match(self, speed_factor: float, spread: float = float('inf'),
                             dur_ratio: float = None, video_fps: float = None,
                             anchor_count: int = 0, inlier_count: int = 0,
                             speed_factor_ci_low: float = None,
                             speed_factor_ci_high: float = None):
        best_match, best_expr, best_key, best_ratio, min_error = (
            None, None, None, None, float('inf')
        )
        for conversion in FPS_CONVERSIONS:
            ratio_val = conversion.value
            error = abs(speed_factor - ratio_val)
            if dur_ratio is not None:
                error_dur = abs(dur_ratio - ratio_val)
                if error_dur < 0.002 and error_dur < error and error < 0.05 and (speed_factor - 1) * (dur_ratio - 1) > 0:
                    error = error_dur
            if error < min_error:
                min_error = error
                best_match = tr(f"fps_{conversion.key}")
                best_expr = conversion.expression
                best_key = conversion.key
                best_ratio = ratio_val
        factor_ci_width = float('inf')
        candidate_in_interval = False
        if speed_factor_ci_low is not None and speed_factor_ci_high is not None:
            factor_ci_width = max(0.0, speed_factor_ci_high - speed_factor_ci_low)
            candidate_in_interval = (
                best_ratio is not None
                and speed_factor_ci_low <= best_ratio <= speed_factor_ci_high
            )
        confidence = self._calcular_confianca(
            min_error, spread, anchor_count, inlier_count,
            candidate_in_interval, factor_ci_width,
        )
        return best_match, best_expr, best_key, min_error, confidence

    def _calcular_confianca(self, min_error: float, spread: float,
                             anchor_count: int = 0, inlier_count: int = 0,
                             candidate_in_interval: bool = False,
                             factor_ci_width: float = float('inf')) -> str:
        """Classifica a conversão pelo padrão de FPS e pela concordância das âncoras."""
        if anchor_count <= 0 or inlier_count <= 0 or not candidate_in_interval:
            return tr("conf_indeterminada")
        inlier_ratio = inlier_count / anchor_count
        if (
            min_error < 0.003 and spread < 2.0 and factor_ci_width < 0.003
            and anchor_count >= 7 and inlier_ratio >= 0.85
        ):
            return tr("conf_alta")
        if (
            min_error < 0.008 and spread < 5.0 and factor_ci_width < 0.008
            and anchor_count >= 6 and inlier_ratio >= 0.75
        ):
            return tr("conf_media")
        if (
            min_error < 0.030 and spread < 15.0 and factor_ci_width < 0.030
            and anchor_count >= 5 and inlier_ratio >= 0.60
        ):
            return tr("conf_baixa")
        return tr("conf_indeterminada")

    def _inferir_fps_origem_dublagem(self, speed_factor: float):
        if not self.guide_fps or self.guide_fps <= 0 or speed_factor <= 0:
            return None
        return self.guide_fps / speed_factor

    # ====================== VALIDAÇÃO E UI BÁSICA ======================
    def _setup_ffmpeg_menu_action(self) -> None:
        menu = self.view.btn_config.menu()
        if menu is None:
            return
        self.action_ffmpeg = QAction(tr("menu_ffmpeg"), self.view)
        self.action_ffmpeg.triggered.connect(self.open_ffmpeg_installer)
        menu.addAction(self.action_ffmpeg)

    def _setup_mkvtoolnix_menu_action(self) -> None:
        """Adiciona a configuração opcional do mkvmerge ao menu já existente."""
        menu = self.view.btn_config.menu()
        if menu is None:
            return
        self.action_mkvtoolnix = QAction(tr("menu_mkvtoolnix"), self.view, checkable=True)
        valor_salvo = QSettings("Vicio", "DublaSync").value(mth.PREFERENCE_KEY, None)
        if valor_salvo is None:
            habilitado = bool(mth.caminho_configurado_mkvmerge())
        else:
            habilitado = str(valor_salvo).strip().lower() not in {"false", "0", "no"}
        self.action_mkvtoolnix.setChecked(habilitado)
        self.action_mkvtoolnix.toggled.connect(
            lambda ativa: QSettings("Vicio", "DublaSync").setValue(
                mth.PREFERENCE_KEY, ativa
            )
        )
        self.action_mkvtoolnix.triggered.connect(self._ao_alternar_mkvtoolnix)
        menu.addAction(self.action_mkvtoolnix)
        # Mantém a redefinição ao fim do menu, após a configuração da pasta
        # do MKVToolNix, para separar essa ação mais abrangente das demais.
        menu.addSeparator()
        menu.addAction(self.view.action_redefinir_configuracoes)

    def _ao_alternar_mkvtoolnix(self, habilitado: bool) -> None:
        """Abre a seleção do executável ao habilitar o MKVToolNix."""
        if habilitado:
            self._escolher_mkvmerge()

    def _usar_mkvtoolnix(self) -> bool:
        """Indica se o usuário prefere o MKVToolNix ao gerar arquivos MKV."""
        action = getattr(self, "action_mkvtoolnix", None)
        return action is None or action.isChecked()

    def _log_mkvtoolnix(self, message: str) -> None:
        """Centraliza a entrega de eventos técnicos do módulo à UI atual."""
        self.view.log_message(message)
        self._console_line("tech", message)

    def _escolher_mkvmerge(self) -> None:
        """Permite informar manualmente o executável mkvmerge em qualquer sistema."""
        from PySide6.QtWidgets import QFileDialog

        configured = mth.caminho_configurado_mkvmerge()
        initial_dir = str(Path(configured).parent) if configured else ""
        selected_dir = QFileDialog.getExistingDirectory(
            self.view,
            tr("dlg_selecionar_mkvmerge"),
            initial_dir,
        )
        if not selected_dir:
            self.action_mkvtoolnix.setChecked(False)
            return
        executable_path = mth.localizar_mkvmerge(selected_dir)
        if not executable_path:
            self._log_mkvtoolnix(
                tr("log_mkvtoolnix_pasta_sem_exe").format(path=selected_dir)
            )
            self._mostrar_mensagem(
                "aviso",
                tr("popup_mkvtoolnix_invalido"),
                tr("mkvtoolnix_exe_nao_encontrado"),
            )
            return

        validation = mth.validar_mkvmerge(executable_path)
        if validation.valid:
            mth.salvar_caminho_mkvmerge(validation.path)
            extract_validation = mth.validar_mkvextract_configurado()
            self._log_mkvtoolnix(
                tr("log_mkvtoolnix_validado").format(
                    path=validation.path,
                    version=validation.version or "mkvmerge",
                )
            )
            self._mostrar_mensagem(
                "sucesso",
                tr("popup_mkvtoolnix_configurado"),
                tr("mkvtoolnix_configurado").format(
                    path=validation.path,
                    version=validation.version or "mkvmerge",
                ) + "\n" + (
                    tr("mkvextract_disponivel") if extract_validation.valid
                    else tr("mkvextract_indisponivel")
                ),
            )
            return

        self._log_mkvtoolnix(
            tr("log_mkvtoolnix_indisponivel").format(erro=validation.error)
        )
        if validation.path:
            self._log_mkvtoolnix(f"[MKVTOOLNIX] Caminho informado: {validation.path}")
        self._mostrar_mensagem(
            "aviso",
            tr("popup_mkvtoolnix_invalido"),
            tr("mkvtoolnix_invalido"),
        )

    def _is_ffmpeg_missing(self, e: object) -> bool:
        msg = str(e).lower()
        return any(p in msg for p in (
            "winerror 2",
            "winerror 3",
            "não pode encontrar o caminho",
            "o sistema não pode encontrar o arquivo",
            "the system cannot find",
            "no such file or directory",
            "não encontrados no sistema",
            tr("media_tools_missing").lower(),
        ))

    def _eh_cancelamento(self, msg: str) -> bool:
        return any(p in msg.lower() for p in ("cancelad", "canceled", "cancelled"))

    def _estilizar_msgbox(self, msg: QMessageBox, nivel: str) -> None:
        msg.setIconPixmap(_criar_icone_mensagem(nivel))
        is_dark = getattr(self.view.result_label, 'is_dark', True)
        if is_dark and tema_cobalto_ativo():
            dlg_bg, dlg_fg = "#101826", "#9aa8ba"
        else:
            dlg_bg, dlg_fg = ("#2d2d30", "#e7d9b8") if is_dark else ("#f0f0f0", "#333333")
        msg.setStyleSheet(
            f"QMessageBox {{ background-color: {dlg_bg}; color: {dlg_fg}; }} "
            f"QMessageBox QLabel, QMessageBox QCheckBox {{ color: {dlg_fg}; background: transparent; }}"
        )

    @staticmethod
    def _erro_tecnico(texto: object) -> bool:
        """Reconhece saídas de ferramentas que não devem ir para a janela."""
        value = str(texto or "").casefold()
        technical_markers = (
            "ffmpeg", "avformatcontext", "error initializing", "invalid argument",
            "traceback", "winerror", "errno", "0x", "unable to", "[out#",
            "[error", "subprocess", "failed to", "exit code",
        )
        return "\n" in value or any(marker in value for marker in technical_markers)

    def _confirm_manual_analysis(self, *, analysis_window=None):
        from ui.dialogs.inconclusive_analysis import confirm_manual_analysis
        if analysis_window is None:
            analysis_window = active_analysis_window(self)
        return confirm_manual_analysis(self.view, self._estilizar_msgbox, analysis_window=analysis_window)

    def _analysis_message_box(self, analysis_window=None):
        if analysis_window is None:
            analysis_window = active_analysis_window(self)
        return analysis_message_box(self.view, analysis_window)

    def _mostrar_mensagem(self, nivel: str, titulo: str, texto: str, *, analysis_window=None) -> None:
        if nivel == "erro" and not is_export_disk_full_notice(texto) and self._erro_tecnico(texto):
            # O detalhe permite diagnóstico no Log de Eventos, mas não é útil
            # nem legível para quem está usando a interface.
            self.view.log_message(tr("log_technical_error").format(value0=texto))
            titulo = tr("operation_failed_title")
            texto = tr("operation_failed_message")
        msg = self._analysis_message_box(analysis_window)
        msg.setWindowTitle(titulo)
        msg.setText(texto)
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        self._estilizar_msgbox(msg, nivel)
        msg.exec()

    def _mostrar_sucesso_com_pasta(self, titulo: str, texto: str, file_path: str, *, analysis_window=None) -> None:
        msg = self._analysis_message_box(analysis_window)
        msg.setWindowTitle(titulo)
        msg.setText(texto)
        btn_pasta = msg.addButton(tr("btn_abrir_pasta"), QMessageBox.ButtonRole.AcceptRole)
        btn_ok = msg.addButton(tr("qt_ok"), QMessageBox.ButtonRole.RejectRole)
        msg.setDefaultButton(btn_ok)
        self._estilizar_msgbox(msg, "sucesso")
        msg.exec()
        if msg.clickedButton() == btn_pasta:
            try:
                output_folder = _output_folder_for_file(file_path)
                opened = QDesktopServices.openUrl(
                    QUrl.fromLocalFile(str(output_folder))
                )
                if not opened:
                    raise OSError(
                        tr("folder_open_error").format(value0=output_folder)
                    )
            except Exception as e:
                self.view.log_message(tr("log_folder_open_error").format(value0=e))

    def _check_and_get_output_path(self, desired_path: str, on_overwrite_all=None, *, analysis_window=None):
        sources = [getattr(self, "guide_path", None), getattr(self, "dubbed_path", None)]
        for track in getattr(self, "subtitle_tracks", ()):
            sources.extend(SubtitleManager.related_paths(track.path))
        protected = str(safe_output_destination(desired_path, sources))
        if protected != str(desired_path):
            self.view.log_message(tr("output_source_protected").format(path=protected))
            return protected
        if not os.path.exists(desired_path):
            return desired_path
        msg = self._analysis_message_box(analysis_window)
        msg.setWindowTitle(tr("dlg_arquivo_existe_titulo"))
        msg.setText(tr("dlg_arquivo_existe_msg").format(arquivo=os.path.basename(desired_path)))
        btn_sobrescrever = msg.addButton(tr("btn_sobrescrever"), QMessageBox.ButtonRole.AcceptRole)
        btn_sobrescrever_todos = None
        if on_overwrite_all is not None:
            btn_sobrescrever_todos = msg.addButton(
                tr("btn_sobrescrever_todos"),
                QMessageBox.ButtonRole.AcceptRole,
            )
        btn_novo = msg.addButton(tr("btn_gerar_novo"), QMessageBox.ButtonRole.AcceptRole)
        btn_cancelar = msg.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        self._estilizar_msgbox(msg, "aviso")
        msg.exec()
        clicked = msg.clickedButton()
        if clicked == btn_cancelar or clicked is None:
            return None
        if clicked == btn_sobrescrever_todos:
            on_overwrite_all()
            return desired_path
        if clicked == btn_sobrescrever:
            return desired_path
        base, ext = os.path.splitext(desired_path)
        contador, novo_path = 1, f"{base} (1){ext}"
        while os.path.exists(novo_path):
            contador += 1
            novo_path = f"{base} ({contador}){ext}"
        return str(safe_output_destination(novo_path, sources))

    def _output_path_for(self, source_path: str, filename: str):
        """Resolve a saída compartilhada sem alterar a política de colisões."""
        try:
            return str(output_path_for(source_path, filename))
        except OutputDirectoryError as exc:
            if getattr(self, "_temporal_point_dialog", None) is not None:
                failure = export_disk_full(exc)
                if failure is not None:
                    is_video = filename.lower().endswith(".mkv") or getattr(self, "_temporal_video_output", None)
                    self.view.log_technical_message(f"[TEMPORAL] Falha ao preparar a pasta de saída - {failure}")
                    self._mostrar_mensagem("erro", tr("export_disk_full_title"),
                                           failure.notice(audio_only=not is_video))
                    return None
            self._mostrar_mensagem(
                "aviso", tr("output_folder_error_title"), str(exc)
            )
            return None

    def _nome_base_saida_audio(self) -> str:
        """Usa a referência em vídeo como nome da saída de áudio, quando houver."""
        source_path = (
            self.guide_path
            if self.guide_path and self.guide_has_video
            else self.dubbed_path
        )
        return os.path.splitext(os.path.basename(source_path or ""))[0]

    def _start_main_media_metadata(self, path, role, subtitles=()):
        self._cancel_segmented_metadata()
        worker = self._main_metadata_worker
        if worker is not None:
            # A second card may be dropped before the first probe completes.
            # Preserve both roles; for the same role, only the newest file wins.
            if worker.role != role:
                self._main_metadata_pending[role] = (path, role, subtitles)
                return
            self._main_metadata_worker = None
            retire_worker(worker, cancel=True, retained_workers=self._main_metadata_retiring)
        if self._main_metadata_actions is None:
            buttons = [self.view.btn_analyze, self.btn_segmented, self.btn_temporal,
                       self.btn_sync_audio, self.btn_mux]
            buttons.extend(getattr(self, name) for name in ("btn_cmd", "btn_output_folder")
                           if hasattr(self, name))
            cancel = self.view.btn_cancel
            self._main_metadata_actions = ([(button, button.isEnabled()) for button in buttons],
                                           not cancel.isHidden(), cancel.isEnabled())
            for button in buttons:
                button.setEnabled(False)
            # Keep the layout stable for short probes. Disable the actions
            # immediately, but show cancellation only for an ongoing slow probe.
            if not cancel.isHidden():
                cancel.setEnabled(True)
        worker = self._main_metadata_worker = MainMediaMetadataWorker(path, role, subtitles)
        worker.finished.connect(self._finish_main_media_metadata, Qt.ConnectionType.QueuedConnection)
        try:
            worker.start()
            if self.view.btn_cancel.isHidden() and not self._main_metadata_cancel_timer.isActive():
                self._main_metadata_cancel_timer.start()
        except Exception as error:
            self._cancel_main_media_metadata()
            self._mostrar_mensagem("erro", tr("popup_erro"), str(error))

    @Slot()
    def _show_main_metadata_cancel(self):
        worker = self._main_metadata_worker
        if (worker is not None and not worker.isFinished()
                and self._main_metadata_actions is not None and isValid(self.view)):
            self.view.btn_cancel.setEnabled(True)
            self.view.btn_cancel.show()

    def _restore_main_metadata_actions(self):
        self._main_metadata_cancel_timer.stop()
        actions, self._main_metadata_actions = self._main_metadata_actions, None
        if actions is None or not isValid(self.view):
            return
        buttons, visible, enabled = actions
        for button, was_enabled in buttons:
            button.setEnabled(was_enabled)
        self.view.btn_cancel.setEnabled(enabled)
        self.view.btn_cancel.setVisible(visible)

    @Slot()
    def _cancel_main_media_metadata(self):
        worker = getattr(self, "_main_metadata_worker", None)
        self._main_metadata_worker = None
        self._main_metadata_pending.clear()
        self._restore_main_metadata_actions()
        if worker is not None:
            retire_worker(worker, cancel=True, retained_workers=self._main_metadata_retiring)

    def shutdown_main_media_metadata(self):
        self._cancel_segmented_metadata()
        self._cancel_main_media_metadata()
        for worker in list(self._main_metadata_retiring):
            if worker.isRunning():
                worker.cancel()
                worker.wait(3000)

    @Slot()
    def _finish_main_media_metadata(self):
        worker = self.sender()
        if worker is not self._main_metadata_worker or worker is None:
            return
        self._main_metadata_worker = None
        self._restore_main_metadata_actions()
        result, failure = worker.result, worker.failure
        path, role, subtitles = worker.path, worker.role, worker.subtitles
        retire_worker(worker, retained_workers=self._main_metadata_retiring)
        if not isValid(self.view):
            return
        try:
            if failure is not None:
                category, detail = failure
                stamp = datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S")
                if category == "reject":
                    self._registrar_rejeicao(path, role, stamp, detail)
                elif category == "inspect":
                    self.view.log_message(tr("log_media_inspect_error").format(
                        value0=stamp, value1=role, value2=path, value3=detail))
                    self._mostrar_erro_arquivo_incompativel()
                elif self._is_ffmpeg_missing(detail):
                    self.open_ffmpeg_installer()
                else:
                    key = "falha_ler_guia" if role == "GUIA" else "falha_ler_dublado"
                    self._mostrar_mensagem("erro", tr("popup_erro"), tr(key).format(erro=detail))
                return
            if result is None:
                return
            if role == "GUIA":
                self._apply_guide_metadata(path, result, subtitles)
            else:
                self._apply_dubbed_metadata(path, result, subtitles)
        finally:
            if (isValid(self.view) and self._main_metadata_worker is None
                    and self._main_metadata_pending):
                role = next(iter(self._main_metadata_pending))
                self._start_main_media_metadata(*self._main_metadata_pending.pop(role))

    def _registrar_rejeicao(self, filepath, tipo_guia, data_hora, motivo):
        self.view.log_message(tr("log_media_unsupported").format(value0=data_hora, value1=tipo_guia, value2=filepath, value3=motivo))
        self._mostrar_erro_arquivo_incompativel()

    def _mostrar_erro_arquivo_incompativel(self):
        self._mostrar_mensagem(
            "erro",
            tr("media_file_unsupported_title"),
            tr("media_file_unsupported_message")
        )

    # ====================== INSTALAÇÃO DO FFmpeg ======================
    def open_ffmpeg_installer(self) -> None:
        self.ffmpeg_dialog = FFmpegInstallerDialog(self.view)
        self.ffmpeg_dialog.btn_cancel.clicked.connect(self._cancel_ffmpeg_job)
        self.ffmpeg_dialog.btn_reset.clicked.connect(self._confirmar_reset_ffmpeg)
        self.ffmpeg_dialog.set_working()
        self.ffmpeg_dialog.show()
        if ft.ffmpeg_requer_configuracao():
            self.ffmpeg_dialog.set_progress(tr("ffmpeg_config_necessaria"), 0)
            self._mostrar_opcoes_ffmpeg(
                self.ffmpeg_dialog, tr("ffmpeg_reconfigurar_pergunta")
            )
            return
        self.ffmpeg_dialog.append_log(tr("ffmpeg_verificando"))
        self._start_ffmpeg_verify()

    def _confirmar_reset_ffmpeg(self) -> None:
        """Esquece o caminho salvo do FFmpeg após confirmação do usuário."""
        dlg = getattr(self, "ffmpeg_dialog", None)
        if not dlg:
            return

        msg = QMessageBox(dlg)
        msg.setWindowTitle(tr("popup_redefinir_ffmpeg"))
        msg.setText(tr("ffmpeg_reset_confirmacao"))
        self._estilizar_msgbox(msg, "aviso")
        btn_reset = msg.addButton(
            tr("btn_redefinir_config_ffmpeg"), QMessageBox.ButtonRole.AcceptRole
        )
        msg.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        msg.exec()
        if msg.clickedButton() is not btn_reset:
            return

        ft.remover_caminho_ffmpeg()
        dlg.set_progress(tr("ffmpeg_config_redefinida"), 0)
        dlg.append_log(tr("ffmpeg_reset_log"))
        dlg.btn_reset.setEnabled(False)
        dlg.btn_cancel.setEnabled(False)
        dlg.btn_close.setEnabled(True)
        self.view.log_message(tr("ffmpeg_reset_log"))

    def _start_ffmpeg_verify(self) -> None:
        self.ffmpeg_verifier = FFmpegVerifier()
        self.ffmpeg_verifier.finished.connect(self._on_ffmpeg_verified)
        self.ffmpeg_verifier.start()

    def _on_ffmpeg_verified(self, info: dict) -> None:
        dlg = getattr(self, "ffmpeg_dialog", None)
        if not dlg or self._closing_main:
            return
        if info["ok"]:
            ft.marcar_ffmpeg_configurado()
            dlg.set_progress(tr("ffmpeg_pronto"), 100)
            dlg.append_log(tr("log_caminho").format(path=info['path']))
            dlg.append_log(tr("log_versao").format(version=info['version']))
            dlg.append_log(tr("log_rb_disponivel"))
            dlg.set_finished()
            self.view.log_message(tr("log_ffmpeg_verificado").format(path=info['path']))
            return
        dlg.append_log(tr("log_ffmpeg_encontrado_sem_rb") if info["installed"] else tr("log_ffmpeg_nao_encontrado_x"))
        pergunta = tr("ffmpeg_pergunta_sem_rb") if info["installed"] else tr("ffmpeg_pergunta_nao_encontrado")
        self._mostrar_opcoes_ffmpeg(dlg, pergunta)

    def _mostrar_opcoes_ffmpeg(self, dlg, pergunta: str) -> None:
        """Exibe as opções de instalação ou seleção do FFmpeg."""
        msg = QMessageBox(dlg)
        msg.setWindowTitle(tr("popup_instalar_ffmpeg"))
        msg.setText(pergunta)
        self._estilizar_msgbox(msg, "info")
        btn_install = msg.addButton(tr("btn_instalar_agora"), QMessageBox.ButtonRole.AcceptRole)
        btn_pick = msg.addButton(tr("btn_escolher_pasta"), QMessageBox.ButtonRole.ActionRole)
        msg.addButton(tr("btn_mais_tarde"), QMessageBox.ButtonRole.RejectRole)
        msg.exec()
        clicked = msg.clickedButton()
        if clicked == btn_install:
            dlg.set_working()
            self.ffmpeg_installer = FFmpegInstaller(use_fallback=True)
            self.ffmpeg_installer.progress.connect(dlg.set_progress)
            self.ffmpeg_installer.finished.connect(self._on_ffmpeg_installed)
            self.ffmpeg_installer.error.connect(self._on_ffmpeg_error)
            self.ffmpeg_installer.start()
        elif clicked == btn_pick:
            self._escolher_pasta_ffmpeg(dlg)
        else:
            dlg.append_log(tr("ffmpeg_instalacao_recusada"))
            dlg.set_progress(tr("verificacao_concluida"), 100)
            dlg.set_finished()

    def _escolher_pasta_ffmpeg(self, dlg) -> None:
        from PySide6.QtWidgets import QFileDialog
        pasta = QFileDialog.getExistingDirectory(dlg, tr("dlg_selecionar_pasta_ffmpeg"))
        if not pasta:
            return
        exe_path = ft.find_ffmpeg_exe_in(pasta)
        if not exe_path:
            self._mostrar_mensagem(
                "aviso",
                tr("popup_ffmpeg_nao_encontrado"),
                tr("ffmpeg_nenhum_exe_pasta").format(pasta=pasta)
            )
            return
        info = ft.verify(exe_path)
        if not info["ok"]:
            self._mostrar_mensagem(
                "aviso",
                tr("popup_ffmpeg_nao_encontrado"),
                tr("ffmpeg_pergunta_sem_rb"),
            )
            return
        bin_dir = str(Path(exe_path).parent)
        ft.salvar_caminho_ffmpeg(bin_dir)
        ft.refresh_path()
        ft.add_to_user_path(bin_dir)
        linhas = [
            tr("log_caminho").format(path=info['path']),
            tr("log_versao").format(version=info['version']),
            tr("log_rb_disponivel"),
            tr("log_rb_salvo_path")
        ]
        self.view.log_message(tr("log_ffmpeg_configurado").format(path=info['path']))
        if dlg:
            for l in linhas:
                dlg.append_log(l)
            dlg.set_progress(tr("popup_ffmpeg_configurado"), 100)
            dlg.set_finished()
        else:
            self._mostrar_mensagem("sucesso", tr("popup_ffmpeg_configurado"), "\n".join(linhas))

    def _on_ffmpeg_installed(self, result: dict) -> None:
        dlg = getattr(self, "ffmpeg_dialog", None)
        if not dlg:
            return
        if result.get("installed"):
            ft.marcar_ffmpeg_configurado()
        if result.get("ok"):
            dlg.set_progress(tr("ffmpeg_instalado_verificado"), 100)
            dlg.append_log(tr("log_caminho").format(path=result['path']))
            dlg.append_log(tr("log_versao").format(version=result['version']))
            dlg.append_log(tr("log_rb_disponivel"))
            self.view.log_message(tr("log_ffmpeg_instalado").format(path=result['path']))
        else:
            dlg.set_progress(tr("ffmpeg_instalado_pendencias"), 100)
            dlg.append_log(tr("log_rb_nao_disponivel"))
            self.view.log_message(tr("log_ffmpeg_sem_rb"))
        dlg.set_finished()

    def _on_ffmpeg_error(self, message: str) -> None:
        dlg = getattr(self, "ffmpeg_dialog", None)
        if not dlg:
            return
        dlg.append_log(message)
        if self._eh_cancelamento(message):
            dlg.progress_lbl.setText(tr("cancelado"))
        else:
            dlg.set_progress(tr("falha_operacao"), 100)
            self.view.log_message(tr("log_ffmpeg_erro").format(erro=message))
        dlg.set_finished()

    def _cancel_ffmpeg_job(self) -> None:
        installer = getattr(self, "ffmpeg_installer", None)
        if installer and installer.isRunning():
            installer.cancel()
        dlg = getattr(self, "ffmpeg_dialog", None)
        if dlg:
            dlg.append_log(tr("cancelado_fechar"))
            dlg.progress_lbl.setText(tr("cancelado"))
            dlg.set_finished()

    # ====================== INJEÇÃO DE BOTÕES NA UI ======================
    def _inserir_botao_na_barra_acoes(self, widget, fallback_index: int = 1, after_widget=None):
        layout = self.view.sync_action_layout
        if after_widget is not None and layout.indexOf(after_widget) >= 0:
            layout.insertWidget(layout.indexOf(after_widget) + 1, widget)
        else:
            layout.insertWidget(min(fallback_index, layout.count()), widget)

    def _sync_audio_button_text(self) -> str:
        return _as_tr("btn", "Sincronizar Áudio")

    def setup_cli_button(self):
        self.btn_cmd = QPushButton(tr("btn_cmd"), self.view)
        self.btn_cmd.setObjectName("btnCmd")
        self.btn_cmd.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cmd.setStyleSheet(obter_estilo_btn_utilitario(self._is_dark()))
        self.btn_cmd.hide()
        self.btn_cmd.clicked.connect(self.show_cli_window)
        self.btn_output_folder = QPushButton(tr("batch_btn_output_folder"), self.view)
        self.btn_output_folder.setObjectName("btnOutputFolder")
        self.btn_output_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_output_folder.setStyleSheet(obter_estilo_btn_utilitario(self._is_dark()))
        self.btn_output_folder.setToolTip(tr("output_folder_open"))
        self.btn_output_folder.hide()
        self._main_output_path = ""
        self.btn_output_folder.clicked.connect(self._open_main_output_folder)
        if hasattr(self.view, 'progress_lbl'):
            parent = self.view.progress_lbl.parentWidget()
            if parent and parent.layout():
                layout = parent.layout()
                for i in range(layout.count()):
                    item = layout.itemAt(i)
                    if item and item.widget() == self.view.progress_lbl:
                        hbox = QHBoxLayout()
                        hbox.setContentsMargins(0, 0, 0, 0)
                        layout.takeAt(i)
                        hbox.addWidget(self.view.progress_lbl)
                        hbox.addStretch()
                        hbox.addWidget(self.btn_cmd)
                        hbox.addWidget(self.btn_output_folder)
                        layout.insertLayout(i, hbox)
                        break

    def _set_main_output_folder_path(self, output_path: str) -> None:
        """Exibe a pasta gerada no lugar do atalho de linha de comando."""
        self._main_output_path = str(output_path or "")
        available = bool(self._main_output_path)
        self.btn_output_folder.setVisible(available)
        self.btn_output_folder.setEnabled(available)
        if available:
            self.btn_cmd.hide()

    def _clear_main_output_folder_path(self) -> None:
        self._main_output_path = ""
        self.btn_output_folder.hide()

    def _open_main_output_folder(self) -> None:
        if not self._main_output_path:
            return
        try:
            output_folder = _output_folder_for_file(self._main_output_path)
            opened = QDesktopServices.openUrl(QUrl.fromLocalFile(str(output_folder)))
            if not opened:
                raise OSError(tr("folder_open_error").format(value0=output_folder))
        except Exception as exc:
            self.view.log_message(tr("log_folder_open_error").format(value0=exc))

    def setup_mux_button(self):
        self.btn_mux = QPushButton(tr("btn_sincronizar_video"), self.view)
        self.btn_mux.setObjectName("btnMux")
        self.btn_mux.setMinimumHeight(40)
        self.btn_mux.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mux.setToolTip(tr("tooltip_sincronizar_mkv"))
        self.btn_mux.setStyleSheet(obter_estilo_btn_mux(self._is_dark()))
        self.btn_mux.hide()
        self.btn_mux.clicked.connect(self._on_sync_video_clicked)
        self._inserir_botao_na_barra_acoes(self.btn_mux, after_widget=self.view.btn_analyze)
        self.view.watch_sync_action_button(self.btn_mux, "mux")

    def setup_sync_audio_button(self):
        self.btn_sync_audio = QPushButton(self._sync_audio_button_text(), self.view)
        self.btn_sync_audio.setObjectName("btnSyncAudio")
        self.btn_sync_audio.setMinimumHeight(40)
        self.btn_sync_audio.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_audio.setToolTip(tr("tooltip_sincronizar_audio"))
        self.btn_sync_audio.setStyleSheet(obter_estilo_btn_sync_audio(self._is_dark()))
        self.btn_sync_audio.hide()
        self.btn_sync_audio.clicked.connect(self._on_sync_audio_clicked)
        self._inserir_botao_na_barra_acoes(
            self.btn_sync_audio, fallback_index=2, after_widget=self.btn_mux)
        self.view.watch_sync_action_button(self.btn_sync_audio, "sync_audio")

    def setup_temporal_button(self):
        self.btn_temporal = QPushButton(tr("btn_analise_temporal"), self.view)
        self.btn_temporal.setObjectName("btnTemporal")
        self.btn_temporal.setMinimumHeight(40)
        self.btn_temporal.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_temporal.setToolTip(tr("tooltip_analise_temporal"))
        self.btn_temporal.setStyleSheet(obter_estilo_btn_temporal(self._is_dark()))
        self.btn_temporal.hide()
        self.btn_temporal.clicked.connect(self._on_temporal_clicked)
        after = getattr(self, "btn_sync_audio", None)
        self._inserir_botao_na_barra_acoes(
            self.btn_temporal,
            fallback_index=3,
            after_widget=after
        )
        self.view.watch_sync_action_button(self.btn_temporal, "temporal")

    def setup_segmented_button(self):
        self.btn_segmented = QPushButton(tr_trechos("segmentada_btn"), self.view)
        self.btn_segmented.setObjectName("btnSegmentedAnalysis")
        self.btn_segmented.setMinimumHeight(40)
        self.btn_segmented.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_segmented.setToolTip(tr_trechos("segmentada_info"))
        self.btn_segmented.setStyleSheet(obter_estilo_btn_segmented(self._is_dark()))
        self.btn_segmented.hide()
        self.btn_segmented.clicked.connect(self._on_segmented_clicked)
        self._inserir_botao_na_barra_acoes(
            self.btn_segmented, fallback_index=4, after_widget=self.btn_temporal)
        self.view.watch_sync_action_button(self.btn_segmented, "segmented")

    def open_segmented_analysis(self, *, continue_normal_analysis: bool = False):
        if not (self.guide_path and self.dubbed_path):
            return
        if self._main_metadata_worker is not None or self._segmented_metadata_worker is not None:
            return
        if self._segmented_panel is not None:
            self._segmented_panel._unified_window.start_analysis()
            return
        if self.view.btn_cancel.isVisible():
            return
        # The normal action bar already provides cancellation; no modal dialog
        # is needed for this short metadata preflight. Restore its original
        # visibility before binding the review, so its own snapshot stays valid.
        buttons = [self.view.btn_analyze, self.view.btn_cancel, self.btn_segmented,
                   self.btn_temporal, self.btn_sync_audio, self.btn_mux]
        buttons.extend(getattr(self, name) for name in ("btn_cmd", "btn_output_folder")
                       if hasattr(self, name))
        visibility = {button: (not button.isHidden(), button.isEnabled()) for button in buttons}
        self._segmented_metadata_context = (
            self._operation_generation, continue_normal_analysis, visibility)
        worker = self._segmented_metadata_worker = MediaMetadataWorker((self.dubbed_path,), get_file_info)
        action = self.view.btn_analyze if continue_normal_analysis else self.btn_segmented
        try:
            self._mostrar_acao_em_andamento(action)
            worker.finished.connect(self._finish_segmented_metadata, Qt.ConnectionType.QueuedConnection)
            worker.start()
        except Exception as error:
            self._cancel_segmented_metadata()
            self._mostrar_mensagem("erro", tr("popup_erro"), str(error))

    def _release_segmented_metadata(self, *, cancel=False):
        worker = getattr(self, "_segmented_metadata_worker", None)
        if worker is None:
            return None
        context = self._segmented_metadata_context
        self._segmented_metadata_worker = None
        self._segmented_metadata_context = None
        retire_worker(worker, cancel=cancel, retained_workers=self._main_metadata_retiring)
        if not isValid(self.view) or context[0] != self._operation_generation:
            return None
        _, continue_normal_analysis, visibility = context
        for button, (visible, enabled) in visibility.items():
            button.setEnabled(enabled)
            button.setVisible(visible)
        return continue_normal_analysis

    def _cancel_segmented_metadata(self):
        continuation = self._release_segmented_metadata(cancel=True)
        if continuation is not None:
            self._restore_cancelled_segmented_open(continuation)

    @Slot()
    def _finish_segmented_metadata(self):
        worker = self.sender()
        if worker is None or worker is not self._segmented_metadata_worker:
            return
        metadata, error = worker.result, worker.error
        cancelled = worker.isInterruptionRequested()
        continue_normal_analysis = self._release_segmented_metadata()
        if continue_normal_analysis is None:
            return
        try:
            if cancelled or (metadata is None and error is None):
                self._restore_cancelled_segmented_open(continue_normal_analysis)
                return
            if error is not None:
                raise error
            _, _, _, streams = metadata[0]
            window = self._build_segmented_window(streams[self.audio_info.get("index", 0)])
            self._bind_segmented_window(window, continue_normal_analysis=continue_normal_analysis)
            window.start_analysis()
        except Exception as error:
            if not isValid(self.view):
                return
            if self._segmented_panel is not None:
                self._segmented_panel.close()
            self._restore_cancelled_segmented_open(continue_normal_analysis)
            self._mostrar_mensagem("erro", tr("popup_erro"), str(error))

    def _restore_cancelled_segmented_open(self, continue_normal_analysis):
        if continue_normal_analysis:
            self._normal_analysis_after_segmented = False
            self._complete_analysis_start_time = None
            self._analyze_hidden_after_click = False
            self.view.btn_analyze.show()
        self._segmented_hidden_after_click = False
        self._atualizar_botao_analise_segmentada()

    def _build_segmented_window(self, stream):
        from ui.dialogs.correction_mode import confirm_segmented_full_reencode
        from ui.dialogs.segmented_analysis_dialog import SegmentedAnalysisDialog

        window = SegmentedAnalysisDialog(
            self.view, self.guide_path, self.guide_audio_idx, self.guide_dur,
            self.dubbed_path, self.audio_info.get("index", 0), self.dubbed_dur, stream,
            self.subtitle_tracks, self.view.log_message,
            lambda level, title, message: self._mostrar_mensagem(level, title, message, analysis_window=window),
            lambda path: self._mostrar_sucesso_com_pasta(tr("popup_sucesso"), path, path, analysis_window=window),
            lambda: self._choose_temporal_output_mode(analysis_window=window),
            lambda reason: confirm_segmented_full_reencode(
                self.view, reason, self._estilizar_msgbox, analysis_window=window),
            self._iniciar_log_saida_segmentada, self.view.log_technical_message,
            output_path_resolver=lambda path: self._check_and_get_output_path(path, analysis_window=window),
            reference_fps=self.guide_fps if self.guide_has_video else 0.0,
            has_video=self.guide_has_video, projects=self.analysis_projects,
            confirm_manual_cb=lambda: self._confirm_manual_analysis(analysis_window=window),
            auxiliary=getattr(self, "_auxiliary_reference", None),
            auxiliary_report=self._auxiliary_report, subtitle_sources=self._subtitle_sources())
        return window

    def _bind_segmented_window(self, window, *, continue_normal_analysis=False, analyzing=True):
        panel = self._segmented_panel = window.backend
        self._normal_analysis_after_segmented = continue_normal_analysis
        if analyzing:
            widgets = [
                self.view.result_label, self.view.console_text, self.view.btn_analyze,
                self.view.btn_cancel, self.btn_segmented, self.btn_temporal, self.btn_sync_audio, self.btn_mux,
            ]
            widgets.extend(getattr(self, name) for name in ("btn_cmd", "btn_output_folder")
                           if hasattr(self, name))
            self._segmented_previous_visibility = {
                widget: (not widget.isHidden(), widget.isEnabled()) for widget in widgets
            }
            for widget in widgets:
                widget.hide()
        panel.closed.connect(self._on_segmented_panel_closed)
        panel.state_changed.connect(self._on_segmented_state_changed)
        panel.report_changed.connect(self._on_segmented_analysis_report)
        window.analysis_started.connect(self._on_segmented_analysis_started)
        window.analysis_finished.connect(self._on_segmented_analysis_finished)

    def _on_segmented_analysis_started(self):
        self._complete_analysis_start_time = (
            time.time() if self._normal_analysis_after_segmented else None
        )
        self._console_start()
        action = self.view.btn_analyze if self._normal_analysis_after_segmented else self.btn_segmented
        self._mostrar_acao_em_andamento(action)

    def _on_segmented_analysis_report(self, text: str):
        panel = self._segmented_panel
        if panel is not None and panel._unified_window._analysis_on_main:
            if (self._normal_analysis_after_segmented and panel.analysis is not None
                    and not panel.analysis["ops"]):
                return
            self.view.result_label.setText(text)
            self.view.console_text.setHtml(text)
            bar = self.view.console_text.verticalScrollBar()
            bar.setValue(bar.maximum())

    def _on_segmented_analysis_finished(self):
        panel = self._segmented_panel
        if panel is None:
            return
        window = panel._unified_window
        speed_diagnosis = bool(panel.analysis and
                               panel.analysis.get("diagnostico", {}).get("requires_speed_correction"))
        continue_normal = bool(
            self._normal_analysis_after_segmented
            and panel.analysis is not None
            and not panel.analysis["ops"]
            and not panel.analysis.get("manual_review", False)
        )
        started_at = self._complete_analysis_start_time
        self._complete_analysis_start_time = None
        self._normal_analysis_after_segmented = False
        if continue_normal:
            panel.close()
            self._analyze_hidden_after_click = True
            self.view.btn_analyze.hide()
            self.start_analysis(started_at=started_at)
            return
        if window.review is None and not window.isVisible():
            # Sem janela de resultado, a mensagem permanece na área principal.
            panel.close()
        else:
            for widget, (visible, enabled) in self._segmented_previous_visibility.items():
                widget.setEnabled(enabled)
                widget.setVisible(visible)
            self.btn_sync_audio.hide()
            self.btn_mux.hide()
            if window.review is not None:
                self.view.result_label.setText(self.view.progress_lbl.text())
            elif speed_diagnosis:
                self.view.result_label.setText(panel.result.text())
        if panel._inconclusive_diagnosis:
            self.view.progress_lbl.setText(tr("analysis_inconclusive_title"))
            self.view.result_label.hide()
            self.view.console_text.show()
        else:
            self._console_end()
        self.view.btn_cancel.hide()
        self.btn_segmented.setEnabled(True)
        self._segmented_hidden_after_click = False
        self._atualizar_botao_analise_segmentada()

    def _iniciar_log_saida_segmentada(self, output: str, report: str) -> None:
        self._iniciar_grupo_log_atual()
        self.view.set_active_log_output(output)
        if report:
            self.view.log_diagnostic_top(report)
            self.save_analysis_log(report)

    def _on_segmented_clicked(self):
        if not (self.guide_path and self.dubbed_path):
            return
        self._segmented_hidden_after_click = True
        self.btn_segmented.hide()
        self.open_segmented_analysis()

    def _atualizar_botao_analise_segmentada(self):
        self.btn_segmented.setVisible(bool(
            self.guide_path and self.dubbed_path
            and not self._segmented_hidden_after_click))

    def _on_segmented_panel_closed(self):
        panel = self._segmented_panel
        if panel is None:
            return
        self._segmented_panel = None
        self._normal_analysis_after_segmented = False
        self._complete_analysis_start_time = None
        self.view.sync_bottom_layout.removeWidget(panel)
        panel.deleteLater()
        for widget, (visible, enabled) in self._segmented_previous_visibility.items():
            widget.setEnabled(enabled)
            widget.setVisible(visible)
        self._segmented_previous_visibility = {}
        self.btn_mux.hide()
        self.btn_sync_audio.hide()
        self._analyze_hidden_after_click = False
        self.view.btn_analyze.show()
        self._segmented_hidden_after_click = False
        self.btn_segmented.setEnabled(True)
        self._atualizar_botao_analise_segmentada()
        if panel._inconclusive_diagnosis:
            self.view.result_label.hide()
            self.view.console_text.show()
        self.view.show()
        self.view.raise_()
        self.view.activateWindow()

    def _on_segmented_state_changed(self, busy: bool, ready: bool):
        panel = self._segmented_panel
        if panel is None:
            return
        if panel._unified_window is not None:
            return
        # Replanejar os checks não muda a operação mostrada na barra principal.
        if panel._pending_selected is not None:
            return
        has_breaks = bool(panel.analysis and panel.analysis["ops"])
        if not busy:
            self._analyze_hidden_after_click = False
        self.view.btn_analyze.setVisible(not busy and not self._analyze_hidden_after_click)
        self.btn_temporal.setVisible(not busy and bool(
            self.guide_path and self.dubbed_path
            and not self._temporal_hidden_after_click))
        self.btn_temporal.setEnabled(not busy)
        self.btn_segmented.setVisible(not busy and not self._segmented_hidden_after_click)
        self.btn_segmented.setEnabled(not busy)
        self.btn_mux.setVisible(not busy and has_breaks)
        self.btn_sync_audio.setVisible(not busy and has_breaks)
        self.btn_mux.setEnabled(ready)
        self.btn_sync_audio.setEnabled(ready)
        self.view.btn_cancel.setVisible(busy)
        self.view.btn_cancel.setEnabled(busy)
        if busy:
            self._mostrar_acao_em_andamento(self.btn_segmented)

    def _on_sync_video_clicked(self):
        if self._segmented_panel is not None:
            self._segmented_panel._corrigir(False)
        else:
            self.start_mux()

    def _on_sync_audio_clicked(self):
        if self._segmented_panel is not None:
            self._segmented_panel._corrigir(True)
        else:
            self.start_sync_audio()

    def _on_main_analyze_clicked(self):
        if self._segmented_panel is not None:
            self._segmented_panel.close()
        self._analyze_hidden_after_click = True
        self.view.btn_analyze.hide()
        self._temporal_hidden_after_click = False
        self._segmented_hidden_after_click = False
        if self.view.analise_completa_habilitada():
            self.open_segmented_analysis(continue_normal_analysis=True)
            return
        self.start_analysis()

    def _on_temporal_clicked(self):
        if self._segmented_panel is not None:
            self._segmented_panel.close()
        if not (self.guide_path and self.dubbed_path):
            return
        self._temporal_hidden_after_click = True
        self.btn_temporal.hide()
        self.open_temporal_analysis()

    def _on_main_cancel_clicked(self):
        if self._main_metadata_worker is not None:
            self._cancel_main_media_metadata()
            return
        if self._segmented_metadata_worker is not None:
            self._cancel_segmented_metadata()
            return
        if self._segmented_panel is not None:
            self._normal_analysis_after_segmented = False
            self._complete_analysis_start_time = None
            self._segmented_panel._cancelar()
        else:
            self.cancel_operation()

    def _mostrar_acao_em_andamento(self, action: QPushButton) -> None:
        """Mantém na barra somente a ação em curso e o botão Cancelar."""
        buttons = (
            self.view.btn_analyze, self.btn_mux,
            self.btn_sync_audio, self.btn_temporal, self.btn_segmented,
        )
        for button in buttons:
            button.setVisible(button is action)
        action.setEnabled(False)
        for name in ("btn_cmd", "btn_output_folder"):
            if hasattr(self, name):
                getattr(self, name).hide()
        self.view.btn_cancel.setStyleSheet(obter_estilo_btn_cancel(self._is_dark()))
        self.view.btn_cancel.setEnabled(True)
        self.view.btn_cancel.show()

    # ====================== FLUXO DE ARQUIVOS (CARDS) ======================
    def connect_signals(self):
        self.view.card_guide.file_dropped.connect(self.handle_guide_dropped)
        self.view.card_guide.files_dropped.connect(self.handle_guide_files_dropped)
        self.view.card_dubbed.files_dropped.connect(self.handle_dubbed_files_dropped)
        self.view.card_guide.file_cleared.connect(self.handle_guide_cleared)
        self.view.card_dubbed.file_cleared.connect(self.handle_dubbed_cleared)
        self.view.btn_analyze.clicked.connect(self._on_main_analyze_clicked)
        self.view.btn_cancel.clicked.connect(self._on_main_cancel_clicked)
        self.view.idioma_changed.connect(self.retraduzir_relatorio)
        control = getattr(self.view, "auxiliary_audio", None)
        if control is not None:
            control.checkbox.toggled.connect(self._change_auxiliary_audio)
            control.choice.currentIndexChanged.connect(self._change_auxiliary_audio)

    def _refresh_auxiliary_audio(self):
        self._auxiliary_reference = None
        if self._auxiliary_enabled:
            self._auxiliary_reference = AuxiliaryReference.from_selection(
                self.guide_path, self.guide_audio_idx, self._guide_metadata,
                self.dubbed_path, self.audio_info.get("index", 0), self._dubbed_metadata,
                self._auxiliary_selection)
        self._auxiliary_status = "aux_available" if self._auxiliary_reference else "aux_unavailable"
        self._display_auxiliary_audio()

    def _display_auxiliary_audio(self):
        control = getattr(self.view, "auxiliary_audio", None)
        if control is not None:
            streams = self._dubbed_metadata[3] if self._dubbed_metadata else ()
            control.set_state(self._auxiliary_enabled, streams, self.audio_info.get("index", 0),
                              self._auxiliary_selection, self._auxiliary_status, self._auxiliary_language())

    def _auxiliary_language(self):
        if self._guide_metadata:
            return audio_track_language(self._guide_metadata[3][self.guide_audio_idx])
        return None

    def _change_auxiliary_audio(self, _):
        if (self._main_metadata_worker is not None or self._segmented_metadata_worker is not None
                or not self.view.btn_cancel.isHidden()):
            self._display_auxiliary_audio()
            return
        control = self.view.auxiliary_audio
        enabled, selection = control.checkbox.isChecked(), control.choice.currentData()
        if (enabled, selection) == (self._auxiliary_enabled, self._auxiliary_selection):
            return
        self._auxiliary_enabled, self._auxiliary_selection = enabled, selection
        self._refresh_auxiliary_audio()
        self._limpar_audio_temp()
        self._limpar_sync_audio_temp()
        self._resetar_estado_processo()
        self.analysis_result = {}
        self._analyze_hidden_after_click = False
        self._temporal_hidden_after_click = False
        self._segmented_hidden_after_click = False
        self.check_ready()

    def _auxiliary_report(self, status, detail):
        if self._auxiliary_reference is not None and status and getattr(self.view, "auxiliary_audio", None) is not None:
            self._auxiliary_status = status
            self.view.auxiliary_audio.set_status(status)
        self.view.log_technical_message(detail)

    def _subtitle_sources(self):
        return SubtitleSources(
            SubtitleSource.from_media(self.guide_path, getattr(self, "guide_subtitle_tracks", ()),
                                      getattr(self, "_guide_metadata", None), discover=True),
            SubtitleSource.from_media(self.dubbed_path, getattr(self, "subtitle_tracks", ()),
                                      getattr(self, "_dubbed_metadata", None)))

    def _atualizar_card_guia(self) -> None:
        info = getattr(self, "_guide_info", None)
        if not info:
            return
        has_video = self.guide_has_video
        card = self.view.card_guide
        card.set_icon_name("film" if has_video else "audio-waveform")
        duration = format_time(info['dur']) if info['dur'] > 0 else tr('card_duration_unavailable')
        details = f"<b>{info['nome']}</b><br>{tr('card_duracao').format(v=duration)}"
        if has_video:
            details += f"<br>{tr('card_fps').format(v=info['fps'] or 'N/A')}"
        if (tracks := getattr(self, "guide_subtitle_tracks", ())):
            details += f"<br>✔ {tr('reference_subtitle_count').format(count=len(tracks))}"
        card.update_info(details, info['nome'])

    def _atualizar_card_dublado(self) -> None:
        info = getattr(self, "_dubbed_info", None)
        if not info:
            return
        subtitle_count = len(self.subtitle_tracks)
        subtitle_line = f"<br>✔ Legendas: {subtitle_count}" if subtitle_count else ""
        duration = format_time(info['dur']) if info['dur'] > 0 else tr('card_duration_unavailable')
        self.view.card_dubbed.update_info(
            f"<b>{info['nome']}</b><br>{tr('card_duracao').format(v=duration)}"
            f"{subtitle_line}",
            info['nome'],
        )

    def _install_analysis_project_media(self, media):
        self._cancel_segmented_metadata()
        self._cancel_main_media_metadata()
        if self._segmented_panel is not None:
            self._segmented_panel.close()
        self._close_temporal_point_selection()
        for key, value in media.items():
            setattr(self, key, value)
        self._refresh_auxiliary_audio()
        self._resetar_estado_processo()
        self.analysis_result = {}
        self._guide_info = {"nome": os.path.basename(self.guide_path), "dur": self.guide_dur,
                            "fps": self.guide_fps, "faixa": self.guide_audio_idx}
        self._dubbed_info = {"nome": os.path.basename(self.dubbed_path), "dur": self.dubbed_dur}
        self._iniciar_grupo_log_atual()
        self._atualizar_card_guia()
        self._atualizar_card_dublado()
        self._analyze_hidden_after_click = False
        self._temporal_hidden_after_click = False
        self._segmented_hidden_after_click = False
        self.check_ready()

    def handle_guide_files_dropped(self, paths: list[str]):
        self._handle_media_and_subtitles(paths, reference=True)

    def handle_guide_dropped(self, path: str, subtitles=()):
        self._start_main_media_metadata(path, "GUIA", subtitles)

    def _apply_guide_metadata(self, path, metadata, subtitles=()):
        try:
            dur, fps, data, streams = metadata
            self._resetar_estado_processo()
            self.analysis_result = {}
            self.guide_path, self.guide_dur, self.guide_fps = path, dur, fps or 0.0
            self._iniciar_grupo_log_atual()
            self.guide_has_video = any(s.get('codec_type') == 'video' for s in data.get('streams', []))
            selected_idx = 0
            if len(streams) > 1:
                dialog = TrackSelectionDialog(streams, self.view)
                if dialog.exec():
                    selected_idx = dialog.get_selected_index()
            self.guide_audio_idx = selected_idx
            self._guide_metadata = metadata
            self.guide_subtitle_tracks = SubtitleManager.create_tracks(subtitles)
            self._refresh_auxiliary_audio()
            self._guide_info = {
                "nome": os.path.basename(path),
                "dur": dur,
                "fps": fps,
                "faixa": selected_idx
            }
            self._atualizar_card_guia()
            self._analyze_hidden_after_click = False
            self._temporal_hidden_after_click = False
            self._segmented_hidden_after_click = False
            self.check_ready()
        except Exception as e:
            if self._is_ffmpeg_missing(e):
                self.open_ffmpeg_installer()
            else:
                self._mostrar_mensagem("erro", tr("popup_erro"), tr("falha_ler_guia").format(erro=e))

    def handle_guide_cleared(self):
        self._analyze_hidden_after_click = False
        self._cancel_all_workers()
        self._limpar_audio_temp()
        self._limpar_sync_audio_temp()
        self._resetar_estado_processo()
        self.analysis_result = {}
        self._analysis_done = False
        self._console_end()
        self.guide_path = None
        self.guide_dur = 0
        self.guide_fps = 0.0
        self.guide_audio_idx = 0
        self.guide_has_video = False
        self._guide_metadata = None
        self.guide_subtitle_tracks = []
        self._refresh_auxiliary_audio()
        self._guide_info = None
        self.view.card_guide.reset()
        self.check_ready()

    def handle_dubbed_files_dropped(self, paths: list[str]):
        self._handle_media_and_subtitles(paths, reference=False)

    def _handle_media_and_subtitles(self, paths, *, reference):
        """Recebe uma mídia e, opcionalmente, legendas externas do mesmo card."""
        subtitle_paths = [path for path in paths if is_subtitle_path(path)]
        media_paths = [path for path in paths if path not in subtitle_paths]
        missing_subtitles = [path for path in subtitle_paths if not os.path.isfile(path)]
        if missing_subtitles:
            self._mostrar_mensagem(
                "aviso",
                tr("popup_aviso"),
                tr("subtitle_file_missing").format(value0=os.path.basename(missing_subtitles[0])),
            )
            return
        try:
            subtitle_paths = SubtitleManager.normalize_paths(subtitle_paths)
        except (OSError, ValueError) as exc:
            self._mostrar_mensagem("aviso", tr("popup_aviso"), str(exc))
            return
        if not media_paths and subtitle_paths:
            media = self.guide_path if reference else self.dubbed_path
            role = "GUIA" if reference else "DUBLAGEM"
            pending = self._main_metadata_pending.get(role)
            worker = self._main_metadata_worker
            if pending:
                path, _, tracks = pending
                self._main_metadata_pending[role] = path, role, (*tracks, *subtitle_paths)
                return
            if worker is not None and worker.role == role:
                worker.subtitles = (*worker.subtitles, *subtitle_paths)
                return
            if not media:
                self._mostrar_mensagem(
                    "aviso",
                    tr("popup_aviso"),
                    tr("subtitle_load_reference_first" if reference else "subtitle_load_dubbing_first"),
                )
                return
            tracks = self.guide_subtitle_tracks if reference else self.subtitle_tracks
            existing_paths = {
                os.path.normcase(os.path.abspath(track.path))
                for track in tracks
            }
            new_tracks = [
                track for track in SubtitleManager.create_tracks(subtitle_paths)
                if os.path.normcase(os.path.abspath(track.path)) not in existing_paths
            ]
            tracks.extend(new_tracks)
            if reference:
                self._atualizar_card_guia()
            else:
                self._atualizar_card_dublado()
            if new_tracks:
                key = "subtitle_log_added_reference" if reference else "subtitle_log_added"
                self.view.log_message(tr(key).format(value0=len(new_tracks)))
            return
        if len(media_paths) != 1:
            self._mostrar_mensagem(
                "aviso",
                tr("popup_aviso"),
                tr("reference_file_selection" if reference else "dubbed_file_selection"),
            )
            return
        if reference:
            self.handle_guide_dropped(media_paths[0], subtitle_paths)
        else:
            self.handle_dubbed_dropped(media_paths[0], subtitle_paths)

    def handle_dubbed_dropped(self, path: str, subtitle_paths: list[str] | None = None):
        self._start_main_media_metadata(path, "DUBLAGEM", subtitle_paths)

    def _apply_dubbed_metadata(self, path, metadata, subtitle_paths=()):
        try:
            dur, fps, data, streams = metadata
            self._resetar_estado_processo()
            self.analysis_result = {}
            self.subtitle_tracks = SubtitleManager.create_tracks(subtitle_paths or [])
            self.dubbed_path, self.dubbed_dur = path, dur
            selected_idx = 0
            selection = -2 if len(streams) == 2 else None if len(streams) > 2 else -1
            if len(streams) > 1:
                options = ({"choose_auxiliary": True, "auxiliary_language": self._auxiliary_language()}
                           if self._auxiliary_enabled and len(streams) > 2 else {})
                dialog = TrackSelectionDialog(streams, self.view, **options)
                if dialog.exec():
                    selected_idx = dialog.get_selected_index()
                    if options:
                        selection = dialog.get_auxiliary_index()
                elif options:
                    selection = -1
            stream = streams[selected_idx]
            self.audio_info = {
                **stream,
                'index': selected_idx,
                'codec_name': stream.get('codec_name', 'ac3'),
                'sample_rate': stream.get('sample_rate', '48000'),
                'channels': stream.get('channels', 2),
                'bitrate': normalize_audio_props(stream).get('bit_rate')
            }
            self._dubbed_metadata = metadata
            self._auxiliary_selection = selection
            self._refresh_auxiliary_audio()
            self._dubbed_info = {
                "nome": os.path.basename(path),
                "dur": dur,
            }
            self._atualizar_card_dublado()
            self._analyze_hidden_after_click = False
            self._temporal_hidden_after_click = False
            self._segmented_hidden_after_click = False
            self.check_ready()
        except Exception as e:
            if self._is_ffmpeg_missing(e):
                self.open_ffmpeg_installer()
            else:
                self._mostrar_mensagem("erro", tr("popup_erro"), tr("falha_ler_dublado").format(erro=e))

    def handle_dubbed_cleared(self):
        self._analyze_hidden_after_click = False
        self._cancel_all_workers()
        self._limpar_audio_temp()
        self._limpar_sync_audio_temp()
        self._resetar_estado_processo()
        self.analysis_result = {}
        self._analysis_done = False
        self._console_end()
        self.dubbed_path = None
        self.dubbed_dur = 0
        self.audio_info = {}
        self._dubbed_metadata = None
        self._auxiliary_selection = -1
        self._refresh_auxiliary_audio()
        self.subtitle_tracks = []
        self._pending_audio_subtitle_request = None
        self._dubbed_info = None
        self.view.card_dubbed.reset()
        self.check_ready()

    def check_ready(self):
        if self._segmented_panel is not None:
            self._segmented_panel.close()
        self._clear_temporal_state()
        self._cancel_temporal_workers()
        if hasattr(self, "btn_output_folder"):
            self._clear_main_output_folder_path()
        self._analysis_done = False
        self._console_end()
        self.view.btn_analyze.setVisible(not self._analyze_hidden_after_click)
        self.view.btn_cancel.hide()
        if hasattr(self, 'btn_cmd'):
            self.btn_cmd.hide()
        if hasattr(self, 'btn_mux'):
            self.btn_mux.hide()
        self._atualizar_botao_temporal()
        if hasattr(self, 'btn_segmented'):
            self._atualizar_botao_analise_segmentada()
        if hasattr(self, 'btn_sync_audio'):
            if self.dubbed_path and not self.guide_path:
                self.btn_sync_audio.show()
                self.btn_sync_audio.setEnabled(True)
            else:
                self.btn_sync_audio.hide()
        if self.guide_path and self.dubbed_path:
            self.view.btn_analyze.setEnabled(True)
            self.view.btn_analyze.setStyleSheet(obter_estilo_btn_analyze(self._is_dark(), enabled=True))
            self.view.result_label.setText(tr("status_pronto"))
        else:
            self.view.btn_analyze.setEnabled(False)
            self.view.btn_analyze.setStyleSheet(obter_estilo_btn_analyze(self._is_dark(), enabled=False))
            self.view.result_label.setText(tr("status_aguardando"))
            self.view.progress_bar.setValue(0)
            self.view.progress_lbl.setText(tr("status_operacao"))

    # ====================== ANÁLISE E RELATÓRIO ======================
    def get_mux_command(self, audio_source: str, offset: float) -> str:
        delay = round(offset, 3)
        out_name = str(output_path_for(
            self.guide_path,
            f"{os.path.splitext(os.path.basename(self.guide_path))[0]}_sync.mkv",
            create=False,
        ))
        analysis = getattr(self, "analysis_result", None) or {}
        if delay < 0 or getattr(self, "_auxiliary_reference", None) is not None or analysis.get("subtitle_alignment"):
            idx = self.audio_info.get("index", 0) if audio_source == self.dubbed_path else 0
            return subprocess.list2cmdline(build_ffmpeg_mux_command(
                self.guide_path, audio_source, out_name, delay, idx))
        return (
            f'ffmpeg -y -fflags +genpts -v warning -progress pipe:1 -nostats '
            f'-i "{self.guide_path}" -itsoffset {delay:.3f} -i "{audio_source}" '
            f'-map 0:v:0 -map 1:a:0 -map 0:a? -map 0:s? -map 0:t? '
            f'-map_chapters 0 -map_metadata 0 -c copy '
            f'-metadata:s:a:0 title="DublaSync" -metadata:s:a:0 language=por '
            f'-disposition:a:0 default "{out_name}"'
        )

    def get_cli_command(self, filter_type: str = "rubberband", tempo_override: str = None):
        try:
            tempo_str = tempo_override or self.analysis_result.get(
                'tempo_str',
                f"{self.analysis_result.get('speed_factor', 1.0):.6f}"
            )
            base_name, _ = os.path.splitext(os.path.basename(self.dubbed_path))
            enc, ext, encoder_opts = self._get_audio_output()
            out_name = str(output_path_for(
                self.dubbed_path, f"{base_name}_fps-corrigido{ext}", create=False,
            ))
            cli = f"[1] {tr('cli_correcao_avancada_atempo' if filter_type == 'atempo' else 'cli_correcao_avancada')}\n"
            cli += (
                f'ffmpeg -y -v warning -progress pipe:1 -nostats '
                f'-i "{self.dubbed_path}" '
                f'-map 0:a:{self.audio_info.get("index", 0)} '
                f'-vn -sn -dn -c:a {enc}'
            )
            cli += " " + " ".join(
                f'"{option}"' if any(char in option for char in " ()") else option
                for option in encoder_opts + output_params(self.audio_info)
            )
            cli += f' -filter:a "{self._build_speed_filter(filter_type, tempo_str)}" "{out_name}"'
            if self.analysis_result and getattr(self, 'guide_has_video', False):
                cli += "\n\n"
                if not self._precisa_correcao_velocidade():
                    cli += f"{tr('cli_mux_mkv')}\n{self.get_mux_command(self.dubbed_path, self.analysis_result.get('offset', 0.0))}"
            return cli
        except Exception as e:
            return tr("cli_erro").format(erro=e)

    def show_cli_window(self):
        is_dark = getattr(self.view.result_label, 'is_dark', True)
        te_bg, te_fg, te_border = obter_paleta_linha_comando(is_dark)
        dialog = QDialog(self.view)
        dialog.setWindowTitle(tr("dlg_cli_titulo"))
        dialog.resize(850, 240)
        if not is_dark:
            dialog.setStyleSheet("QDialog { background-color: #f7f3ea; }")
        layout = QVBoxLayout(dialog)
        radio_layout = QHBoxLayout()
        radio_rb = QRadioButton(tr("cli_rb_btn"))
        radio_rb.setChecked(True)
        radio_atempo = QRadioButton(tr("cli_atempo_btn"))
        radio_layout.addWidget(radio_rb)
        radio_layout.addWidget(radio_atempo)
        radio_layout.addStretch()
        layout.addLayout(radio_layout)
        text_edit = QTextEdit()
        text_edit.setReadOnly(True)
        text_edit.setStyleSheet(
            f"background-color: {te_bg}; color: {te_fg}; "
            f"font-family: Consolas, monospace; font-size: 13px; border: 1px solid {te_border};"
        )

        def update_text():
            text_edit.setPlainText(
                self.get_cli_command("atempo" if radio_atempo.isChecked() else "rubberband")
            )

        radio_rb.toggled.connect(update_text)
        radio_atempo.toggled.connect(update_text)
        update_text()
        layout.addWidget(text_edit)
        btn_layout = QHBoxLayout()
        btn_close = QPushButton(tr("btn_fechar"))
        btn_close.setFixedWidth(100)
        btn_close.clicked.connect(dialog.accept)
        btn_layout.addStretch()
        btn_layout.addWidget(btn_close)
        layout.addLayout(btn_layout)
        dialog.exec()

    # ====================== RETRADUÇÃO E RESET ======================
    def retraduzir_relatorio(self, _codigo: str = ""):
        if hasattr(self, 'action_ffmpeg'):
            self.action_ffmpeg.setText(tr("menu_ffmpeg"))
        if hasattr(self, 'action_mkvtoolnix'):
            self.action_mkvtoolnix.setText(tr("menu_mkvtoolnix"))
        if hasattr(self, 'btn_cmd'):
            self.btn_cmd.setText(tr("btn_cmd"))
        if hasattr(self, 'btn_output_folder'):
            self.btn_output_folder.setText(tr("batch_btn_output_folder"))
            self.btn_output_folder.setToolTip(tr("output_folder_open"))
        if hasattr(self, 'btn_mux'):
            self.btn_mux.setText(tr("btn_sincronizar_video"))
            self.btn_mux.setToolTip(tr("tooltip_sincronizar_mkv"))
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.setText(self._sync_audio_button_text())
            self.btn_sync_audio.setToolTip(tr("tooltip_sincronizar_audio"))
        if hasattr(self, 'btn_temporal'):
            self.btn_temporal.setText(tr("btn_analise_temporal"))
            self.btn_temporal.setToolTip(tr("tooltip_analise_temporal"))
        if hasattr(self, 'btn_segmented'):
            self.btn_segmented.setText(tr_trechos("segmentada_btn"))
            self.btn_segmented.setToolTip(tr_trechos("segmentada_info"))
        self.view._schedule_sync_action_labels()
        if getattr(self, '_last_completed_type', None) == "temporal_inconclusive":
            self.view.progress_lbl.setText(tr("analysis_inconclusive_title"))
        elif getattr(self, '_last_completed_type', None) == "temporal_incomplete":
            self.view.progress_lbl.setText(tr("temporal_incomplete_title"))
        elif getattr(self, '_last_completed_type', None) and getattr(self, '_last_completed_time', None):
            self.view.progress_lbl.setText(
                tr("status_concluido_tempo").format(tempo=self._last_completed_time)
            )
        else:
            texto_atual = self.view.progress_lbl.text()
            if texto_atual in ("Análise Concluída!", "Analysis Complete!", "¡Análisis Completado!"):
                self.view.progress_lbl.setText(tr("prog_analise_concluida"))
            elif texto_atual in (
                "Conversão Finalizada com Sucesso!",
                "Conversion Completed Successfully!",
                "¡Conversión Finalizada con Éxito!"
            ):
                self.view.progress_lbl.setText(tr("status_conversao_ok"))
        self._atualizar_card_guia()
        self._atualizar_card_dublado()
        if self._segmented_panel is not None:
            self._segmented_panel.retranslate_report()
        if self.temporal_dialog is not None and hasattr(self.temporal_dialog, "retranslate_sync_menu"):
            self.temporal_dialog.retranslate_sync_menu()
        if not self.analysis_result:
            return
        texto_final, _, _ = self._montar_relatorio(self.analysis_result)
        self.view.result_label.setText(
            f"<html><body style='margin: 0;'>{texto_final.replace(chr(10), '<br>')}</body></html>"
        )

    def _cancel_all_workers(self):
        self._cancel_segmented_metadata()
        self._cancel_main_media_metadata()
        for attr in [
            'worker',
            '_worker2',
            'ff_worker',
            'mkvmerge_worker',
            'temporal_worker',
            'temporal_ff_worker',
            'audio_sync_worker'
        ]:
            w = getattr(self, attr, None)
            if w and w.isRunning():
                w.cancel()
                self._retire_worker(attr, w)

    def prepare_close(self) -> bool:
        """Mantém o loop do Qt ativo até os trabalhos cancelados liberarem os recursos."""
        if not self._closing_main:
            self._closing_main = True
            self._cancel_segmented_metadata()
            self._cancel_main_media_metadata()
            self.batch_sync_controller.cancel()
            self.extraction_controller.cancel_for_shutdown()
            installer = getattr(self, "ffmpeg_installer", None)
            if installer and installer.isRunning():
                installer.cancel()

        panel = self._segmented_panel
        reviews = (self._temporal_point_dialog, panel._unified_window if panel else None)
        # Uma revisão independente continua aberta quando só a janela principal fecha.
        if not self._closing_application and not any(review and review.isVisible() for review in reviews):
            self._closing_application = True
            self._operation_generation += 1
            self._normal_analysis_after_segmented = False
            self._cancel_all_workers()
            if panel is not None:
                panel.close()

        tools = (getattr(self, name, None) for name in ("ffmpeg_installer", "ffmpeg_verifier"))
        pending = (self._main_metadata_retiring or self.batch_sync_controller.shutdown_pending()
                   or self.extraction_controller.shutdown_pending() or any(worker and worker.isRunning() for worker in tools)
                   or (self._closing_application and retiring_workers_pending()))
        if pending:
            if not self._main_close_timer.isActive():
                self._main_close_timer.start()
                self._main_close_was_enabled = self.view.isEnabled()
                self.view.setEnabled(False)
            return False

        if self._main_close_timer.isActive():
            self._main_close_timer.stop()
            self.view.setEnabled(self._main_close_was_enabled)
        if self._closing_application:
            self._cleanup_generated_mux_subtitles()
            self._limpar_audio_temp()
            self._limpar_sync_audio_temp()
        self._closing_application = self._closing_main = False
        return True

    def _retire_worker(self, attr: str, worker=None) -> None:
        """Mantém o QThread vivo até a execução terminar de fato."""

        worker = worker or getattr(self, attr, None)
        if worker is None:
            return
        if getattr(self, attr, None) is worker:
            setattr(self, attr, None)
        retire_worker(worker, retained_workers=self._retiring_workers, poll_interval_ms=100)

    def cancel_operation(self):
        preserve_audio_only = self._preserve_audio_only_on_cancel
        self._resetar_estado_processo()
        self._speed_correction_state = None
        self._pending_audio_subtitle_request = None
        self._cancel_all_workers()
        self._cleanup_generated_mux_subtitles()
        self._limpar_audio_temp()
        self._limpar_sync_audio_temp()
        self._console_line("warn", tr("op_cancelada_usuario"))
        self._console_end()
        self.reset_ui(require_new_analysis=not preserve_audio_only)

    def operation_error(self, err: str):
        preserve_audio_only = self._preserve_audio_only_on_cancel
        disk_full = is_export_disk_full_notice(err)
        if getattr(self, "_temporal_video_mux_active", False):
            self._temporal_video_mux_active = False
            self._temporal_video_output = None
            if self.temporal_dialog:
                self.temporal_dialog.set_finished(self._temporal_can_apply(self._temporal_result))
                self.temporal_dialog.set_status(str(err))
        self._retire_worker("worker")
        self._retire_worker("_worker2")
        self._retire_worker("ff_worker")
        self._resetar_estado_processo()
        self._speed_correction_state = None
        self._pending_audio_subtitle_request = None
        self._cleanup_generated_mux_subtitles()
        self._limpar_audio_temp()
        self._limpar_sync_audio_temp()
        if self._eh_cancelamento(err):
            self.view.log_message(tr("log_aviso").format(erro=err))
            self._mostrar_mensagem("aviso", tr("popup_aviso"), err)
            self._console_line("warn", tr("op_cancelada_usuario"))
            status = tr("cancelado")
        else:
            self.view.log_message(tr("log_erro").format(erro=err))
            self._console_line("error", str(err))
            if self._is_ffmpeg_missing(err):
                self.open_ffmpeg_installer()
            else:
                self._mostrar_mensagem("erro", tr("export_disk_full_title" if disk_full else "popup_erro"), err)
            status = err.splitlines()[0] if disk_full else tr("falha_operacao")
        self._console_end()
        self.reset_ui(
            status_text=status,
            require_new_analysis=self._eh_cancelamento(err) and not preserve_audio_only,
        )

    def reset_ui(
        self,
        status_text: str = None,
        require_new_analysis: bool = False,
    ):
        self._analyze_hidden_after_click = False
        self._temporal_hidden_after_click = False
        if hasattr(self, "btn_output_folder"):
            self._clear_main_output_folder_path()
        if require_new_analysis:
            self.analysis_result = {}
            self._analysis_done = False
            self._clear_temporal_state()

        self.view.btn_cancel.hide()
        if hasattr(self, 'btn_cmd'):
            self.btn_cmd.hide()
        if hasattr(self, 'btn_mux'):
            self.btn_mux.setEnabled(not require_new_analysis)
            if (
                not require_new_analysis
                and self.analysis_result
                and getattr(self, 'guide_has_video', False)
            ):
                self.btn_mux.show()
            else:
                self.btn_mux.hide()
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.setEnabled(not require_new_analysis)
            if not require_new_analysis and self.analysis_result:
                self.btn_sync_audio.show()
            elif (
                not require_new_analysis
                and self.dubbed_path
                and not self.guide_path
            ):
                self.btn_sync_audio.show()
            else:
                self.btn_sync_audio.hide()
        self._atualizar_botao_temporal()
        if hasattr(self, 'btn_segmented'):
            self._atualizar_botao_analise_segmentada()
        self.view.btn_analyze.setVisible(not self._analyze_hidden_after_click)
        analyze_enabled = bool(self.guide_path and self.dubbed_path)
        self.view.btn_analyze.setEnabled(analyze_enabled)
        self.view.btn_analyze.setStyleSheet(
            obter_estilo_btn_analyze(self._is_dark(), enabled=analyze_enabled)
        )
        if status_text:
            self.view.progress_lbl.setText(status_text)
        else:
            self.view.progress_bar.setValue(0)
            self.view.progress_lbl.setText(tr("status_nova_operacao"))
