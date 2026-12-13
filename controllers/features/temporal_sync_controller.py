"""Mixins que concentram fluxos de recursos do DublaSync."""

from __future__ import annotations

import os
import time

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QCheckBox, QMessageBox

from ui.dialogs.temporal_analysis_dialogs import TemporalPointSelectionDialog
from utils.core_logic import (
    format_elapsed_time, format_time,
    get_ffmpeg_audio_encoders,
)
from utils.translations import get_idioma, tr
from utils.export_errors import export_disk_full, is_export_disk_full_notice
from utils.number_format import format_milliseconds
from utils.audio_encoding import encoder_options, output_params
from utils.audio_move import audio_move_filter, limit_initial_move, moved_audio, piece_duration, temporal_move_fills
from utils.temporal_threshold import (
    DEFAULT_NEGATIVE_VARIATION_MS, DEFAULT_VARIATION_MS,
    format_variation_limits, level_tolerance_seconds,
)
from workers.audio_sync_worker import AudioSyncWorker
from workers.temporal_hybrid_correction_worker import TemporalHybridCorrectionWorker
from workers.tasks import FFmpegWorker, TemporalSyncWorker
from utils.translation_helpers import tr_or_fallback as _tr_temporal
from utils.media_preview_texts import preview_text
from utils.temporal_audio_preview import temporal_audio_ranges
from utils.temporal_alignment import temporal_cut_is_valid
from utils.manual_analysis import temporal_manual_result, usable_durations


