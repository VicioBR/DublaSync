"""Revisão local da análise segmentada na janela de checkpoints e no player existentes."""

import html
import math

from PySide6.QtCore import QPoint, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QApplication, QDialog, QHBoxLayout, QLabel, QMenu, QPushButton, QSizePolicy,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ui.dialogs.temporal_analysis_dialogs import _parse_jump_text, _parse_time_text
from ui.dialogs.temporal_analysis_window import (FILL_BUTTON_LEFT_PADDING, FILL_BUTTON_RIGHT_PADDING,
                                                 UnifiedTemporalPointDialog)
from ui.dialogs.segmented_audio_preview import SegmentedVideoRefinementDialog
from ui.styles import tema_cobalto_ativo
from ui.widgets.segmented_chart import SegmentedChartWidget
from ui.widgets.compact_preview import CollapsibleSection
from ui.widgets.preview_controls import PREVIEW_BUTTON_HEIGHT
from ui.widgets.theme_chevron_button import ThemeChevronMenuButton
from utils.core_logic import format_time
from utils.media_preview_texts import preview_text
from utils.number_format import format_milliseconds
from utils import sincronia_trechos as st
from utils.segmented_texts import tr
from utils.segmented_verification import describe_localization

_FILL_OPTIONS = {
    "auto": "segmentada_checkpoints_preencher_auto",
    "silencio": "trechos_preenchimento_silencio",
    "loop": "trechos_preenchimento_loop",
}


_FILL_HEADER_INSET = 4


class _FillMenuButton(ThemeChevronMenuButton):
    mode_selected = Signal(str)
    fit_requested = Signal()

    def __init__(self, parent, *, single_click=False):
        super().__init__(parent)
        self._single_click = single_click
        self._fill_menu = QMenu(self)
        self._fill_menu.setToolTipsVisible(True)
        for mode, key in _FILL_OPTIONS.items():
            action = self._fill_menu.addAction(tr(key))
            action.setData(mode)
            action.setToolTip(tr(f"segmentada_dica_{mode}"))
        self._fill_menu.triggered.connect(lambda action: self.mode_selected.emit(action.data()))
        self._header_click_timer = None
        if single_click:
            self.clicked.connect(self._open_fill_menu)
        else:
            # O cabeçalho espera o intervalo do sistema para distinguir os gestos.
            self._header_click_timer = QTimer(self)
            self._header_click_timer.setSingleShot(True)
            self._header_click_timer.setTimerType(Qt.TimerType.PreciseTimer)
            self._header_click_timer.timeout.connect(self._open_pending_header_menu)
            self.clicked.connect(self._queue_header_menu)

    def full_text_width(self):
        """Largura natural do botão, inclusive margens e espaço da seta desenhada."""
        self.ensurePolished()
        metrics = self.fontMetrics()
        advance = metrics.horizontalAdvance(self.text())
        # boundingRect pode devolver uma origem fora do texto ao usar glifos substitutos.
        bounds = metrics.tightBoundingRect(self.text())
        text_width = max(advance, bounds.right() + 1) - min(0, bounds.left())
        return max(self.sizeHint().width(),
                   text_width + FILL_BUTTON_LEFT_PADDING + FILL_BUTTON_RIGHT_PADDING + 1)

    def _queue_header_menu(self):
        self._header_click_timer.start(QApplication.doubleClickInterval())

    def _open_pending_header_menu(self):
        if self.isEnabled() and self.isVisible():
            self._open_fill_menu()

    def _open_fill_menu(self):
        if self._header_click_timer is not None:
            self._header_click_timer.stop()
        self._fill_menu.popup(self.mapToGlobal(QPoint(0, self.height())))

    def mouseDoubleClickEvent(self, event):
        if not self._single_click and event.button() == Qt.MouseButton.LeftButton:
            self._header_click_timer.stop()
            # Não deixe a soltura do segundo clique emitir clicked novamente.
            self.setDown(False)
            event.accept()
            self.fit_requested.emit()
        else:
            super().mouseDoubleClickEvent(event)

    def keyPressEvent(self, event):
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            event.accept()
            self._open_fill_menu()
        elif event.key() == Qt.Key.Key_Space:
            # O gerenciador contextual trata o atalho antes deste botão.
            event.accept()
        else:
            super().keyPressEvent(event)


