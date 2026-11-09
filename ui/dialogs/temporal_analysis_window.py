"""Seleção dos checkpoints e refinamento na mesma janela, com um único player."""

import math

from PySide6.QtCore import QEvent, QObject, QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractItemView, QAbstractSlider, QAbstractSpinBox,
    QApplication, QComboBox, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QFrame, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
    QSplitterHandle, QStyleOptionViewItem, QTableWidgetItem, QToolButton,
    QVBoxLayout, QWidget,
)

from ui.dialogs.temporal_analysis_dialogs import TemporalPointSelectionDialog, _parse_jump_text, _parse_time_text
from ui.dialogs.video_refinement import VideoRefinementDialog
from ui.styles import tema_cobalto_ativo
from ui.widgets.growing_splitter import GrowingSplitter
from ui.widgets.activity_scroll_area import ActivityScrollArea
from ui.widgets.compact_preview import CollapsibleSection, CompactPreviewLayout
from ui.widgets.preview_interval_controls import PreviewIntervalControls
from ui.widgets.theme_chevron_button import ThemeChevronMenuButton, ThemeChevronToolButton
from ui.widgets.window_layout import unify_analysis_horizontal_scroll
from utils.media_preview_texts import preview_text as _t
from utils.number_format import format_milliseconds
from utils.temporal_diagnostics import TemporalFreezeMonitor