class TemporalSyncMixin:
    _TEMPORAL_RECODE_PROMPT_HIDDEN_KEY = "segmented_recode_prompt_hidden"
    _TEMPORAL_RECODE_MODE_KEY = "segmented_recode_mode"

    def _atualizar_botao_temporal(self):
        if not hasattr(self, 'btn_temporal'):
            return
        if (self.guide_path and self.dubbed_path
                and not self._temporal_hidden_after_click):
            self.btn_temporal.show()
            self.btn_temporal.setEnabled(True)
        else:
            self.btn_temporal.hide()

    # ====================== ANÁLISE TEMPORAL (JANELA) ======================
    def open_temporal_analysis(self):
        if not self.guide_path or not self.dubbed_path:
            return
        if self.temporal_worker and self.temporal_worker.isRunning():
            return
        self.temporal_dialog = None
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
        self._mostrar_acao_em_andamento(self.btn_temporal)
        self.view.progress_bar.setValue(0)
        self.view.progress_bar.show()
        self.view.progress_lbl.setText(
            _tr_temporal("temporal_progress", "Verificando assincronia no meio do vídeo...")
        )
        self._console_start()
        self._console_line("step", _tr_temporal("con_inicio_temporal", "Iniciando análise temporal..."))
        self._resetar_estado_processo()
        self._process_start_time = time.time()
        self._start_temporal_worker()

    def _start_temporal_worker(self):
        auxiliary = getattr(self, "_auxiliary_reference", None)
        subtitles = self._subtitle_sources()
        self.temporal_worker = TemporalSyncWorker(
            self.guide_path,
            self.dubbed_path,
            self.guide_dur,
            self.dubbed_dur,
            self.guide_audio_idx,
            self.audio_info.get('index', 0),
            min_variation=self._limite_variacao_temporal_em_uso(),
            min_negative_variation=self._limite_variacao_negativa_temporal_em_uso(),
            reference_has_video=self.guide_has_video,
            subtitles=subtitles,
            **({"auxiliary": auxiliary} if auxiliary is not None else {}),
        )
        if auxiliary is not None:
            self.temporal_worker.auxiliary_diagnostic.connect(
                self._callback_da_operacao_atual(self._auxiliary_report))
        self.temporal_worker.subtitle_diagnostic.connect(
            self._callback_da_operacao_atual(self.view.log_technical_message))
        self.temporal_worker.subtitle_status.connect(self._callback_da_operacao_atual(self._temporal_progress))
        self.temporal_worker.progress.connect(self._callback_da_operacao_atual(self._temporal_progress))
        self.temporal_worker.finished.connect(self._callback_da_operacao_atual(self._temporal_finished))
        self.temporal_worker.error.connect(self._callback_da_operacao_atual(self._temporal_error))
        self.temporal_worker.start()

    def _temporal_progress(self, text: str, percent: float | None = None):
        if self.temporal_dialog:
            self.temporal_dialog.set_status(text)
        self.view.progress_lbl.setText(text)
        if percent is None:
            self._console_line("progress", text)
        else:
            self.view.progress_bar.setValue(int(percent))
            self._console_progress(text, percent)

    def _temporal_error(self, err: str):
        self._retire_worker("temporal_worker")
        self.view.btn_cancel.hide()
        self.temporal_dialog = None
        if self._eh_cancelamento(err):
            self._console_line("warn", tr("op_cancelada_usuario"))
            self.reset_ui(status_text=tr("cancelado"))
        else:
            self._console_line("error", str(err))
            self.view.log_message(tr("log_erro").format(erro=err))
            self._mostrar_mensagem("erro", tr("popup_erro"), err)
            self.reset_ui(status_text=tr("falha_operacao"))
        self._console_end()

    def _montar_log_temporal(self, result: dict) -> str:
        linhas = []
        linhas.append(_tr_temporal("temporal_log_titulo", "ANÁLISE TEMPORAL (CHECKPOINTS)"))
        linhas.append(_tr_temporal("temporal_log_preparando", "Preparando análise"))
        linhas.append(
            _tr_temporal(
                "temporal_log_comparando",
                "Comparando faixas e medindo pontos (arquivos grandes podem levar alguns minutos)"
            )
        )
        min_variation = float(result.get(
            "min_variation",
            DEFAULT_VARIATION_MS / 1000.0,
        ))
        min_negative_variation = float(result.get("min_negative_variation", result.get(
            "min_variation", DEFAULT_NEGATIVE_VARIATION_MS / 1000.0)))
        level_tolerance = float(result.get(
            "level_tolerance",
            level_tolerance_seconds(min_variation, min_negative_variation),
        ))
        linhas.append(
            _tr_temporal(
                "temporal_log_limites",
                "Critério: variação mínima {limite} | TOL interno {tol}",
            ).format(
                limite=format_variation_limits(min_variation, min_negative_variation,
                                               "," if get_idioma() in {"pt", "es"} else "."),
                tol=f"{format_milliseconds(level_tolerance * 1000)} ms",
            )
        )
        trans = result.get("transitions", [])
        if result.get("first_offset_uncertain", False):
            linhas.append(preview_text("initial_delay_uncertain", value=format_milliseconds(
                result.get("first_offset", 0.) * 1000, always_sign=True)))
        for i, t in enumerate(trans, start=1):
            linhas.append(
                _tr_temporal(
                    "temporal_log_transicao",
                    "Análise completa: transição ~{tempo}, salto {salto} ({n}º ponto de assincronia - quebra de sincronia)"
                ).format(
                    tempo=format_time(t["time"])[:12],
                    salto=(
                        f"{format_milliseconds(t['jump'] * 1000, always_sign=True)} ms"
                        + (" (estimado; confirme manualmente)" if t.get("estimated") else "")
                    ),
                    n=i
                )
            )
            if t.get("subtitle_support") == "pause":
                linhas.append(
                    "[LEGENDAS] Checkpoint {n}: ponto refinado com apoio de uma "
                    "pausa entre legendas.".format(n=i)
                )
            elif t.get("subtitle_support") == "fade_tiebreak":
                linhas.append(
                    "[LEGENDAS] Checkpoint {n}: legenda ajudou a desempatar "
                    "possíveis pontos de corte em tela preta.".format(n=i)
                )
        for rejected in result.get("rejected_transitions", []):
            if rejected.get("reason") == "splice_review":
                linhas.append("[AVISO] A quebra em ~{tempo} foi localizada pelo áudio. "
                              "Confira a emenda antes de aplicar.".format(
                                  tempo=format_time(rejected.get("time", 0.0))[:12]))
                continue
            linhas.append(
                "[AVISO] Quebra em ~{tempo} estimada: o refinamento local não "
                "foi confirmado. O ponto foi mantido desmarcado para conferência "
                "e ajuste manual.".format(
                    tempo=format_time(rejected.get("time", 0.0))[:12]
                )
            )
        retries = int(result.get("anchor_retry_attempts", 0) or 0)
        recovered = int(result.get("anchor_retry_recovered", 0) or 0)
        if retries:
            linhas.append(
                "Âncoras locais: {recuperadas} recuperada(s) em {tentativas} tentativa(s) "
                "próxima(s) com correlação confiável.".format(
                    recuperadas=recovered,
                    tentativas=retries,
                )
            )
        transient_changes = int(result.get("transient_changes_ignored", 0) or 0)
        if transient_changes:
            linhas.append(
                "[AVISO] {n} transição(ões) temporária(s) ignorada(s): o nível "
                "não teve três âncoras consistentes para confirmar uma quebra real.".format(
                    n=transient_changes
                )
            )
        if trans:
            linhas.append(
                _tr_temporal(
                    "temporal3_offset_aplicado",
                    "Delay global do início também aplicado: {v} ms - o áudio entregue já está totalmente sincronizado."
                ).format(v=format_milliseconds(result.get('first_offset', 0.0) * 1000,
                                                always_sign=True))
            )
        linhas.append("")
        linhas.append(
            _tr_temporal(
                "temporal_log_ancoras_titulo",
                "Pontos de ancoragem (lista completa - {g}/{t} válidos):"
            ).format(
                g=result.get("good", 0),
                t=result.get("total", 0)
            )
        )
        for idx, a in enumerate(result.get("anchors", []), start=1):
            status = (
                _tr_temporal("temporal_status_valido", "Válido")
                if a.get("good")
                else _tr_temporal("temporal_status_anormal", "Anormal")
            ).upper()
            tol = (
                _tr_temporal("temporal_log_consistente", "consistente")
                if a.get("inlier")
                else _tr_temporal("temporal_log_fora_tol", "fora da tolerância")
            )
            linhas.append(
                f"[{idx:02d}] ~{format_time(a['t'])[:12]} | desvio: "
                f"{format_milliseconds(a['offset'] * 1000, always_sign=True)} ms | {status} | {tol}"
            )
        linhas.append(
            _tr_temporal(
                "temporal3_det_linha",
                "score {score} | âncoras {ancoras} | resíduo {residuo} | escala {escala} | confiança {conf}"
            ).format(
                score=f"{result.get('score', 0.0):.1f}",
                ancoras=f"{result.get('good', 0)}/{result.get('total', 0)}",
                residuo=f"{format_milliseconds(result.get('residual_ms', 0.0), decimals=1)} ms",
                escala=f"{result.get('scale', 1.0):.6f}",
                conf=result.get("confidence", "-")
            )
        )
        if "alignment_distributed_support" in result:
            linhas.append(tr("temporal_acoustic_validation").format(
                anchors=result["alignment_supported_anchors"],
                status=tr("temporal_acoustic_confirmed" if result["alignment_distributed_support"]
                          else "analysis_inconclusive_title")))
        performance = result.get("temporal_performance")
        if performance:
            linhas.append(tr("temporal_perf_summary").format(
                mode=tr("temporal_perf_cache" if performance["reuse"] else "temporal_perf_original"),
                total=performance["elapsed_seconds"], comparisons=performance["comparisons"],
                comparison=performance["comparison_seconds"], extractions=performance["extractions"],
                requests=performance["requests"], extraction=performance["extraction_seconds"],
                hits=performance["hits"], cache=performance["cache_seconds"],
                memory=performance["peak_cache_bytes"] / (1024 * 1024),
            ))
        return "\n".join(linhas)

    def _temporal_finished(self, result: dict):
        self._retire_worker("temporal_worker")
        inconclusive = result.get("alignment_inconclusive", False)
        incomplete = not result.get("ok", False)
        blocked = inconclusive or incomplete
        # O diagnóstico fica nos logs, não como plano disponível para revisão.
        self._temporal_result = None if blocked else result
        elapsed = time.time() - getattr(self, '_process_start_time', time.time())
        self._last_completed_time = format_elapsed_time(elapsed)
        self._last_completed_type = ("temporal_incomplete" if incomplete else
                                     "temporal_inconclusive" if inconclusive else "temporal")
        status_msg = (tr("temporal_incomplete_title") if incomplete else
                      tr("analysis_inconclusive_title") if inconclusive else
                      tr("status_concluido_tempo").format(tempo=self._last_completed_time))
        self.view.btn_cancel.hide()
        self.reset_ui(status_text=status_msg)
        self.view.progress_bar.setValue(100)
        self.view.progress_bar.hide()
        if incomplete:
            warning = tr({"curto": "temporal_duration_short",
                          "duracao_indisponivel": "temporal_duration_unknown"}.get(
                              result.get("reason"), "temporal_incomplete_message"))
        else:
            warning = tr("analysis_inconclusive_message") if inconclusive else None
        self._console_line("warn" if blocked else "ok", warning or status_msg)
        if inconclusive and not incomplete:
            # Mantém o histórico e o aviso visíveis mesmo após fechar a pergunta.
            self.view.result_label.hide()
            self.view.console_text.show()
        else:
            self._console_end()
        temporal_log = self._montar_log_temporal(result)
        if warning:
            temporal_log += f"\n[{status_msg}] {warning}"
        # Registra o diagnóstico completo na interface antes de persistir a
        # sessão. Assim, o mesmo bloco é preservado no Log de Eventos e no
        # SyncLog.log, em vez de somente o resumo abaixo.
        self.view.log_diagnostic_top(temporal_log)
        self.save_analysis_log(temporal_log)
        self.view.log_message(
            _tr_temporal(
                "temporal2_log_resumo",
                "Análise temporal: score {score} | confiança {conf} | âncoras {ancoras} | transições {trans}"
            ).format(
                score=f"{result.get('score', 0.0):.1f}",
                conf=result.get("confidence", "-"),
                ancoras=f"{result.get('good', 0)}/{result.get('total', 0)}",
                trans=len(result.get("transitions", []))
            )
        )
        # Nunca transforma medições inconclusivas em correções automáticas.
        if warning:
            if (inconclusive and not incomplete
                    and usable_durations(self.guide_dur, self.dubbed_dur)):
                if self._confirm_manual_analysis():
                    self._temporal_result = temporal_manual_result()
                    self._open_temporal_point_selection()
            else:
                self._mostrar_mensagem("aviso", status_msg, warning)
            return
        # Resultados completos e com alinhamento confiável conservam o fluxo
        # anterior, inclusive sem checkpoints ou com correção bloqueada.
        self._open_temporal_point_selection()

    def _temporal_can_apply(self, result: dict) -> bool:
        if not result or result.get("alignment_inconclusive") or not result.get('ok', False):
            return False
        if result.get('confidence') not in (
            tr("conf_alta"),
            tr("conf_media"),
            tr("conf_baixa"),
        ):
            return False
        trans = result.get('transitions', [])
        cuts = result.get('cuts', [])
        if not trans or len(trans) != len(cuts):
            return False
        if not result.get('cuts_ok', False):
            return False
        if len(trans) > 8:
            return False
        if any(abs(t['jump']) > 15.0 for t in trans):
            return False
        return True

    # ====================== SELEÇÃO DE PONTOS ======================
    def _close_temporal_point_selection(self):
        dialog = getattr(self, "_temporal_point_dialog", None)
        if dialog is not None:
            dialog.reject()

    def _open_temporal_point_selection(self):
        existing = getattr(self, "_temporal_point_dialog", None)
        if existing is not None and existing.isVisible():
            existing.raise_()
            existing.activateWindow()
            return
        r = self._temporal_result
        if not r:
            self._mostrar_mensagem(
                "aviso",
                tr("popup_aviso"),
                _tr_temporal(
                    "temporal2_sem_correcao",
                    "Nenhuma correção automática disponível (confiança/limites)."
                )
            )
            return
        self._show_temporal_point_selection(self._build_temporal_point_selection())

    def _build_temporal_point_selection(self):
        r = self._temporal_result
        trans = r.get("transitions", [])
        cuts = r.get("cuts", [])
        allow_manual_jump = bool(r.get("ok", False) and len(trans) == len(cuts))
        can_review = self._temporal_can_apply(r) or (allow_manual_jump and len(trans) == 1)
        is_dark = getattr(self.view.result_label, 'is_dark', True)
        transitions = []
        for transition, cut in zip(trans, cuts):
            item = dict(transition)
            item['cut'] = float(cut)
            transitions.append(item)
        dialog_class = TemporalPointSelectionDialog
        preview_options = {
            "reference_path": getattr(self, "guide_path", None),
            "refine_callback": (self._refine_temporal_point
                                if getattr(self, "guide_has_video", False) else None),
        }
        if getattr(self, "guide_path", None) and os.path.isfile(self.guide_path):
            try:
                from ui.dialogs.temporal_analysis_window import UnifiedTemporalPointDialog
                from ui.dialogs.temporal_audio_preview import TemporalVideoRefinementDialog
                dialog_class = UnifiedTemporalPointDialog
                preview_options = {
                    "file_path": self.guide_path,
                    "audio_index": self.guide_audio_idx,
                    "point_context": self._temporal_video_point_context,
                    "dubbed_path": self.dubbed_path,
                    "dubbed_audio_index": self.audio_info.get("index", 0),
                    "preview_class": TemporalVideoRefinementDialog,
                    "reference_has_video": getattr(self, "guide_has_video", False),
                }
            except ImportError as error:
                self.view.log_message(str(error))
        dlg = dialog_class(
            transitions,
            self.dubbed_dur,
            self.view,
            is_dark,
            allow_manual_jump=allow_manual_jump,
            validate_jumps=self._temporal_jump_error,
            to_audio_cut=lambda dialog, row, video_time: (
                video_time - self._temporal_video_point_context(dialog, row)["base"]
            ),
            validate_cut=lambda dialog, row, cut: self._temporal_video_cut_error(
                self._temporal_video_point_context(dialog, row), cut
            ),
            guide_dur=self.guide_dur,
            **preview_options,
        )
        if hasattr(dlg, "preview") and hasattr(dlg.preview, "set_audio_preview_plan"):
            dlg._auxiliary_reference = getattr(self, "_auxiliary_reference", None)
            dlg._subtitle_sources = self._subtitle_sources()
            dlg._break_initial_offset = lambda: self._review_initial_offset(r, dlg.get_selected())
            dlg._break_waveform_plan_provider = lambda **draft: self._temporal_audio_preview_plan(dlg, **draft)
            dlg.preview.set_audio_preview_plan(lambda: self._temporal_audio_preview_plan(dlg), dlg,
                                               initial_offset=r.get("first_offset", 0.),
                                               initial_offset_uncertain=r.get("first_offset_uncertain", False))
        dlg.attach_analysis(r)
        dlg.set_review_enabled(can_review or (allow_manual_jump and hasattr(dlg, "preview")))
        if allow_manual_jump and not trans and hasattr(dlg, "preview") and not r.get("manual_review"):
            dlg._register_automatic_initial_offset(r.get("first_offset", 0.))
        dlg.configure_sync_menu(getattr(self, "guide_has_video", False), self._cancel_temporal_jobs)
        if not can_review and (trans or not r.get('ok', False)):
            dlg.set_status(_tr_temporal(
                "temporal2_sem_correcao",
                "Nenhuma correção automática disponível (confiança/limites)."
            ))
        dlg.mark_review_saved()
        dlg.setWindowModality(Qt.WindowModality.NonModal)
        return dlg

    def _show_temporal_point_selection(self, dlg):
        projects = getattr(self, "analysis_projects", None)
        if projects is not None:
            projects.bind_temporal(dlg)
        self._temporal_point_dialog = dlg
        self.temporal_dialog = dlg

        def clear_dialog():
            if getattr(self, "_temporal_point_dialog", None) is dlg:
                self._temporal_point_dialog = None
            if self.temporal_dialog is dlg:
                self.temporal_dialog = None
            self.btn_mux.hide()
            self.btn_sync_audio.hide()
            self.view.show()
            self.view.raise_()
            self.view.activateWindow()
            dlg.deleteLater()

        def apply_selection():
            selected = dlg.get_selected()
            moves = dlg._active_audio_moves() if hasattr(dlg, "_active_audio_moves") else ()
            if not moves and all(self._neutral_manual_checkpoint(item) for item in selected):
                selected = []
            initial_sync_offset = (dlg._whole_audio_sync_offset()
                                   if not selected and hasattr(dlg, "preview") else None)
            initial_move_ms = getattr(dlg, "_initial_move_ms", 0) if not selected else 0
            if not selected and not initial_move_ms and initial_sync_offset is None:
                self._mostrar_mensagem(
                    "aviso",
                    tr("popup_aviso"),
                    _tr_temporal("temporal_sel_nenhum", "Nenhum ponto selecionado.")
                )
                return
            self._temporal_video_output = None
            if not dlg.sync_audio_only:
                base = os.path.splitext(os.path.basename(self.guide_path))[0]
                desired = self._output_path_for(self.guide_path, f"{base}_sync.mkv")
                output = self._check_and_get_output_path(desired, analysis_window=dlg) if desired else None
                if not output:
                    return
                self._temporal_video_output = output
            if initial_sync_offset is not None:
                self._apply_temporal_correction(selected, initial_move_ms=initial_move_ms,
                                                initial_sync_offset=initial_sync_offset)
            elif initial_move_ms or moves:
                self._apply_temporal_correction(selected, initial_move_ms=initial_move_ms, audio_moves=moves)
            else:
                self._apply_temporal_correction(selected)

        dlg.correctionsConfirmed.connect(apply_selection)
        dlg.rejected.connect(self._cancel_temporal_jobs)
        dlg.rejected.connect(clear_dialog)
        if hasattr(dlg, "prepare_for_show"):
            dlg.prepare_for_show()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _temporal_video_point_context(self, dialog, row):
        """Régua do player, seguindo as bases do cálculo existente sem o mudar."""
        result = self._temporal_result
        if not result:
            raise ValueError(preview_text("changed_selection"))
        transitions = result.get("transitions", [])
        selected = dialog.get_selected()
        if not any(item["index"] == row for item in selected):
            selected.append(dialog.get_point_selection(row))
        selected.sort(key=lambda item: item["index"])
        cumulative = self._review_initial_offset(result, selected)
        points = []
        for item in selected:
            transition = self._review_transition(item, transitions)
            jump = item.get("jump")
            if jump is None:
                jump = float(transition.get("jump", 0.0))
            if abs(jump) < 0.001 - 1e-9 and (item.get("jump") is None or item["index"] != row):
                continue
            after = cumulative + jump
            base = cumulative if jump > 0 else after
            audio_cut = item.get("audio_cut")
            if audio_cut is None:
                audio_cut = float(transition.get("time", 0.0)) - base
            # A tabela também valida sua representação em milissegundos.
            displayed = dialog._original_audio_cuts[item["index"]]
            if item.get("audio_cut") is not None:
                displayed = round(float(item["audio_cut"]), 3)
            points.append({"index": item["index"], "base": base, "jump": jump,
                           "after": after,
                           "manual_break": transition.get("manual_break", False),
                           "cut": float(audio_cut), "displayed": float(displayed), "item": item})
            cumulative = after
        current = next((point for point in points if point["index"] == row), None)
        if current is None:
            raise ValueError(preview_text("invalid_order"))
        index = points.index(current)
        current["previous"] = points[index - 1] if index else None
        current["next"] = points[index + 1] if index + 1 < len(points) else None
        return current

    def _temporal_jump_error(self, dialog):
        """Valida a revisão com o mesmo cálculo da confirmação final."""
        selected = dialog.get_selected()
        if not selected:
            return None
        has_move = hasattr(dialog, "_active_audio_moves") and bool(dialog._active_audio_moves())
        neutral_manual = any(self._neutral_manual_checkpoint(item) for item in selected)
        _, _, error = self._compute_selected_temporal_cuts(
            selected, allow_empty=has_move or neutral_manual or "initial_sync_offset" in selected[0])
        if error:
            return error
        for item in selected:
            if item.get("jump") is not None and abs(item["jump"]) < 0.001 - 1e-9:
                continue
            context = self._temporal_video_point_context(dialog, item["index"])
            if abs(context["jump"]) < 0.001 - 1e-9:
                continue
            error = self._temporal_video_cut_error(context, context["cut"])
            if error:
                return error
        return None

    def _temporal_video_cut_error(self, context, cut):
        """Impede que uma escolha visual inválida seja substituída pelo fallback."""
        previous = context["previous"]
        following = context["next"]
        jump = context["jump"]
        if self._temporal_initial_break(context, cut):
            time = cut + context["base"]
            if (time < -1e-9
                    or previous and not self._temporal_initial_break(previous)):
                return preview_text("outside_audio")
            if (previous and time <= previous["cut"] + previous["base"] + max(0., previous["jump"])
                    or following and time + max(0., jump) >= following["cut"] + following["base"]):
                return preview_text("invalid_order")
            return None
        if cut <= 0.5 + max(0.0, -jump) or cut >= self.dubbed_dur - 0.5:
            return preview_text("outside_audio")
        if previous and self._temporal_initial_break(previous):
            previous = None
        displayed = round(cut, 3)
        if previous and (displayed <= previous["displayed"] + 1.0
                         or cut <= previous["cut"] + 0.5 + max(0.0, -context["jump"])):
            return preview_text("invalid_order")
        if following and (displayed >= following["displayed"] - 1.0
                          or cut >= following["cut"] - 0.5 - max(0.0, -following["jump"])):
            return preview_text("invalid_order")
        return None

    @staticmethod
    def _temporal_initial_break(point, cut=None):
        cut = point["cut"] if cut is None else cut
        return point.get("manual_break", False) and cut <= 1e-9

    def _refine_temporal_point(self, row, dialog):
        """Refinamento exclusivo da seleção dos checkpoints temporais."""
        if dialog._video_refinement is not None:
            dialog._video_refinement.raise_()
            dialog._video_refinement.activateWindow()
            return
        if not getattr(self, "guide_has_video", False):
            dialog._avisar(preview_text("no_video"))
            return
        if not self.guide_path or not os.path.isfile(self.guide_path):
            dialog._avisar(preview_text("file_missing"))
            return
        try:
            context = self._temporal_video_point_context(dialog, row)
            from ui.dialogs.video_refinement import VideoRefinementDialog
        except ImportError as error:
            dialog._avisar(preview_text("unavailable"))
            self.view.log_message(str(error))
            return
        except (ValueError, TypeError, IndexError) as error:
            dialog._avisar(str(error))
            return
        transition = self._temporal_result["transitions"][row]
        initial = (context["cut"] + context["base"]
                   if context["item"].get("audio_cut") is not None
                   else float(transition.get("time", 0.0)))
        preview = VideoRefinementDialog(
            self.guide_path, initial, self.guide_dur, self.guide_audio_idx,
            to_audio_cut=lambda video_time: video_time - context["base"],
            validate_cut=lambda cut: self._temporal_video_cut_error(context, cut),
            parent=dialog, is_dark=getattr(self.view.result_label, "is_dark", True),
            checkpoint_number=row + 1,
            dubbed_path=self.dubbed_path,
            dubbed_audio_index=self.audio_info.get('index', 0),
            dubbed_duration=self.dubbed_dur,
        )
        dialog._video_refinement = preview

        def import_point():
            if preview.audio_cut is not None:
                dialog.set_video_cut(row, preview.audio_cut, preview.selected_time)

        def release_preview():
            if dialog._video_refinement is preview:
                dialog._video_refinement = None
            preview.deleteLater()

        preview.accepted.connect(import_point)
        preview.finished.connect(release_preview)
        preview.show()


    @staticmethod
    def _review_transition(item, transitions):
        if "transition" in item:
            return item["transition"]
        return transitions[item["index"]]

    @staticmethod
    def _neutral_manual_checkpoint(item):
        return item.get("jump") == 0. and item.get("transition", {}).get("manual_break", False)

    def _review_initial_offset(self, result, selected):
        if selected and "initial_sync_offset" in selected[0]:
            return selected[0]["initial_sync_offset"]
        if selected and selected[0].get("manual_break_initial_offset") is not None:
            return selected[0]["manual_break_initial_offset"]
        # Editar o salto do checkpoint altera o trecho seguinte. Recalcular
        # o atraso inicial a partir das âncoras posteriores compensava essa
        # edição e fazia o trecho anterior andar no sentido oposto.
        return float(result.get("first_offset", 0.0))

    def _compute_selected_temporal_cuts(self, selected_items: list, *, reference_times=None, allow_empty=False):
        r = self._temporal_result
        if not r:
            return None, None, _tr_temporal("temporal_sel_erro", "Não foi possível aplicar os pontos selecionados.")
        transitions = r.get('transitions', [])
        selected_items = sorted(selected_items, key=lambda x: x.get("index", 0))
        selected_items = [x for x in selected_items
                          if "transition" in x or 0 <= x.get("index", -1) < len(transitions)]
        if not selected_items:
            return None, None, _tr_temporal("temporal_sel_nenhum", "Nenhum ponto selecionado.")
        first_offset = self._review_initial_offset(r, selected_items)
        adjusted_trans = []
        cuts = []
        cum = first_offset
        s_prev = 0.0
        for item in selected_items:
            trn = self._review_transition(item, transitions)
            manual_jump = item.get("jump")
            jump = (
                float(manual_jump)
                if manual_jump is not None else float(trn.get('jump', 0.0))
            )
            if abs(jump) < 0.001 - 1e-9:
                continue
            off_after = cum + jump
            base = cum if jump > 0 else off_after
            original_time = float(trn.get('time', 0.0))
            original_cut = original_time - base
            edited_audio_cut = (reference_times[item["index"]] - base
                                if reference_times is not None else item.get("audio_cut"))
            if reference_times is not None and trn.get("manual_break") and abs(edited_audio_cut) < 1e-9:
                edited_audio_cut = 0.
            if edited_audio_cut is not None:
                # A edição manual sempre usa a régua do áudio dublado. Não
                # subtrai ``base``: ela já é uma posição direta no arquivo de
                # origem e, portanto, não recebe os offsets anteriores duas
                # vezes.
                candidate_cut = float(edited_audio_cut)
            else:
                # Aceitar o checkpoint aplica a posição da análise. A escolha
                # não é deslocada automaticamente para cena ou silêncio.
                candidate_cut = original_cut
            # Para adiantar (salto negativo), o trecho entre
            # ``candidate_cut + jump`` e ``candidate_cut`` será removido.
            # Portanto, ambos os lados precisam ficar depois do corte anterior.
            adjusted_time = candidate_cut + base
            initial = s_prev == 0.0 and self._temporal_initial_break(trn, candidate_cut)
            if (adjusted_time < -1e-9 if initial else
                    not temporal_cut_is_valid(candidate_cut, jump, s_prev, self.dubbed_dur)):
                return None, None, _tr_temporal(
                    "temporal_sel_erro_cortes",
                    "Não foi possível gerar cortes válidos para os pontos selecionados."
                )
            adjusted_trans.append({
                "row": item["index"],
                "time": float(adjusted_time),
                "jump": jump,
                "cut": float(candidate_cut),
                "fill_mode": "loop" if not initial and jump > 0 and item.get("loop") else "silence",
                **({"initial_silence": True} if initial else {}),
                "manual": (
                    edited_audio_cut is not None
                    or manual_jump is not None
                    or bool(trn.get("estimated") or trn.get("manual_break"))
                ),
                "detected": original_time,
            })
            cuts.append(float(candidate_cut))
            cum = off_after
            if not initial:
                s_prev = candidate_cut
        if not adjusted_trans and not allow_empty:
            return None, None, _tr_temporal("temporal_sel_nenhum_valido", "Nenhum ponto válido foi selecionado.")
        return adjusted_trans, cuts, None

    # ====================== CORREÇÃO TEMPORAL ======================
    def _temporal_audio_preview_plan(self, dialog, *, selected=None, reference_times=None):
        if selected is None:
            selected = dialog.get_selected()
        result = self._temporal_result
        neutral = [item for item in selected if self._neutral_manual_checkpoint(item)]
        if selected:
            move_button = getattr(dialog, "btn_move_audio", None)
            allow_empty = move_button is not None and (move_button.isChecked() or bool(dialog._active_audio_moves())
                or getattr(dialog, "_editing_audio_move_value", False))
            transitions, _, error = self._compute_selected_temporal_cuts(
                selected, reference_times=reference_times,
                allow_empty=allow_empty or bool(neutral) or "initial_sync_offset" in selected[0])
            if error:
                raise ValueError(error)
        else:
            transitions = []
        first_offset = self._review_initial_offset(result, selected)
        if not selected:
            whole_offset = dialog._whole_audio_sync_offset()
            if whole_offset is not None:
                first_offset = whole_offset
        initial_splices = [point for point in transitions if point.get("initial_silence")]
        first_offset += sum(point["jump"] for point in initial_splices)
        row = dialog._active_row
        center = (dialog._video_refined_times.get(row, dialog._original_video_times[row])
                  if row >= 0 else dialog.preview._selected_time)
        try:
            sample_rate = int(self.audio_info.get("sample_rate", 48000))
        except (TypeError, ValueError):
            sample_rate = 48000
        plan = {"path": self.dubbed_path, "audio_index": self.audio_info.get("index", 0),
                "sample_rate": sample_rate if sample_rate > 0 else 48000,
                "duration": self.dubbed_dur, "first_offset": first_offset,
                "transitions": transitions[len(initial_splices):], "initial_splices": initial_splices,
                "center": center}
        if len(selected) == len(neutral) and dialog.automatic_initial_offset:
            plan["constant_offset_review"] = True
        if neutral:
            markers = {}
            for item in neutral:
                point = item["index"]
                time = (reference_times[point] if reference_times is not None else item["reference_time"])
                if time is not None:
                    before = first_offset + sum(transition["jump"] for transition in plan["transitions"]
                                                if transition["row"] < point)
                    markers[point] = {"time": time, "cut": time - before, "jump": 0.}
            plan["neutral_checkpoints"] = markers
        apply_move = getattr(dialog, "_plan_with_audio_moves", None)
        if apply_move is not None and reference_times is not None:
            return apply_move(plan, times=reference_times.values())
        return apply_move(plan) if apply_move is not None else plan

    def _build_temporal_moved_output(self, audio_idx, first_offset, transitions, moves, enc, out_path, props):
        source_props = {**self.audio_info, **(props or {})}
        sample_rate = int(source_props.get("sample_rate") or 48000)
        plan = {"duration": self.dubbed_dur, "first_offset": first_offset,
                "transitions": transitions, "audio_moves": moves, "sample_rate": sample_rate}
        pieces, _ = moved_audio(plan)
        graph = audio_move_filter(
            pieces, audio_idx, temporal_move_fills(plan), sample_rate,
            loop_limit=TemporalHybridCorrectionWorker.LOOP_SOURCE_MAX_DURATION,
            min_loop_duration=TemporalHybridCorrectionWorker.MIN_CHUNK_DURATION)
        cmd = ["ffmpeg", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats",
               "-i", self.dubbed_path, "-filter_complex", graph, "-map", "[out]",
               "-vn", "-sn", "-dn", "-c:a", enc]
        cmd.extend(encoder_options(enc, source_props) + output_params(source_props))
        return cmd + [out_path], piece_duration(pieces)

    def _build_temporal_full_reencode(self, audio_idx, first_offset, adjusted_trans,
                                       enc, sup_bit, out_path, props=None):
        """Fallback integral, executado somente após confirmação explícita."""
        ranges = temporal_audio_ranges(self.dubbed_dur, first_offset, adjusted_trans)

        loop_fills = [item["fill"] for item in ranges if item["fill"] and item["fill"]["mode"] == "loop"]
        stream_labels = [f"[s{i}]" for i in range(len(ranges))]
        stream_labels.extend(f"[l{i}]" for i in range(len(loop_fills)))
        parts = [f"[0:a:{audio_idx}]asplit={len(stream_labels)}" + "".join(stream_labels)]
        concat_labels = []
        loop_index = 0
        try:
            sample_rate = float(self.audio_info.get("sample_rate", 48000))
        except (TypeError, ValueError):
            sample_rate = 48000.0

        for index, item in enumerate(ranges):
            fill = item["fill"]
            segment = (
                f"[s{index}]atrim=start={item['start']:.6f}:end={item['end']:.6f},"
                "asetpts=PTS-STARTPTS"
            )
            if fill and fill["mode"] == "silence":
                segment += f",adelay=delays={int(round(fill['duration'] * 1000))}:all=1"
            parts.append(segment + f"[a{index}]")

            if fill and fill["mode"] == "loop":
                loop_duration = min(
                    float(fill["duration"]),
                    TemporalHybridCorrectionWorker.LOOP_SOURCE_MAX_DURATION,
                    float(fill["loop_available"]),
                )
                if loop_duration < TemporalHybridCorrectionWorker.MIN_CHUNK_DURATION:
                    raise ValueError(tr("hybrid_loop_source_short"))
                loop_start = float(fill["loop_start"])
                loop_end = loop_start + loop_duration
                loop_samples = max(1, int(round(loop_duration * sample_rate)))
                parts.append(
                    f"[l{loop_index}]atrim=start={loop_start:.6f}:end={loop_end:.6f},"
                    "asetpts=PTS-STARTPTS,"
                    f"aloop=loop=-1:size={loop_samples},atrim=start=0:end={fill['duration']:.6f},"
                    f"asetpts=PTS-STARTPTS[loop{loop_index}]"
                )
                concat_labels.append(f"[loop{loop_index}]")
                loop_index += 1
            concat_labels.append(f"[a{index}]")
        parts.append("".join(concat_labels) + f"concat=n={len(concat_labels)}:v=0:a=1[out]")
        target_dur = max(
            0.1,
            self.dubbed_dur + first_offset + sum(float(item["jump"]) for item in adjusted_trans)
        )
        cmd = [
            "ffmpeg", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats",
            "-i", self.dubbed_path,
            "-filter_complex", ";".join(parts),
            "-map", "[out]", "-vn", "-sn", "-dn", "-c:a", enc
        ]
        source_props = {**self.audio_info, **(props or {})}
        cmd.extend(encoder_options(enc, source_props) + output_params(source_props))
        cmd.append(out_path)
        return cmd, target_dur

    def _start_temporal_full_reencode(self):
        """Inicia o plano integral já aprovado pela pessoa usuária."""
        fallback = getattr(self, "_temporal_full_reencode", None)
        if not fallback:
            self._temporal_ff_error(tr("temporal_fallback_unavailable"))
            return
        cmd, target_dur, out_path = fallback
        self._temporal_hybrid_active = False
        self._registrar_conversao_audio("correção temporal integral")
        self.temporal_ff_worker = FFmpegWorker(
            cmd,
            target_dur,
            out_path,
            _tr_temporal("temporal_aplicando", "Aplicando correção temporal...")
        )
        self._start_temporal_export_worker()

    def _start_temporal_export_worker(self):
        worker = self.temporal_ff_worker
        worker.export_audio_only = not bool(getattr(self, "_temporal_video_output", None))
        worker.diagnostic.connect(self._callback_da_operacao_atual(self.view.log_technical_message))
        worker.progress.connect(self._callback_da_operacao_atual(self._temporal_ff_progress))
        worker.finished.connect(self._callback_da_operacao_atual(self._temporal_ff_finished))
        worker.error.connect(self._callback_da_operacao_atual(self._temporal_ff_error))
        worker.start()

    def _choose_temporal_output_mode(self, *, analysis_window=None):
        """Permite escolher precisão integral ou preservação dos frames."""
        settings = QSettings("Vicio", "DublaSync")
        hidden = str(
            settings.value(self._TEMPORAL_RECODE_PROMPT_HIDDEN_KEY, False)
        ).strip().lower() in {"true", "1", "yes"}
        saved = str(settings.value(self._TEMPORAL_RECODE_MODE_KEY, "copy") or "copy")
        if hidden:
            return saved if saved in {"copy", "reencode"} else "copy"

        message = self._analysis_message_box(analysis_window)
        message.setIcon(QMessageBox.Icon.Question)
        message.setWindowTitle(_tr_temporal("temporal_output_mode_title", "Precisão da correção temporal"))
        message.setText(_tr_temporal("temporal_output_mode_prompt", "Como deseja salvar o áudio corrigido?"))
        message.setInformativeText(_tr_temporal(
            "temporal_output_mode_info",
            "Sem recodificação preserva os frames comprimidos nos trechos fora das "
            "junções e é mais rápido. Os cortes de união precisam respeitar os limites "
            "desses frames, portanto podem variar alguns milissegundos.\n\n"
            "Recodificar áudio recria toda a faixa para unir os trechos na posição exata "
            "das amostras. É mais lento, porém oferece maior precisão nas junções."
        ))
        copy_button = message.addButton(
            _tr_temporal("temporal_output_mode_copy", "Sem recodificação - mais rápido"),
            QMessageBox.ButtonRole.AcceptRole,
        )
        recode_button = message.addButton(
            _tr_temporal("temporal_output_mode_reencode", "Recodificar áudio - maior precisão"),
            QMessageBox.ButtonRole.ActionRole,
        )
        cancel_button = message.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        message.setDefaultButton(copy_button)
        message.setEscapeButton(cancel_button)
        dont_show_again = QCheckBox(tr("extract_dont_show_again"), message)
        message.setCheckBox(dont_show_again)
        self._estilizar_msgbox(message, "info")
        message.exec()

        if message.clickedButton() is copy_button:
            mode = "copy"
        elif message.clickedButton() is recode_button:
            mode = "reencode"
        else:
            return None
        if dont_show_again.isChecked():
            settings.setValue(self._TEMPORAL_RECODE_PROMPT_HIDDEN_KEY, True)
            settings.setValue(self._TEMPORAL_RECODE_MODE_KEY, mode)
            settings.sync()
        return mode

    def _confirm_temporal_full_reencode(self, reason: str) -> bool:
        """Pede autorização antes de trocar a correção local pela integral."""
        msg = self._analysis_message_box(getattr(self, "temporal_dialog", None))
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setWindowTitle(_tr_temporal("temporal_recode_titulo", "Recodificação completa necessária"))
        msg.setText(_tr_temporal(
            "temporal_recode_texto",
            "Esta correção não pode ser feita somente na janela da quebra."
        ))
        msg.setInformativeText(_tr_temporal(
            "temporal_recode_info",
            "Para continuar, será necessário recodificar o áudio inteiro. Deseja prosseguir?"
        ))
        if reason:
            msg.setDetailedText(str(reason))
        btn_recode = msg.addButton(
            _tr_temporal("temporal_recode_continuar", "Recodificar áudio inteiro"),
            QMessageBox.ButtonRole.AcceptRole
        )
        btn_cancel = msg.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        msg.setDefaultButton(btn_cancel)
        msg.exec()
        return msg.clickedButton() is btn_recode

    def _apply_temporal_correction(self, selected_items=None, *, initial_move_ms=0, audio_moves=(),
                                   initial_sync_offset=None):
        r = self._temporal_result
        manual_initial = bool(r and initial_move_ms and selected_items == [])
        whole_sync = r and selected_items == [] and initial_sync_offset is not None
        native_sync = whole_sync or any("initial_sync_offset" in item for item in selected_items or ())
        manual_single_jump = bool(
            r
            and len(r.get('transitions', [])) == 1
            and len(r.get('cuts', [])) == 1
            and selected_items
            and len(selected_items) == 1
            and selected_items[0].get('index') == 0
            and selected_items[0].get('jump') is not None
        )
        has_manual_break = any(item.get("transition", {}).get("manual_break") for item in selected_items or ())
        review = getattr(self, "_temporal_point_dialog", None)
        constant_offset_review = whole_sync and getattr(review, "automatic_initial_offset", 0.)
        smart_applied = bool(audio_moves and getattr(review, "_smart_move_rows", None)
                             and review._selected_jump_rows().intersection(review._smart_move_rows))
        smart_initial = getattr(review, "_smart_initial_result", None)
        smart_applied |= bool(audio_moves and smart_initial and smart_initial["status"] == "corrected")
        smart_results = getattr(review, "_smart_results", {})
        smart_splice = any(item.get("jump") is not None
                           and smart_results.get(item.get("index"), {}).get("status") in ("corrected", "confirmed")
                           for item in selected_items or ())
        if not (self._temporal_can_apply(r) or manual_single_jump or has_manual_break
                or manual_initial or native_sync or smart_applied or smart_splice):
            self._mostrar_mensagem(
                "aviso",
                tr("popup_aviso"),
                _tr_temporal(
                    "temporal2_sem_correcao",
                    "Nenhuma correção automática disponível (confiança/limites)."
                )
            )
            return
        if selected_items is None:
            self._open_temporal_point_selection()
            return
        adjusted_trans, _, erro = (([], [], None) if manual_initial or whole_sync else
                                   self._compute_selected_temporal_cuts(
                                       selected_items, allow_empty=bool(audio_moves or native_sync)))
        if erro or (not adjusted_trans and not (manual_initial or audio_moves or native_sync)):
            self._mostrar_mensagem(
                "aviso",
                tr("popup_aviso"),
                erro or _tr_temporal("temporal_sel_erro", "Não foi possível aplicar os pontos selecionados.")
            )
            return
        # Escolhas do player são explícitas. Se outros pontos foram mudados
        # depois, não deixa o fallback existente substituir esse corte.
        if any(item.get("_video_refined") for item in selected_items):
            active_items = [item for item in sorted(selected_items, key=lambda value: value["index"])
                            if ("transition" in item or 0 <= item.get("index", -1) < len(r["transitions"]))
                            and abs(float(item["jump"] if item.get("jump") is not None
                                         else self._review_transition(item, r["transitions"]).get("jump", 0.0))) >= 0.001 - 1e-9]
            for item, applied in zip(active_items, adjusted_trans):
                if item.get("_video_refined") and abs(float(item["audio_cut"]) - applied["cut"]) > 1e-7:
                    self._mostrar_mensagem("aviso", tr("popup_aviso"), preview_text("invalid_order"))
                    return
        first_offset = self._review_initial_offset(r, selected_items)
        if whole_sync:
            first_offset = initial_sync_offset
        initial_splices = [point for point in adjusted_trans if point.get("initial_silence")]
        first_offset += sum(point["jump"] for point in initial_splices)
        if manual_initial:
            first_offset += limit_initial_move(self.dubbed_dur, first_offset, initial_move_ms) / 1000
        source_transitions = adjusted_trans[len(initial_splices):]
        output_mode = self._choose_temporal_output_mode()
        if output_mode is None:
            return
        if (audio_moves or manual_initial) and output_mode != "reencode":
            if not self._confirm_temporal_full_reencode(preview_text("move_audio_reencode")):
                return
            output_mode = "reencode"
        audio_idx = self.audio_info.get('index', 0)
        props = AudioSyncWorker._probe_props(self.dubbed_path, audio_idx)
        try:
            enc, ext, sup_bit = self._get_audio_encoding_info()
        except ValueError as error:
            self._mostrar_mensagem("aviso", tr("popup_aviso"), str(error))
            return
        base = self._nome_base_saida_audio()
        desired = self._output_path_for(
            self.dubbed_path, f"{base}_sync{ext}"
        )
        out_path = self._check_and_get_output_path(desired, analysis_window=self.temporal_dialog) if desired else None
        if not out_path:
            return
        baked = True
        if first_offset < 0 and source_transitions and not audio_moves:
            first_transition_start = (
                source_transitions[0]['cut'] + min(0.0, source_transitions[0]['jump'])
            )
            if abs(first_offset) >= first_transition_start - 1.0:
                baked = False
        effective_first_offset = first_offset if baked else 0.0
        try:
            if audio_moves or manual_initial or constant_offset_review:
                fallback_cmd, fallback_dur = self._build_temporal_moved_output(
                    audio_idx, effective_first_offset, source_transitions, audio_moves, enc, out_path, props)
            else:
                fallback_cmd, fallback_dur = self._build_temporal_full_reencode(
                    audio_idx, effective_first_offset, source_transitions, enc, sup_bit, out_path, props)
        except ValueError as exc:
            self._mostrar_mensagem("aviso", tr("popup_aviso"), str(exc))
            return

        # O modo híbrido preserva os trechos fora das quebras. Se ele não for
        # compatível com a mídia, a recodificação integral só acontece após a
        # confirmação explícita da pessoa usuária.
        strategy = None
        if props:
            strategy = AudioSyncWorker._estrategia_copy(props, get_ffmpeg_audio_encoders())
            # WAV ainda é um contêiner; nesse caso o filtro integral une amostras.
            if strategy and (strategy["out_ext"] != ext or strategy["elem_ext"] == ".wav"):
                strategy = None
        short_initial_silence = (strategy and (initial_splices or constant_offset_review)
                                 and 0.0 < effective_first_offset < TemporalHybridCorrectionWorker.MIN_CHUNK_DURATION)
        self._temporal_full_reencode = (fallback_cmd, fallback_dur, out_path)
        self._temporal_hybrid_active = False
        self._temporal_baked = baked
        self._temporal_applied_transitions = [dict(item) for item in source_transitions]
        self._temporal_initial_offset = first_offset
        if self.temporal_dialog:
            self.temporal_dialog.set_running(True)
        self.view.log_message(
            _tr_temporal(
                "temporal2_correcao_multi",
                "Correção temporal: {n} transição(ões) aplicada(s)."
            ).format(n=len(adjusted_trans))
        )
        for i, trn in enumerate(adjusted_trans, start=1):
            if trn.get("manual"):
                self.view.log_message(
                    _tr_temporal(
                        "temporal_ponto_manual",
                        "Ponto {n} aplicado MANUALMENTE em ~{tempo} (detectado: ~{det})"
                    ).format(
                        n=i,
                        tempo=format_time(trn["time"])[:12],
                        det=format_time(trn.get("detected", trn["time"]))[:12]
                    )
                )
            else:
                self.view.log_message(
                    _tr_temporal(
                        "temporal_ponto_aplicado_em",
                        "Ponto {n} aplicado em ~{tempo}"
                    ).format(
                        n=i,
                        tempo=format_time(trn["time"])[:12]
                    )
                )
        if baked:
            self.view.log_message(
                _tr_temporal("temporal2_offset_global", "Delay Ggobal de início embutido: {v} ms.").format(
                    v=format_milliseconds(effective_first_offset * 1000)
                )
            )
        self.view.log_message(tr("log_exportacao").format(arquivo=os.path.basename(out_path)))
        if output_mode == "reencode":
            self.view.log_message(_tr_temporal(
                "temporal_full_reencode_selected",
                "Recodificação integral selecionada: junções aplicadas com precisão de amostras.",
            ))
            self._start_temporal_full_reencode()
        elif strategy and not short_initial_silence:
            self._temporal_hybrid_active = True
            self._registrar_conversao_audio(
                "correção temporal parcial nas janelas das quebras"
            )
            self.view.log_message(_tr_temporal(
                "temporal_hybrid_preserving",
                "Correção híbrida: preservando os trechos fora das quebras por cópia direta.",
            ))
            self.temporal_ff_worker = TemporalHybridCorrectionWorker(
                self.dubbed_path,
                audio_idx,
                self.dubbed_dur,
                effective_first_offset,
                source_transitions,
                out_path,
                props,
                strategy
            )
            self._start_temporal_export_worker()
        else:
            # O híbrido descarta silêncios iniciais abaixo de MIN_CHUNK_DURATION.
            # Uma quebra manual curta não pode desaparecer na saída; use o
            # fallback integral existente somente com autorização.
            reason = (preview_text("initial_offset_short_reencode" if constant_offset_review
                                   else "insert_break_short_initial_reencode")
                      if short_initial_silence else _tr_temporal(
                          "temporal_recode_motivo_codec",
                          "O formato deste áudio não permite copiar e unir os trechos locais com segurança."
                      ))
            if self._confirm_temporal_full_reencode(reason):
                self.view.log_message(_tr_temporal(
                    "temporal_full_reencode_confirmed",
                    "Recodificação integral confirmada para concluir a correção temporal.",
                ))
                self._start_temporal_full_reencode()
            else:
                self.view.log_message(_tr_temporal(
                    "temporal_full_reencode_cancelled",
                    "Correção temporal cancelada: recodificação integral não autorizada.",
                ))
                if self.temporal_dialog:
                    self.temporal_dialog.set_finished(self._temporal_can_apply(self._temporal_result))
                    self.temporal_dialog.set_status(tr("temporal_cancelled_original_kept"))

    def _temporal_ff_progress(self, text: str, percent: float):
        if self.temporal_dialog:
            self.temporal_dialog.set_status(text)
        self.view.progress_lbl.setText(text)
        self.view.progress_bar.show()
        self.view.progress_bar.setValue(int(percent))

    def _temporal_ff_finished(self, output_path: str):
        self._retire_worker("temporal_ff_worker")
        self._temporal_hybrid_active = False
        self._temporal_audio = output_path
        self._temporal_global_offset = (
            0.0
            if getattr(self, '_temporal_baked', True)
            else float(getattr(self, '_temporal_initial_offset', 0.0))
        )
        self.view.log_message(tr("log_sucesso").format(arquivo=os.path.basename(output_path)))
        self.view.log_message(
            _tr_temporal(
                "temporal_aplicado_modo",
                "Correção temporal aplicada. O Sincronizar Vídeo usará este áudio com delay {delay}."
            ).format(delay=f"{self._temporal_global_offset:+.3f} s")
        )
        video_output = getattr(self, "_temporal_video_output", None)
        if video_output:
            # Usa o áudio e o delay já calculados, no muxador existente.
            self._mkv_out_name = video_output
            self.view.set_active_log_output(video_output)
            self._temporal_video_mux_active = True
            self._process_start_time = time.time()
            if self.temporal_dialog:
                self.temporal_dialog.set_status(tr("mkv_muxando"))
            self._start_mux_with_audio(output_path, self._temporal_global_offset)
            return
        if self.temporal_dialog:
            self.temporal_dialog.set_finished(False)
            self.temporal_dialog.set_status(
                _tr_temporal(
                    "temporal_sucesso",
                    "Áudio corrigido salvo em:\n{caminho}"
                ).format(caminho=output_path).split("\n")[0]
            )
        self._set_main_output_folder_path(output_path)
        self._mostrar_sucesso_com_pasta(
            tr("popup_sucesso"),
            _tr_temporal(
                "temporal_sucesso",
                "Áudio corrigido salvo em:\n{caminho}"
            ).format(caminho=output_path),
            output_path,
            analysis_window=self.temporal_dialog,
        )

    def _temporal_ff_error(self, err: str):
        self._retire_worker("temporal_ff_worker")
        cancelled = self._eh_cancelamento(err)
        disk_full = is_export_disk_full_notice(err)
        if not cancelled and not disk_full:
            failure = export_disk_full(err)
            if failure is not None:
                self.view.log_technical_message(f"[TEMPORAL] Falha de armazenamento - {failure}")
                err = failure.notice(audio_only=not bool(getattr(self, "_temporal_video_output", None)))
                disk_full = True
        if disk_full:
            self._temporal_hybrid_active = False
            self._temporal_full_reencode = None
            self._temporal_video_output = None
        if (
            getattr(self, '_temporal_hybrid_active', False)
            and not cancelled
            and getattr(self, '_temporal_full_reencode', None)
        ):
            self._temporal_hybrid_active = False
            if self._confirm_temporal_full_reencode(str(err)):
                self.view.log_message(_tr_temporal(
                    "temporal_full_reencode_confirmed_after_failure",
                    "Recodificação integral confirmada após a falha da correção local.",
                ))
                self._start_temporal_full_reencode()
            else:
                self.view.log_message(_tr_temporal(
                    "temporal_full_reencode_cancelled",
                    "Correção temporal cancelada: recodificação integral não autorizada.",
                ))
                if self.temporal_dialog:
                    self.temporal_dialog.set_finished(self._temporal_can_apply(self._temporal_result))
                    self.temporal_dialog.set_status(tr("temporal_cancelled_original_kept"))
            return
        if self.temporal_dialog:
            self.temporal_dialog.set_finished(self._temporal_can_apply(self._temporal_result))
            self.temporal_dialog.set_status(str(err))
        self.view.log_message(tr("log_erro").format(erro=err))
        if not cancelled:
            self._mostrar_mensagem("erro", tr("export_disk_full_title" if disk_full else "popup_erro"), err)

    def _cancel_temporal_jobs(self):
        self._temporal_video_output = None
        if getattr(self, "_temporal_video_mux_active", False):
            self._temporal_video_mux_active = False
            self._resetar_estado_processo()
            self._cancel_all_workers()
            self._cleanup_generated_mux_subtitles()
            self._console_end()
            self.reset_ui(status_text=tr("cancelado"))
            if self.temporal_dialog:
                self.temporal_dialog.set_finished(self._temporal_can_apply(self._temporal_result))
                self.temporal_dialog.set_status(tr("cancelado"))
            return
        for attr in ('temporal_worker', 'temporal_ff_worker'):
            w = getattr(self, attr, None)
            if w and w.isRunning():
                w.cancel()
