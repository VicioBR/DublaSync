"""Análise segmentada, revisão e geração na mesma janela."""

import html

from PySide6.QtCore import Qt, Signal
from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QDialog, QLabel, QMenu, QProgressBar, QPushButton,
    QStackedWidget, QVBoxLayout, QWidget,
)

from ui.dialogs.analysis_close import confirm_analysis_close, confirm_analysis_escape
from ui.dialogs.segmented_checkpoint_dialog import SegmentedCheckpointDialog
from ui.dialogs.segmented_analysis_panel import SegmentedAnalysisPanel
from ui.styles import configurar_barra_progresso, tema_cobalto_ativo
from ui.widgets.window_layout import (
    analysis_reference_window, configure_analysis_window, ensure_analysis_taskbar_entry,
    install_half_screen_resize,
    place_analysis_centered, set_analysis_window_title,
)
from utils import sincronia_trechos as st
from utils.audio_sync_texts import _as_tr
from utils.segmented_checkpoints import SegmentedCheckpointPlan
from utils.segmented_texts import tr
from utils.translations import tr as ui_tr


class SegmentedAnalysisDialog(QDialog):
    analysis_started = Signal()
    analysis_finished = Signal()

    def __init__(self, parent, *args, has_video=True, projects=None, **kwargs):
        super().__init__(parent)
        self.setProperty("analysisScrollbars", True)
        self._has_video = bool(has_video)
        self._projects = projects
        self.setObjectName("segmentedAnalysisWindow")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
        configure_analysis_window(self)
        flags = self.windowFlags() | Qt.WindowType.WindowMinMaxButtonsHint
        self.setWindowFlags(Qt.WindowType(flags.value & ~Qt.WindowType.WindowContextHelpButtonHint.value))
        self.is_dark = parent.is_dark
        self._closing = False
        self._analysis_on_main = False
        self._opening_layout_prepared = False
        self._analysis_positioned = False
        self.review = None
        self.sync_menu = None
        self.action_audio = None
        self.action_video = None
        self.btn_cancel = None
        self.btn_close = None
        self.set_theme(self.is_dark)
        self.progress_lbl = QLabel(self)
        self.progress_lbl.setWordWrap(True)
        self.progress_lbl.hide()
        self.progress_bar = QProgressBar(self)
        configurar_barra_progresso(self.progress_bar)
        self.progress_bar.hide()
        layout = QVBoxLayout(self)
        self.pages = QStackedWidget(self)
        layout.addWidget(self.pages, 1)
        layout.addWidget(self.progress_lbl)
        layout.addWidget(self.progress_bar)
        self.backend = SegmentedAnalysisPanel(self, *args, reference_has_video=self._has_video, **kwargs)
        self.backend._unified_window = self
        self.backend.hide()
        # O relatório de progresso existente passa a pertencer à nova janela.
        self.backend.layout().removeWidget(self.backend.report_scroll)
        self.pages.addWidget(self.backend.report_scroll)
        from ui.dialogs.analysis_help import AnalysisHelp
        from utils.shortcut_manager import ShortcutManager
        report = self.backend.report_scroll
        help_context = AnalysisHelp(report, "segmented", ShortcutManager(report))
        help_context.associate(self.backend.speed_chart, "results.speed")
        self.pages.currentChanged.connect(self._update_page_margins)
        self.backend.state_changed.connect(self._update_state)
        self.backend.closed.connect(self._backend_closed)
        self.retranslate()
        self.set_theme(self.is_dark)
        self.resize(parent.size())
        self._update_state(False, False)
        install_half_screen_resize(self)

    def _update_page_margins(self, _index):
        layout = self.layout()
        if self.review is None or self.pages.currentWidget() is not self.review:
            layout.unsetContentsMargins()
            return
        margins = layout.contentsMargins()
        margins.setTop(0)
        # A revisão tem rolagem própria, que deve alcançar a borda da janela.
        margins.setRight(0)
        layout.setContentsMargins(margins)

    def _ensure_taskbar_entry(self):
        ensure_analysis_taskbar_entry(self)

    def showEvent(self, event):
        self._ensure_taskbar_entry()
        updates_enabled = self.updatesEnabled()
        prepare = self.review is not None and not self._opening_layout_prepared
        if prepare:
            self.setUpdatesEnabled(False)
        try:
            super().showEvent(event)
            if not self._analysis_positioned and not event.spontaneous():
                self._analysis_positioned = place_analysis_centered(self)
            if prepare:
                self.review.finish_opening_layout()
                self._opening_layout_prepared = True
        finally:
            if prepare:
                self.setUpdatesEnabled(updates_enabled)

    def start_analysis(self):
        if self.backend._busy() or self._closing:
            return
        self._clear_review()
        self.hide()
        self._analysis_positioned = False
        self._analysis_on_main = True
        main_window = analysis_reference_window(self)
        self.backend.status = main_window.progress_lbl
        self.backend.progress = main_window.progress_bar
        self.analysis_started.emit()
        self.pages.setCurrentWidget(self.backend.report_scroll)
        self.backend._analisar()

    def show_result(self):
        self._clear_review()
        panel = self.backend
        if panel.analysis.get("diagnostico", {}).get("requires_speed_correction"):
            panel._show_speed_diagnosis()
            self.pages.setCurrentWidget(panel.report_scroll)
            self.show()
            self.raise_()
            self.activateWindow()
            return
        try:
            self._create_review()
            self._prepare_for_show()
            self.show()
            self.raise_()
            self.activateWindow()
        except (ValueError, OSError) as error:
            panel._set_report(html.escape(str(error)))
            self.pages.setCurrentWidget(panel.report_scroll)
            panel._show_message("aviso", ui_tr("popup_aviso"), str(error))

    def _create_review(self, state=None):
        self._opening_layout_prepared = False
        panel = self.backend
        plan = SegmentedCheckpointPlan(
            panel._detected_analysis, panel.analysis, panel._selected_ops, panel._cut_overrides)
        review = SegmentedCheckpointDialog(
            plan, self, self.is_dark, video_path=panel.video_path,
            video_idx=panel.video_idx, video_dur=panel.video_dur,
            dub_path=panel.dub_path, dub_idx=panel.dub_idx,
            dubbed_start=st.inicio_faixa(panel.dub_path, panel.dub_idx),
            fill_modes=panel._fill_modes, technical_log_cb=panel.technical_log_cb,
            confirm_callback=self._confirm_result, embedded=True, reference_fps=panel.reference_fps,
            dubbed_stream=panel.dub_stream, reference_has_video=self._has_video)
        review._auxiliary_reference = panel.auxiliary
        review._subtitle_sources = panel.subtitle_sources
        if state is not None:
            try:
                review.restore_review_state(state)
            except (ValueError, TypeError, IndexError, KeyError):
                review.reject()
                review.deleteLater()
                raise
            review._reset_review_history()
        if self._projects is not None:
            self._projects.bind_segmented(review, panel)
        # A escolha no menu mantém a mesma confirmação e validação dos ajustes.
        review.btn_ok.clicked.disconnect(review.accept)
        self.sync_menu = QMenu(review.btn_ok)
        self.action_video = self.sync_menu.addAction(ui_tr("btn_sincronizar_video"))
        self.action_audio = self.sync_menu.addAction(_as_tr("btn", "Sincronizar Áudio"))
        self.action_video.triggered.connect(lambda: self.generate(False))
        self.action_audio.triggered.connect(lambda: self.generate(True))
        review.btn_ok.setMenu(self.sync_menu)
        review.btn_ok.setText(tr("segmentada_sincronizar"))
        self.btn_close = review.btn_cancel
        self.btn_close.setText(ui_tr("btn_fechar"))
        review.selection_buttons.removeWidget(self.btn_close)
        review.selection_buttons.insertWidget(
            review.selection_buttons.indexOf(review.btn_ok), self.btn_close)
        self.btn_cancel = QPushButton(ui_tr("btn_cancelar"), review)
        self.btn_cancel.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self.backend._cancelar)
        self.btn_cancel.hide()
        review.selection_buttons.insertWidget(
            review.selection_buttons.indexOf(self.btn_close), self.btn_cancel)
        self.review = review
        review.rejected.connect(self.reject)
        self.sync_menu.aboutToShow.connect(self._update_generation_actions)
        self.pages.addWidget(review)
        self.pages.setCurrentWidget(review)
        review.audioMoveChanged.connect(self._update_generation_actions)
        from ui.dialogs.analysis_shortcuts import install_sync_shortcuts
        install_sync_shortcuts(review, self.action_video, self.action_audio, self.btn_cancel,
                               self._update_generation_actions)

    def _prepare_for_show(self):
        self.btn_cancel.hide()
        self._update_generation_actions()
        self.progress_lbl.clear()
        self.progress_lbl.hide()
        self.ensurePolished()
        self.layout().activate()
        self.review.prepare_for_show()
        if self.isVisible() and not self.review._opening_layout_prepared:
            self.review.finish_opening_layout()
            self.review._opening_layout_prepared = True

    def _update_generation_actions(self):
        ready = (self.review is not None and not self.backend._busy()
                 and bool(self.review._selected_jump_rows() or self.review._initial_move_ms
                          or self.review._initial_sync is not None or self.review.automatic_initial_offset))
        self.action_audio.setEnabled(ready)
        self.action_video.setEnabled(ready and self._has_video)

    def _confirm_result(self, result):
        panel = self.backend
        panel.analysis, panel._cut_overrides, panel._selected_ops, panel._fill_modes = result
        panel._detected_analysis = self.review._plan.detected
        self.progress_lbl.setText(tr("segmentada_checkpoints_devolvido"))
        if panel.log_cb:
            _, log, _ = panel._build_report()
            panel.log_cb(log)
        panel._update_buttons()

    def generate(self, audio_only):
        if self.review is None or self.backend._busy() or self._closing:
            return
        if not audio_only and not self._has_video:
            return
        # A geração confirma os ajustes usando a validação existente.
        self.review.preview._pause_player()
        self.review.revised_plan = None
        self.review.accept()
        if self.review.revised_plan is not None:
            self.backend._corrigir(audio_only)

    def _update_state(self, busy, ready):
        self.progress_lbl.setVisible(bool(self.progress_lbl.text()))
        if self.action_audio is not None:
            self._update_generation_actions()
        if self.btn_cancel is not None:
            self.btn_cancel.setVisible(busy)
        if self.review is not None:
            self.review.set_running(busy)
            self.review.set_status("")
        if (self._analysis_on_main and not busy
                and not self.backend._analysis_in_progress):
            self._restore_window_progress()
            self.analysis_finished.emit()

    def _restore_window_progress(self):
        self.progress_lbl.clear()
        self.progress_lbl.hide()
        self.backend.progress.hide()
        self.backend.status = self.progress_lbl
        self.backend.progress = self.progress_bar
        self._analysis_on_main = False

    def set_theme(self, is_dark):
        self.is_dark = is_dark
        cobalt = is_dark and tema_cobalto_ativo()
        bg = "#101826" if cobalt else "#222223" if is_dark else "#fffdf8"
        fg = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        palette = self.palette()
        palette.setColor(QPalette.ColorRole.Window, QColor(bg))
        palette.setColor(QPalette.ColorRole.WindowText, QColor(fg))
        self.setPalette(palette)
        self.setAutoFillBackground(True)
        self.setStyleSheet(f"QDialog#segmentedAnalysisWindow {{background:{bg}; color:{fg};}}")
        if self.review is not None:
            self.review.set_theme(is_dark)

    def retranslate(self):
        set_analysis_window_title(self, tr("segmentada_checkpoints_titulo"),
                                  self.backend.video_path)
        if self.action_audio is not None:
            self.action_audio.setText(_as_tr("btn", "Sincronizar Áudio"))
            self.action_video.setText(ui_tr("btn_sincronizar_video"))
            self.btn_cancel.setText(ui_tr("btn_cancelar"))
            self.btn_close.setText(ui_tr("btn_fechar"))
        if self.review is not None:
            self.review._refresh_analysis_title()
            self.review.retranslate_no_breaks_banner()
            self.review._retranslate_project_menu()
            self.review.btn_ok.setText(tr("segmentada_sincronizar"))
            self.review.hint_label.setText(tr("segmentada_checkpoints_dica"))
            self.review.explanation_label.setText(tr("segmentada_checkpoints_explicacao"))
            self.review._refresh_video_cuts()
            self.review._smart_refresh_display()
        elif self.backend.analysis and not self.backend._analysis_in_progress:
            if self.backend.analysis.get("manual_review"):
                return
            if self.backend.analysis.get("diagnostico", {}).get("requires_speed_correction"):
                self.backend._show_speed_diagnosis()
            else:
                self.backend._set_report(html.escape(st.sem_saltos(self.backend.analysis["trechos"][0]["nivel"])))

    def _clear_review(self):
        if self.review is not None:
            review, self.review = self.review, None
            self.sync_menu = None
            self.action_audio = self.action_video = None
            self.btn_cancel = self.btn_close = None
            review.rejected.disconnect(self.reject)
            self.pages.removeWidget(review)
            review.reject()
            review.deleteLater()

    def _backend_closed(self):
        if not self._closing:
            self.reject()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            if self.review is not None:
                if self.review._cancel_smart_sync():
                    event.accept()
                    return
                if self.review._cancel_drag_on_escape(event):
                    return
                if self.isFullScreen():
                    self.review.preview._toggle_fullscreen()
                    event.accept()
                    return
            confirm_analysis_escape(self, self.review, event)
            return
        super().keyPressEvent(event)

    def closeEvent(self, event):
        if not self._closing and not confirm_analysis_close(self, self.review):
            event.ignore()
            return
        super().closeEvent(event)

    def done(self, result):
        if self._closing:
            return
        self._closing = True
        if self._analysis_on_main:
            self._restore_window_progress()
        self._clear_review()
        if not self.backend._closing:
            self.backend.close()
        super().done(result)