class _ClickSelectionDelegate(QStyledItemDelegate):
    """Mostra o foco da célula somente após um clique na tabela."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.suppress_selection_highlight = False

    def paint(self, painter, option, index):
        clean_option = QStyleOptionViewItem(option)
        clean_option.state &= ~QStyle.StateFlag.State_MouseOver
        if self.suppress_selection_highlight:
            clean_option.state &= ~(
                QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_HasFocus
            )
        elif not self.parent().property("clickSelectionVisible"):
            clean_option.state &= ~QStyle.StateFlag.State_HasFocus
        foreground = index.data(Qt.ItemDataRole.ForegroundRole)
        if (index.column() in (2, self.parent().property("correctionColumn"))
                and clean_option.state & QStyle.StateFlag.State_Selected
                and isinstance(foreground, QBrush) and foreground.style() != Qt.BrushStyle.NoBrush):
            self.initStyleOption(clean_option, index)
            widget = clean_option.widget
            style = widget.style() if widget else QApplication.style()
            text_rect = style.subElementRect(QStyle.SubElement.SE_ItemViewItemText, clean_option, widget)
            margin = style.pixelMetric(QStyle.PixelMetric.PM_FocusFrameHMargin, clean_option, widget) + 1
            text_rect.adjust(margin, 0, -margin, 0)
            text = clean_option.fontMetrics.elidedText(
                clean_option.text, clean_option.textElideMode, max(0, text_rect.width())
            )
            clean_option.text = ""
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, clean_option, painter, widget)
            painter.save()
            painter.setFont(clean_option.font)
            painter.setPen(foreground.color())
            painter.drawText(text_rect, clean_option.displayAlignment, text)
            painter.restore()
            return
        super().paint(painter, clean_option, index)


class _OutsideTableClickFilter(QObject):
    """Remove o destaque da tabela ao clicar no fundo vazio."""

    def eventFilter(self, watched, event):
        if (event.type() not in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                or not isinstance(watched, QWidget)):
            return False
        dialog = self.parent()
        if watched is not dialog and not dialog.isAncestorOf(watched):
            return False
        position = dialog.mapFromGlobal(event.globalPosition().toPoint())
        target = dialog.childAt(position) or watched
        controls = (QAbstractButton, QAbstractSlider, QAbstractSpinBox,
                    QComboBox, QLineEdit, QSplitterHandle)
        protected = (dialog.table, dialog.preview.video_stack,
                     dialog.preview.wave_tracks_panel, dialog.preview.wave_footer)
        for origin in (watched, target):
            widget = origin
            while widget is not None and widget is not dialog:
                if (widget in protected or isinstance(widget, controls)
                        or isinstance(widget, QLabel) and widget.text()):
                    return False
                widget = widget.parentWidget()
        dialog._hide_table_selection()
        return False


class UnifiedTemporalPointDialog(TemporalPointSelectionDialog):
    COLUMN_SETTINGS_KEY = "segmented_preview/table_columns/temporal"

    def __init__(self, transitions, dubbed_dur, parent=None, is_dark=True, *,
                 file_path, audio_index, point_context, dubbed_path=None,
                 dubbed_audio_index=0, fixed_compact_mode=True,
                 preview_class=VideoRefinementDialog, **kwargs):
        self._preview_controls = None
        self._preview_intervals = {}
        self._fixed_compact_mode = bool(fixed_compact_mode)
        super().__init__(transitions, dubbed_dur, parent, is_dark, **kwargs)
        self.setWindowTitle(_t("unified_title"))
        flags = self.windowFlags() | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowMinimizeButtonHint
        if not self._embedded:
            self.setWindowFlags(Qt.WindowType(flags.value & ~Qt.WindowType.WindowContextHelpButtonHint.value))
        self._point_context = point_context
        self._active_row = 0 if transitions else -1
        self._changing_row = False
        self._updating_table = False
        self._requesting_point = False
        self._point_request_row = None
        self._initial_sizes_set = False
        self._opening_layout_prepared = False
        self._preparing_initial_layout = False
        self._automatic_workspace_size = True
        self._workspace_fit_pending = False
        self._workspace_fit_timer = QTimer(self)
        self._workspace_fit_timer.setSingleShot(True)
        self._workspace_fit_timer.timeout.connect(self._fit_workspace_to_window)
        self._workspace_height_timer = QTimer(self)
        self._workspace_height_timer.setSingleShot(True)
        self._workspace_height_timer.timeout.connect(self._update_workspace_height)
        self._footer_margins_timer = QTimer(self)
        self._footer_margins_timer.setSingleShot(True)
        self._footer_margins_timer.timeout.connect(self._update_footer_margins)
        self._analysis_only = False
        self._outside_table_click_filter = _OutsideTableClickFilter(self)

        layout = self.layout()
        self.no_breaks_banner = QFrame(self)
        self.no_breaks_banner.setObjectName("temporalNoBreaksBanner")
        self.no_breaks_banner.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.no_breaks_banner.setStyleSheet(
            "QFrame#temporalNoBreaksBanner {background:#123d2c; border:1px solid #35865c;"
            "border-left:5px solid #65d497; border-radius:8px;}"
            "QLabel {background:transparent; border:none; color:#f1fff6;}")
        banner_layout = QVBoxLayout(self.no_breaks_banner)
        banner_layout.setContentsMargins(18, 14, 18, 14)
        banner_layout.setSpacing(6)
        self.no_breaks_title = QLabel(_t("no_breaks_title"), self.no_breaks_banner)
        self.no_breaks_title.setWordWrap(True)
        self.no_breaks_title.setStyleSheet("font-size:20px; font-weight:bold;")
        self.no_breaks_detail = QLabel(_t("no_breaks_detail"), self.no_breaks_banner)
        self.no_breaks_detail.setWordWrap(True)
        self.no_breaks_detail.setStyleSheet("font-size:13px;")
        banner_layout.addWidget(self.no_breaks_title)
        banner_layout.addWidget(self.no_breaks_detail)
        layout.insertWidget(0, self.no_breaks_banner)
        self.no_breaks_banner.hide()
        self.explanation_label.hide()
        self.hint_label.hide()
        layout.removeWidget(self.table)
        layout.removeWidget(self.footer_scroll)
        self.btn_help = QPushButton(_t("help"))
        self.btn_help.clicked.connect(self._show_help)

        base = 0.0
        initial_time = 0.0
        if transitions:
            initial_time = self._original_video_times[0]
            try:
                base = self._point_context(self, 0)["base"]
            except (ValueError, TypeError, IndexError):
                # Um salto ainda inválido continua disponível para edição.
                base = initial_time - self._original_audio_cuts[0]
        self.preview = preview_class(
            file_path, initial_time, self._guide_dur, audio_index,
            to_audio_cut=lambda time: time - base,
            validate_cut=lambda cut: (
                self._validate_cut(self, self._active_row, cut)
                if self.table.rowCount() else None),
            parent=self, is_dark=is_dark, dubbed_path=dubbed_path,
            dubbed_audio_index=dubbed_audio_index, dubbed_duration=dubbed_dur,
            embedded=True,
        )
        self._video_refinement = self.preview
        self._freeze_monitor = TemporalFreezeMonitor(self)
        self.preview.btn_use.setText(_t("update_point"))
        self.preview.btn_use.clicked.disconnect(self.preview._use_point)
        self.preview.btn_use.clicked.connect(self._request_current_point)
        self.preview.pointSelected.connect(self._store_preview_point)
        self.preview.selectionEdited.connect(self._cancel_point_request)

        self.workspace_splitter = GrowingSplitter()
        self.workspace_splitter.setObjectName("checkpointWorkspaceSplitter")
        self.workspace_splitter.setChildrenCollapsible(False)
        self.workspace_splitter.setHandleWidth(8)
        self.workspace_splitter.addWidget(self.preview)
        self.points_panel = QWidget()
        self.points_panel.setObjectName("checkpointPointsPanel")
        self.points_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        points_layout = QVBoxLayout(self.points_panel)
        points_layout.setContentsMargins(0, 0, 0, 0)
        # A alça termina no gráfico; tempos e comandos ficam abaixo dela.
        self.preview.layout().removeWidget(self.preview.control_panel)
        points_layout.addWidget(self.preview.control_panel)
        self.preview._update_minimum_size()
        panel_header = QHBoxLayout()
        self._points_header_layout = panel_header
        content_margin = VideoRefinementDialog.CONTENT_MARGIN
        panel_header.setContentsMargins(content_margin, 0, content_margin, 0)
        self.btn_points = ThemeChevronToolButton()
        self.btn_points.setText(f"{_t('compact_points')} ({self.table.rowCount()})")
        self.btn_points.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_points.setArrowType(Qt.ArrowType.DownArrow)
        self.btn_points.setCheckable(True)
        self.btn_points.setChecked(True)
        self.btn_points.setToolTip(_t("points_toggle_tip"))
        self.btn_points.toggled.connect(self._toggle_points)
        panel_header.addWidget(self.btn_points)
        self.initial_delay = QLabel()
        self.initial_delay.setObjectName("checkpointInitialDelay")
        self.initial_delay.hide()
        panel_header.addWidget(self.initial_delay)
        panel_header.addStretch()
        self.points_count = QLabel()
        panel_header.addWidget(self.points_count)
        points_layout.addLayout(panel_header)

        self.table.setObjectName("unifiedCheckpointTable")
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.DoubleClicked)
        self.table.setMouseTracking(True)
        self.table.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self.table.setProperty("clickSelectionVisible", False)
        self._table_highlight_delegate = _ClickSelectionDelegate(self.table)
        self.table.setItemDelegate(self._table_highlight_delegate)
        self.table.selectionModel().selectionChanged.connect(self._clear_automatic_table_selection)
        self.table.selectionModel().selectionChanged.connect(self._update_use_button_availability)
        self._update_use_button_availability()
        # A numeração é uma coluna visual extra; os índices usados pelo cálculo
        # e pela edição existentes continuam os mesmos.
        self.table.setColumnCount(6)
        self.table.horizontalHeaderItem(0).setText("#")
        self._checkbox_delegate.center_checkboxes = True
        self.table.setHorizontalHeaderItem(5, QTableWidgetItem(_t("checkpoint_number")))
        for row in range(self.table.rowCount()):
            number = QTableWidgetItem(str(row + 1))
            number.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            number.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
            number.setToolTip(_t("checkpoint_seek_tip"))
            self.table.setItem(row, 5, number)
            for column in range(5):
                item = self.table.item(row, column)
                if item.flags() & Qt.ItemFlag.ItemIsEnabled:
                    item.setFlags(item.flags() | Qt.ItemFlag.ItemIsSelectable)
        header = self.table.horizontalHeader()
        header.moveSection(header.visualIndex(5), 1)
        header.setStretchLastSection(False)
        for column in (0, 4):
            self.table.horizontalHeaderItem(column).setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self._fitting_columns.configure(fixed_columns=(0, 5), settings_key=self.COLUMN_SETTINGS_KEY)
        table_layout = QVBoxLayout()
        table_layout.setContentsMargins(content_margin, 0, content_margin, 0)
        table_layout.addWidget(self.table)
        points_layout.addLayout(table_layout, 1)
        self.workspace_splitter.addWidget(self.points_panel)
        self.workspace_splitter.setStretchFactor(0, 4)
        self.workspace_splitter.setStretchFactor(1, 1)
        self.workspace_splitter.handle(1).setCursor(Qt.CursorShape.SplitVCursor)
        self.workspace_splitter.handle(1).setToolTip(_t("resize_lower_waveform"))
        self.preview.preview_splitter.sectionHeightRequested.connect(self._resize_video)
        self.workspace_splitter.sectionHeightRequested.connect(self._resize_waveform)
        tracks = self.preview.dual_waveform.splitter
        tracks.handle(1).setToolTip(_t("resize_upper_waveform"))
        tracks.sectionHeightRequested.connect(self._resize_waveform_lane)
        self.preview.show_waveform.toggled.connect(self._update_workspace_height)
        self.workspace_scroll = ActivityScrollArea()
        self.preview.waveform.setProperty("checkpointLocalWheel", True)
        self.workspace_scroll.setObjectName("checkpointWorkspaceScroll")
        self.workspace_scroll.viewport().setObjectName("checkpointWorkspaceViewport")
        self.workspace_scroll.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.workspace_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.workspace_scroll.setWidgetResizable(True)
        self.workspace_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.workspace_scroll.setWidget(self.workspace_splitter)
        self.workspace_scroll.viewport().installEventFilter(self)
        self.workspace_scroll.verticalScrollBar().valueChanged.connect(self.preview._hide_timeline_preview)
        self.points_panel.installEventFilter(self)
        self.table.viewport().installEventFilter(self)
        layout.addWidget(self.workspace_scroll, 1)
        self.selection_buttons.insertWidget(0, self.btn_help)
        self.selection_buttons.insertStretch(1, 1)
        self.btn_restore_point = QPushButton(_t("restore_point"))
        self.btn_restore_point.clicked.connect(self._restore_selected_point)
        self.selection_buttons.insertWidget(
            self.selection_buttons.indexOf(self.btn_restore), self.btn_restore_point)
        self._update_use_button_availability()
        layout.addWidget(self.footer_scroll)
        unify_analysis_horizontal_scroll(self)
        self._update_footer_margins()
        self.btn_ok.setText(_t("confirm_points"))

        self.set_theme(is_dark)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)
        self.table.ensurePolished()
        self._update_table_height()
        self.table.currentCellChanged.connect(self._on_current_cell_changed)
        self.table.itemChanged.connect(self._on_table_changed)
        self._update_points_count()
        if transitions:
            self._select_table_row(0)
        if hasattr(parent, "theme_changed"):
            parent.theme_changed.connect(self.set_theme)
        self._setup_compact_mode()
        if hasattr(self.preview, "plan_changed"):
            controls = PreviewIntervalControls(self)
            self._preview_controls = controls
            self.preview_start, self.preview_end = controls.start, controls.end
            self.btn_preview_interval = controls.button
            self.preview_separator = controls.separator
            self._control_separators = controls.separators
            self._points_header_layout.insertWidget(
                self._points_header_layout.indexOf(self.initial_delay) + 1, controls)
        self._apply_initial_window_size()
        self._reset_review_history()

    def _preview_interval_center(self, row):
        return self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))

    def _load_preview_interval(self, row, center=None):
        if self._preview_controls is not None:
            self._preview_controls.load(row, center)

    def preview_interval(self):
        return self._preview_controls.interval()

    def _preview_interval_edited(self, *args):
        if self._preview_controls is not None:
            self._preview_controls.edited()

    def _notify_preview_plan_changed(self, *, moved_splice=None):
        if hasattr(self.preview, "plan_changed"):
            if moved_splice is None:
                self.preview.plan_changed()
            else:
                self.preview.plan_changed(moved_splice=moved_splice)

    def _apply_initial_window_size(self):
        """Usa o tamanho e a posição da janela principal em modo normal."""
        parent = self.parentWidget()
        main_window = parent.window() if parent is not None else None
        initial_size = main_window.size() if main_window is not None else QSize(900, 750)
        self._initial_window_position = (main_window.frameGeometry().topLeft()
                                         if main_window is not None else None)
        self._initial_position_is_client = False
        if main_window is not None and (main_window.isMaximized() or main_window.isFullScreen()):
            restored = main_window.normalGeometry()
            if restored.isValid():
                initial_size = restored.size()
                self._initial_window_position = restored.topLeft()
                self._initial_position_is_client = True
        self.setWindowState(Qt.WindowState.WindowNoState)
        self.resize(initial_size)
        if self._initial_window_position is not None:
            self._fit_initial_window_to_screen()

    def _fit_initial_window_to_screen(self):
        """Preserva a referência do pai e corrige apenas bordas fora da tela."""
        parent = self.parentWidget()
        main_window = parent.window() if parent is not None else None
        screen = main_window.screen() if main_window is not None else self.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        frame = self.frameGeometry()
        frame_width = max(0, frame.width() - self.width())
        frame_height = max(0, frame.height() - self.height())
        self.resize(min(self.width(), max(1, available.width() - frame_width)),
                    min(self.height(), max(1, available.height() - frame_height)))
        frame = self.frameGeometry()
        position = self._initial_window_position
        if position is None:
            position = frame.topLeft()
        elif self._initial_position_is_client:
            position = position - (self.geometry().topLeft() - frame.topLeft())
        self.move(max(available.left(), min(position.x(), available.right() - frame.width() + 1)),
                  max(available.top(), min(position.y(), available.bottom() - frame.height() + 1)))

    def _setup_compact_mode(self):
        self.compact_audio_controls = QWidget(self.preview.wave_panel)
        self.compact_audio_controls.setObjectName("checkpointCompactAudioControls")
        self.compact_audio_controls.hide()
        self.compact_layout = CompactPreviewLayout(
            self.preview, complete_option=True, compact_audio_controls=self.compact_audio_controls,
            fixed_compact=self._fixed_compact_mode)
        self.complete_mode = self.compact_layout.checkbox
        self.selection_buttons.insertWidget(0, self.complete_mode)
        self.compact_restore = ThemeChevronMenuButton(self)
        self.compact_restore.setObjectName("compactRestoreMenu")
        self.compact_restore.setText(_t("restore_menu"))
        self.compact_restore.setFixedHeight(28)
        self.compact_restore.setStyleSheet(
            "QToolButton#compactRestoreMenu {padding-right:13px;}"
            "QToolButton#compactRestoreMenu::menu-indicator {subcontrol-origin:padding; "
            "subcontrol-position:center right; right:5px; width:10px; height:10px; image:none;}"
        )
        self.compact_restore.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        menu = QMenu(self.compact_restore)
        self._restore_current_action = menu.addAction(_t("restore_current"))
        self._restore_current_action.triggered.connect(self.btn_restore_point.click)
        self._restore_all_action = menu.addAction(_t("restore_all"))
        self._restore_all_action.triggered.connect(self.btn_restore.click)
        menu.addSeparator()
        self._toggle_all_action = menu.addAction(self.btn_toggle_all.text())
        self._toggle_all_action.triggered.connect(self.btn_toggle_all.click)
        menu.aboutToShow.connect(self._refresh_compact_restore)
        self.compact_restore.setMenu(menu)
        self.selection_buttons.insertWidget(
            self.selection_buttons.indexOf(self.btn_help) + 1, self.compact_restore)
        self.compact_restore.hide()
        self._complete_use_text = self.preview.btn_use.text()
        self.compact_layout.modeChanged.connect(self._set_compact_presentation)
        self.compact_layout.layoutChanged.connect(self._update_workspace_height)
        self.compact_layout.apply_saved_mode(default_compact=True)
        if self._fixed_compact_mode:
            self.selection_buttons.removeWidget(self.complete_mode)

    def _refresh_compact_restore(self):
        self._restore_current_action.setEnabled(self.btn_restore_point.isEnabled())
        self._restore_all_action.setEnabled(self.btn_restore.isEnabled())
        self._toggle_all_action.setEnabled(self.btn_toggle_all.isEnabled())
        self._toggle_all_action.setText(self.btn_toggle_all.text())

    def _set_compact_presentation(self, compact):
        if self._analysis_only:
            return
        for button in (self.btn_restore_point, self.btn_restore, self.btn_toggle_all):
            button.setVisible(not compact)
        self.compact_restore.setVisible(compact)
        self.preview.btn_use.setText(self._complete_use_text)
        self.points_count.setVisible(not compact)
        if self.analysis_panel is not None:
            self._set_analysis_compact(compact)
        self._update_workspace_height()

    def _set_analysis_compact(self, compact):
        if self._analysis_only:
            return
        panel = self.analysis_panel
        if compact:
            self._complete_chart_expanded = panel.btn_chart.isChecked()
            self._analysis_layout.removeWidget(panel)
            self.compact_analysis.body.layout().addWidget(panel)
            panel.btn_chart.hide()
            panel.btn_chart.setChecked(True)
            self.compact_analysis.show()
        else:
            self.compact_analysis.body.layout().removeWidget(panel)
            self._analysis_layout.addWidget(panel)
            panel.btn_chart.show()
            panel.btn_chart.setChecked(self._complete_chart_expanded)
            self.compact_analysis.hide()
        panel.show()

    def set_theme(self, is_dark: bool):
        """Sincroniza a apresentação de toda a janela, inclusive o painel movido."""
        self._is_dark = bool(is_dark)
        self.preview.set_theme(is_dark)
        self.workspace_splitter.set_theme(is_dark)
        cobalt = is_dark and tema_cobalto_ativo()
        if self.analysis_panel is not None:
            self.analysis_panel.set_theme(is_dark)
        field = "#182233" if cobalt else "#1e1e1e" if is_dark else "#ffffff"
        fg = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        header_bg = "#243247" if cobalt else "#343434" if is_dark else "#eee5d3"
        border = "#40536b" if cobalt else "#555047" if is_dark else "#cbbfa8"
        highlight = "#304560" if cobalt else "#4b4028" if is_dark else "#f3dfaf"
        bg = self.preview._theme_colors["bg"]
        self.setStyleSheet(self.preview.styleSheet() +
            f"QWidget#checkpointPointsPanel, QWidget#previewCompactAnalysis, "
            f"QWidget#temporalAnalysisOnly {{background:{bg};}}"
            f"QScrollArea#checkpointWorkspaceScroll, QWidget#checkpointWorkspaceViewport, "
            f"QScrollArea#checkpointHorizontalScroll, QWidget#checkpointHorizontalViewport, "
            f"QWidget#checkpointHorizontalContent, "
            f"QScrollArea#horizontalControlsScroll, QWidget#horizontalControlsViewport, "
            f"QWidget#horizontalControlsContent, "
            f"QSplitter#checkpointWorkspaceSplitter {{background:{bg}; border:none;}}"
            f"QTableWidget#unifiedCheckpointTable {{background:{field}; color:{fg}; gridline-color:{border};"
            f"selection-background-color:{highlight}; selection-color:{fg}; border:1px solid {border};}}"
            f"QTableWidget#unifiedCheckpointTable::item:selected {{background:{highlight}; color:{fg};}}"
            f"QTableWidget#unifiedCheckpointTable QHeaderView {{background:{header_bg};}}"
            f"QHeaderView::section {{background:{header_bg}; color:{fg}; padding:2px 5px; border:1px solid {border};}}"
            f"QToolButton {{background:{field}; color:{fg}; padding:5px; border:1px solid {border}; border-radius:4px;}}"
            f"QToolButton:checked {{background:{field};}} QToolButton:hover {{background:{header_bg};}}")
        dica_color = "#f1c40f" if is_dark else "#005999"
        self.hint_label.setStyleSheet(f"font-size: 12px; color: {dica_color}; margin-bottom: 10px;")
        self._default_fg = QBrush(QColor(fg))
        with QSignalBlocker(self.table):
            for row in range(self.table.rowCount()):
                for column in range(self.table.columnCount()):
                    item = self.table.item(row, column)
                    if item is not None:
                        item.setForeground(self._default_fg)
                self._check_item_color(self.table.item(row, 2))
                self._check_item_color(self.table.item(row, self.table.property("correctionColumn")))
        self.table.viewport().update()
        banner_fg = fg if cobalt else "#f1fff6"
        self.no_breaks_banner.setStyleSheet(
            "QFrame#temporalNoBreaksBanner {background:#123d2c; border:1px solid #35865c;"
            "border-left:5px solid #65d497; border-radius:8px;}"
            f"QLabel {{background:transparent; border:none; color:{banner_fg};}}")
        if self._preview_controls is not None:
            self._preview_controls.set_theme()

    def attach_analysis(self, result):
        if not self.table.rowCount():
            base = float(result.get("first_offset", 0.0))
            self.preview.set_cut_mapping(
                lambda time: time - base, lambda cut: None)
        self.initial_delay.setText(_t("initial_delay", value=format_milliseconds(
            result.get("first_offset", 0.0) * 1000, always_sign=True)))
        self.initial_delay.show()
        panel = self._create_analysis_panel(result)
        no_breaks = bool(result.get("ok", False) and not result.get("transitions", []))
        self.no_breaks_banner.setVisible(no_breaks)
        if no_breaks:
            self.set_status("")
            self._show_analysis_only(panel)
            return
        panel.btn_chart.setChecked(False)
        content_margin = VideoRefinementDialog.CONTENT_MARGIN
        panel_layout = QVBoxLayout()
        panel_layout.setContentsMargins(content_margin, 0, content_margin, 0)
        panel_layout.addWidget(panel)
        self._analysis_layout = panel_layout
        self.points_panel.layout().addLayout(panel_layout)
        self.lbl_operation_status.setContentsMargins(content_margin, 0, content_margin, 0)
        panel.layoutChanged.connect(self._update_workspace_height)
        self.compact_analysis = CollapsibleSection(_t("analysis_title"), self.points_panel)
        self.compact_analysis.setObjectName("previewCompactAnalysis")
        self.compact_analysis.layout().setContentsMargins(content_margin, 0, content_margin, 0)
        analysis_body = QVBoxLayout(self.compact_analysis.body)
        analysis_body.setContentsMargins(0, 0, 0, 0)
        self.points_panel.layout().addWidget(self.compact_analysis)
        self.compact_analysis.hide()
        self.compact_analysis.layoutChanged.connect(self._update_workspace_height)
        if self.compact_layout.enabled:
            self._set_analysis_compact(True)
        self._update_workspace_height()
        self._queue_workspace_fit()

    def _show_analysis_only(self, panel):
        """Apresenta as mesmas medições sem o player quando não há quebras."""
        self._analysis_only = True
        self.preview._pause_player()
        # takeWidget preserva o player e seu ciclo de encerramento existentes.
        workspace = self.workspace_scroll.takeWidget()
        workspace.setParent(self)
        workspace.hide()
        content = QWidget()
        content.setObjectName("temporalAnalysisOnly")
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(VideoRefinementDialog.CONTENT_MARGIN, 0,
                                         VideoRefinementDialog.CONTENT_MARGIN, 0)
        content_layout.addWidget(self.initial_delay)
        content_layout.addWidget(panel, 1)
        panel.btn_chart.setChecked(True)
        panel.btn_chart.hide()
        panel.chart_body.show()
        panel.chart.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        panel.layout().setStretch(panel.layout().indexOf(panel.chart_body), 1)
        self.workspace_scroll.setWidget(content)
        for button in (self.complete_mode, self.compact_restore, self.btn_restore_point,
                       self.btn_restore, self.btn_toggle_all):
            button.hide()
        self._update_workspace_height()
        self.layout().activate()
        screen = self.screen()
        available = screen.availableGeometry() if screen else None
        self.resize(min(780, available.width() - 24) if available else 780,
                    min(560, available.height() - 48) if available else 560)

    def set_running(self, running):
        super().set_running(running)
        self.preview.setEnabled(not running)
        self.preview.control_panel.setEnabled(not running)
        if self._preview_controls is not None:
            self._preview_controls.setEnabled(not running)
        self.compact_audio_controls.setEnabled(not running)
        if running:
            self.preview.player.pause()
        else:
            self._update_use_button_availability()

    def showEvent(self, event):
        updates_enabled = self.updatesEnabled()
        prepare = not self._opening_layout_prepared
        if prepare:
            self.setUpdatesEnabled(False)
        try:
            super().showEvent(event)
            if prepare:
                if not self._initial_sizes_set:
                    self.prepare_for_show()
                self.finish_opening_layout()
                self._opening_layout_prepared = True
        finally:
            if prepare:
                self.setUpdatesEnabled(updates_enabled)
        if hasattr(self, "_freeze_monitor"):
            self._freeze_monitor.start()
        QApplication.instance().installEventFilter(self._outside_table_click_filter)

    def prepare_for_show(self):
        """Finaliza a apresentação antes da primeira pintura da janela."""
        self.ensurePolished()
        self._initial_sizes_set = True
        self.layout().activate()
        self._update_table_height()
        if self.isWindow():
            self._fit_initial_window_to_screen()
        self._fit_workspace_to_window(allow_hidden=True)
        self._fitting_columns.fit(allow_hidden=True)
        self.workspace_scroll.verticalScrollBar().setValue(0)
        self.workspace_scroll.setFocus(Qt.FocusReason.OtherFocusReason)
        if not self._analysis_only:
            self.preview.prepare_initial_waveform()

    def finish_opening_layout(self):
        """Estabiliza as áreas já dimensionadas, antes da primeira pintura."""
        self._preparing_initial_layout = True
        try:
            root = self.window()
            if self.isWindow():
                self._fit_initial_window_to_screen()
            self._fitting_columns.fit(allow_hidden=True)
            previous = None
            for _ in range(6):
                if root.layout() is not None:
                    root.layout().activate()
                self.layout().activate()
                self.horizontal_workspace._fit_width()
                self.footer_scroll._fit_height()
                self._update_footer_margins()
                self._fit_workspace_to_window(allow_hidden=True)
                self._update_workspace_height()
                if root.layout() is not None:
                    root.layout().activate()
                self.layout().activate()
                self._sync_opening_scrollbars()
                state = (
                    self.footer_scroll.height(),
                    self.workspace_scroll.viewport().size(),
                    tuple(self.preview.preview_splitter.sizes()),
                    self.horizontal_workspace.horizontalScrollBar().maximum(),
                    self.workspace_scroll.verticalScrollBar().maximum(),
                )
                if state == previous:
                    break
                previous = state
            self.horizontal_workspace._width_timer.stop()
            self.footer_scroll._height_timer.stop()
            self._workspace_fit_timer.stop()
            self._workspace_height_timer.stop()
            self._footer_margins_timer.stop()
            self._workspace_fit_pending = False
        finally:
            self._preparing_initial_layout = False

    def _sync_opening_scrollbars(self):
        # O Show pode tornar a barra visível antes de aplicar o range final.
        for area in (self.workspace_scroll, self.horizontal_workspace):
            if not area.isVisible():
                continue
            for bar, policy, set_policy in (
                (area.verticalScrollBar(), area.verticalScrollBarPolicy(),
                 area.setVerticalScrollBarPolicy),
                (area.horizontalScrollBar(), area.horizontalScrollBarPolicy(),
                 area.setHorizontalScrollBarPolicy),
            ):
                needed = bar.maximum() > bar.minimum()
                if (policy == Qt.ScrollBarPolicy.ScrollBarAsNeeded
                        and bar.isVisible() != needed):
                    set_policy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn if needed
                               else Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
                    set_policy(policy)

    def _queue_workspace_fit(self):
        if (self._analysis_only or not self._initial_sizes_set or not self._automatic_workspace_size
                or self._workspace_fit_pending or self._preparing_initial_layout):
            return
        self._workspace_fit_pending = True
        self._workspace_fit_timer.start(0)

    def _fit_workspace_to_window(self, allow_hidden=False):
        self._workspace_fit_timer.stop()
        self._workspace_fit_pending = False
        if (self._analysis_only or not self._automatic_workspace_size
                or not self.isVisible() and not allow_hidden):
            return
        self.points_panel.layout().activate()
        points_height = self._points_panel_height()
        splitter = self.preview.preview_splitter
        preview_extra = max(0, self.preview.minimumHeight() - splitter.height())
        available = (self.workspace_scroll.viewport().height() - points_height
                     - self.workspace_splitter.handleWidth() - splitter.handleWidth()
                     - preview_extra)
        minimum_video = max(self.preview.video_panel.minimumHeight(),
                            self.preview.video_panel.minimumSizeHint().height())
        minimum_wave = max(self.preview.wave_region.minimumHeight(),
                           self.preview.wave_region.minimumSizeHint().height())
        if self.preview.show_waveform.isChecked():
            video_height = max(minimum_video, min(round(available * 0.6),
                                                  available - minimum_wave))
            wave_height = max(minimum_wave, available - video_height)
        else:
            wave_height = minimum_wave
            video_height = max(minimum_video, available - wave_height)
        splitter.setSizes([video_height, wave_height])
        self._update_workspace_height()

    def hideEvent(self, event):
        if hasattr(self, "_freeze_monitor"):
            self._freeze_monitor.stop()
        app = QApplication.instance()
        if app is not None and hasattr(self, "_outside_table_click_filter"):
            app.removeEventFilter(self._outside_table_click_filter)
        super().hideEvent(event)

    def _update_table_height(self, *args):
        height = (self.table.horizontalHeader().height()
                  + self.table.verticalHeader().length()
                  + self.table.frameWidth() * 2)
        if (self.table.horizontalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and self.table.horizontalScrollBar().maximum() > self.table.horizontalScrollBar().minimum()):
            height += self.table.horizontalScrollBar().sizeHint().height()
        self.table.setFixedHeight(height)
        self._update_workspace_height()

    def _points_panel_height(self):
        layout = self.points_panel.layout()
        height = layout.minimumSize().height()
        if layout.hasHeightForWidth():
            height = max(height, layout.totalHeightForWidth(self.points_panel.width()))
        # Textos com quebra de linha precisam da altura da largura atual,
        # inclusive dentro do splitter, cuja altura é definida explicitamente.
        self.points_panel.setMinimumHeight(height)
        return height

    def _update_workspace_height(self):
        if hasattr(self, "_workspace_height_timer"):
            self._workspace_height_timer.stop()
        if not hasattr(self, "workspace_scroll"):
            return
        if self._analysis_only:
            self.workspace_scroll.setMinimumWidth(0)
            return
        # Só a seção arrastada muda de altura; a rolagem absorve o crescimento.
        self.preview._update_minimum_size()
        self.workspace_splitter.setSizes([
            self.preview.minimumHeight(), self._points_panel_height()])
        self.workspace_splitter.handle(1).setEnabled(self.preview.show_waveform.isChecked())
        self.workspace_scroll.setMinimumWidth(0)

    def _resize_video(self, index, height):
        if index != 0:
            return
        self._automatic_workspace_size = False
        sizes = self.preview.preview_splitter.sizes()
        sizes[0] = height
        self.preview.preview_splitter.setSizes(sizes)
        self._update_workspace_height()

    def _resize_waveform(self, index, height):
        if index != 0:
            return
        lower = self.preview.dual_waveform.lower
        self._resize_waveform_lane(1, lower.height() + height - self.preview.height())

    def _resize_waveform_lane(self, index, height):
        if not self.preview.show_waveform.isChecked():
            return
        self._automatic_workspace_size = False
        preview_splitter = self.preview.preview_splitter
        sizes = preview_splitter.sizes()
        tracks = self.preview.dual_waveform.splitter
        track_sizes = tracks.sizes()
        previous_total = sum(track_sizes)
        track_sizes[index] = height
        tracks.setSizes(track_sizes)
        sizes[1] += sum(tracks.sizes()) - previous_total
        preview_splitter.setSizes(sizes)
        self._update_workspace_height()

    def _update_footer_margins(self):
        self._footer_margins_timer.stop()
        # O rodapé fica fora da rolagem vertical e segue a borda útil do conteúdo.
        content_margin = VideoRefinementDialog.CONTENT_MARGIN
        scrollbar_width = self.workspace_scroll.width() - self.workspace_scroll.viewport().width()
        self.selection_buttons.setContentsMargins(
            content_margin, 0, content_margin + max(0, scrollbar_width), 0)

    def eventFilter(self, watched, event):
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.RightButton):
            index = self.table.indexAt(event.position().toPoint())
            if index.isValid() and index in self.table.selectedIndexes():
                self._restore_selected_point()
                event.accept()
                return True
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton):
            index = self.table.indexAt(event.position().toPoint())
            if index.isValid():
                self.table.setProperty("clickSelectionVisible", True)
                self.table.viewport().update()
                if index.column() == 5 and index.row() == self._active_row:
                    # Uma linha já ativa também pode voltar ao tempo do checkpoint.
                    self._activate_row(index.row())
        if (hasattr(self, "workspace_scroll") and watched is self.workspace_scroll.viewport()
                and event.type() == QEvent.Type.Resize):
            if not self._preparing_initial_layout:
                self._footer_margins_timer.start(0)
            if event.size() != event.oldSize():
                self._queue_workspace_fit()
        if watched is getattr(self, "points_panel", None):
            if (event.type() == QEvent.Type.LayoutRequest
                    or event.type() == QEvent.Type.Resize
                    and event.size().width() != event.oldSize().width()):
                if not self._preparing_initial_layout:
                    self._workspace_height_timer.start(0)
        return super().eventFilter(watched, event)

    def _clear_automatic_table_selection(self, *args):
        if not self.table.property("clickSelectionVisible") and self.table.selectedIndexes():
            self.table.clearSelection()

    def _hide_table_selection(self):
        self.table.setProperty("clickSelectionVisible", False)
        self.table.clearSelection()
        self.table.viewport().update()

    def _update_use_button_availability(self, *args):
        if self.preview._closed:
            return
        selected = bool(self._review_enabled and self.table.isEnabled()
                        and self.table.selectedIndexes())
        self.preview.btn_use.setToolTip("" if selected else _t("select_point_tip"))
        self.preview.set_use_button_allowed(selected)
        if hasattr(self, "btn_restore_point"):
            self.btn_restore_point.setEnabled(selected)
            self.btn_restore_point.setToolTip(
                _t("restore_point_tip") if selected else _t("select_point_tip"))

    def _update_points_count(self):
        mark_tip = _t("checkpoint_mark_tip")
        with QSignalBlocker(self.table):
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item is not None:
                    tip = mark_tip if item.checkState() == Qt.CheckState.Unchecked else ""
                    if item.toolTip() != tip:
                        item.setToolTip(tip)
        if hasattr(self, "points_count"):
            count = sum(self.table.item(row, 0).checkState() == Qt.CheckState.Checked
                        for row in range(self.table.rowCount()))
            self.points_count.setText(_t("selected_count", count=count))

    def _select_table_row(self, row):
        self._changing_row = True
        try:
            self.table.setCurrentCell(row, 5)
            self.table.scrollToItem(self.table.item(row, 5))
            if self._initial_sizes_set and self.table.isVisible():
                rect = self.table.visualItemRect(self.table.item(row, 5))
                center = self.table.viewport().mapTo(self.workspace_splitter, rect.center())
                self.workspace_scroll.ensureVisible(center.x(), center.y(), 0, rect.height())
        finally:
            self._changing_row = False

    def _cancel_point_request(self):
        if not self._requesting_point:
            self._point_request_row = None

    def _request_current_point(self):
        if self.preview._closed or not self.table.selectedIndexes():
            return False
        # Somente o botão autoriza importar o tempo da prévia para a tabela.
        self._point_request_row = self._active_row
        self._requesting_point = True
        try:
            queued = self.preview.request_point()
        finally:
            self._requesting_point = False
        if not queued:
            self._point_request_row = None
        return queued

    def _store_preview_point(self, audio_cut, video_time):
        row = self._point_request_row
        self._point_request_row = None
        if row is None:
            return
        with self._review_edit():
            self._updating_table = True
            try:
                self.set_video_cut(row, audio_cut, video_time)
            finally:
                self._updating_table = False
            if row == self._active_row:
                self._refresh_mapping()
            if hasattr(self.preview, "confirm_audio_preview"):
                self.preview.confirm_audio_preview()

    def _on_current_cell_changed(self, row, column, previous_row, previous_column):
        if self._changing_row or row < 0 or row == self._active_row:
            return
        self._activate_row(row)

    def _refresh_mapping(self):
        if not self.table.rowCount():
            return
        try:
            context = self._point_context(self, self._active_row)
        except (ValueError, TypeError, IndexError) as error:
            message = str(error)
            self.preview._validate_cut = lambda cut: message
            self.preview._display_position()
            return
        audio_offset = context.get("after")
        if hasattr(self.preview, "audio_preview_offset_for_checkpoint"):
            audio_offset = self.preview.audio_preview_offset_for_checkpoint(context)
        self.preview.set_cut_mapping(
            lambda time: time - context["base"],
            lambda cut: self._validate_cut(self, self._active_row, cut),
            preview_audio_offset=audio_offset,
        )

    def _can_align_waveform(self, row=None):
        row = self._active_row if row is None else row
        if not 0 <= row < self.table.rowCount() or not self.table.isEnabled():
            return False
        column = self.table.property("correctionColumn")
        item = self.table.item(row, int(column) if column is not None else 3)
        return bool(item is not None and item.flags() & Qt.ItemFlag.ItemIsEditable
                    and self.table.item(row, 0).checkState() == Qt.CheckState.Checked)

    def _waveform_alignment_value(self, row=None):
        row = self._active_row if row is None else row
        if not 0 <= row < self.table.rowCount():
            return 0.0
        column = self.table.property("correctionColumn")
        item = self.table.item(row, int(column) if column is not None else 3)
        value = _parse_jump_text(item.text()) if item is not None else None
        opening = getattr(self, "_opening_corrections", {}).get(row, self._original_jumps[row])
        return 0.0 if value is None else value - opening

    def _apply_waveform_alignment(self, delta, row=None):
        """O arraste passa pelo mesmo campo, validação e histórico da edição manual."""
        row = self._active_row if row is None else row
        if not self._can_align_waveform(row):
            return
        column = self.table.property("correctionColumn")
        item = self.table.item(row, int(column) if column is not None else 3)
        current = _parse_jump_text(item.text())
        if current is None:
            return
        self.preview._pause_player()
        item.setText(f"{format_milliseconds((current + delta) * 1000.0, always_sign=True)} ms")
        self.preview.dual_waveform.refresh()

    def _waveform_cut_is_valid(self, row, cut, time):
        try:
            return 0.0 <= time <= self._guide_dur and not self._validate_cut(self, row, cut)
        except (ValueError, TypeError, IndexError):
            return False

    def _waveform_splice_move_limits(self, row, cut, time, lower, upper):
        """Encontra os limites válidos na mesma precisão da tabela de checkpoints."""
        def furthest(direction, limit):
            lo, hi = 0, math.floor(limit * 1000.0)
            if self._waveform_cut_is_valid(row, cut + direction * hi / 1000.0,
                                           time + direction * hi / 1000.0):
                return direction * hi / 1000.0
            while lo < hi:
                middle = (lo + hi + 1) // 2
                delta = direction * middle / 1000.0
                if self._waveform_cut_is_valid(row, cut + delta, time + delta):
                    lo = middle
                else:
                    hi = middle - 1
            return direction * lo / 1000.0

        return furthest(-1, -lower), furthest(1, upper)

    def _move_waveform_splice(self, row, cut, time):
        if not self._can_align_waveform(row) or not self._waveform_cut_is_valid(row, cut, time):
            return
        with self._review_edit():
            with QSignalBlocker(self.table):
                self._set_waveform_splice_cut(row, cut, time)
            if row == self._active_row:
                self._refresh_mapping()

    def _set_waveform_splice_cut(self, row, cut, time):
        self.set_video_cut(row, cut, time, moved_splice=row)

    def _activate_row(self, row):
        if not 0 <= row < self.table.rowCount():
            return
        changed_row = row != self._active_row
        self._active_row = row
        self._point_request_row = None
        self._load_preview_interval(row)
        if changed_row and hasattr(self.preview, "select_audio_preview_checkpoint"):
            self.preview.select_audio_preview_checkpoint(row)
        self._refresh_mapping()
        video_time = self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))
        if video_time is not None and 0 <= video_time <= self._guide_dur:
            self.preview.set_checkpoint(
                video_time, self.preview._to_audio_cut, self.preview._validate_cut,
                preview_audio_offset=self.preview._preview_audio_offset)
        else:
            self.preview.btn_use.setEnabled(False)
            self.preview.status.setText(_t("invalid_time"))
        self._select_table_row(row)


    def _on_table_changed(self, item):
        if self._formatting or self._updating_table or not hasattr(self, "preview") or self.preview._closed:
            return
        self._update_points_count()
        if item.column() == 3 and self._allow_manual_jump:
            self.preview._pause_player()
            if not hasattr(self.preview, "plan_changed"):
                self.preview.audio_source.setCurrentIndex(1)
            self._activate_row(item.row())
            self._notify_preview_plan_changed()
            return
        self._refresh_mapping()
        if item.column() == 2 and item.row() == self._active_row:
            self._activate_row(self._active_row)
        if item.column() in (0, 2, 3, 4):
            self._notify_preview_plan_changed()

    def set_video_cut(self, row, audio_cut, video_time, *, moved_splice=None):
        super().set_video_cut(row, audio_cut, video_time)
        if row == self._active_row:
            self._load_preview_interval(row)
        self._notify_preview_plan_changed(moved_splice=moved_splice)

    def _restore_selected_point(self):
        selected = self.table.selectedIndexes()
        if not selected or self.preview._closed:
            return
        row = selected[0].row()
        self._point_request_row = None
        self._updating_table = True
        try:
            super()._restore_point(row)
        finally:
            self._updating_table = False
        self._activate_row(row)
        self._notify_preview_plan_changed()
        self._update_use_button_availability()

    def _restore_times(self):
        self._point_request_row = None
        self._updating_table = True
        try:
            super()._restore_times()
        finally:
            self._updating_table = False
        self._activate_row(self._active_row)
        self._notify_preview_plan_changed()

    def _toggle_points(self, expanded):
        self.table.setVisible(expanded)
        self.btn_points.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self._update_workspace_height()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and not self.isActiveWindow():
            if hasattr(self, "table"):
                self._hide_table_selection()
        if event.type() == QEvent.Type.WindowStateChange and hasattr(self, "preview"):
            self.preview._update_fullscreen_button(self.isFullScreen())
            self.preview._hide_timeline_preview()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.preview._toggle_fullscreen()
            event.accept()
            return
        super().keyPressEvent(event)

    def accept(self):
        self._point_request_row = None
        super().accept()
