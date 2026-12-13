"""Painel de análise segmentada integrado à aba Sincronizador."""
import html
import os
import time
from copy import deepcopy
from datetime import datetime

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, QTimer, Signal
from shiboken6 import isValid
from PySide6.QtWidgets import (QAbstractItemView, QComboBox, QDialog, QFileDialog, QFrame,
                               QHBoxLayout, QHeaderView, QLabel, QMessageBox, QScrollArea,
                               QPushButton, QStyle, QStyleOptionViewItem, QStyledItemDelegate, QTableWidget,
                               QTableWidgetItem, QVBoxLayout, QWidget)

from ui.main_window import ResultLabel
from ui.widgets.segmented_chart import SegmentedChartWidget
from ui.styles import obter_estilo_botoes_global, tema_cobalto_ativo
from utils.core_logic import format_elapsed_time
from utils.audio_sync_texts import _as_tr
from utils.media_preview_texts import preview_text
from utils.number_format import format_milliseconds
from utils.qt_worker_lifecycle import retire_worker
from utils import sincronia_trechos as st
from utils import trechos_emenda_copia as emenda_copia
from utils import mkvtoolnix_handler as mth
from utils.export_errors import export_disk_full, is_export_disk_full_notice
from ui.dialogs.analysis_message import analysis_message_box
from utils.output_directory import (
    OutputDirectoryError, sync_output_directory, sync_output_directory_for,
)
from utils.segmented_texts import tr
from utils.manual_analysis import segmented_manual_result, usable_durations
from ui.dialogs.inconclusive_analysis import confirm_manual_analysis
from workers.trechos_worker import (TrechosAnaliseWorker, TrechosCorrecaoWorker,
                                    TrechosReplanejarWorker)
from workers.audio_sync_worker import AudioSyncWorker


class _SelectionDelegate(QStyledItemDelegate):
    """Centraliza o indicador do tema e alterna ao clicar em toda a célula."""

    def paint(self, painter, option, index):
        if not index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            return super().paint(painter, option, index)
        centered = QStyleOptionViewItem(option)
        self.initStyleOption(centered, index)
        centered.state &= ~(QStyle.StateFlag.State_MouseOver |
                            QStyle.StateFlag.State_HasFocus |
                            QStyle.StateFlag.State_Selected)
        centered.state |= QStyle.StateFlag.State_Enabled
        style = option.widget.style() if option.widget else self.parent().style()
        indicator = style.subElementRect(
            QStyle.SubElement.SE_ItemViewItemCheckIndicator, centered, option.widget)
        centered.rect.translate(option.rect.center().x() - indicator.center().x(), 0)
        painter.save()
        painter.setClipRect(option.rect)
        super().paint(painter, centered, index)
        painter.restore()

    def editorEvent(self, event, model, option, index):
        flags = index.flags()
        if not (flags & Qt.ItemFlag.ItemIsUserCheckable and
                flags & Qt.ItemFlag.ItemIsEnabled):
            return super().editorEvent(event, model, option, index)
        if event.type() == QEvent.Type.MouseButtonPress:
            return True
        if event.type() == QEvent.Type.MouseButtonRelease:
            current = index.data(Qt.ItemDataRole.CheckStateRole)
            checked = current in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
            model.setData(index, Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked,
                          Qt.ItemDataRole.CheckStateRole)
            return True
        return super().editorEvent(event, model, option, index)