class SegmentedCheckpointDialog(UnifiedTemporalPointDialog):
    COLUMN_SETTINGS_KEY = "segmented_preview/table_columns/breaks"
    HELP_ENGINE = "segmented"

    def _analysis_title_label(self):
        return tr("segmentada_checkpoints_titulo")

    def __init__(self, plan, parent=None, is_dark=True, *, video_path, video_idx,
                 video_dur, dub_path, dub_idx, dubbed_start=0.0, fill_modes=None,
                 technical_log_cb=None, confirm_callback=None, embedded=False, reference_fps=0.0,
                 dubbed_stream=None, reference_has_video=True):
        self._confirm_callback = confirm_callback
        self._plan = plan
        self._base_break_plan = plan
        self._base_fill_modes = dict.fromkeys(range(len(plan.delays)), "silencio")
        self._base_fill_modes.update(fill_modes or {})
        self._checkpoint_ready = False
        self._delay_values = dict(enumerate(plan.delays))
        self._fill_modes = self._base_fill_modes.copy()
        self._dubbed_start = float(dubbed_start)
        stream = dubbed_stream or {}
        self._dubbed_rate = int(stream.get("sample_rate") or 48000)
        self._dubbed_channels = int(stream.get("channels") or 2)
        # Os ajustes guardam o atraso final, independente das emendas anteriores.
        self._correction_drafts = {}
        self._opening_corrections = {
            row: plan.context(row, plan.delays, plan.times, plan.selected)["jump"]
            for row in range(len(plan.delays))}
        self._reviewed_rows = set()
        self._comparison_points = {}
        self._comparison_index = 0
        self.revised_plan = None
        super().__init__(
            plan.transitions(), plan.current["dur_dub"], parent, is_dark,
            file_path=video_path, audio_index=video_idx, guide_dur=video_dur,
            dubbed_path=dub_path, dubbed_audio_index=dub_idx,
            fixed_compact_mode=True,
            preview_class=SegmentedVideoRefinementDialog,
            reference_has_video=reference_has_video,
            embedded=embedded,
            point_context=lambda dialog, row: self._context(row),
            to_audio_cut=lambda dialog, row, time: time - self._context(row)["base"],
            validate_cut=lambda dialog, row, cut: self._cut_error(row, cut),
        )
        self.no_breaks_banner.setVisible(
            not plan.detected["ops"] and not plan.detected.get("manual_review")
            and not plan.detected.get("diagnostico", {}).get("requires_speed_correction")
        )
        if plan.detected.get("manual_review"):
            self.set_manual_inconclusive_banner()
        self.preview._cut_error_handler = self._handle_preview_cut_error
        if self.preview.status.text() == tr("trechos_plano_invalido"):
            self.preview.status.clear()
        # A seleção continua funcional, sem encobrir as cores dos valores.
        self._table_highlight_delegate.suppress_selection_highlight = True
        self._table_highlight_delegate.validate_reference_time = self._validate_reference_time
        self._original_video_times = list(plan.detected_times)
        self._video_refined_times = dict(enumerate(plan.times))
        self.explanation_label.setText(tr("segmentada_checkpoints_explicacao"))
        self.hint_label.setText(tr("segmentada_checkpoints_dica"))
        self.btn_ok.setText(tr("segmentada_checkpoints_devolver"))
        self.btn_restore.setText(tr("segmentada_checkpoints_restaurar_todos"))
        self.btn_restore_point.setText(tr("segmentada_checkpoints_restaurar"))
        self._restore_current_action.setText(tr("segmentada_checkpoints_restaurar"))
        self._restore_all_action.setText(tr("segmentada_checkpoints_restaurar_todos"))
        self.lbl_operation_status = QLabel(self)
        self.lbl_operation_status.setWordWrap(True)
        self.lbl_operation_status.hide()
        self.layout().insertWidget(self.layout().count() - 1, self.lbl_operation_status)
        with QSignalBlocker(self.table):
            self.table.setProperty("audioMoveColumn", None)
            self.table.setColumnCount(10)
            # Os índices 6 e 7 eram Mover áudio e Excluir na tabela
            # intermediária temporal. Ambos podem ter sido ocultados.
            # Na tabela segmentada são Correção e Quebra detectada.
            self._fitting_columns.set_column_visible(6, True)
            self._fitting_columns.set_column_visible(7, True)
            self.table.setProperty("correctionColumn", 6)
            self.table.horizontalHeaderItem(3).setText(tr("segmentada_checkpoints_detectado"))
            self.table.horizontalHeaderItem(3).setToolTip(tr("segmentada_dica_defasagem"))
            self.table.horizontalHeaderItem(5).setText(tr("segmentada_checkpoints_numero"))
            self.table.horizontalHeaderItem(4).setText(tr("segmentada_checkpoints_preencher"))
            self.table.horizontalHeaderItem(4).setToolTip(tr("segmentada_dica_preenchimento"))
            self.table.setItemDelegateForColumn(4, self._table_highlight_delegate)
            self.table.setHorizontalHeaderItem(6, QTableWidgetItem(tr("segmentada_checkpoints_correcao")))
            self.table.horizontalHeaderItem(6).setToolTip(tr("segmentada_sync_scope"))
            detected_header = QTableWidgetItem(tr("trechos_col_quebra_detectada"))
            detected_header.setToolTip(tr("segmentada_dica_quebra_detectada"))
            self.table.setHorizontalHeaderItem(7, detected_header)
            sync_header = QTableWidgetItem(tr("segmentada_checkpoints_sincronia"))
            sync_header.setToolTip(tr("segmentada_checkpoints_sincronia_dica"))
            self.table.setHorizontalHeaderItem(8, sync_header)
            section_header = QTableWidgetItem(tr("trechos_col_trecho"))
            section_header.setToolTip(tr("segmentada_dica_trecho"))
            self.table.setHorizontalHeaderItem(9, section_header)
            for row, delay in enumerate(plan.delays):
                section_item = QTableWidgetItem()
                section_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                section_item.setToolTip(tr("segmentada_dica_trecho"))
                self.table.setItem(row, 9, section_item)
                detected_time = plan.break_times[row]
                detected_item = QTableWidgetItem(
                    preview_text("insert_break_manual") if plan.current["trechos"][row + 1].get("manual_break")
                    else f"~{format_time(detected_time)[:12]}" if detected_time is not None else "-")
                detected_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                detected_item.setToolTip(describe_localization(plan.detected["trechos"][row + 1]))
                self.table.setItem(row, 7, detected_item)
                item = self.table.item(row, 3)
                item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                item.setToolTip(tr("segmentada_dica_defasagem"))
                item.setText(self._delay_text(delay))
                correction = QTableWidgetItem()
                correction.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable | Qt.ItemFlag.ItemIsEditable)
                self.table.setItem(row, 6, correction)
                self.table.item(row, 0).setCheckState(
                    Qt.CheckState.Checked if row in plan.selected else Qt.CheckState.Unchecked)
            header = self.table.horizontalHeader()
            header.moveSection(header.visualIndex(7), header.visualIndex(5) + 1)
            header.moveSection(header.visualIndex(8), header.visualIndex(4))
            header.moveSection(header.visualIndex(9), header.visualIndex(5) + 1)
            correction = header.visualIndex(6)
            delay = header.visualIndex(3)
            header.moveSection(correction, delay + int(correction > delay))
        self._create_sync_controls()
        self._create_segmented_chart(reference_fps)
        self._checkpoint_ready = True
        self._initial_move_ms = plan.current.get("initial_move_ms", 0)
        self._audio_moves = tuple(plan.current.get("audio_moves", ()))
        self.set_review_enabled(True)
        initial = plan.detected["trechos"][0]
        self.preview.set_audio_preview_plan(
            self._audio_preview_plan, self, initial_offset=plan.initial_delay,
            initial_offset_uncertain=initial.get("erro_ms") is None and "olho" not in initial)
        self._refresh_video_cuts()
        self._configure_break_table_columns()
        self._create_fill_header()
        from ui.dialogs.analysis_shortcuts import install_segmented_shortcuts
        install_segmented_shortcuts(self)
        for row in range(self.table.rowCount()):
            self._check_item_color(self.table.item(row, 2))
            self._check_item_color(self.table.item(row, 3))
        self._atualizar_botao_marcacao()
        self._update_points_count()
        self._activate_row(0)
        self._update_workspace_height()
        # Aplica a mesma regra da análise temporal após incluir os controles extras.
        self._apply_initial_window_size()
        self._capture_break_rows()
        self._reset_review_history()
        if (not plan.detected["ops"] and not plan.detected.get("manual_review")
                and not plan.detected.get("diagnostico", {}).get("requires_speed_correction")):
            self._register_automatic_initial_offset(plan.initial_delay)

    def _restore_break_structure(self, entries, removed):
        super()._restore_break_structure(entries, removed)
        plan = self._base_break_plan
        if removed:
            plan = plan.without_breaks(removed)
        self._plan = plan.with_manual_breaks(entries) if entries else plan
        self._opening_corrections = {
            row: self._plan.context(row, self._plan.delays, self._plan.times, self._plan.selected)["jump"]
            for row in range(len(self._plan.delays))}
        for row in self._manual_break_rows:
            self._opening_corrections[row] = self._opening_jump(row)
            self.table.item(row, 7).setText(preview_text("insert_break_manual"))

    def _create_fill_header(self):
        header = self.table.horizontalHeader()
        button = _FillMenuButton(header.viewport())
        self.fill_header_button = button
        button.setObjectName("checkpointFillHeader")
        button.setText(tr("segmentada_checkpoints_preencher"))
        button.setToolTip(tr("segmentada_checkpoints_preencher_todos"))
        button.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        button.mode_selected.connect(self._apply_fill_mode)
        button.fit_requested.connect(lambda: header.sectionDoubleClicked.emit(4))
        self._fitting_columns.columnsFitted.connect(self._position_fill_header)
        header.sectionMoved.connect(self._position_fill_header)
        header.geometriesChanged.connect(self._position_fill_header)
        self.table.horizontalScrollBar().valueChanged.connect(self._position_fill_header)
        self._position_fill_header()
        button.show()
        self._fitting_columns.set_extra_width_hint(4, self._fill_column_width)

    def _fill_column_width(self):
        """Mede o cabeçalho sobreposto e todos os botões de preenchimento atuais."""
        width = self.fill_header_button.full_text_width() + 2 * _FILL_HEADER_INSET
        for row in range(self.table.rowCount()):
            container = self.table.cellWidget(row, 4)
            if container is None:
                continue
            button = container.findChild(_FillMenuButton)
            if button is not None:
                margins = container.layout().contentsMargins()
                width = max(width, button.full_text_width() + margins.left() + margins.right()
                            + int(self.table.showGrid()))
        return width

    def _position_fill_header(self, *_):
        header = self.table.horizontalHeader()
        # Mantém livres as bordas usadas para redimensionar as seções.
        self.fill_header_button.setGeometry(header.sectionViewportPosition(4) + _FILL_HEADER_INSET, 1,
                                            max(0, header.sectionSize(4) - 2 * _FILL_HEADER_INSET),
                                            max(0, header.viewport().height() - 2))

    def _apply_fill_mode(self, mode, row=None):
        if not self._checkpoint_ready or not self._review_enabled or self._review_running:
            return
        modes = (dict.fromkeys(range(self.table.rowCount()), mode) if row is None
                 else {**self._fill_modes, row: mode})
        if modes == self._fill_modes:
            return
        with self._review_edit():
            self._fill_modes = modes
            self._refresh_video_cuts()
            self.preview.plan_changed()

    def _break_levels(self, time, jump, previous, selected):
        delays, _, _ = self._values()
        levels = {row: delays[row] for row in selected}
        levels[-1] = self._plan.moved_initial_delay(self._initial_move_ms, self._initial_sync_delta())
        return time - levels.get(previous, levels[-1]), levels, "correction_drafts"

    def _handle_preview_cut_error(self, error, confirmed):
        if error != tr("trechos_plano_invalido"):
            return False
        if confirmed:
            self._avisar(error)
        return True

    def _avisar(self, texto):
        if texto == tr("trechos_plano_invalido"):
            texto = tr("segmentada_checkpoints_corte_invalido_explicacao")
        super()._avisar(texto)

    def _review_extra_state(self):
        if not self._checkpoint_ready:
            return {}
        return {
            "delay_values": dict(self._delay_values),
            "correction_drafts": dict(self._correction_drafts),
            "reviewed_rows": sorted(self._reviewed_rows),
            "fill_modes": dict(self._fill_modes),
            "loops": [row for row in sorted(self._selected_jump_rows())
                      if self._fill_modes.get(row) == "loop" and self._context(row)["jump"] >= 0.0005],
        }

    def _restore_review_extra_state(self, state):
        super()._restore_review_extra_state(state)
        self._delay_values = dict(state["delay_values"])
        self._correction_drafts = dict(state["correction_drafts"])
        self._reviewed_rows = set(state["reviewed_rows"])
        self._fill_modes = dict(state["fill_modes"])

    def _review_state_error(self):
        error = super()._review_state_error()
        if error or not self._checkpoint_ready:
            return error
        try:
            self._build_checkpoint_plan(*self._values())
        except (ValueError, TypeError, IndexError) as failure:
            return str(failure)
        return None

    @staticmethod
    def _delay_text(value):
        return f"{format_milliseconds(value * 1000, always_sign=True)} ms"

    @staticmethod
    def _correction_text(value):
        return f"{format_milliseconds(value * 1000, always_sign=True)} ms"

    def _create_sync_controls(self):
        self.btn_restore_correction = QPushButton(tr("segmentada_sync_restore"))
        self.btn_restore_correction.setToolTip(tr("segmentada_sync_restore_tip"))
        self.btn_restore_correction.setAutoDefault(False)
        self.btn_restore_correction.clicked.connect(self._restore_correction)
        self.selection_buttons.insertWidget(
            self.selection_buttons.indexOf(self.compact_restore) + 1, self.btn_restore_correction)
        self.btn_restore_correction.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
        self.set_theme(self._is_dark)

    def set_theme(self, is_dark):
        super().set_theme(is_dark)
        if hasattr(self, "segmented_chart"):
            self.segmented_chart.set_theme(is_dark)
        self._correction_pending_background = (
            "#122d2c" if is_dark and tema_cobalto_ativo()
            else "#3b3427" if is_dark else "#e7f2fa")
        if self._checkpoint_ready:
            self._refresh_video_cuts()
            for row in range(self.table.rowCount()):
                self._check_item_color(self.table.item(row, 3))
            self._smart_refresh_display()

    def _create_segmented_chart(self, reference_fps):
        self.segmented_analysis = CollapsibleSection(
            preview_text("analysis_title"), self.points_panel)
        self.segmented_analysis.setObjectName("previewCompactAnalysis")
        self.segmented_analysis.button.setToolTip(tr("segmentada_grafico_dica"))
        self._place_chart_button(self.segmented_analysis.button)
        margin = self.preview.CONTENT_MARGIN
        self.segmented_analysis.layout().setContentsMargins(margin, 0, margin, 0)
        layout = QVBoxLayout(self.segmented_analysis.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.segmented_chart = SegmentedChartWidget(self.segmented_analysis.body, self._is_dark)
        self.segmented_chart.set_data(self._plan.detected, reference_fps=reference_fps)
        layout.addWidget(self.segmented_chart)
        points_layout = self.points_panel.layout()
        points_layout.insertWidget(points_layout.count() - 1, self.segmented_analysis)
        self.segmented_analysis.layoutChanged.connect(self._update_workspace_height)

    def _sync_interval_values(self):
        _, times, selected = self._values()
        row = self._active_row
        end = next((times[i] for i in range(row + 1, len(times)) if i in selected), self._guide_dur)
        return times[row], end

    def _update_sync_controls(self):
        if not hasattr(self, "btn_restore_correction") or not self._checkpoint_ready:
            return
        if self._next_removed_automatic_checkpoint() is not None:
            self.btn_restore_correction.setEnabled(self._review_enabled and not self._review_running)
            return
        row = self._active_row
        if not 0 <= row < self.table.rowCount():
            self.btn_restore_correction.setEnabled(False)
            return
        try:
            enabled = self._review_enabled and row in self._values()[2]
        except (ValueError, TypeError, IndexError):
            enabled = False
        changed = enabled and abs(self._context(row)["after"] - self._opening_delay(row)) > 1e-9
        self.btn_restore_correction.setEnabled(changed)

    def _edit_correction(self, item):
        row, text = item.row(), item.text().strip()
        try:
            if row not in self._values()[2]:
                raise ValueError(tr("segmentada_sync_unselected"))
            current = self._context(row)["jump"]
            value = current if text == self._correction_text(current) else _parse_jump_text(text)
            if value is None or not math.isfinite(value):
                raise ValueError(tr("segmentada_sync_invalid"))
        except (ValueError, TypeError, IndexError) as error:
            self._refresh_video_cuts()
            self._avisar(str(error))
            return
        if row != self._active_row:
            self._activate_row(row, seek=False)
        if abs(value - current) < 1e-9:
            self._refresh_video_cuts()
            return
        self._prepare_correction(row, value)

    def _candidate_corrections(self, row, value):
        _, _, selected = self._values()
        if row not in selected:
            raise ValueError(tr("segmentada_sync_unselected"))
        if not math.isfinite(value):
            raise ValueError(tr("segmentada_sync_invalid"))
        candidate = dict(self._correction_drafts)
        candidate.pop(row, None)
        context = self._checkpoint_context(row, *self._values(corrections=candidate))
        if abs(value - context["jump"]) > 1e-9:
            candidate[row] = context["base"] + float(value)
        return candidate

    def _correction_waveform_plan(self, row, value):
        return self._audio_preview_plan(corrections=self._candidate_corrections(row, value))

    def _prepare_correction(self, row, value, *, seek=False):
        """Valida a prévia com o mesmo plano usado na confirmação final."""
        try:
            candidate = self._candidate_corrections(row, value)
            self._build_checkpoint_plan(*self._values(corrections=candidate))
        except (ValueError, TypeError, IndexError) as error:
            self._avisar(str(error))
            self._refresh_video_cuts()
            return False
        self.preview._pause_player()
        self._invalidate_comparison_moments()
        self._correction_drafts = candidate
        self._reviewed_rows.add(row)
        self._refresh_video_cuts()
        self._refresh_mapping()
        if seek:
            start, end = self._sync_interval_values()
            position = (self.preview._pending_seek_time if self.preview._pending_seek_time is not None
                        else self.preview._selected_time)
            if not start <= position < end:
                position = (start + end) / 2
            self.preview.seek_to(position, mark_edited=False)
        self.preview.plan_changed(defer_listening=True)
        self._record_review_state()
        return True

    def _restore_correction(self, *args):
        if not self._review_enabled or self._review_running or self.preview._closed:
            return
        source = self._next_removed_automatic_checkpoint()
        if source is not None:
            self._restore_removed_automatic_checkpoint(source)
            return
        row = self._active_row
        if row not in self._opening_corrections:
            return
        with self._review_edit():
            if self._prepare_correction(row, self._opening_delay(row) - self._context(row)["base"], seek=True):
                self._reviewed_rows.discard(row)
                self._update_sync_controls()

    def _next_removed_automatic_checkpoint(self):
        sections = self._base_break_plan.current["trechos"]
        return next((source for source in self._removed_detected_rows
                     if not sections[source + 1].get("manual_break")), None)

    def _restore_removed_automatic_checkpoint(self, source):
        state = self.review_state()
        removed = state["removed_detected_rows"]
        plan = self._base_break_plan
        time = plan.times[source]
        row = sum(point is not None and point < source for point in self._break_source_rows)
        # As posições das quebras manuais são gravadas na ordem de inserção.
        # Recoloca a linha nativa na sequência e desloca as entradas seguintes.
        for entry in state.get("manual_breaks", []):
            if entry[0] < row or (entry[0] == row and entry[1] < time):
                row += 1
            else:
                entry[0] += 1
        removed.remove(source)
        state["video_times"].insert(row, format_time(time)[:12])
        for key in ("selected", "loops", "reviewed_rows"):
            state[key] = [point + (point >= row) for point in state[key]]
        for key in ("jump_drafts", "video_refined_times", "video_refined_cuts", "delay_values",
                    "correction_drafts", "fill_modes", "splice_move_origins", "preview_intervals"):
            if key in state:
                state[key] = {point + (point >= row): value for point, value in state[key].items()}
        state["video_refined_times"][row] = time
        state["delay_values"][row] = plan.delays[source]
        if source in plan.selected:
            state["selected"].append(row)
        if source in self._base_fill_modes:
            state["fill_modes"][row] = self._base_fill_modes[source]
        state.pop("audio_previews", None)
        with self._review_edit():
            try:
                self.restore_review_state(state, preserve_audio_preview=True)
            except (ValueError, TypeError, IndexError) as error:
                self._avisar(str(error))

    def _waveform_correction_values(self, row):
        return self._context(row)["jump"], self._opening_corrections[row]

    def _opening_delay(self, row):
        return self._manual_openings[row][1] if row in self._manual_openings else self._plan.delays[row]

    def _reset_manual_delay(self, row):
        context = self._context(row)
        if abs(context["after"] - self._opening_delay(row)) > 1e-9:
            self._set_waveform_correction(row, self._opening_delay(row) - context["base"])

    def _set_waveform_correction(self, row, value):
        self._prepare_correction(row, value)

    def start_comparison(self, row):
        self._activate_row(row)
        self._next_comparison_moment()
        self.preview.confirm_audio_preview()

    def _next_comparison_moment(self):
        row = self._active_row
        points = self._comparison_points.get(row)
        if points:
            self._comparison_index = (self._comparison_index + 1) % len(points)
            self._seek_comparison_moment()
            return
        start, end = self._sync_interval_values()
        points = self._plan.current["trechos"][row + 1].get("conferir") or [
            {"t": (start + end) / 2 - self._plan.reference_start}]
        self._comparison_points[row] = points
        self._comparison_index = 0
        self._seek_comparison_moment()

    def _seek_comparison_moment(self):
        points = self._comparison_points[self._active_row]
        point = points[self._comparison_index % len(points)]
        start, end = self._sync_interval_values()
        time = max(start, min(end, float(point["t"]) + self._plan.reference_start))
        self.preview.seek_to(time, mark_edited=False)
        self._update_sync_controls()

    def _validate_reference_time(self, text):
        # A célula aplica esta mesma formatação ao receber o texto do editor.
        time = _parse_time_text(self._auto_format_time(text))
        if _parse_time_text(text) is None or time is None:
            warning = preview_text("invalid_time")
        elif not 0.0 <= time <= self._guide_dur:
            warning = tr("segmentada_checkpoints_tempo_invalido")
        else:
            return True
        # O delegado precisa concluir o fechamento do editor antes do aviso modal.
        QTimer.singleShot(0, self, lambda: self._avisar(warning))
        return False

    def _values(self, *, corrections=None):
        if not self._checkpoint_ready:
            return self._plan.delays, self._plan.times, self._plan.selected
        delays, times, selected = [], [], set()
        for row in range(self.table.rowCount()):
            text = self.table.item(row, 3).text().strip()
            cached = self._delay_values.get(row)
            delay = cached if cached is not None else _parse_jump_text(text)
            time = self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))
            if delay is None or time is None or not math.isfinite(delay) or not math.isfinite(time):
                raise ValueError(tr("segmentada_checkpoints_linha_invalida").format(n=row + 1))
            if not 0.0 <= time <= self._guide_dur:
                raise ValueError(tr("segmentada_checkpoints_tempo_invalido"))
            delays.append(delay)
            times.append(time)
            if self.table.item(row, 0).checkState() == Qt.CheckState.Checked:
                selected.add(row)
        drafts = self._correction_drafts if corrections is None else corrections
        for row in sorted(selected):
            if row in drafts:
                # O salto é recalculado pelo contexto; o atraso manual fica fixo.
                delays[row] = drafts[row]
        return delays, times, selected

    def _context(self, row):
        return self._checkpoint_context(row, *self._values())

    def _checkpoint_context(self, row, delays, times, selected):
        return self._plan.context(row, delays, times, selected, initial_move_ms=self._initial_move_ms,
                                  initial_sync_delta=self._initial_sync_delta())

    def _build_checkpoint_plan(self, delays, times, selected):
        return self._plan.build(delays, times, selected, initial_move_ms=self._initial_move_ms,
                                initial_sync_delta=self._initial_sync_delta())

    def _initial_smart_base(self):
        return self._plan.initial_delay if self._automatic_initial_offset_applied else 0.

    def _initial_sync_delta(self):
        automatic_delta = self._initial_smart_base() - self._plan.initial_delay
        return automatic_delta + (self._initial_sync[1] if self._initial_sync is not None else 0.)

    def _cut_error(self, row, cut):
        try:
            delays, times, selected = self._values()
            selected = set(selected) | {row}
            times = list(times)
            times[row] = cut + self._checkpoint_context(row, delays, times, selected)["base"]
            self._build_checkpoint_plan(delays, times, selected)
        except (ValueError, TypeError, IndexError) as error:
            return str(error)
        return None

    def _refresh_video_cuts(self):
        if not self._checkpoint_ready:
            return super()._refresh_video_cuts()
        if self._formatting:
            return
        self._formatting = True
        try:
            with QSignalBlocker(self.table):
                try:
                    delays, times, selected = self._values()
                except ValueError:
                    self._video_refined_cuts.clear()
                    for row in range(self.table.rowCount()):
                        self.table.item(row, 1).setText("")
                        self.table.item(row, 9).setText("-")
                    return
                for row in range(self.table.rowCount()):
                    context = self._checkpoint_context(row, delays, times, selected)
                    correction = self.table.item(row, 6)
                    flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                    if row in selected:
                        flags |= Qt.ItemFlag.ItemIsEditable
                    else:
                        self._correction_drafts.pop(row, None)
                    correction.setFlags(flags)
                    correction.setText(self._correction_text(context["jump"])
                                       if row in selected else tr("trechos_acao_ignorada"))
                    self._style_break_correction(row, context["jump"], selected)
                    self.table.item(row, 3).setText(self._delay_text(delays[row]))
                    self._check_item_color(self.table.item(row, 3))
                    self._video_refined_cuts[row] = context["cut"]
                    self.table.item(row, 1).setText(format_time(context["cut"])[:12])
                    section = self._plan.current["trechos"][row + 1]
                    if row in selected and st.quebra_no_silencio_inicial(context["cut"], context["jump"], section):
                        self.table.removeCellWidget(row, 4)
                        self.table.item(row, 4).setText(tr("trechos_preenchimento_silencio") if context["jump"] > 0 else "-")
                    else:
                        self._update_fill_control(row, context["jump"], selected)
                self._refresh_sync_column(delays, times, selected)
        finally:
            self._formatting = False
        self._update_sync_controls()

    def _refresh_sync_column(self, delays, times, selected):
        try:
            revised, overrides = self._build_checkpoint_plan(delays, times, selected)
            for row in self._reviewed_rows & selected:
                revised["trechos"][row + 1].setdefault("olho", 0.0)
            _, _, data = st.resultado(
                revised["trechos"], revised["ops"], revised["dur"],
                selecionados=selected, incluir_dados=True,
                cortes_ajustados=overrides, modos=self._fill_modes)
        except (ValueError, TypeError, IndexError):
            for row in range(self.table.rowCount()):
                self.table.item(row, 9).setText("-")
                self._set_sync_cell(row, "-", tr("segmentada_checkpoints_corte_invalido_explicacao"))
            return
        for row, cells in enumerate(data["linhas"][1:]):
            self.table.item(row, 9).setText(cells[0])
            result = cells[4]
            text = result[0] if isinstance(result, tuple) else result
            if isinstance(result, tuple):
                tooltip = tr("segmentada_checkpoints_revisar_dica")
            elif text == tr("trechos_emenda_revisar"):
                tooltip = tr("trechos_emenda_dica")
            else:
                tooltip = tr("segmentada_checkpoints_sincronia_incerta_dica"
                             if text.startswith(tr("trechos_lip_incerta"))
                             else "segmentada_checkpoints_sincronia_dica")
            self._set_sync_cell(row, result, tooltip)

    def _set_sync_cell(self, row, result, tooltip):
        display_text = result[0] if isinstance(result, tuple) else result
        if display_text.startswith(tr("trechos_lip_incerta")):
            display_text = display_text.replace("⚠️", "🟡", 1)
        item = self.table.item(row, 8)
        if item is None:
            item = QTableWidgetItem()
            self.table.setItem(row, 8, item)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        item.setData(Qt.ItemDataRole.UserRole + 2, tooltip)
        item.setToolTip(tooltip)
        if isinstance(result, tuple):
            item.setText("")
            label = self.table.cellWidget(row, 8)
            if label is None:
                label = QLabel(self.table)
                label.setTextFormat(Qt.TextFormat.RichText)
                label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
                label.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
                label.linkActivated.connect(
                    lambda _href, point=row: self.start_comparison(point))
                self.table.setCellWidget(row, 8, label)
            if display_text == tr("trechos_emenda_delay_revisar"):
                label.setText("🟡 <a href='revisar'>"
                              + html.escape(display_text.removeprefix("🟡 ")) + "</a>")
            else:
                label.setText(html.escape(display_text) + " - <a href='revisar'>"
                              + html.escape(tr("segmentada_checkpoints_revisar")) + "</a>")
            label.setFont(self.table.font())
            label.setStyleSheet(f"color:{self._default_fg.color().name()}; background:transparent; padding:2px;")
            label.setToolTip(tooltip)
        else:
            self.table.removeCellWidget(row, 8)
            item.setText(display_text)

    def _update_fill_control(self, row, jump, selected):
        item = self.table.item(row, 4)
        item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
        item.setData(Qt.ItemDataRole.CheckStateRole, None)
        item.setToolTip(tr("segmentada_dica_preenchimento"))
        container = self.table.cellWidget(row, 4)
        if row not in selected or jump < 0.0005:
            if container is not None:
                self.table.removeCellWidget(row, 4)
            item.setText("-")
            item.setToolTip(tr("segmentada_sync_unselected") if row not in selected else
                            tr("segmentada_checkpoints_preencher_desnecessario"))
            return
        item.setText("")
        mode = self._fill_modes.get(row, "auto")
        if container is None:
            container = QWidget(self.table)
            button = _FillMenuButton(container, single_click=True)
            button.setObjectName("checkpointFillMode")
            button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
            button.setToolTip(item.toolTip())
            button.mode_selected.connect(lambda mode, point=row: self._apply_fill_mode(mode, point))
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.addWidget(button)
            self.table.setCellWidget(row, 4, container)
        else:
            button = container.findChild(_FillMenuButton)
        button.setText(tr(_FILL_OPTIONS.get(mode, _FILL_OPTIONS["auto"])))
        if hasattr(self, "_review_shortcuts"):
            self._review_shortcuts.tip(button, "fill")

    def _check_item_color(self, item):
        if not self._checkpoint_ready:
            return super()._check_item_color(item)
        if item is None:
            return
        if item.column() == 6:
            row = item.row()
            self._style_break_correction(row, self._context(row)["jump"], self._values()[2])
            return
        if item.column() not in (2, 3):
            return
        row = item.row()
        if item.column() == 3:
            opening = self._opening_delay(row) if row in self._manual_openings else self._plan.detected_delays[row]
            original = self._delay_text(opening)
            value = self._values()[0][row]
            changed = value is None or abs(value - opening) >= 0.0005
        else:
            original = format_time(self._plan.detected_times[row])[:12]
            value = self._video_refined_times.get(row, _parse_time_text(item.text()))
            changed = value is None or abs(value - self._plan.detected_times[row]) >= 0.0005
        with QSignalBlocker(self.table):
            item.setForeground(QColor("#f1c40f" if self._is_dark else "#005999")
                               if changed else self._default_fg)
            tooltip = tr("segmentada_checkpoints_original").format(v=original)
            if item.column() == 3:
                tooltip += "\n" + tr("segmentada_dica_defasagem")
            item.setToolTip(tooltip)

    def _style_break_correction(self, row, value, selected):
        previous_edits = sorted(point for point in self._correction_drafts if point < row and point in selected)
        self._style_correction(
            self.table.item(row, 6), value if row in selected else self._opening_corrections[row],
            self._opening_corrections[row], manual=row in self._correction_drafts,
            source=previous_edits[-1] + 1 if previous_edits else None,
            hint=tr("segmentada_sync_correction_tip") + " " + tr("segmentada_sync_scope"))
        if row not in selected:
            point_tip = tr("segmentada_sync_unselected")
        elif abs(value) < 0.0005:
            point_tip = tr("segmentada_sync_no_correction")
        else:
            context = self._context(row)
            point_tip = tr("segmentada_sync_correction_point").format(
                audio=format_time(context["cut"])[:12],
                video=format_time(context["cut"] + context["base"])[:12])
        item = self.table.item(row, 6)
        item.setToolTip(point_tip + "\n" + item.toolTip())

    def _restore_point_values(self, row):
        super()._restore_point_values(row)
        if self._checkpoint_ready:
            self._correction_drafts.pop(row, None)
            self._reviewed_rows.discard(row)
            opening = self._opening_delay(row) if row in self._manual_openings else self._plan.detected_delays[row]
            self._delay_values[row] = opening
            self.table.item(row, 3).setText(self._delay_text(opening))
            self._video_refined_times[row] = self._plan.detected_times[row]

    def _restore_selected_point(self):
        self._invalidate_comparison_moments()
        super()._restore_selected_point()
        self._refresh_video_cuts()
        self._refresh_mapping()
        self.preview.plan_changed()
        self._record_review_state()

    def _restore_times(self):
        with self._review_edit():
            self._invalidate_comparison_moments()
            self._correction_drafts.clear()
            super()._restore_times()
            self._refresh_video_cuts()
            self._refresh_mapping()
            self.preview.plan_changed()

    def _refresh_mapping(self):
        if not self._checkpoint_ready or not self.table.rowCount():
            return super()._refresh_mapping()
        try:
            context = self._context(self._active_row)
        except (ValueError, TypeError, IndexError) as error:
            message = str(error)
            self.preview._validate_cut = lambda cut: message
            self.preview._display_position()
            return
        self.preview.set_cut_mapping(
            lambda time: time - context["base"],
            lambda cut: self._cut_error(self._active_row, cut),
            preview_audio_offset=context["base"] - self._dubbed_start,
        )
        self._update_automatic_marker()

    def _automatic_marker_time(self, row):
        return self._plan.detected_times[row]

    def _update_automatic_marker(self):
        row = self._active_row
        if not 0 <= row < len(self._plan.detected_times):
            return
        if self._plan.current["trechos"][row + 1].get("manual_break"):
            self.preview.waveform.set_reference_marker(None)
            return
        automatic_time = self._plan.detected_times[row]
        detected_time = self._plan.break_times[row]
        displacement = "-"
        if detected_time is not None:
            delta = automatic_time - detected_time
            displacement = (tr("trechos_deslocamento_mesmo") if abs(delta) < 0.0005 else
                            tr("trechos_deslocamento_depois" if delta > 0 else
                               "trechos_deslocamento_antes").format(
                                   v=format_milliseconds(abs(delta) * 1000)))
        self.preview.waveform.set_reference_marker(
            self._automatic_marker_time(row), tr("segmentada_checkpoints_automatico"),
            tr("segmentada_checkpoints_automatico_dica").format(
                time=format_time(automatic_time)[:12],
                break_time=f"~{format_time(detected_time)[:12]}" if detected_time is not None else "-",
                displacement=displacement))

    def _checkpoint_zoom_time(self, row):
        if not self._checkpoint_ready:
            return super()._checkpoint_zoom_time(row)
        return self.preview.dual_waveform.checkpoint_start(row, self._values()[1][row])

    def _on_checkpoint_double_clicked(self, row, column):
        if column in (1, 3, 5, 7, 9):
            self._cancel_table_seek()
            self._activate_row(row, keep_waveform_zoom=True)
        else:
            super()._on_checkpoint_double_clicked(row, column)

    def _activate_row(self, row, *, seek=True, follow_waveform=True, keep_waveform_zoom=False):
        if not self._checkpoint_ready:
            return super()._activate_row(
                row, seek=seek, follow_waveform=follow_waveform, keep_waveform_zoom=keep_waveform_zoom)
        if not 0 <= row < self.table.rowCount():
            return
        self._comparison_index = 0
        changed_row = row != self._active_row
        self._active_row = row
        if changed_row:
            self.preview.set_checkpoint_zoom_target(None)
        if not seek or not follow_waveform:
            self.preview._on_wave_navigation()
        if changed_row:
            self.preview.select_audio_preview_checkpoint(row)
        self._refresh_mapping()
        if not seek:
            self._select_table_row(row)
            self._update_sync_controls()
            return
        try:
            context = self._context(row)
            detected_time = self._plan.break_times[row]
            if keep_waveform_zoom:
                video_time = self._checkpoint_zoom_time(row)
            else:
                video_time = detected_time if detected_time is not None else self._values()[1][row]
        except (ValueError, TypeError, IndexError):
            return
        if 0 <= video_time <= self._guide_dur:
            self.preview.set_checkpoint(
                video_time, self.preview._to_audio_cut, self.preview._validate_cut,
                preview_audio_offset=context["base"] - self._dubbed_start,
                show_seek_target=True, follow_waveform=follow_waveform)
        if follow_waveform:
            self.preview.waveform.center_on(
                video_time, include=self._automatic_marker_time(row), keep_span=keep_waveform_zoom)
        self._select_table_row(row)
        self._update_sync_controls()

    def _on_table_changed(self, item):
        if (self._checkpoint_ready and not self._formatting and not self._updating_table
                and item is not None and item.column() == 6 and not self.preview._closed):
            self._edit_correction(item)
            return
        if (self._checkpoint_ready and not self._formatting and not self._updating_table
                and item is not None and item.column() in (0, 2)):
            self._invalidate_comparison_moments()
        super()._on_table_changed(item)
        if (self._checkpoint_ready and not self._formatting and not self._updating_table
                and item is not None and item.column() in (0, 2)):
            self.preview.plan_changed()
        self._update_sync_controls()

    def _invalidate_comparison_moments(self):
        self._comparison_points.clear()

    def done(self, result):
        self._correction_drafts.clear()
        self._comparison_points.clear()
        super().done(result)

    def get_point_selection(self, row):
        context = self._context(row)
        return {"index": row, "audio_cut": context["cut"], "jump": context["jump"],
                "loop": context["jump"] >= 0.0005 and self._fill_modes.get(row) == "loop",
                "_video_refined": True}

    def get_selected(self):
        return [self.get_point_selection(row) for row in sorted(self._values()[2])]

    def set_video_cut(self, row, audio_cut, video_time):
        with self._review_edit():
            super().set_video_cut(row, audio_cut, video_time)

    def _set_waveform_splice_cut(self, row, cut, time):
        self._invalidate_comparison_moments()
        super().set_video_cut(row, cut, time, defer_listening=True)

    def _build_review_plan(self, *, corrections=None):
        delays, times, selected = self._values(corrections=corrections)
        revised, overrides = self._build_checkpoint_plan(delays, times, selected)
        for row in range(len(delays)):
            section = revised["trechos"][row + 1]
            section.pop("manual_loop_right", None)
            if row in self._reviewed_rows & selected:
                section.setdefault("olho", 0.0)
        return revised, overrides, selected

    def _audio_preview_plan(self, *, corrections=None):
        revised, overrides, selected = self._build_review_plan(corrections=corrections)
        return self._plan_with_audio_moves(
            self._audio_plan_from_review(revised, overrides, selected, self._fill_modes))

    def _insert_break_waveform_plan(self, row, state):
        plan = self._plan.with_manual_breaks([state["manual_breaks"][-1]])
        selected = set(state["selected"])
        delays = [state["correction_drafts"].get(point, delay) if point in selected else delay
                  for point, delay in sorted(state["delay_values"].items())]
        times = [state["video_refined_times"].get(point, _parse_time_text(text))
                 for point, text in enumerate(state["video_times"])]
        revised, overrides = plan.build(delays, times, selected, initial_move_ms=state["initial_move_ms"],
                                        initial_sync_delta=self._initial_sync_delta())
        return self._plan_with_audio_moves(
            self._audio_plan_from_review(revised, overrides, selected, state["fill_modes"]),
            times=(times[point] for point in selected))

    def _audio_plan_from_review(self, revised, overrides, selected, fill_modes):
        sections, operations, _, jumps = st.plano_selecionado(
            revised["trechos"], revised["ops"], selected, revised["dur_dub"], overrides,
            inicio_ref=self._plan.reference_start)
        initial_count = st.separar_quebras_iniciais(sections, operations)
        transitions = [
            {"row": row, "cut": cut, "jump": jump,
             "time": cut + sections[i]["nivel"] + self._plan.reference_start,
             "fill_mode": fill_modes.get(row, "auto"),
             "level_before": sections[i]["nivel"], "level_after": sections[i + 1]["nivel"],
             "fill_section": sections[i + 1].get("emenda", {})}
            for i, (row, (cut, jump)) in enumerate(zip(jumps, operations))]
        plan = {
            "path": self.preview.dubbed_path, "audio_index": self.preview.dubbed_audio_index,
            "duration": revised["dur_dub"],
            "first_offset": sections[initial_count]["nivel"] + self._plan.reference_start,
            "sample_rate": self._dubbed_rate, "channels": self._dubbed_channels,
            "dubbed_start": self._dubbed_start, "reference_path": self.preview.file_path,
            "reference_index": self.preview.audio_index, "reference_start": self._plan.reference_start,
            "center": (self.preview._pending_seek_time if self.preview._pending_seek_time is not None
                       else self.preview._selected_time), "transitions": transitions[initial_count:],
            "initial_splices": transitions[:initial_count],
            "cache_context": (self._dubbed_start, self.preview.file_path, self.preview.audio_index,
                              self._plan.reference_start,
                              tuple((t["level_before"], t["level_after"]) for t in transitions)),
        }
        neutral = {}
        for row in selected - jumps.keys():
            if revised["trechos"][row + 1].get("manual_break"):
                cut = revised["ops"][row][0]
                time = cut + revised["trechos"][row]["nivel"] + self._plan.reference_start
                neutral[row] = {"time": time, "cut": overrides.get(row, cut), "jump": 0.}
        if neutral:
            plan["neutral_checkpoints"] = neutral
        visible = self.preview._waveform_preview_plan
        if (visible is not None and visible["first_offset"] == plan["first_offset"]
                and visible["transitions"] == plan["transitions"]):
            lane = self.preview.dual_waveform.lanes[1]
            durations = dict(visible.get("fill_durations", {}))
            for index, point in enumerate(plan["transitions"]):
                rendered = lane.splice_times.get(point["row"])
                expected = round(point["jump"] * self._dubbed_rate) / self._dubbed_rate
                if rendered is not None and expected > 0.:
                    duration = rendered[1] - rendered[0]
                    if abs(duration - expected) > .5 / self._dubbed_rate:
                        durations[index] = duration
            if durations:
                plan["fill_durations"] = durations
        return plan

    def accept(self):
        if not self._review_enabled or self._smart_worker is not None:
            return
        try:
            revised, overrides, selected = self._build_review_plan()
        except (ValueError, TypeError, IndexError) as error:
            self._avisar(str(error))
            return
        modes = dict(self._fill_modes)
        revised["initial_move_ms"] = self._initial_move_ms if not selected else 0
        revised["audio_moves"] = self._active_audio_moves()
        if self._initial_sync is not None:
            revised["initial_sync_applied"] = True
        if self.automatic_initial_offset:
            revised["constant_offset_review"] = True
        self.revised_plan = revised, overrides, selected, modes
        if self._confirm_callback is not None:
            self._confirm_callback(self.revised_plan)
        else:
            QDialog.accept(self)
