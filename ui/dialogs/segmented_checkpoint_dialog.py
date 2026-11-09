"""Revisão local da análise segmentada na janela de checkpoints e no player existentes."""

import html
import math

from PySide6.QtCore import QEvent, QSignalBlocker, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QComboBox, QDialog, QHBoxLayout,
    QLabel, QPushButton, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ui.dialogs.temporal_analysis_dialogs import _parse_jump_text, _parse_time_text
from ui.dialogs.temporal_analysis_window import UnifiedTemporalPointDialog
from ui.dialogs.segmented_audio_preview import SegmentedVideoRefinementDialog
from ui.styles import tema_cobalto_ativo
from ui.widgets.segmented_chart import SegmentedChartWidget
from ui.widgets.compact_preview import CollapsibleSection
from ui.widgets.preview_controls import PREVIEW_BUTTON_HEIGHT, PreviewComboBox
from utils.core_logic import format_time
from utils.media_preview_texts import preview_text
from utils.number_format import format_milliseconds
from utils import sincronia_trechos as st
from utils.segmented_texts import tr
from utils.segmented_verification import describe_localization


class _FillComboBox(PreviewComboBox):
    """Seletor de preenchimento com uma seta e sem alterações pela roda."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.view().installEventFilter(self)
        self.view().viewport().installEventFilter(self)

    def paintEvent(self, event):
        # O desenho nativo já inclui a seta deste seletor.
        QComboBox.paintEvent(self, event)

    def wheelEvent(self, event):
        event.accept()

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.Wheel
                and watched in (self.view(), self.view().viewport())):
            event.accept()
            return True
        return super().eventFilter(watched, event)


class SegmentedCheckpointDialog(UnifiedTemporalPointDialog):
    COLUMN_SETTINGS_KEY = "segmented_preview/table_columns/breaks"

    def __init__(self, plan, parent=None, is_dark=True, *, video_path, video_idx,
                 video_dur, dub_path, dub_idx, dubbed_start=0.0, fill_modes=None,
                 technical_log_cb=None, confirm_callback=None, embedded=False):
        self._confirm_callback = confirm_callback
        self._plan = plan
        self._checkpoint_ready = False
        self._delay_values = dict(enumerate(plan.delays))
        self._fill_modes = dict(fill_modes or {})
        self._dubbed_start = float(dubbed_start)
        self._manual_audio_rows = {row for row in range(len(plan.delays))
                                   if plan.current["trechos"][row + 1].get("manual_loop_right")}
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
            embedded=embedded,
            point_context=lambda dialog, row: self._context(row),
            to_audio_cut=lambda dialog, row, time: time - self._context(row)["base"],
            validate_cut=lambda dialog, row, cut: self._cut_error(row, cut),
        )
        self.setWindowTitle(tr("segmentada_checkpoints_titulo"))
        self.preview._cut_error_handler = self._handle_preview_cut_error
        if self.preview.status.text() == tr("trechos_plano_invalido"):
            self.preview.status.clear()
        # A seleção continua funcional, sem encobrir as cores dos valores.
        self._table_highlight_delegate.suppress_selection_highlight = True
        self._original_video_times = list(plan.detected_times)
        self._video_refined_times = dict(enumerate(plan.times))
        self.explanation_label.setText(tr("segmentada_checkpoints_explicacao"))
        self.hint_label.setText(tr("segmentada_checkpoints_dica"))
        self.btn_ok.setText(tr("segmentada_checkpoints_devolver"))
        self.btn_restore.setText(tr("segmentada_checkpoints_restaurar_todos"))
        self.btn_restore_point.setText(tr("segmentada_checkpoints_restaurar"))
        self._restore_current_action.setText(tr("segmentada_checkpoints_restaurar"))
        self._restore_all_action.setText(tr("segmentada_checkpoints_restaurar_todos"))
        self.initial_delay.setText(tr("trechos_ui_atraso_inicial").format(
            v=format_milliseconds(plan.initial_delay * 1000, always_sign=True)))
        self.initial_delay.show()
        self.lbl_operation_status = QLabel(self)
        self.lbl_operation_status.setWordWrap(True)
        self.lbl_operation_status.hide()
        self.layout().insertWidget(self.layout().count() - 1, self.lbl_operation_status)
        with QSignalBlocker(self.table):
            self.table.setColumnCount(10)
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
                    f"~{format_time(detected_time)[:12]}" if detected_time is not None else "-")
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
            header.moveSection(header.visualIndex(6), header.visualIndex(3) + 1)
            header.moveSection(header.visualIndex(8), header.visualIndex(4))
            header.moveSection(header.visualIndex(9), header.visualIndex(5) + 1)
        self._create_sync_controls()
        self._create_segmented_chart()
        self._checkpoint_ready = True
        self.preview.set_audio_preview_plan(self._audio_preview_plan, self, initial_offset=plan.initial_delay)
        self.preview.audio_source.setCurrentIndex(0)
        self._refresh_video_cuts()
        self._fitting_columns.configure(fixed_columns=(0, 5), settings_key=self.COLUMN_SETTINGS_KEY)
        for row in range(self.table.rowCount()):
            self._check_item_color(self.table.item(row, 2))
            self._check_item_color(self.table.item(row, 3))
        self._atualizar_botao_marcacao()
        self._update_points_count()
        self._activate_row(0)
        self._update_workspace_height()
        # Aplica a mesma regra da análise temporal após incluir os controles extras.
        self._apply_initial_window_size()
        self._reset_review_history()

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
            "manual_audio_rows": sorted(self._manual_audio_rows),
            "loops": [row for row in sorted(self._selected_jump_rows())
                      if self._fill_modes.get(row) == "loop" and self._context(row)["jump"] >= 0.0005],
        }

    def _restore_review_extra_state(self, state):
        self._delay_values = dict(state["delay_values"])
        self._correction_drafts = dict(state["correction_drafts"])
        self._reviewed_rows = set(state["reviewed_rows"])
        self._fill_modes = dict(state["fill_modes"])
        self._manual_audio_rows = set(state.get("manual_audio_rows", []))

    def _review_state_error(self):
        error = super()._review_state_error()
        if error or not self._checkpoint_ready:
            return error
        try:
            self._plan.build(*self._values())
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
        self.selection_buttons.removeWidget(self.btn_help)
        self.selection_buttons.insertWidget(0, self.btn_help)
        self.selection_buttons.insertWidget(
            self.selection_buttons.indexOf(self.compact_restore) + 1, self.btn_restore_correction)
        self.btn_restore_correction.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
        self.set_theme(self._is_dark)

    def _preview_interval_center(self, row):
        if not self._checkpoint_ready:
            return super()._preview_interval_center(row)
        return self._values()[1][row]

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

    def _create_segmented_chart(self):
        self.segmented_analysis = CollapsibleSection(
            preview_text("analysis_title"), self.points_panel)
        self.segmented_analysis.setObjectName("previewCompactAnalysis")
        self.segmented_analysis.button.setToolTip(tr("segmentada_grafico_dica"))
        margin = self.preview.CONTENT_MARGIN
        self.segmented_analysis.layout().setContentsMargins(margin, 0, margin, 0)
        layout = QVBoxLayout(self.segmented_analysis.body)
        layout.setContentsMargins(0, 0, 0, 0)
        self.segmented_chart = SegmentedChartWidget(self.segmented_analysis.body, self._is_dark)
        self.segmented_chart.set_data(self._plan.detected)
        layout.addWidget(self.segmented_chart)
        self.points_panel.layout().addWidget(self.segmented_analysis)
        self.segmented_analysis.layoutChanged.connect(self._update_workspace_height)

    def _sync_interval_values(self):
        _, times, selected = self._values()
        row = self._active_row
        end = next((times[i] for i in range(row + 1, len(times)) if i in selected), self._guide_dur)
        return times[row], end

    def _update_sync_controls(self):
        if not hasattr(self, "btn_restore_correction") or not self._checkpoint_ready:
            return
        row = self._active_row
        if not 0 <= row < self.table.rowCount():
            self.btn_restore_correction.setEnabled(False)
            return
        try:
            enabled = self._review_enabled and row in self._values()[2]
        except (ValueError, TypeError, IndexError):
            enabled = False
        changed = enabled and abs(self._context(row)["after"] - self._plan.delays[row]) > 1e-9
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
            self._activate_row(row)
        if abs(value - current) < 1e-9:
            self._refresh_video_cuts()
            return
        self._prepare_correction(row, value)

    def _prepare_correction(self, row, value):
        """Valida a prévia com o mesmo plano usado na confirmação final."""
        try:
            _, _, selected = self._values()
            if row not in selected:
                raise ValueError(tr("segmentada_sync_unselected"))
            if not math.isfinite(value):
                raise ValueError(tr("segmentada_sync_invalid"))
            candidate = dict(self._correction_drafts)
            candidate.pop(row, None)
            context = self._plan.context(row, *self._values(corrections=candidate))
            if abs(value - context["jump"]) > 1e-9:
                candidate[row] = context["base"] + float(value)
            self._plan.build(*self._values(corrections=candidate))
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
        start, end = self._sync_interval_values()
        position = (self.preview._pending_seek_time if self.preview._pending_seek_time is not None
                    else self.preview._selected_time)
        if not start <= position < end:
            position = (start + end) / 2
        self.preview.seek_to(position, mark_edited=False)
        self.preview.plan_changed()
        self._record_review_state()
        return True

    def _restore_correction(self, *args):
        row = self._active_row
        if row not in self._opening_corrections:
            return
        with self._review_edit():
            if self._prepare_correction(row, self._plan.delays[row] - self._context(row)["base"]):
                self._reviewed_rows.discard(row)
                self._update_sync_controls()

    def start_comparison(self, row):
        self._activate_row(row)
        self._next_comparison_moment()
        position = self.preview._pending_seek_time if self.preview._pending_seek_time is not None else self.preview._selected_time
        self._load_preview_interval(row, center=position)
        self.preview.confirm_audio_preview(explicit=True)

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
        return self._plan.context(row, *self._values())

    def _cut_error(self, row, cut):
        try:
            delays, times, selected = self._values()
            selected = set(selected) | {row}
            times = list(times)
            times[row] = cut + self._plan.context(row, delays, times, selected)["base"]
            self._plan.build(delays, times, selected)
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
                    context = self._plan.context(row, delays, times, selected)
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
                    self._update_fill_control(row, context["jump"], selected)
                self._refresh_sync_column(delays, times, selected)
        finally:
            self._formatting = False
        self._update_sync_controls()

    def _refresh_sync_column(self, delays, times, selected):
        try:
            revised, overrides = self._plan.build(delays, times, selected)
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
            container.setStyleSheet("background:transparent;")
            combo = _FillComboBox(container)
            for value, key in (("auto", "segmentada_checkpoints_preencher_auto"),
                               ("silencio", "trechos_preenchimento_silencio"),
                               ("loop", "trechos_preenchimento_loop")):
                combo.addItem(tr(key), value)
                combo.setItemData(combo.count() - 1, tr(f"segmentada_dica_{value}"),
                                  Qt.ItemDataRole.ToolTipRole)
            combo.setToolTip("\n".join(
                f"{combo.itemText(index)}: {combo.itemData(index, Qt.ItemDataRole.ToolTipRole)}"
                for index in range(combo.count())))
            container.setToolTip(combo.toolTip())
            combo.setMaximumHeight(30)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(2, 2, 2, 2)
            layout.addWidget(combo)
            combo.currentIndexChanged.connect(
                lambda _index, point=row, widget=combo:
                self._on_fill_changed(point, widget.currentData()))
            self.table.setCellWidget(row, 4, container)
        else:
            combo = container.findChild(_FillComboBox)
        with QSignalBlocker(combo):
            combo.setCurrentIndex(max(0, combo.findData(mode)))
        combo.setEnabled(row in selected)
        self.table.setRowHeight(row, max(34, self.table.rowHeight(row)))

    def _on_fill_changed(self, row, mode):
        if mode not in {"auto", "silencio", "loop"} or not self._checkpoint_ready:
            return
        with self._review_edit():
            self._fill_modes[row] = mode
            with QSignalBlocker(self.table):
                self.table.item(row, 4).setData(Qt.ItemDataRole.CheckStateRole, None)
            self.preview.plan_changed()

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
            original = self._delay_text(self._plan.detected_delays[row])
            text = item.text().strip()
            value = self._values()[0][row]
            changed = value is None or abs(value - self._plan.detected_delays[row]) >= 0.0005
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
            self._manual_audio_rows.discard(row)
            self._correction_drafts.pop(row, None)
            self._reviewed_rows.discard(row)
            self._delay_values[row] = self._plan.detected_delays[row]
            self.table.item(row, 3).setText(self._delay_text(self._plan.detected_delays[row]))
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
        if not self._checkpoint_ready:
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

    def _activate_row(self, row):
        if not self._checkpoint_ready:
            return super()._activate_row(row)
        if not 0 <= row < self.table.rowCount():
            return
        self._comparison_index = 0
        changed_row = row != self._active_row
        self._active_row = row
        self._point_request_row = None
        self._load_preview_interval(row)
        if changed_row:
            self.preview.select_audio_preview_checkpoint(row)
        self._refresh_mapping()
        try:
            context = self._context(row)
            detected_time = self._plan.break_times[row]
            video_time = (detected_time if detected_time is not None
                          else self._values()[1][row])
        except (ValueError, TypeError, IndexError):
            return
        if 0 <= video_time <= self._guide_dur:
            self.preview.set_checkpoint(
                video_time, self.preview._to_audio_cut, self.preview._validate_cut,
                preview_audio_offset=context["base"] - self._dubbed_start,
                show_seek_target=True)
        self.preview.waveform.center_on(video_time, include=self._automatic_marker_time(row))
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
            self._manual_audio_rows.add(row)
            super().set_video_cut(row, audio_cut, video_time)

    def _set_waveform_splice_cut(self, row, cut, time):
        # Mover a emenda preserva a fonte de preenchimento usada pelo checkpoint.
        self._invalidate_comparison_moments()
        super().set_video_cut(row, cut, time, moved_splice=row)

    def _build_review_plan(self):
        delays, times, selected = self._values()
        revised, overrides = self._plan.build(delays, times, selected)
        for row in range(len(delays)):
            section = revised["trechos"][row + 1]
            if row in self._manual_audio_rows:
                section["manual_loop_right"] = True
            else:
                section.pop("manual_loop_right", None)
            if row in self._reviewed_rows & selected:
                section.setdefault("olho", 0.0)
        return revised, overrides, selected

    def _audio_preview_plan(self):
        revised, overrides, selected = self._build_review_plan()
        sections, operations, _, jumps = st.plano_selecionado(
            revised["trechos"], revised["ops"], selected, revised["dur_dub"], overrides)
        transitions = [
            {"row": row, "cut": cut, "jump": jump,
             "time": cut + sections[i]["nivel"] + self._plan.reference_start,
             "fill_mode": self._fill_modes.get(row, "auto"),
             "manual_loop_right": row in self._manual_audio_rows,
             "level_before": sections[i]["nivel"], "level_after": sections[i + 1]["nivel"]}
            for i, (row, (cut, jump)) in enumerate(zip(jumps, operations))]
        return {
            "path": self.preview.dubbed_path, "audio_index": self.preview.dubbed_audio_index,
            "duration": revised["dur_dub"], "first_offset": self._plan.initial_delay,
            "sample_rate": 48000, "channels": 2,
            "dubbed_start": self._dubbed_start, "reference_path": self.preview.file_path,
            "reference_index": self.preview.audio_index, "reference_start": self._plan.reference_start,
            "center": (self.preview._pending_seek_time if self.preview._pending_seek_time is not None
                       else self.preview._selected_time), "transitions": transitions,
            "cache_context": (self._dubbed_start, self.preview.file_path, self.preview.audio_index,
                              self._plan.reference_start,
                              tuple((t["manual_loop_right"], t["level_before"], t["level_after"]) for t in transitions)),
        }

    def accept(self):
        if not self._review_enabled:
            return
        try:
            revised, overrides, selected = self._build_review_plan()
        except (ValueError, TypeError, IndexError) as error:
            self._avisar(str(error))
            return
        modes = dict(self._fill_modes)
        self.revised_plan = revised, overrides, selected, modes
        if self._confirm_callback is not None:
            self._confirm_callback(self.revised_plan)
        else:
            QDialog.accept(self)