class SegmentedAnalysisPanel(QWidget):
    closed = Signal()
    state_changed = Signal(bool, bool)
    report_changed = Signal(str)

    def __init__(self, parent, video_path: str, video_idx: int, video_dur: float,
                 dub_path: str, dub_idx: int, dub_dur: float, dub_stream: dict,
                 subtitle_tracks=(), log_cb=None, message_cb=None, success_cb=None,
                 choose_mode_cb=None, confirm_recode_cb=None, log_output_cb=None,
                 technical_log_cb=None, output_path_resolver=None, *, reference_fps=0.0,
                 reference_has_video=True, confirm_manual_cb=None, auxiliary=None, auxiliary_report=None,
                 subtitle_sources=None):
        super().__init__(parent)
        self.setProperty("analysisScrollbars", True)
        self.video_path, self.video_idx, self.video_dur = video_path, video_idx, video_dur
        self.reference_has_video = bool(reference_has_video)
        self.reference_fps = reference_fps if self.reference_has_video else 0.0
        self.dub_path, self.dub_idx, self.dub_dur = dub_path, dub_idx, dub_dur
        self.dub_stream = dub_stream
        self.subtitle_tracks = tuple(subtitle_tracks)
        self.log_cb = log_cb
        self.message_cb = message_cb
        self.confirm_manual_cb = confirm_manual_cb
        self.auxiliary = auxiliary
        self.auxiliary_report = auxiliary_report
        self.subtitle_sources = subtitle_sources
        self._inconclusive_diagnosis = False
        self.success_cb = success_cb
        self.choose_mode_cb = choose_mode_cb
        self.confirm_recode_cb = confirm_recode_cb
        self.log_output_cb = log_output_cb
        self.technical_log_cb = technical_log_cb
        self.output_path_resolver = output_path_resolver
        self.is_dark = parent.is_dark
        self.analysis = None
        self._detected_analysis = None
        self._selected_ops = set()
        self._cut_overrides = {}
        self._fill_modes = {}
        self._pending_selected = None
        self._replan_after_review = False
        self.worker = None
        self._closing = False
        self._workers = []
        self._review = None
        self._checkpoint_review = None
        self._unified_window = None
        self._analysis_in_progress = False
        self._showing_progress = False
        self._progress_lines = []
        self._last_progress_message = ""
        self._last_progress_pct = -10
        self.status = parent.progress_lbl
        self.progress = parent.progress_bar
        self._build()

    def _build(self):
        layout = QVBoxLayout(self)
        self.content_layout = layout
        self.result = ResultLabel(html.escape(tr("tr_status_pronto")))
        self.result.setTextFormat(Qt.TextFormat.RichText)
        self.result.setWordWrap(True)
        self.result.setOpenExternalLinks(False)
        self.result.linkActivated.connect(self._on_link)
        scroll = QScrollArea()
        self.report_scroll = scroll
        # O timer pertence ao relatório: sua destruição cancela o callback.
        self._progress_scroll_timer = QTimer(scroll)
        self._progress_scroll_timer.setSingleShot(True)
        self._progress_scroll_timer.timeout.connect(self._scroll_progress_to_end)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        report = QWidget()
        report_layout = QVBoxLayout(report)
        report_layout.setContentsMargins(0, 0, 0, 0)
        report_layout.addWidget(self.result)
        self.speed_chart = SegmentedChartWidget(report, self.is_dark)
        self.speed_chart.hide()
        report_layout.addWidget(self.speed_chart)
        report_layout.addStretch(0)
        report_layout.setStretch(0, 1)
        scroll.setWidget(report)
        layout.addWidget(scroll, 1)
        self.selection_scroll = QScrollArea()
        self.selection_scroll.setWidgetResizable(True)
        self.selection_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.selection_content = QWidget()
        selection_layout = QVBoxLayout(self.selection_content)
        self.selection_title = QLabel()
        selection_header = QHBoxLayout()
        selection_header.addWidget(self.selection_title, 1)
        self.btn_review_checkpoints = QPushButton(tr("segmentada_checkpoints_abrir"))
        self.btn_review_checkpoints.clicked.connect(self._open_checkpoint_review)
        from utils.shortcut_manager import ShortcutManager
        self._keyboard_shortcuts = ShortcutManager(self)
        self._keyboard_shortcuts.button("review_open", self.btn_review_checkpoints)
        selection_header.addWidget(self.btn_review_checkpoints)
        selection_layout.addLayout(selection_header)
        self.initial_offset = QLabel()
        selection_layout.addWidget(self.initial_offset)
        self.selection_table = QTableWidget(0, 8)
        self.selection_table.verticalHeader().hide()
        self.selection_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.selection_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.selection_table.setWordWrap(False)
        self._selection_delegate = _SelectionDelegate(self.selection_table)
        self.selection_table.setItemDelegateForColumn(0, self._selection_delegate)
        self.selection_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        self.selection_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeMode.Fixed)
        self.selection_table.horizontalHeader().setStretchLastSection(True)
        for column, width in enumerate((36, 260, 155, 175, 110, 310, 200, 145)):
            self.selection_table.setColumnWidth(column, width)
        self.selection_table.itemChanged.connect(self._on_selection_changed)
        selection_layout.addWidget(self.selection_table)
        selection_layout.addStretch()
        self.selection_scroll.setWidget(self.selection_content)
        layout.addWidget(self.selection_scroll, 1)
        self.selection_scroll.hide()
        self.set_theme(self.is_dark)

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self.result.set_theme(is_dark)
        self.speed_chart.set_theme(is_dark)
        cobalt = is_dark and tema_cobalto_ativo()
        bg = "#101826" if cobalt else "#222223" if is_dark else "#fffdf8"
        header = "#182233" if cobalt else "#303033" if is_dark else "#f1e9db"
        fg = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        border = "#334155" if cobalt else "#665a43" if is_dark else "#e0d3c0"
        self.selection_content.setStyleSheet(f"background:{bg};")
        self.selection_title.setStyleSheet(
            f"color:{fg}; background:{bg}; font: bold 14px Consolas; padding:4px;")
        self.initial_offset.setStyleSheet(
            f"color:{fg}; background:{bg}; font:13px Consolas; padding:4px;")
        self.btn_review_checkpoints.setStyleSheet(
            "QPushButton {color:#9aa8ba;} "
            "QPushButton:hover, QPushButton:pressed {color:#9aa8ba;} "
            "QPushButton:disabled {color:#64748b;}" if cobalt else
            obter_estilo_botoes_global(False) if not is_dark else "")
        self.selection_table.setStyleSheet(
            f"QTableWidget {{background:{bg}; color:{fg}; border:1px solid {border}; "
            f"font:13px Consolas; gridline-color:{border};}} "
            f"QHeaderView::section {{background:{header}; color:{fg}; "
            f"border:1px solid {border}; padding:4px;}}")
        self._combo_style = (f"QComboBox {{background:{header}; color:{fg}; "
                             f"border:1px solid {border}; padding:2px 6px;}} "
                             f"QComboBox QAbstractItemView {{background:{bg}; color:{fg};}}")
        if cobalt:
            self._combo_style += " QComboBox:disabled {color:#64748b;}"
        self._cell_style = f"color:{fg}; background:transparent; font:13px Consolas;"
        for row in range(self.selection_table.rowCount()):
            link = self.selection_table.cellWidget(row, 6)
            if link is not None:
                link.setStyleSheet(self._cell_style)
            container = self.selection_table.cellWidget(row, 7)
            combo = container.findChild(QComboBox) if container is not None else None
            if combo is not None:
                combo.setStyleSheet(self._combo_style)
        if self._showing_progress:
            self._render_progress_lines()
        self._apply_report_text_color()
        self._allow_report_links()
        if self._review is not None:
            self._review.set_theme(is_dark)
        if self._checkpoint_review is not None:
            self._checkpoint_review.set_theme(is_dark)
        if self._unified_window is not None:
            self._unified_window.set_theme(is_dark)

    def _allow_report_links(self):
        self.result.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse |
            Qt.TextInteractionFlag.TextSelectableByKeyboard |
            Qt.TextInteractionFlag.LinksAccessibleByMouse)

    def _set_report(self, text: str):
        self._set_speed_chart_visible(False)
        self.result.setText(text)
        self._apply_report_text_color()
        self._allow_report_links()
        self.report_changed.emit(text)

    def _apply_report_text_color(self):
        if self.is_dark and tema_cobalto_ativo():
            self.result.setStyleSheet(self.result.styleSheet() + " color:#9aa8ba;")

    def _append_progress_line(self, kind: str, message: str):
        self._progress_lines.append((datetime.now().strftime("%H:%M:%S"), kind, message))
        self._render_progress_lines()

    def _render_progress_lines(self):
        cobalt = self.is_dark and tema_cobalto_ativo()
        timestamp_color = "#64748b" if cobalt else "#9f947d" if self.is_dark else "#8a7a68"
        base_color = "#9aa8ba" if cobalt else "#e7d9b8" if self.is_dark else "#443b32"
        colors = {
            "step": "#22c55e" if cobalt else "#c9a968" if self.is_dark else "#007acc",
            "progress": base_color,
            "warn": "#f1c40f" if self.is_dark else "#b8860b",
            "error": "#e74c3c" if self.is_dark else "#c0392b",
        }
        lines = [
            f"<span style='color:{timestamp_color}'>[{stamp}]</span> "
            f"<span style='color:{colors.get(kind, base_color)}'>{html.escape(message)}</span>"
            for stamp, kind, message in self._progress_lines
        ]
        self._set_report("<span style='font-size:13px'>" + "<br>".join(lines) + "</span>")
        if isValid(self._progress_scroll_timer):
            self._progress_scroll_timer.start(0)

    def _scroll_progress_to_end(self):
        if self._closing or not self._showing_progress or not isValid(self.report_scroll):
            return
        bar = self.report_scroll.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _show_message(self, level: str, title: str, text: str):
        if self.message_cb is not None:
            self.message_cb(level, title, text)
            return
        box = analysis_message_box(self, self.window())
        box.setWindowTitle(title)
        box.setText(text)
        box.setIcon({
            "erro": QMessageBox.Icon.Critical,
            "aviso": QMessageBox.Icon.Warning,
            "sucesso": QMessageBox.Icon.Information,
        }.get(level, QMessageBox.Icon.Information))
        box.exec()

    def _busy(self):
        return self.worker is not None and self.worker.isRunning()

    def _update_buttons(self):
        processing = self._busy() or self._review is not None
        busy = processing or self._checkpoint_review is not None
        ready = bool(self.analysis and (self.analysis["ops"] or self.analysis.get("initial_move_ms")
                                        or self.analysis.get("initial_sync_applied"))
                     and not self.analysis.get("diagnostico",{}).get("requires_speed_correction"))
        self.btn_review_checkpoints.setEnabled(ready and not busy)
        if self.selection_table.isEnabled() == processing:
            self.selection_table.setEnabled(not processing)
        self._update_selection_controls(busy)
        self.state_changed.emit(busy, ready and not busy)

    def _update_selection_controls(self, busy):
        # A revisão bloqueia alterações do plano, mas permite navegar na tabela.
        with QSignalBlocker(self.selection_table):
            for row in range(self.selection_table.rowCount()):
                check = self.selection_table.item(row, 0)
                if check is not None:
                    flags = check.flags()
                    check.setFlags(flags & ~Qt.ItemFlag.ItemIsEnabled if busy else
                                   flags | Qt.ItemFlag.ItemIsEnabled)
                container = self.selection_table.cellWidget(row, 7)
                combo = container.findChild(QComboBox) if container is not None else None
                if combo is not None:
                    combo.setEnabled(not busy and row in self._selected_ops)

    def _start_worker(self, worker):
        self.worker = worker
        self._workers.append(worker)
        worker.progress.connect(self._on_progress)
        worker.error.connect(self._on_error)
        if self.technical_log_cb is not None:
            worker.diagnostic.connect(self.technical_log_cb)
        self._update_buttons()
        worker.start()
        self._update_buttons()

    def _analisar(self):
        if self._busy() or self._review is not None or self._checkpoint_review is not None:
            return
        self._analysis_started = time.monotonic()
        self._inconclusive_diagnosis = False
        self.analysis = None
        self._detected_analysis = None
        self._selected_ops.clear()
        self._cut_overrides.clear()
        self._fill_modes.clear()
        self.selection_scroll.hide()
        self.report_scroll.show()
        self.progress.show()
        self.progress.setValue(0)
        self._analysis_in_progress = True
        self._showing_progress = True
        self._progress_lines = []
        self._last_progress_message = ""
        self._last_progress_pct = -10
        self._append_progress_line("step", tr("segmentada_analise_inicio"))
        worker = TrechosAnaliseWorker(
            self.video_path, self.video_idx, self.video_dur,
            self.dub_path, self.dub_idx, self.dub_dur,
            reference_has_video=self.reference_has_video,
            subtitles=self.subtitle_sources,
            **({"auxiliary": self.auxiliary} if self.auxiliary is not None else {}))
        if self.auxiliary is not None and self.auxiliary_report is not None:
            worker.auxiliary_diagnostic.connect(self.auxiliary_report)
        if self.technical_log_cb is not None:
            worker.subtitle_diagnostic.connect(self.technical_log_cb)
        worker.subtitle_status.connect(self._on_progress)
        worker.finished.connect(self._on_analysis)
        worker.inconclusive.connect(self._on_inconclusive)
        self._start_worker(worker)

    def _on_progress(self, message: str, value: float | None = None):
        if self._closing:
            return
        self.status.setText(message)
        if value is None:
            if self._analysis_in_progress:
                self._append_progress_line("progress", message)
            return
        pct = max(0, min(100, int(value)))
        self.progress.setValue(pct)
        if self._analysis_in_progress and (
                message != self._last_progress_message or
                pct >= self._last_progress_pct + 5 or
                (pct == 100 and self._last_progress_pct < 100)):
            self._append_progress_line("progress", f"{message} - {pct}%")
            self._last_progress_message = message
            self._last_progress_pct = pct

    @staticmethod
    def _default_selection(result):
        return {row for row, section in enumerate(result["trechos"][1:])
                if "nivel_sugerido" not in section}

    def _on_analysis(self, result: dict):
        if self._closing:
            return
        self._analysis_in_progress = False
        self._showing_progress = False
        self.analysis = result
        self._detected_analysis = deepcopy(result)
        self._selected_ops = self._default_selection(result)
        self._cut_overrides = {}
        self._fill_modes = dict.fromkeys(self._selected_ops, "silencio")
        self.worker = None
        self.progress.setValue(100)
        self.progress.hide()
        elapsed = format_elapsed_time(
            time.monotonic() - getattr(self, "_analysis_started", time.monotonic()))
        self.status.setText(tr("trechos_ui_concluido").format(tempo=elapsed))
        if result.get("diagnostico",{}).get("requires_speed_correction"):
            message = tr("seam_speed_first").format(factor=f'{result["diagnostico"]["speed_factor"]:.9f}')
            if self._unified_window is None:
                self._show_speed_diagnosis()
            if self.log_cb:
                self.log_cb(message)
            if self._unified_window is not None:
                self._unified_window.show_result()
        elif result["ops"]:
            if self._unified_window is not None:
                if self.log_cb:
                    _, log_text, _ = self._build_report()
                    self.log_cb(log_text)
                self._unified_window.show_result()
            else:
                self._show_report()
        else:
            self._set_report(html.escape(st.sem_saltos(result["trechos"][0]["nivel"])))
            if self._unified_window is not None:
                self._unified_window.show_result()
        if self.log_cb:
            self.log_cb(f"[{tr('segmentada_btn')}] {len(result['ops'])} quebra(s); "
                        f"{result['descartes']} salto(s) descartado(s).")
        self._update_buttons()

    def _build_report(self):
        return st.resultado(
            self.analysis["trechos"], self.analysis["ops"], self.analysis["dur"],
            selecionados=self._selected_ops, incluir_dados=True,
            cortes_ajustados=self._cut_overrides, modos=self._fill_modes)

    def _show_report(self, write_log: bool = True):
        _, log_text, data = self._build_report()
        self.selection_title.setText(data["titulo"])
        self.initial_offset.setText(tr("trechos_ui_atraso_inicial").format(
            v=format_milliseconds(self.analysis["trechos"][0]["nivel"] * 1000)))
        self._populate_selection_table(data)
        self.report_scroll.hide()
        self.selection_scroll.show()
        if write_log and self.log_cb:
            self.log_cb(log_text)

    def _populate_selection_table(self, data: dict):
        table = self.selection_table
        table.blockSignals(True)
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(max(0, len(data["linhas"]) - 1))
            table.setHorizontalHeaderLabels([
                tr("trechos_col_aplicar"), data["colunas"][0],
                data["colunas"][5], data["colunas"][6], data["colunas"][1],
                data["colunas"][2], data["colunas"][4],
                tr("trechos_col_preenchimento")])
            for column, key in enumerate((
                    "aplicar", "trecho", "quebra_detectada", "deslocamento",
                    "defasagem", "correcao", "conferencia",
                    "preenchimento")):
                table.horizontalHeaderItem(column).setToolTip(tr(f"segmentada_dica_{key}"))
            table.horizontalHeaderItem(0).setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            _, _, _, jumps = st.plano_selecionado(
                self.analysis["trechos"], self.analysis["ops"], self._selected_ops,
                cortes_ajustados=self._cut_overrides)
            for row, cells in enumerate(data["linhas"][1:]):
                check_state = (Qt.CheckState.Checked if row in self._selected_ops
                               else Qt.CheckState.Unchecked)
                check = table.item(row, 0)
                if check is None:
                    check = QTableWidgetItem()
                    check.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                    check.setCheckState(check_state)
                    table.setItem(row, 0, check)
                elif check.checkState() != check_state:
                    check.setCheckState(check_state)
                for column, text, key in (
                        (1, cells[0], "trecho"),
                        (2, cells[5], "quebra_detectada"),
                        (3, cells[6], "deslocamento"),
                        (4, cells[1], "defasagem")):
                    cell = QTableWidgetItem(text)
                    cell.setToolTip(tr(f"segmentada_dica_{key}"))
                    if key == "quebra_detectada" and data.get("localization_details"):
                        cell.setToolTip(data["localization_details"][row+1])
                    table.setItem(row, column, cell)
                table.removeCellWidget(row, 5)
                correction = QTableWidgetItem(cells[2])
                correction.setToolTip(cells[3])
                table.setItem(row, 5, correction)
                conference = cells[4]
                if isinstance(conference, tuple):
                    label = QLabel(html.escape(conference[0]) + conference[1])
                    label.setTextFormat(Qt.TextFormat.RichText)
                    label.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse)
                    label.setAlignment(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft)
                    label.setStyleSheet(self._cell_style)
                    label.setToolTip(cells[3])
                    label.linkActivated.connect(self._on_link)
                    table.setCellWidget(row, 6, label)
                else:
                    table.removeCellWidget(row, 6)
                    conference_item = QTableWidgetItem(conference)
                    conference_item.setToolTip(cells[3])
                    table.setItem(row, 6, conference_item)
                cut = self._cut_overrides.get(row, self.analysis["ops"][row][0])
                if jumps.get(row, 0.0) > 0 and not st.quebra_no_silencio_inicial(
                        cut, jumps[row], self.analysis["trechos"][row + 1]):
                    table.takeItem(row, 7)
                    combo = QComboBox(table)
                    for mode, key in (("auto", "trechos_preenchimento_auto"),
                                      ("silencio", "trechos_preenchimento_silencio"),
                                      ("loop", "trechos_preenchimento_loop")):
                        combo.addItem(tr(key), mode)
                        combo.setItemData(combo.count() - 1,
                                          tr(f"segmentada_dica_{mode}"),
                                          Qt.ItemDataRole.ToolTipRole)
                    combo.setToolTip("\n".join(
                        f"{combo.itemText(index)}: {combo.itemData(index, Qt.ItemDataRole.ToolTipRole)}"
                        for index in range(combo.count())))
                    combo.setCurrentIndex(max(0, combo.findData(self._fill_modes.get(row, "auto"))))
                    combo.setEnabled(row in self._selected_ops)
                    combo.setStyleSheet(self._combo_style)
                    combo.setMaximumHeight(30)
                    combo.currentIndexChanged.connect(
                        lambda _index, op=row, widget=combo:
                        self._on_fill_changed(op, widget.currentData()))
                    container = QWidget(table)
                    container.setToolTip(combo.toolTip())
                    container.setStyleSheet("background:transparent;")
                    combo_layout = QHBoxLayout(container)
                    combo_layout.setContentsMargins(2, 2, 2, 2)
                    combo_layout.addWidget(combo)
                    table.setCellWidget(row, 7, container)
                else:
                    table.removeCellWidget(row, 7)
                    table.setItem(row, 7, QTableWidgetItem("-"))
                table.setRowHeight(row, 36)
            table.setFixedHeight(table.horizontalHeader().height() + 36 * table.rowCount() + 28)
        finally:
            table.setUpdatesEnabled(True)
            table.blockSignals(False)
        self._update_selection_controls(
            self._busy() or self._review is not None or self._checkpoint_review is not None)

    def _on_selection_changed(self, item: QTableWidgetItem):
        if item.column() != 0 or not self.analysis:
            return
        index = item.row()
        selected = set(self._selected_ops)
        if item.checkState() == Qt.CheckState.Checked:
            selected.add(index)
        else:
            selected.discard(index)
        self._begin_replan(selected)

    def _begin_replan(self, selected: set, after_review: bool = False):
        self._pending_selected = selected
        self._replan_after_review = after_review
        if after_review:
            self.status.setText(tr("trechos_replano_andamento"))
        worker = TrechosReplanejarWorker(
            self.video_path, self.video_idx, self.analysis["inicio_ref"],
            self.dub_path, self.dub_idx, self.analysis["trechos"],
            self.analysis["ops"], selected, self.analysis["dur_dub"])
        worker.finished.connect(self._on_replanned)
        worker.error.connect(self._on_replan_error)
        if self.technical_log_cb is not None:
            worker.diagnostic.connect(self.technical_log_cb)
        self.worker = worker
        self._workers.append(worker)
        self._update_buttons()
        worker.start()
        self._update_buttons()

    def _on_replanned(self, cortes: dict):
        if self._closing:
            return
        self.worker = None
        self._selected_ops = self._pending_selected
        self._pending_selected = None
        after_review = self._replan_after_review
        self._replan_after_review = False
        self._cut_overrides = cortes
        if after_review:
            self.status.setText(tr("trechos_replano_concluido"))
        self._show_report(write_log=False)
        self._update_buttons()

    def _on_replan_error(self, message: str):
        if self._closing:
            return
        self.worker = None
        self._pending_selected = None
        if self._replan_after_review:
            self._selected_ops = self._default_selection(self.analysis)
            self._cut_overrides = {}
            message += "\n" + tr("trechos_replano_review_reset")
        self._replan_after_review = False
        self.status.setText(tr("trechos_replano_falha"))
        self._show_report(write_log=False)
        self._update_buttons()
        if message != tr("op_cancelada_usuario"):
            self._show_message("aviso", tr("popup_aviso"), message)

    def _on_fill_changed(self, index: int, mode: str):
        if mode not in {"auto", "silencio", "loop"}:
            return
        self._fill_modes[index] = mode
        _, _, data = st.resultado(
            self.analysis["trechos"], self.analysis["ops"], self.analysis["dur"],
            selecionados=self._selected_ops, incluir_dados=True,
            cortes_ajustados=self._cut_overrides, modos=self._fill_modes)
        correction = self.selection_table.item(index, 5)
        if correction is not None:
            correction.setText(data["linhas"][index + 1][2])

    def _show_speed_diagnosis(self):
        factor = self.analysis["diagnostico"]["speed_factor"]
        self._set_report(html.escape(tr("seam_speed_first").format(factor=f'{factor:.9f}')))
        self.speed_chart.set_data(self.analysis, reference_fps=self.reference_fps)
        self._set_speed_chart_visible(True)

    def _set_speed_chart_visible(self, visible):
        layout = self.speed_chart.parentWidget().layout()
        layout.setStretch(0, int(not visible))
        layout.setStretch(2, int(visible))
        self.speed_chart.setVisible(visible)

    def retranslate_report(self):
        if self._unified_window is not None:
            self._unified_window.retranslate()
            return
        self.btn_review_checkpoints.setText(tr("segmentada_checkpoints_abrir"))
        if not self.analysis or self._review is not None:
            return
        if self.analysis.get("diagnostico", {}).get("requires_speed_correction"):
            self._show_speed_diagnosis()
            return
        if self.analysis["ops"]:
            self._show_report(write_log=False)
        else:
            self._set_report(html.escape(st.sem_saltos(self.analysis["trechos"][0]["nivel"])))

    def _open_checkpoint_review(self, checked=False, *, row=None, compare=False):
        if self.analysis and self.analysis.get("diagnostico", {}).get("requires_speed_correction"):
            self._show_speed_diagnosis()
            return
        if self._checkpoint_review is not None:
            if row is not None:
                if compare:
                    self._checkpoint_review.start_comparison(row)
                else:
                    self._checkpoint_review._activate_row(row)
            self._checkpoint_review.raise_()
            self._checkpoint_review.activateWindow()
            return
        if (self._busy() or self._review is not None or not self.analysis
                or not (self.analysis["ops"] or self.analysis.get("manual_review"))):
            return
        from ui.dialogs.segmented_checkpoint_dialog import SegmentedCheckpointDialog
        from utils.segmented_checkpoints import SegmentedCheckpointPlan

        try:
            plan = SegmentedCheckpointPlan(
                self._detected_analysis, self.analysis, self._selected_ops, self._cut_overrides)
            review = SegmentedCheckpointDialog(
                plan, self.parentWidget(), self.is_dark,
                video_path=self.video_path, video_idx=self.video_idx, video_dur=self.video_dur,
                dub_path=self.dub_path, dub_idx=self.dub_idx,
                dubbed_start=st.inicio_faixa(self.dub_path, self.dub_idx),
                fill_modes=self._fill_modes, technical_log_cb=self.technical_log_cb,
                reference_fps=self.reference_fps, dubbed_stream=self.dub_stream,
                reference_has_video=self.reference_has_video)
        except (ValueError, OSError) as error:
            self._show_message("aviso", tr("popup_aviso"), str(error))
            return
        self._checkpoint_review = review
        review._auxiliary_reference = self.auxiliary
        review._subtitle_sources = self.subtitle_sources
        review.setWindowModality(Qt.WindowModality.NonModal)
        review.finished.connect(lambda code: self._on_checkpoint_review_finished(review, code))
        self._update_buttons()
        review.show()
        if row is not None:
            if compare:
                review.start_comparison(row)
            else:
                review._activate_row(row)
        review.raise_()
        review.activateWindow()

    def _on_checkpoint_review_finished(self, review, code):
        if self._checkpoint_review is not review:
            return
        self._checkpoint_review = None
        if code == QDialog.DialogCode.Accepted and review.revised_plan is not None:
            self.analysis, self._cut_overrides, self._selected_ops, self._fill_modes = review.revised_plan
            self._detected_analysis = review._plan.detected
            self._show_report()
            self.status.setText(tr("segmentada_checkpoints_devolvido"))
        review.deleteLater()
        self._update_buttons()

    def _on_link(self, href: str):
        if (not href.startswith("conferir:") or self._busy() or not self.analysis
                or self._review is not None):
            return
        try:
            index = int(href.split(":", 1)[1])
            segment = self.analysis["trechos"][index]
        except (ValueError, IndexError):
            return
        if index <= 0 or not segment.get("conferir"):
            return
        self._open_checkpoint_review(row=index - 1, compare=True)

    def _on_review_finished(self, review, index: int, code: int):
        if self._review is not review:
            return
        self._review = None
        self.content_layout.removeWidget(review)
        review.setParent(None)
        review.deleteLater()
        if self.analysis and self.analysis["ops"]:
            self.selection_scroll.show()
        else:
            self.report_scroll.show()
        if code == QDialog.DialogCode.Accepted and review.escolha is not None:
            self.analysis["trechos"], self.analysis["ops"] = st.ajustar_trecho(
                self.analysis["trechos"], self.analysis["ops"], index, review.escolha)
            self._cut_overrides = {}
            try:
                st.plano_selecionado(self.analysis["trechos"], self.analysis["ops"],
                                    self._selected_ops, self.analysis["dur_dub"],
                                    inicio_ref=self.analysis["inicio_ref"])
            except ValueError:
                self._selected_ops = self._default_selection(self.analysis)
                self._show_message("aviso", tr("popup_aviso"), tr("trechos_plano_invalido"))
            if len(self._selected_ops) < len(self.analysis["ops"]):
                self._begin_replan(set(self._selected_ops), after_review=True)
            else:
                self._show_report()
        self._update_buttons()

    def _unique_output(self, extension: str) -> str:
        try:
            directory = str(sync_output_directory_for(self.video_path))
        except OutputDirectoryError as exc:
            if self._show_output_disk_full(exc, extension):
                return ""
            directory = ""
        if not directory or not os.access(directory, os.W_OK):
            directory = QFileDialog.getExistingDirectory(self.window(), tr("btn_escolher_pasta"))
            if not directory:
                return ""
            try:
                directory = str(sync_output_directory(directory))
            except OutputDirectoryError as exc:
                if not self._show_output_disk_full(exc, extension):
                    self._show_message("aviso", tr("output_folder_error_title"), str(exc))
                return ""
        stem = os.path.splitext(os.path.basename(self.video_path))[0]
        name = f"{stem}_sync"
        path = os.path.join(directory, name + extension)
        if self.output_path_resolver is not None:
            return self.output_path_resolver(path) or ""
        number = 2
        while os.path.exists(path):
            path = os.path.join(directory, f"{name} ({number}){extension}")
            number += 1
        return path

    def _show_output_disk_full(self, error, extension):
        failure = export_disk_full(error)
        if failure is None:
            return False
        if self.technical_log_cb is not None:
            self.technical_log_cb(f"[QUEBRAS] Falha ao preparar a pasta de saída - {failure}")
        self._show_message("erro", tr("export_disk_full_title"), failure.notice(audio_only=extension != ".mkv"))
        return True

    def _corrigir(self, audio_only: bool, mode: str = None):
        if not audio_only and not self.reference_has_video:
            return
        if self.analysis and self.analysis.get("diagnostico",{}).get("requires_speed_correction"):
            self._show_message("aviso",tr("popup_aviso"),tr("seam_speed_first").format(
                factor=f'{self.analysis["diagnostico"]["speed_factor"]:.9f}'))
            return
        if (self._busy() or self._review is not None or self._checkpoint_review is not None
                or not self.analysis or not (self.analysis["ops"] or self.analysis.get("initial_move_ms")
                                             or self.analysis.get("initial_sync_applied")
                                             or self.analysis.get("constant_offset_review"))):
            return
        new_attempt = mode is None
        try:
            trechos_aplicados, ops_aplicadas, _, saltos = st.plano_selecionado(
                self.analysis["trechos"], self.analysis["ops"], self._selected_ops,
                self.analysis["dur_dub"], self._cut_overrides, inicio_ref=self.analysis["inicio_ref"])
        except ValueError as error:
            self._show_message("aviso", tr("popup_aviso"), str(error))
            return
        if mode is None:
            if self.choose_mode_cb is None:
                return
            mode = self.choose_mode_cb()
        if mode not in {"copy", "reencode"}:
            return
        source_props = AudioSyncWorker._probe_props(self.dub_path, self.dub_idx)
        if not source_props:
            self._show_message("aviso", tr("popup_aviso"), _as_tr(
                "falha_props", "Não foi possível ler as propriedades de áudio do arquivo dublado."))
            return
        moves = self.analysis.get("audio_moves", ())
        initial_move_ms = self.analysis.get("initial_move_ms", 0)
        if (moves or initial_move_ms) and mode == "copy":
            if self.confirm_recode_cb is None or not self.confirm_recode_cb(preview_text("move_audio_reencode")):
                return
            mode = "reencode"
        strategy = emenda_copia.estrategia(source_props, self.dub_path) if mode == "copy" else None
        if mode == "copy" and strategy is None:
            if self.confirm_recode_cb is None or not self.confirm_recode_cb(
                    tr("segmentada_copia_indisponivel")):
                return
            mode = "reencode"
        use_mkvtoolnix = not audio_only and mth.uso_mkvtoolnix_habilitado()
        if not audio_only:
            if use_mkvtoolnix:
                validation = mth.validar_mkvmerge_configurado()
                if not validation.valid:
                    self._show_message("aviso", tr("popup_aviso"),
                                       validation.error or tr("segmentada_mkv_falta"))
                    return
            extension = ".mkv"
        else:
            try:
                extension = (strategy["out_ext"] if mode == "copy" else
                             st.parametros_saida(source_props)[1])
            except ValueError as error:
                self._show_message("aviso", tr("popup_aviso"), str(error))
                return
        output = self._unique_output(extension)
        if not output:
            return
        self._correction_started = time.monotonic()
        self.progress.show()
        self.progress.setValue(0)
        initial_count = st.separar_quebras_iniciais(trechos_aplicados, ops_aplicadas)
        offset = trechos_aplicados[initial_count]["nivel"] + self.analysis["inicio_ref"]
        worker = TrechosCorrecaoWorker(
            self.video_path, self.video_dur, self.dub_path, source_props,
            self.dub_idx, ops_aplicadas[initial_count:], offset, self.analysis["dur_dub"],
            output, self.video_idx, self.analysis["inicio_ref"],
            trechos_aplicados[initial_count:], audio_only, self.subtitle_tracks, mode,
            [self._fill_modes.get(i, "auto") for i in tuple(saltos)[initial_count:]],
            use_mkvtoolnix=use_mkvtoolnix, audio_moves=moves, initial_move_ms=initial_move_ms)
        self._correction_audio_only = audio_only
        worker.finished.connect(self._on_corrected)
        worker.copy_unavailable.connect(self._on_copy_unavailable)
        if self.log_cb:
            if new_attempt:
                _, selected_log = st.resultado(
                    self.analysis["trechos"], self.analysis["ops"],
                    self.analysis["dur"], selecionados=self._selected_ops,
                    cortes_ajustados=self._cut_overrides, modos=self._fill_modes)
                if self.log_output_cb is not None:
                    self.log_output_cb(output, selected_log)
                else:
                    self.log_cb(selected_log)
            elif self.log_output_cb is not None:
                self.log_output_cb(output, "")
            worker.log.connect(self.log_cb)
        self._start_worker(worker)

    def _on_copy_unavailable(self, reason: str):
        if self._closing:
            return
        worker = self.worker
        if worker is None:
            return
        self._workers.remove(worker)
        retire_worker(worker)
        self.worker = None
        self._update_buttons()
        if self.log_cb:
            self.log_cb(f"[{tr('segmentada_btn')}] {reason}")
        if self.confirm_recode_cb is not None and self.confirm_recode_cb(reason):
            self._corrigir(self._correction_audio_only, mode="reencode")
        else:
            self.status.setText(tr("cancelado"))
            self.progress.hide()

    def _on_corrected(self, path: str):
        if self._closing:
            return
        self.worker = None
        self.progress.setValue(100)
        self.progress.hide()
        elapsed = format_elapsed_time(
            time.monotonic() - getattr(self, "_correction_started", time.monotonic()))
        if self._unified_window is not None:
            self.status.clear()
        else:
            self.status.setText(tr("trechos_ui_concluido").format(tempo=elapsed))
        self._update_buttons()
        if self.log_cb:
            self.log_cb(f"[{tr('segmentada_btn')}] {path}")
        if self.success_cb is not None:
            self.success_cb(path)
        else:
            self._show_message("sucesso", tr("popup_sucesso"), path)

    def _on_inconclusive(self):
        if self._closing or not self._analysis_in_progress:
            return
        title = tr("analysis_inconclusive_title")
        message = tr("analysis_inconclusive_message")
        self._append_progress_line("warn", message)
        self._inconclusive_diagnosis = True
        self._analysis_in_progress = False
        self._showing_progress = False
        self.worker = None
        self.progress.hide()
        self.status.setText(title)
        if self.log_cb:
            self.log_cb(f"[{title}] {message}")
        # A atualização de estado pode fechar a janela de progresso, então a
        # decisão precisa ocorrer antes dela. Nenhuma base acústica é reaproveitada.
        if usable_durations(self.video_dur, self.dub_dur):
            confirm = self.confirm_manual_cb or (lambda: confirm_manual_analysis(self))
            if confirm() and not self._closing:
                reference_start = st.inicio_faixa(self.video_path, self.video_idx)
                dubbed_start = st.inicio_faixa(self.dub_path, self.dub_idx)
                self.analysis = segmented_manual_result(
                    self.video_dur, self.dub_dur, reference_start, dubbed_start)
                self._detected_analysis = deepcopy(self.analysis)
                if self._unified_window is not None:
                    self._unified_window.show_result()
                else:
                    self._open_checkpoint_review()
        else:
            self._show_message("aviso", title, message)
        self._update_buttons()

    def _on_error(self, message: str):
        if self._closing:
            return
        if self._analysis_in_progress:
            cancelled = message == tr("op_cancelada_usuario")
            self._append_progress_line("warn" if cancelled else "error", message)
            self._analysis_in_progress = False
        self.worker = None
        cancelled = message == tr("op_cancelada_usuario")
        disk_full = is_export_disk_full_notice(message)
        self.progress.hide()
        self.status.setText(message.splitlines()[0] if disk_full
                            else tr("cancelado" if cancelled else "falha_operacao"))
        self._update_buttons()
        if self.log_cb:
            self.log_cb(f"[{tr('segmentada_btn')}] {message}")
        if not cancelled:
            self._show_message("erro", tr("export_disk_full_title" if disk_full else "popup_erro"), message)

    def _cancelar(self):
        if self._checkpoint_review is not None:
            self._checkpoint_review.reject()
            return
        if self._review is not None:
            self._review.reject()
            return
        if self._busy():
            self.worker.cancel()
            self.status.setText(tr("op_cancelada_usuario"))

    def closeEvent(self, event):
        self._closing = True
        if isValid(self._progress_scroll_timer):
            self._progress_scroll_timer.stop()
        if self._checkpoint_review is not None:
            self._checkpoint_review.reject()
        if self._review is not None:
            self._review.reject()
        for worker in self._workers:
            retire_worker(worker, cancel=True)
        self._workers.clear()
        self.worker = None
        self.progress.hide()
        self.closed.emit()
        super().closeEvent(event)
