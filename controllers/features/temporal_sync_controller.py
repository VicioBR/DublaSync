"""Mixins que concentram fluxos de recursos do DublaSync."""

from __future__ import annotations

import os
import time
from statistics import median

from PySide6.QtCore import QSettings, Qt
from PySide6.QtWidgets import QCheckBox, QMessageBox

from ui.dialogs.temporal_analysis_dialogs import TemporalPointSelectionDialog
from ui.widgets.window_layout import place_analysis_side_by_side
from utils.core_logic import (
    format_elapsed_time, format_time,
    get_ffmpeg_audio_encoders,
)
from utils.translations import get_idioma, tr
from utils.number_format import format_milliseconds
from utils.audio_encoding import encoder_options, output_params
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
        self.temporal_worker = TemporalSyncWorker(
            self.guide_path,
            self.dubbed_path,
            self.guide_dur,
            self.dubbed_dur,
            self.guide_audio_idx,
            self.audio_info.get('index', 0),
            min_variation=self._limite_variacao_temporal_em_uso(),
            min_negative_variation=self._limite_variacao_negativa_temporal_em_uso(),
        )
        self.temporal_worker.progress.connect(self._callback_da_operacao_atual(self._temporal_progress))
        self.temporal_worker.finished.connect(self._callback_da_operacao_atual(self._temporal_finished))
        self.temporal_worker.error.connect(self._callback_da_operacao_atual(self._temporal_error))
        self.temporal_worker.start()

    def _temporal_progress(self, text: str, percent: float):
        if self.temporal_dialog:
            self.temporal_dialog.set_status(text)
        self.view.progress_lbl.setText(text)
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
        return "\n".join(linhas)

    def _temporal_finished(self, result: dict):
        self._retire_worker("temporal_worker")
        self._temporal_result = result
        elapsed = time.time() - getattr(self, '_process_start_time', time.time())
        self._last_completed_time = format_elapsed_time(elapsed)
        self._last_completed_type = "temporal"
        status_msg = tr("status_concluido_tempo").format(tempo=self._last_completed_time)
        self.view.btn_cancel.hide()
        self.reset_ui(status_text=status_msg)
        self.view.progress_bar.setValue(100)
        self.view.progress_bar.hide()
        self._console_line("ok", status_msg)
        self._console_end()
        temporal_log = self._montar_log_temporal(result)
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
        # O resultado abre a mesma janela mesmo sem checkpoints ou quando a
        # correção é bloqueada. A disponibilidade de edição é definida nela.
        self._open_temporal_point_selection()

    def _temporal_can_apply(self, result: dict) -> bool:
        if not result or not result.get('ok', False):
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
            place_analysis_side_by_side(existing)
            if hasattr(existing, "finish_opening_layout"):
                existing.finish_opening_layout()
            existing.raise_()
            existing.activateWindow()
            return
        r = self._temporal_result
        trans = r.get('transitions', []) if r else []
        cuts = r.get('cuts', []) if r else []
        allow_manual_jump = bool(
            r and r.get('ok', False) and trans and len(trans) == len(cuts)
        )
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
        can_review = self._temporal_can_apply(r) or (allow_manual_jump and len(trans) == 1)
        is_dark = getattr(self.view.result_label, 'is_dark', True)
        transitions = []
        for transition, cut in zip(trans, cuts):
            item = dict(transition)
            item['cut'] = float(cut)
            transitions.append(item)
        dialog_class = TemporalPointSelectionDialog
        preview_options = {
            "refine_callback": (self._refine_temporal_point
                                if getattr(self, "guide_has_video", False) else None),
        }
        if getattr(self, "guide_has_video", False) and self.guide_path and os.path.isfile(self.guide_path):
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
            dlg.preview.set_audio_preview_plan(lambda: self._temporal_audio_preview_plan(dlg), dlg,
                                               initial_offset=r.get("first_offset", 0.))
        dlg.attach_analysis(r)
        dlg.set_review_enabled(can_review)
        dlg.configure_sync_menu(getattr(self, "guide_has_video", False), self._cancel_temporal_jobs)
        if not can_review and (trans or not r.get('ok', False)):
            dlg.set_status(_tr_temporal(
                "temporal2_sem_correcao",
                "Nenhuma correção automática disponível (confiança/limites)."
            ))
        dlg.setWindowModality(Qt.WindowModality.NonModal)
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
            if not selected:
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
                output = self._check_and_get_output_path(desired) if desired else None
                if not output:
                    return
                self._temporal_video_output = output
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
        rebuilt, _ = self._manual_single_jump_initial_offset(result, selected)
        cumulative = rebuilt if rebuilt is not None else float(result.get("first_offset", 0.0))
        points = []
        for item in selected:
            transition = transitions[item["index"]]
            jump = item.get("jump")
            if jump is None:
                jump = float(transition.get("jump", 0.0))
            if abs(jump) < 0.01 and item.get("jump") is None:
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
        _, _, error = self._compute_selected_temporal_cuts(selected)
        if error:
            return error
        for item in selected:
            context = self._temporal_video_point_context(dialog, item["index"])
            if abs(context["jump"]) < 0.01:
                continue
            error = self._temporal_video_cut_error(context, context["cut"])
            if error:
                return error
        return None

    def _temporal_video_cut_error(self, context, cut):
        """Impede que uma escolha visual inválida seja substituída pelo fallback."""
        if cut <= 0.5 + max(0.0, -context["jump"]) or cut >= self.dubbed_dur - 0.5:
            return preview_text("outside_audio")
        previous = context["previous"]
        following = context["next"]
        displayed = round(cut, 3)
        if previous and (displayed <= previous["displayed"] + 1.0
                         or cut <= previous["cut"] + 0.5 + max(0.0, -context["jump"])):
            return preview_text("invalid_order")
        if following and (displayed >= following["displayed"] - 1.0
                          or cut >= following["cut"] - 0.5 - max(0.0, -following["jump"])):
            return preview_text("invalid_order")
        return None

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
    def _manual_single_jump_initial_offset(result: dict, selected_items: list):
        """Reconstrói a base de um ponto único cujo salto foi digitado."""
        transitions = result.get("transitions", []) if result else []
        if (
            len(transitions) != 1
            or len(selected_items or []) != 1
            or selected_items[0].get("index") != 0
            or selected_items[0].get("jump") is None
        ):
            return None, 0
        try:
            transition_time = float(transitions[0].get("time", 0.0))
            manual_jump = float(selected_items[0]["jump"])
        except (TypeError, ValueError):
            return None, 0

        offsets_after = []
        for anchor in result.get("anchors", []):
            try:
                confirmed = bool(anchor.get("good")) and bool(anchor.get("inlier", True))
                if confirmed and float(anchor.get("t", 0.0)) > transition_time:
                    offsets_after.append(float(anchor["offset"]))
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
        if len(offsets_after) < 2:
            # Nunca herda o primeiro desvio automático quando a pessoa
            # explicitamente substituiu o salto detectado.
            return 0.0, 0
        # A mediana posterior é o nível após o salto. A base inicial é esse
        # nível menos o salto manual; assim, o valor falso da primeira âncora
        # não é levado para o áudio de saída.
        return float(median(offsets_after) - manual_jump), len(offsets_after)


    def _compute_selected_temporal_cuts(self, selected_items: list):
        r = self._temporal_result
        if not r:
            return None, None, _tr_temporal("temporal_sel_erro", "Não foi possível aplicar os pontos selecionados.")
        transitions = r.get('transitions', [])
        selected_items = sorted(selected_items, key=lambda x: x.get("index", 0))
        selected_items = [x for x in selected_items if 0 <= x.get("index", -1) < len(transitions)]
        if not selected_items:
            return None, None, _tr_temporal("temporal_sel_nenhum", "Nenhum ponto selecionado.")
        manual_first_offset, _ = self._manual_single_jump_initial_offset(r, selected_items)
        first_offset = (
            manual_first_offset
            if manual_first_offset is not None
            else float(r.get('first_offset', 0.0))
        )
        adjusted_trans = []
        cuts = []
        cum = first_offset
        s_prev = 0.0
        for item in selected_items:
            trn = transitions[item["index"]]
            manual_jump = item.get("jump")
            jump = (
                float(manual_jump)
                if manual_jump is not None else float(trn.get('jump', 0.0))
            )
            if abs(jump) < 0.01:
                continue
            off_after = cum + jump
            base = cum if jump > 0 else off_after
            original_time = float(trn.get('time', 0.0))
            original_cut = original_time - base
            edited_audio_cut = item.get("audio_cut")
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
            min_cut = s_prev + 0.5 + max(0.0, -jump)
            if candidate_cut <= min_cut or candidate_cut >= self.dubbed_dur - 0.5:
                return None, None, _tr_temporal(
                    "temporal_sel_erro_cortes",
                    "Não foi possível gerar cortes válidos para os pontos selecionados."
                )
            adjusted_time = candidate_cut + base
            adjusted_trans.append({
                "row": item["index"],
                "time": float(adjusted_time),
                "jump": jump,
                "cut": float(candidate_cut),
                "fill_mode": "loop" if jump > 0 and item.get("loop") else "silence",
                "manual": (
                    edited_audio_cut is not None
                    or manual_jump is not None
                    or bool(trn.get("estimated"))
                ),
                "detected": original_time,
            })
            cuts.append(float(candidate_cut))
            cum = off_after
            s_prev = candidate_cut
        if not adjusted_trans:
            return None, None, _tr_temporal("temporal_sel_nenhum_valido", "Nenhum ponto válido foi selecionado.")
        return adjusted_trans, cuts, None

    # ====================== CORREÇÃO TEMPORAL ======================
    def _temporal_audio_preview_plan(self, dialog):
        selected = dialog.get_selected()
        transitions, _, error = self._compute_selected_temporal_cuts(selected)
        if error:
            raise ValueError(error)
        result = self._temporal_result
        initial, _ = self._manual_single_jump_initial_offset(result, selected)
        first_offset = initial if initial is not None else float(result.get("first_offset", 0.0))
        row = dialog._active_row
        center = dialog._video_refined_times.get(row, dialog._original_video_times[row])
        try:
            sample_rate = int(self.audio_info.get("sample_rate", 48000))
        except (TypeError, ValueError):
            sample_rate = 48000
        return {"path": self.dubbed_path, "audio_index": self.audio_info.get("index", 0),
                "sample_rate": sample_rate if sample_rate > 0 else 48000,
                "duration": self.dubbed_dur, "first_offset": first_offset,
                "transitions": transitions, "center": center}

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
        self.temporal_ff_worker.progress.connect(self._callback_da_operacao_atual(self._temporal_ff_progress))
        self.temporal_ff_worker.finished.connect(self._callback_da_operacao_atual(self._temporal_ff_finished))
        self.temporal_ff_worker.error.connect(self._callback_da_operacao_atual(self._temporal_ff_error))
        self.temporal_ff_worker.start()

    def _choose_temporal_output_mode(self):
        """Permite escolher precisão integral ou preservação dos frames."""
        settings = QSettings("Vicio", "DublaSync")
        hidden = str(
            settings.value(self._TEMPORAL_RECODE_PROMPT_HIDDEN_KEY, False)
        ).strip().lower() in {"true", "1", "yes"}
        saved = str(settings.value(self._TEMPORAL_RECODE_MODE_KEY, "copy") or "copy")
        if hidden:
            return saved if saved in {"copy", "reencode"} else "copy"

        message = QMessageBox(self.view)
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
        msg = QMessageBox(self.view)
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

    def _apply_temporal_correction(self, selected_items=None):
        r = self._temporal_result
        manual_single_jump = bool(
            r
            and len(r.get('transitions', [])) == 1
            and len(r.get('cuts', [])) == 1
            and selected_items
            and len(selected_items) == 1
            and selected_items[0].get('index') == 0
            and selected_items[0].get('jump') is not None
        )
        if not self._temporal_can_apply(r) and not manual_single_jump:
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
        adjusted_trans, cuts, erro = self._compute_selected_temporal_cuts(selected_items)
        if not adjusted_trans:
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
                            if 0 <= item.get("index", -1) < len(r["transitions"])
                            and abs(float(item["jump"] if item.get("jump") is not None
                                         else r["transitions"][item["index"]].get("jump", 0.0))) >= 0.01]
            for item, applied in zip(active_items, adjusted_trans):
                if item.get("_video_refined") and abs(float(item["audio_cut"]) - applied["cut"]) > 1e-7:
                    self._mostrar_mensagem("aviso", tr("popup_aviso"), preview_text("invalid_order"))
                    return
        manual_first_offset, manual_anchor_count = self._manual_single_jump_initial_offset(
            r, selected_items
        )
        first_offset = (
            manual_first_offset
            if manual_first_offset is not None
            else float(r.get('first_offset', 0.0))
        )
        output_mode = self._choose_temporal_output_mode()
        if output_mode is None:
            return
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
        out_path = self._check_and_get_output_path(desired) if desired else None
        if not out_path:
            return
        baked = True
        if first_offset < 0:
            first_transition_start = (
                adjusted_trans[0]['cut'] + min(0.0, adjusted_trans[0]['jump'])
            )
            if abs(first_offset) >= first_transition_start - 1.0:
                baked = False
        effective_first_offset = first_offset if baked else 0.0
        try:
            fallback_cmd, fallback_dur = self._build_temporal_full_reencode(
                audio_idx,
                effective_first_offset,
                adjusted_trans,
                enc,
                sup_bit,
                out_path,
                props,
            )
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
        self._temporal_full_reencode = (fallback_cmd, fallback_dur, out_path)
        self._temporal_hybrid_active = False
        self._temporal_baked = baked
        self._temporal_applied_transitions = [dict(item) for item in adjusted_trans]
        self._temporal_initial_offset = first_offset
        if self.temporal_dialog:
            self.temporal_dialog.set_running(True)
        self.view.log_message(
            _tr_temporal(
                "temporal2_correcao_multi",
                "Correção temporal: {n} transição(ões) aplicada(s)."
            ).format(n=len(adjusted_trans))
        )
        if manual_first_offset is not None:
            if manual_anchor_count:
                self.view.log_message(_tr_temporal(
                    "temporal_manual_base_rebuilt",
                    "Salto manual: desvio inicial reconstruído com {count} âncora(s) "
                    "confirmada(s) após o ponto ({offset} ms).",
                ).format(
                    count=manual_anchor_count,
                    offset=format_milliseconds(first_offset * 1000, always_sign=True),
                ))
            else:
                self.view.log_message(_tr_temporal(
                    "temporal_manual_base_ignored",
                    "Salto manual: desvio inicial automático ignorado; nenhuma "
                    "âncora posterior suficiente foi encontrada.",
                ))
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
        elif strategy:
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
                adjusted_trans,
                out_path,
                props,
                strategy
            )
            self.temporal_ff_worker.progress.connect(self._callback_da_operacao_atual(self._temporal_ff_progress))
            self.temporal_ff_worker.finished.connect(self._callback_da_operacao_atual(self._temporal_ff_finished))
            self.temporal_ff_worker.error.connect(self._callback_da_operacao_atual(self._temporal_ff_error))
            self.temporal_ff_worker.start()
        else:
            reason = _tr_temporal(
                "temporal_recode_motivo_codec",
                "O formato deste áudio não permite copiar e unir os trechos locais com segurança."
            )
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
            output_path
        )

    def _temporal_ff_error(self, err: str):
        self._retire_worker("temporal_ff_worker")
        if (
            getattr(self, '_temporal_hybrid_active', False)
            and not self._eh_cancelamento(err)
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
        if not self._eh_cancelamento(err):
            self._mostrar_mensagem("erro", tr("popup_erro"), err)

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
