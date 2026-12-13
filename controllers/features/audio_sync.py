"""Mixins que concentram fluxos de recursos do DublaSync."""

from __future__ import annotations

import os
import time
from pathlib import Path

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QCheckBox, QMessageBox

from controllers.models import SpeedCorrectionResult
from ui.dialogs.audio_sync import AudioSyncOffsetDialog
from ui.dialogs.sync_options import FilterSelectionDialog, SpeedFactorDialog
from utils import mkvtoolnix_handler as mth
from utils.audio_sync_texts import _as_tr
from utils.number_format import format_milliseconds
from utils.core_logic import (
    format_elapsed_time,
)
from utils.subtitles import PreparedSubtitle, SubtitleManager, tempo_to_float
from utils.translations import tr
from utils.export_errors import export_disk_full
from ui.dialogs.analysis_message import visible_analysis_window
from workers.audio_sync_worker import AudioSyncWorker
from workers.tasks import FFmpegWorker
from utils.translation_helpers import tr_or_fallback as _tr_temporal
from utils.media_commands import build_ffmpeg_mux_command


class AudioSyncMixin:
    _MKVMERGE_RECOMMENDATION_DISMISSED_KEY = "mkvmerge_recommendation_dismissed"

    def _mostrar_recomendacao_mkvmerge(self) -> bool:
        """Orienta sobre o MKVToolNix antes de sincronizar um vídeo MKV.

        A preferência é persistida somente quando a pessoa marca que não quer
        ver o aviso novamente; sem a marcação, o lembrete continua aparecendo
        nas próximas sincronizações de vídeos MKV. Cancelar ou fechar a janela
        interrompe a sincronização antes que qualquer exportação seja iniciada.
        """
        if Path(str(self.guide_path or "")).suffix.lower() != ".mkv":
            return True

        settings = QSettings("Vicio", "DublaSync")
        dismissed = str(
            settings.value(self._MKVMERGE_RECOMMENDATION_DISMISSED_KEY, False)
        ).strip().lower() in {"true", "1", "yes"}
        if dismissed:
            return True

        message = QMessageBox(self.view)
        message.setWindowTitle(tr("popup_mkvmerge_recomendacao"))
        message.setText(tr("mkvmerge_recomendacao"))
        dont_show_again = QCheckBox(tr("mkvmerge_recomendacao_nao_exibir"), message)
        message.setCheckBox(dont_show_again)
        continue_button = message.addButton(
            tr("btn_continuar"), QMessageBox.ButtonRole.AcceptRole
        )
        message.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        message.setDefaultButton(continue_button)
        self._estilizar_msgbox(message, "info")
        message.exec()

        if dont_show_again.isChecked():
            settings.setValue(self._MKVMERGE_RECOMMENDATION_DISMISSED_KEY, True)
            settings.sync()

        return message.clickedButton() == continue_button

    def _abrir_dialogo_fator(self, selected_filter: str) -> str:
        is_dark = getattr(self.view.result_label, 'is_dark', True)
        analysis_result = self.analysis_result or {}
        dlg = SpeedFactorDialog(
            initial_factor=analysis_result.get('speed_factor', 1.0),
            detected_key=analysis_result.get('fps_match_key'),
            detected_ok=analysis_result.get('min_error', 1.0) < 0.005,
            audio_dur=self.dubbed_dur,
            selected_filter=selected_filter,
            cli_callback=lambda tempo_str: self.get_cli_command(
                filter_type=selected_filter,
                tempo_override=tempo_str
            ),
            is_dark=is_dark,
            parent=self.view
        )
        if not dlg.exec():
            return None
        return dlg.get_factor()

    def _audio_speed_only_finished(
        self,
        output_path: str,
        *,
        preserve_audio_only_action: bool = False,
    ):
        self._retire_worker("ff_worker")
        self._preserve_audio_only_on_cancel = False
        elapsed = time.time() - getattr(self, '_process_start_time', time.time())
        self._last_completed_time = format_elapsed_time(elapsed)
        self._last_completed_type = "audio_speed_only"
        self.view.log_message(tr("log_sucesso").format(arquivo=os.path.basename(output_path)))
        self._console_line(
            "ok",
            _tr_temporal(
                "con_velocidade_concluida",
                "Correção concluída - arquivo salvo: {arquivo}"
            ).format(arquivo=os.path.basename(output_path))
        )
        self._console_end()
        self.reset_ui(
            status_text=tr("status_concluido_tempo").format(tempo=self._last_completed_time),
            require_new_analysis=not preserve_audio_only_action,
        )
        self.view.progress_bar.setValue(100)
        self._set_main_output_folder_path(output_path)
        self._mostrar_sucesso_com_pasta(
            tr("popup_sucesso"),
            tr("proc_concluido_salvo").format(caminho=output_path),
            output_path
        )

    def _precisa_correcao_velocidade(self) -> bool:
        return abs(self.analysis_result.get('diff_percent', 0.0)) > 0.05

    def start_mux(self):
        if not self._mostrar_recomendacao_mkvmerge():
            self._analyze_hidden_after_click = False
            self.view.btn_analyze.show()
            return
        self._start_sync_process()

    # ====================== SINCRONIZAR ÁUDIO (NOVO FLUXO COMPLETO) ======================
    def start_sync_audio(self):
        if not self.dubbed_path:
            self._mostrar_mensagem(
                "aviso",
                tr("popup_aviso"),
                _as_tr("sem_arquivo", "Nenhum arquivo dublado carregado.")
            )
            return

        if self.analysis_result and self._precisa_correcao_velocidade():
            self._start_sync_audio_with_speed_correction()
        else:
            has_analysis = bool(self.analysis_result)
            temporal = getattr(self, '_temporal_audio', None)
            if has_analysis and temporal and os.path.exists(temporal):
                audio_source = temporal
                audio_index = 0
                offset_default_ms = float(getattr(self, '_temporal_global_offset', 0.0)) * 1000.0
            elif has_analysis:
                audio_source = self.dubbed_path
                audio_index = self.audio_info.get("index", 0)
                offset_default_ms = float(self.analysis_result.get("offset", 0.0)) * 1000.0
            else:
                audio_source = self.dubbed_path
                audio_index = self.audio_info.get("index", 0)
                offset_default_ms = 0.0

            dlg = AudioSyncOffsetDialog(offset_default_ms, self.dubbed_path, self.view, has_analysis=has_analysis)
            if not dlg.exec():
                if getattr(dlg, "speed_only_requested", False):
                    self._start_sync_audio_with_speed_correction(force_speed_only=True)
                    return
                self._exigir_nova_analise_apos_cancelamento()
                return
            offset_ms = dlg.get_offset_ms()

            self.view.progress_lbl.setText(_as_tr("obtendo_ext", "Determinando extensão de saída..."))
            try:
                ext = AudioSyncWorker.get_output_extension(audio_source, audio_index)
            except Exception as e:
                self.operation_error(str(e))
                return

            base = self._nome_base_saida_audio()
            sufixo = "_extract" if abs(offset_ms) < 1e-6 else "_sync"
            desired = self._output_path_for(
                self.dubbed_path, f"{base}{sufixo}{ext}"
            )
            out_name = self._check_and_get_output_path(desired) if desired else None
            if not out_name:
                self._exigir_nova_analise_apos_cancelamento()
                return

            self._resetar_estado_processo()
            self._process_start_time = time.time()
            self._preparar_ui_sync_audio()
            self._console_start()
            self._executar_audio_sync_final(audio_source, audio_index, offset_ms, out_name)

    def _preparar_ui_sync_audio(self):
        if hasattr(self, 'btn_mux'):
            self.btn_mux.setEnabled(False)
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.setEnabled(False)
        if hasattr(self, 'btn_temporal'):
            self.btn_temporal.hide()
        self.view.btn_analyze.hide()
        self._mostrar_acao_em_andamento(self.btn_sync_audio)

    def _exigir_nova_analise_apos_cancelamento(self) -> None:
        """Oculta as saídas após cancelar o ajuste pós-conversão."""
        self.reset_ui(
            status_text=tr("op_cancelada_usuario"),
            require_new_analysis=True,
        )

    def _start_sync_audio_with_speed_correction(self, *, force_speed_only: bool = False):
        dialog = FilterSelectionDialog(
            self.view,
            allow_speed_only=True,
            force_speed_only=force_speed_only,
        )
        if not dialog.exec():
            if not force_speed_only:
                self._exigir_nova_analise_apos_cancelamento()
            return
        selected_filter = dialog.get_selected_filter()

        tempo_str = self._abrir_dialogo_fator(selected_filter)
        if tempo_str is None:
            if not force_speed_only:
                self._exigir_nova_analise_apos_cancelamento()
            return

        if dialog.is_speed_only():
            self._start_audio_speed_only(
                selected_filter,
                tempo_str,
                preserve_audio_only_action=force_speed_only,
            )
            return

        self._resetar_estado_processo()
        self._process_start_time = time.time()
        self._preparar_ui_sync_audio()
        self._console_start()

        try:
            self._sync_audio_corrected = self._create_speed_correction_temp_path(
                "DublaSync_sync_corrigido"
            )
            self.view.log_message(tr("mkv_corrigindo"))
            self._console_line("step", tr("mkv_corrigindo"))
            self._start_speed_correction_pipeline(
                selected_filter=selected_filter,
                tempo_str=tempo_str,
                temporary_path=self._sync_audio_corrected,
                on_complete=self._continuar_sync_audio_corrigido,
            )
        except Exception as e:
            self.operation_error(str(e))

    def _start_audio_speed_only(
        self,
        selected_filter: str,
        tempo_str: str,
        *,
        preserve_audio_only_action: bool = False,
    ) -> None:
        """Exporta a velocidade escolhida sem executar o fluxo de sincronia."""
        self._resetar_estado_processo()
        self._process_start_time = time.time()
        try:
            base = self._nome_base_saida_audio()
            _, ext, _ = self._get_audio_encoding_info()
            desired = self._output_path_for(
                self.dubbed_path, f"{base}_fps-corrigido{ext}"
            )
            out_name = self._check_and_get_output_path(desired) if desired else None
            if not out_name:
                if not preserve_audio_only_action:
                    self._exigir_nova_analise_apos_cancelamento()
                return
            filter_str = self._build_speed_filter(selected_filter, tempo_str)
            cmd = self._build_audio_ffmpeg_cmd(self.dubbed_path, out_name, filter_str)
            self._preparar_ui_sync_audio()
            self._registrar_conversao_audio("correção de velocidade sem sincronia")
            self.view.log_message(tr("log_exportacao").format(arquivo=os.path.basename(out_name)))
            self._console_start()
            self._console_line(
                "step", tr("dlg_filtro_so_velocidade"))
            self._console_line("tech", " ".join(cmd))
            self.ff_worker = FFmpegWorker(
                cmd, self.dubbed_dur / tempo_to_float(tempo_str), out_name, tr("mkv_corrigindo"))
            self.ff_worker.progress.connect(self._callback_da_operacao_atual(self.update_progress))
            self.ff_worker.finished.connect(
                self._callback_da_operacao_atual(
                    lambda path: self._audio_speed_only_finished(
                        path,
                        preserve_audio_only_action=preserve_audio_only_action,
                    )
                )
            )
            self.ff_worker.error.connect(self._callback_da_operacao_atual(self.operation_error))
            self._preserve_audio_only_on_cancel = preserve_audio_only_action
            self.ff_worker.start()
        except Exception as e:
            self.operation_error(str(e))

    def _continuar_sync_audio_corrigido(self, correction: SpeedCorrectionResult) -> None:
        self._apresentar_segunda_analise_velocidade(correction.analysis)
        offset_default_ms = correction.final_offset * 1000.0
        dlg = AudioSyncOffsetDialog(offset_default_ms, self.dubbed_path, self.view, has_analysis=True)
        if not dlg.exec():
            self._limpar_sync_audio_temp()
            self._exigir_nova_analise_apos_cancelamento()
            return
        offset_ms = dlg.get_offset_ms()

        try:
            ext = AudioSyncWorker.get_output_extension(correction.corrected_audio_path, 0)
        except Exception as e:
            self._limpar_sync_audio_temp()
            self.operation_error(str(e))
            return

        base = self._nome_base_saida_audio()
        sufixo = "_extract" if abs(offset_ms) < 1e-6 else "_sync"
        desired = self._output_path_for(
            self.dubbed_path, f"{base}{sufixo}{ext}"
        )
        out_name = self._check_and_get_output_path(desired) if desired else None
        if not out_name:
            self._limpar_sync_audio_temp()
            self._exigir_nova_analise_apos_cancelamento()
            return

        self._executar_audio_sync_final(
            correction.corrected_audio_path,
            0,
            offset_ms,
            out_name,
            subtitle_time_scale=SubtitleManager.subtitle_time_scale(correction.tempo_str),
        )

    def _executar_audio_sync_final(
        self,
        source: str,
        audio_index: int,
        offset_ms: float,
        out_name: str,
        subtitle_time_scale: float = 1.0,
    ):
        if abs(offset_ms) < 1e-6:
            msg_inicio = tr("audio_extract_start")
        else:
            msg_inicio = _as_tr("inicio", "Iniciando sincronização de áudio com offset {v} ms...").format(
                v=format_milliseconds(offset_ms, decimals=3, always_sign=True)
            )
        self._iniciar_grupo_log_atual()
        segment_transitions, segment_initial_offset = ([], 0.0)
        temporal_audio = getattr(self, "_temporal_audio", None)
        if temporal_audio and os.path.normcase(os.path.abspath(source)) == os.path.normcase(os.path.abspath(temporal_audio)):
            segment_transitions, segment_initial_offset = self._temporal_subtitle_context()
        self._pending_audio_subtitle_request = {
            "output_path": out_name,
            "offset_seconds": offset_ms / 1000.0,
            "time_scale": subtitle_time_scale,
            "segment_transitions": segment_transitions,
            "segment_initial_offset": segment_initial_offset,
        }
        self.view.set_active_log_output(out_name)
        self._console_line("step", msg_inicio)
        self._current_audio_sync_lines = [msg_inicio]
        self.view.log_message(msg_inicio)
        self.audio_sync_worker = AudioSyncWorker(
            source,
            audio_index,
            offset_ms,
            out_name
        )
        self.audio_sync_worker.progress.connect(self._callback_da_operacao_atual(self._audio_sync_progress))
        self.audio_sync_worker.log.connect(self._callback_da_operacao_atual(self._audio_sync_log))
        self.audio_sync_worker.finished.connect(self._callback_da_operacao_atual(self._audio_sync_finished))
        self.audio_sync_worker.error.connect(self._callback_da_operacao_atual(self._audio_sync_error))
        self.audio_sync_worker.request_recode.connect(self._callback_da_operacao_atual(self._audio_sync_request_recode))
        self.audio_sync_worker.request_output_path.connect(self._callback_da_operacao_atual(self._audio_sync_request_output_path))
        self.audio_sync_worker.start()

    def _limpar_sync_audio_temp(self):
        path = getattr(self, '_sync_audio_corrected', None)
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
        self._sync_audio_corrected = None

    # ====================== SINCRONIZAR ÁUDIO (CALLBACKS) ======================
    def _audio_sync_progress(self, text: str, percent: float):
        self.update_progress(text, percent)

    def _audio_sync_log(self, text: str):
        if hasattr(self, '_current_audio_sync_lines'):
            self._current_audio_sync_lines.append(text)
            self.view.log_message(text)
        self._console_line("progress", text)

    def _audio_sync_request_recode(self, info: object):
        worker = getattr(self, "audio_sync_worker", None)
        if worker is None:
            return
        info = info or {}
        msg = QMessageBox(self.view)
        msg.setWindowTitle(_as_tr("recode_titulo", "Recodificação necessária"))
        msg.setText(
            _as_tr("recode_msg", "").format(
                arquivo=info.get("arquivo", ""),
                entrada=info.get("entrada", ""),
                saida=info.get("saida", ""),
                ext=info.get("ext", "")
            )
        )
        btn_ok = msg.addButton(
            _as_tr("btn_prosseguir", "Prosseguir"),
            QMessageBox.ButtonRole.AcceptRole
        )
        msg.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        self._estilizar_msgbox(msg, "aviso")
        msg.exec()
        worker.allow_recode(msg.clickedButton() == btn_ok)

    def _audio_sync_request_output_path(self, desired_path: str):
        worker = getattr(self, "audio_sync_worker", None)
        if worker is not None:
            worker.select_output_path(self._check_and_get_output_path(desired_path))

    def _audio_sync_finished(self, output_path: str):
        self._retire_worker("audio_sync_worker")
        self._limpar_sync_audio_temp()
        if self._pending_audio_subtitle_request is not None:
            self._pending_audio_subtitle_request["output_path"] = output_path
        self.view.set_active_log_output(output_path)
        self._generate_pending_external_subtitles()
        elapsed = time.time() - (getattr(self, '_process_start_time', None) or time.time())
        self._last_completed_time = format_elapsed_time(elapsed)
        self._last_completed_type = "audio_sync"

        msg_sucesso = tr("log_sucesso").format(arquivo=os.path.basename(output_path))
        if not hasattr(self, '_current_audio_sync_lines'):
            self._current_audio_sync_lines = []
        self._current_audio_sync_lines.append(msg_sucesso)
        self.view.log_message(msg_sucesso)
        self.save_sync_audio_log("\n".join(self._current_audio_sync_lines))

        self._console_line(
            "ok",
            _as_tr(
                "concluido",
                "Áudio sincronizado com sucesso: {arquivo}"
            ).format(arquivo=os.path.basename(output_path))
        )
        self._console_end()
        self.reset_ui(
            status_text=tr("status_concluido_tempo").format(tempo=self._last_completed_time),
            require_new_analysis=True,
        )
        self.view.progress_bar.setValue(100)
        self._set_main_output_folder_path(output_path)
        self._mostrar_sucesso_com_pasta(
            tr("popup_sucesso"),
            tr("proc_concluido_salvo").format(caminho=output_path),
            output_path
        )

    def _audio_sync_error(self, err: str):
        self._retire_worker("audio_sync_worker")
        self._pending_audio_subtitle_request = None
        self._limpar_sync_audio_temp()
        if hasattr(self, '_current_audio_sync_lines') and self._current_audio_sync_lines:
            self._current_audio_sync_lines.append(tr("log_erro").format(erro=err))
            self.view.log_message(tr("log_erro").format(erro=err))
            self.save_sync_audio_log("\n".join(self._current_audio_sync_lines))
        self.operation_error(str(err))

    # ====================== MKV E ÁUDIO SINCRONIZADO (EXISTENTE) ======================
    def _start_sync_process(self):
        if not self.guide_path or not self.dubbed_path or not self.analysis_result:
            return
        if not getattr(self, 'guide_has_video', False):
            self._mostrar_mensagem("aviso", tr("popup_aviso"), tr("mkv_erro_sem_video"))
            return
        self._resetar_estado_processo()
        self._iniciar_grupo_log_atual()
        base = os.path.splitext(os.path.basename(self.guide_path))[0]
        desired = self._output_path_for(
            self.guide_path, f"{base}_sync.mkv"
        )
        out_name = self._check_and_get_output_path(desired) if desired else None
        if not out_name:
            self._exigir_nova_analise_apos_cancelamento()
            return
        self._mkv_out_name = out_name
        self.view.set_active_log_output(out_name)
        temporal = getattr(self, '_temporal_audio', None)
        if hasattr(self, 'btn_mux'):
            self.btn_mux.setEnabled(False)
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.setEnabled(False)
        self.view.btn_analyze.hide()
        msg_inicio = _tr_temporal("con_inicio_mux", "Iniciando geração do MKV...")
        if temporal and os.path.exists(temporal) and not self._precisa_correcao_velocidade():
            self._process_start_time = time.time()
            self._console_start()
            self._console_line("step", msg_inicio)
            self._start_mux_with_audio(temporal, getattr(self, '_temporal_global_offset', 0.0))
            return
        if not self._precisa_correcao_velocidade():
            self._process_start_time = time.time()
            self._console_start()
            self._console_line("step", msg_inicio)
            self._start_mux_with_audio(self.dubbed_path, self.analysis_result.get('offset', 0.0))
        else:
            self._gerar_audio_corrigido_temp()

    def _gerar_audio_corrigido_temp(self):
        dialog = FilterSelectionDialog(self.view)
        if not dialog.exec():
            self._exigir_nova_analise_apos_cancelamento()
            return
        tempo_str = self._abrir_dialogo_fator(dialog.get_selected_filter())
        if tempo_str is None:
            self._exigir_nova_analise_apos_cancelamento()
            return
        if hasattr(self, 'btn_mux'):
            self.btn_mux.setEnabled(False)
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.setEnabled(False)
        self.view.btn_analyze.hide()
        self._resetar_estado_processo()
        self._process_start_time = time.time()
        selected_filter = dialog.get_selected_filter()
        try:
            self._corrected_audio = self._create_speed_correction_temp_path(
                "DublaSync_mux_corrigido"
            )
            self.view.log_message(tr("mkv_corrigindo"))
            self._mostrar_acao_em_andamento(self.btn_mux)
            self._console_start()
            self._console_line("step", _tr_temporal("con_inicio_mux", "Iniciando geração do MKV..."))
            self._console_line("step", tr("mkv_corrigindo"))
            self._start_speed_correction_pipeline(
                selected_filter=selected_filter,
                tempo_str=tempo_str,
                temporary_path=self._corrected_audio,
                on_complete=self._continuar_sync_process_corrigido,
            )
        except Exception as e:
            self.operation_error(str(e))

    def _continuar_sync_process_corrigido(self, correction: SpeedCorrectionResult) -> None:
        self._apresentar_segunda_analise_velocidade(correction.analysis)
        subtitle_time_scale = SubtitleManager.subtitle_time_scale(correction.tempo_str)
        self._start_mux_with_audio(
            correction.corrected_audio_path,
            correction.final_offset,
            subtitle_time_scale,
        )

    def _prepare_subtitles_for_mux(
        self,
        offset: float,
        subtitle_time_scale: float,
    ) -> list[PreparedSubtitle]:
        tracks = getattr(self, "subtitle_tracks", [])
        if not tracks:
            return []
        base_name = self._subtitle_output_base_name()
        segment_transitions, segment_initial_offset = self._temporal_subtitle_context()
        try:
            prepared = SubtitleManager.prepare_tracks(
                tracks,
                time_scale=subtitle_time_scale,
                offset_seconds=offset,
                output_directory=os.path.dirname(
                    getattr(self, "_mkv_out_name", "")
                    or self._output_path_for(
                        self.guide_path or self.dubbed_path,
                        f"{base_name}.mkv",
                    )
                ),
                base_name=base_name,
                rewrite=abs(subtitle_time_scale - 1.0) > 1e-9,
                segment_transitions=segment_transitions,
                segment_initial_offset=segment_initial_offset,
            )
        except Exception as exc:
            raise RuntimeError(tr("subtitle_prepare_error").format(value0=exc)) from exc
        if prepared:
            self.view.log_message(tr("subtitle_log_mux_ready").format(value0=len(prepared)))
        return prepared

    def _temporal_subtitle_context(self) -> tuple[list[dict], float]:
        temporal_audio = getattr(self, "_temporal_audio", None)
        if not temporal_audio or not os.path.exists(temporal_audio):
            return [], 0.0
        transitions = list(getattr(self, "_temporal_applied_transitions", []) or [])
        initial_offset = float(getattr(self, "_temporal_initial_offset", 0.0) or 0.0)
        return transitions, initial_offset

    def _cleanup_generated_mux_subtitles(self) -> None:
        request = getattr(self, "_active_mux_request", None)
        self._active_mux_request = None
        if not request:
            return
        for subtitle in request[4]:
            if not subtitle.generated:
                continue
            for path in SubtitleManager.related_paths(subtitle.path):
                try:
                    os.remove(path)
                except FileNotFoundError:
                    pass
                except OSError as exc:
                    self.view.log_message(
                        tr("subtitle_log_temp_remove").format(value0=os.path.basename(path), value1=exc)
                    )

    def _subtitle_output_base_name(self) -> str:
        """Nomeia legendas pela Referência; a Dublagem é apenas o fallback."""
        reference_path = self.guide_path or self.dubbed_path
        return f"{Path(reference_path).stem}_sync"

    def _generate_pending_external_subtitles(self) -> None:
        request = getattr(self, "_pending_audio_subtitle_request", None)
        self._pending_audio_subtitle_request = None
        tracks = getattr(self, "subtitle_tracks", [])
        if not request or not tracks:
            return
        try:
            prepared = SubtitleManager.prepare_tracks(
                tracks,
                time_scale=request["time_scale"],
                offset_seconds=request["offset_seconds"],
                output_directory=os.path.dirname(request["output_path"]),
                base_name=self._subtitle_output_base_name(),
                rewrite=True,
                segment_transitions=request.get("segment_transitions", ()),
                segment_initial_offset=request.get("segment_initial_offset", 0.0),
            )
            if prepared:
                self.view.log_message(tr("subtitle_log_external_synced").format(value0=len(prepared)))
        except Exception as exc:
            self.view.log_message(tr("subtitle_log_export_error").format(value0=exc))

    def _start_mux_with_audio(self, audio_source: str, offset: float, subtitle_time_scale: float = 1.0):
        delay = round(offset, 3)
        out_name = getattr(self, '_mkv_out_name', None)
        if not out_name:
            base = os.path.splitext(os.path.basename(self.guide_path))[0]
            out_name = self._output_path_for(
                self.guide_path, f"{base}_sync.mkv"
            )
            if not out_name:
                return
        dubbed_audio_index = (
            int(self.audio_info.get('index', 0))
            if os.path.normcase(os.path.abspath(audio_source))
            == os.path.normcase(os.path.abspath(self.dubbed_path))
            else 0
        )
        try:
            subtitles = self._prepare_subtitles_for_mux(delay, subtitle_time_scale)
        except RuntimeError as exc:
            self.operation_error(str(exc))
            return
        self._active_mux_request = (audio_source, delay, out_name, dubbed_audio_index, subtitles)
        self.view.log_message(tr("mkv_muxando"))
        self._mostrar_acao_em_andamento(self.btn_mux)
        self._console_line("progress", _tr_temporal("con_delay", "Delay aplicado: {v} s").format(v=f"{delay:.3f}"))
        self._console_line("step", tr("mkv_muxando"))
        self._start_container_mux(audio_source, delay, out_name, dubbed_audio_index, subtitles)

    def _start_container_mux(
        self,
        audio_source: str,
        delay: float,
        out_name: str,
        dubbed_audio_index: int,
        subtitles: list[PreparedSubtitle],
    ):
        """Único ponto de decisão entre MKVToolNix e o muxador FFmpeg existente."""
        if Path(out_name).suffix.lower() == ".mkv" and self._usar_mkvtoolnix():
            validation = mth.validar_mkvmerge_configurado()
            if validation.valid:
                self._start_mkvtoolnix_mux(
                    audio_source,
                    delay,
                    out_name,
                    validation,
                    dubbed_audio_index,
                    subtitles,
                )
                return
            self._log_mkvtoolnix(
                tr("log_mkvtoolnix_indisponivel").format(erro=validation.error)
            )
            if validation.path:
                self._log_mkvtoolnix(f"[MKVTOOLNIX] Caminho configurado: {validation.path}")
        elif Path(out_name).suffix.lower() == ".mkv":
            self._log_mkvtoolnix(tr("log_mkvtoolnix_desativado"))
        self._start_ffmpeg_mux(audio_source, delay, out_name, dubbed_audio_index, subtitles)

    def _start_mkvtoolnix_mux(
        self,
        audio_source: str,
        delay: float,
        out_name: str,
        validation: mth.MkvmergeValidation,
        dubbed_audio_index: int,
        subtitles: list[PreparedSubtitle],
    ) -> None:
        self._active_muxer = "mkvtoolnix"
        self._log_mkvtoolnix(
            tr("log_mkvtoolnix_validado").format(
                path=validation.path,
                version=validation.version or "mkvmerge",
            )
        )
        self._log_mkvtoolnix(tr("log_mkvtoolnix_iniciando"))
        worker = mth.MkvmergeWorker(
            validation.path,
            self.guide_path,
            audio_source,
            out_name,
            delay,
            tr("mkv_muxando"),
            dubbed_audio_index,
            subtitles,
        )
        self.mkvmerge_worker = worker
        worker.progress.connect(self._callback_da_operacao_atual(self.update_progress))
        worker.log.connect(self._callback_da_operacao_atual(self._log_mkvtoolnix))
        worker.completed.connect(self._callback_da_operacao_atual(self._on_mkvmerge_completed))
        worker.finished.connect(lambda current_worker=worker: self._finalizar_mkvmerge_worker(current_worker))
        worker.start()

    def _finalizar_mkvmerge_worker(self, worker=None) -> None:
        """Libera a thread somente após a conclusão real de sua execução."""
        worker = worker or getattr(self, "mkvmerge_worker", None)
        if worker is not None and not worker.isRunning() and self.mkvmerge_worker is worker:
            self.mkvmerge_worker = None
            worker.deleteLater()

    def _on_mkvmerge_completed(self, result: mth.MkvmergeResult) -> None:
        if result.cancelled:
            self.operation_error(tr("op_cancelada_usuario"))
            return
        if result.success:
            self._sync_finished(result.output_path)
            return

        if result.message:
            self._log_mkvtoolnix(f"[MKVTOOLNIX] {result.message}")
        request = getattr(self, "_active_mux_request", None)
        if getattr(self, "_temporal_video_mux_active", False):
            disk_full = export_disk_full(
                "\n".join((result.message, result.details)), path=request[2] if request else None)
            if disk_full is not None:
                self.view.log_technical_message(f"[MKVTOOLNIX] Falha de armazenamento - {disk_full}")
                self.operation_error(disk_full.notice(audio_only=False))
                return
        self._log_mkvtoolnix(tr("log_mkvtoolnix_fallback"))
        if not request:
            self.operation_error(result.message or tr("falha_operacao"))
            return
        self._start_ffmpeg_mux(*request, fallback=True)

    def _start_ffmpeg_mux(
        self,
        audio_source: str,
        delay: float,
        out_name: str,
        dubbed_audio_index: int,
        subtitles: list[PreparedSubtitle],
        fallback: bool = False,
    ) -> None:
        self._active_muxer = "ffmpeg_fallback" if fallback else "ffmpeg"
        cmd = build_ffmpeg_mux_command(
            self.guide_path, audio_source, out_name, delay, dubbed_audio_index, subtitles,
        )
        self.view.log_message(tr("log_ffmpeg_mux_iniciando"))
        self._console_line("step", tr("log_ffmpeg_mux_iniciando"))
        self._console_line("tech", " ".join(cmd))
        self.ff_worker = FFmpegWorker(cmd, self.guide_dur, out_name, tr("mkv_muxando"))
        if getattr(self, "_temporal_video_mux_active", False):
            self.ff_worker.export_audio_only = False
            self.ff_worker.diagnostic.connect(self._callback_da_operacao_atual(self.view.log_technical_message))
        self.ff_worker.progress.connect(self._callback_da_operacao_atual(self.update_progress))
        self.ff_worker.finished.connect(self._callback_da_operacao_atual(self._sync_finished))
        self.ff_worker.error.connect(self._callback_da_operacao_atual(self.operation_error))
        self.ff_worker.start()

    def _sync_finished(self, output_path: str):
        if getattr(self, "_active_muxer", "ffmpeg") == "mkvtoolnix":
            self._retire_worker("mkvmerge_worker")
        else:
            self._retire_worker("ff_worker")
        elapsed = time.time() - getattr(self, '_process_start_time', time.time())
        self._last_completed_time = format_elapsed_time(elapsed)
        self._last_completed_type = "mux"
        self.view.log_message(tr("log_sucesso").format(arquivo=os.path.basename(output_path)))
        if getattr(self, "_active_muxer", "ffmpeg") == "mkvtoolnix":
            self._log_mkvtoolnix(tr("log_mkvtoolnix_concluido"))
        else:
            self.view.log_message(tr("log_ffmpeg_mux_concluido"))
        self._cleanup_generated_mux_subtitles()
        self._limpar_audio_temp()
        msg_ok = _tr_temporal(
            "con_mux_concluido",
            "MKV sincronizado com sucesso: {arquivo}"
        ).format(arquivo=os.path.basename(output_path))
        self._console_line("ok", msg_ok)
        self._console_end()
        analysis = getattr(self, "temporal_dialog", None) if getattr(self, "_temporal_video_mux_active", False) else None
        notice = (tr("popup_sucesso"), tr("mkv_sucesso").format(caminho=output_path), output_path)
        over_analysis = visible_analysis_window(analysis)
        if over_analysis:
            self._mostrar_sucesso_com_pasta(*notice, analysis_window=analysis)
        self.reset_ui(
            status_text=tr("status_concluido_tempo").format(tempo=self._last_completed_time),
            require_new_analysis=True,
        )
        self.view.progress_bar.setValue(100)
        self._set_main_output_folder_path(output_path)
        if not over_analysis:
            self._mostrar_sucesso_com_pasta(*notice)

    def _limpar_audio_temp(self) -> None:
        path = getattr(self, '_corrected_audio', None)
        if path and os.path.exists(path):
            try:
                os.remove(path)
            except Exception:
                pass
        self._corrected_audio = None
    # ====================== ANÁLISE TEMPORAL COMPLETA (PARALELA) ======================
