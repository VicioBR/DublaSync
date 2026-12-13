"""Mixins que concentram fluxos de recursos do DublaSync."""

from __future__ import annotations

import os
import time

from utils.core_logic import (
    format_elapsed_time, format_time,
)
from utils.number_format import format_milliseconds
from utils.temporal_threshold import (
    DEFAULT_NEGATIVE_VARIATION_MS, DEFAULT_VARIATION_MS,
    clamp_negative_variation_seconds, clamp_variation_seconds,
)
from utils.translations import tr
from utils.translation_helpers import tr_or_fallback as _tr_temporal
from workers.tasks import SyncWorker


class AnalysisMixin:
    def start_analysis(self, *, started_at: float | None = None):
        self._resetar_estado_processo()
        if hasattr(self, "_clear_main_output_folder_path"):
            self._clear_main_output_folder_path()
        self._iniciar_grupo_log_atual()
        self._clear_temporal_state()
        self._cancel_temporal_workers()
        self._analysis_done = False
        self._limite_temporal_nesta_analise = self._limite_variacao_temporal_configurada()
        self._limite_negativo_temporal_nesta_analise = self._limite_variacao_negativa_temporal_configurada()
        self._iniciar_progresso_analise()
        self._process_start_time = started_at if started_at is not None else time.time()
        self.view.btn_analyze.hide()
        if hasattr(self, 'btn_mux'):
            self.btn_mux.hide()
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.hide()
        if hasattr(self, 'btn_temporal'):
            self.btn_temporal.hide()
        if hasattr(self, 'btn_segmented'):
            self.btn_segmented.hide()
        if hasattr(self, 'btn_cmd'):
            self.btn_cmd.hide()
        if hasattr(self, 'btn_output_folder'):
            self.btn_output_folder.hide()
        self._mostrar_acao_em_andamento(self.view.btn_analyze)
        self._console_start()
        self._console_line("step", _tr_temporal("con_inicio_analise", "Iniciando análise de sincronia..."))
        auxiliary = getattr(self, "_auxiliary_reference", None)
        self.worker = SyncWorker(
            self.guide_path,
            self.dubbed_path,
            self.guide_dur,
            self.dubbed_dur,
            self.guide_audio_idx,
            self.audio_info.get('index', 0),
            subtitles=self._subtitle_sources(),
            **({"auxiliary": auxiliary} if auxiliary is not None else {}),
        )
        if auxiliary is not None:
            self.worker.auxiliary_diagnostic.connect(self._callback_da_operacao_atual(self._auxiliary_report))
        self.worker.subtitle_diagnostic.connect(
            self._callback_da_operacao_atual(self.view.log_technical_message))
        self.worker.progress.connect(self._callback_da_operacao_atual(self._atualizar_progresso_sincronia))
        self.worker.finished.connect(self._callback_da_operacao_atual(self.analysis_finished))
        self.worker.error.connect(self._callback_da_operacao_atual(self.operation_error))
        self.worker.start()

    def _iniciar_progresso_analise(self) -> None:
        self.view.progress_bar.setValue(0)
        self.view.progress_bar.show()

    def _atualizar_progresso_sincronia(self, text: str, percent: float) -> None:
        self.update_progress(text, percent)

    def update_progress(self, text: str, percent: float):
        if getattr(self, "_temporal_video_mux_active", False) and self.temporal_dialog:
            self.temporal_dialog.set_status(text)
        self.view.progress_lbl.setText(text)
        self.view.progress_bar.show()
        self.view.progress_bar.setValue(int(percent))
        self._console_progress(text, percent)

    def _montar_relatorio(self, result: dict):
        speed_factor, diff_percent, offset_A = result['speed_factor'], result['diff_percent'], result['offset']
        audio_dur, video_dur, video_fps = self.dubbed_dur, self.guide_dur, self.guide_fps
        slope = 1.0 - speed_factor
        diferenca_bruta = audio_dur - video_dur
        effective_video_dur = video_dur - max(0, offset_A)
        projected_diff_seconds = effective_video_dur * (speed_factor - 1)
        spread = result.get('spread', float('inf'))
        residual_mad = result.get('residual_mad', float('inf'))
        anchor_count = result.get('anchor_count', 0)
        inlier_count = result.get('inlier_count', 0)
        requested_anchor_count = result.get('requested_anchor_count', anchor_count)
        retried_anchor_count = result.get('retried_anchor_count', 0)
        speed_factor_ci_low = result.get('speed_factor_ci_low')
        speed_factor_ci_high = result.get('speed_factor_ci_high')
        lines = [
            tr("rel_dur_audio").format(t=format_time(audio_dur)),
            tr("rel_dur_video").format(t=format_time(video_dur))
        ]
        if video_fps:
            lines.append(tr("rel_fps_real").format(fps=f"{video_fps:.3f}"))
        dur_ratio = None
        if audio_dur and video_dur and video_dur > 0:
            dur_ratio = audio_dur / video_dur
        best_match, best_expr, best_key, min_error, confidence = self._encontrar_fps_match(
            speed_factor,
            spread,
            dur_ratio,
            video_fps,
            anchor_count,
            inlier_count,
            speed_factor_ci_low,
            speed_factor_ci_high,
        )
        calc_factor = speed_factor
        if dur_ratio and abs(dur_ratio - speed_factor) < 0.05:
            calc_factor = dur_ratio
        origem_temporal = self._inferir_fps_origem_dublagem(calc_factor)
        lines.append(tr("rel_dif_total").format(d=f"{diferenca_bruta:.3f}"))
        if offset_A > 0.5:
            lines.append(tr("rel_inicio_video").format(v=f"{offset_A:.2f}"))
        elif offset_A < -0.5:
            lines.append(tr("rel_inicio_audio").format(v=f"{abs(offset_A):.2f}"))
        else:
            lines.append(tr("rel_inicio_ok").format(v=f"{offset_A:.3f}"))
        lines.extend([
            tr("rel_regressao").format(v=f"{slope:.6f}"),
            tr("rel_regressao_nota"),
            "-" * 70,
            tr("rel_dif_pct").format(v=f"{abs(diff_percent):.3f}"),
            tr("rel_fator").format(v=f"{speed_factor:.5f}")
        ])
        if projected_diff_seconds > 0.05:
            lines.append(tr("rel_status_longo"))
        elif projected_diff_seconds < -0.05:
            lines.append(tr("rel_status_curto"))
        self.analysis_result['fps_match_key'] = best_key
        self.analysis_result['min_error'] = min_error
        self.analysis_result['confidence'] = confidence
        is_fps_change_needed = True
        if abs(diff_percent) <= 0.05:
            lines.append(tr("rel_diag_ok"))
            lines.extend([
                tr("rel_delay").format(delay=self._formatar_delay_html(offset_A)),
                tr("rel_sem_fps")
            ])
            is_fps_change_needed = False
            self.analysis_result['tempo_str'] = "1.0"
        else:
            if origem_temporal and origem_temporal > 0:
                lines.append(tr("rel_origem_temporal").format(v=f"{origem_temporal:.3f}"))
            if min_error < 0.005:
                lines.append(tr("rel_diag_padrao").format(m=best_match))
                self.analysis_result['tempo_str'] = best_expr
            else:
                lines.extend([
                    tr("rel_diag_atipica1").format(v=f"{abs(diff_percent):.2f}"),
                    tr("rel_diag_atipica2"),
                    tr("rel_forcar"),
                ])
                self.analysis_result['tempo_str'] = f"{speed_factor:.6f}"
            if min_error < 0.005:
                lines.append(tr("rel_estimativa"))
        texto_final = "\n".join(lines)
        nome_arquivo = os.path.basename(self.guide_path) if self.guide_path else "Desconhecido"
        log_linhas = [tr("rel_log_analisado").format(f=nome_arquivo)]
        if not is_fps_change_needed:
            delay_ms = round(offset_A * 1000)
            delay_formatado = format_milliseconds(delay_ms, always_sign=True)
            log_linhas.extend([
                tr("rel_log_diag_ok"),
                tr("rel_log_delay").format(v=delay_formatado)
            ])
        else:
            if origem_temporal and origem_temporal > 0:
                log_linhas.append(tr("rel_origem_temporal").format(v=f"{origem_temporal:.3f}"))
            if min_error < 0.005:
                log_linhas.append(tr("rel_log_diag_padrao").format(m=best_match))
            else:
                log_linhas.extend([
                    tr("rel_log_diag_atipica").format(v=f"{abs(diff_percent):.2f}"),
                    tr("rel_log_fator").format(v=f"{speed_factor:.6f}")
                ])
            log_linhas.append(tr("rel_confianca").format(v=confidence))
        factor_ci_text = tr("analysis_unavailable")
        if speed_factor_ci_low is not None and speed_factor_ci_high is not None:
            factor_ci_text = f"[{speed_factor_ci_low:.6f}, {speed_factor_ci_high:.6f}]"
        log_linhas.append(
            f"[DEBUG] speed_factor={speed_factor:.6f} | min_error={min_error:.6f} | "
            f"spread={spread:.3f}s | mad={residual_mad:.3f}s | "
            f"âncoras={inlier_count}/{anchor_count} boas (de {requested_anchor_count}; "
            f"refeitas={retried_anchor_count}) | "
            f"faixa_fator={factor_ci_text} | "
            f"confiança={confidence}"
        )
        return texto_final, "\n".join(log_linhas), is_fps_change_needed

    def analysis_finished(self, result: dict):
        self._retire_worker("worker")
        self.analysis_result = result
        self._finalizar_analise_completa(result)

    def _finalizar_analise_completa(self, result: dict):
        elapsed = time.time() - (getattr(self, '_process_start_time', None) or time.time())
        self._last_completed_time = format_elapsed_time(elapsed)
        self._last_completed_type = "analysis"
        self._analysis_done = True
        status_msg = tr("status_concluido_tempo").format(tempo=self._last_completed_time)
        self.analysis_result = result

        texto_final, bloco_log, is_fps_change_needed = self._montar_relatorio(result)
        self.save_analysis_log(bloco_log)
        self._console_line("ok", status_msg)
        self._console_end()
        self.view.result_label.setText(
            f"<html><body style='margin: 0;'>{texto_final.replace(chr(10), '<br>')}</body></html>"
        )
        if hasattr(self.view, 'log_diagnostic_top'):
            self.view.log_diagnostic_top(bloco_log)
        else:
            self.view.log_message(bloco_log)
        self.view.progress_lbl.setText(status_msg)
        self.view.progress_bar.setValue(100)
        self.view.progress_bar.hide()
        self.view.btn_analyze.setVisible(not self._analyze_hidden_after_click)
        self.view.btn_analyze.setEnabled(True)
        self.view.btn_cancel.hide()
        if hasattr(self, 'btn_cmd'):
            self.btn_cmd.setVisible(is_fps_change_needed)
        if hasattr(self, 'btn_mux'):
            if getattr(self, 'guide_has_video', False):
                self.btn_mux.show()
                self.btn_mux.setEnabled(True)
            else:
                self.btn_mux.hide()
        if hasattr(self, 'btn_sync_audio'):
            self.btn_sync_audio.show()
            self.btn_sync_audio.setEnabled(True)
        self._atualizar_botao_temporal()
        if hasattr(self, 'btn_segmented'):
            self._atualizar_botao_analise_segmentada()

    def _limite_variacao_temporal_configurada(self) -> float:
        getter = getattr(
            self.view,
            "limite_variacao_temporal_segundos",
            None,
        )
        value = (
            DEFAULT_VARIATION_MS / 1000.0
            if getter is None
            else getter()
        )
        return clamp_variation_seconds(value)

    def _limite_variacao_temporal_em_uso(self) -> float:
        value = getattr(self, "_limite_temporal_nesta_analise", None)
        if value is None:
            value = self._limite_variacao_temporal_configurada()
        return clamp_variation_seconds(value)

    def _limite_variacao_negativa_temporal_configurada(self) -> float:
        getter = getattr(self.view, "limite_variacao_negativa_temporal_segundos", None)
        value = DEFAULT_NEGATIVE_VARIATION_MS / 1000.0 if getter is None else getter()
        return clamp_negative_variation_seconds(value)

    def _limite_variacao_negativa_temporal_em_uso(self) -> float:
        value = getattr(self, "_limite_negativo_temporal_nesta_analise", None)
        if value is None:
            value = self._limite_variacao_negativa_temporal_configurada()
        return clamp_negative_variation_seconds(value)

    def _salvar_log_prependido(self, bloco_log: str) -> None:
        """Mantém a compatibilidade com os fluxos que já salvavam diagnósticos."""
        self._sincronizar_synclog(self.view.log_text.toPlainText())

    def save_analysis_log(self, bloco_log: str):
        self._salvar_log_prependido(bloco_log)

    def save_sync_audio_log(self, bloco_log: str):
        self._salvar_log_prependido(bloco_log)

    # ====================== CONVERSÃO E MKV ======================
