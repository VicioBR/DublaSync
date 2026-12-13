"""Seleção dos checkpoints e refinamento na mesma janela, com um único player."""

from bisect import bisect_left, bisect_right
import math

from shiboken6 import isValid
from PySide6.QtCore import QEvent, QModelIndex, QObject, QPersistentModelIndex, QPoint, QRect, QSignalBlocker, QSize, Qt, QTimer, Signal
from PySide6.QtGui import QBrush, QColor, QIcon
from PySide6.QtWidgets import (
    QAbstractButton, QAbstractItemView, QAbstractSlider, QAbstractSpinBox,
    QApplication, QCheckBox, QComboBox, QDialog, QDialogButtonBox, QHBoxLayout, QLabel, QLineEdit, QMenu,
    QFrame, QHeaderView, QInputDialog, QPushButton, QSizePolicy, QStyle, QStyledItemDelegate,
    QSpinBox, QSplitter, QSplitterHandle, QStackedWidget, QStyleOptionHeader, QStyleOptionViewItem, QTableWidgetItem, QToolButton,
    QVBoxLayout, QWidget,
)

from ui.dialogs.analysis_close import confirm_analysis_escape
from ui.dialogs.analysis_layout import AnalysisLayoutMixin
from ui.dialogs.temporal_analysis_dialogs import TemporalPointSelectionDialog, _parse_jump_text, _parse_time_text
from ui.dialogs.temporal_synchrony import TemporalSynchronyMixin
from ui.dialogs.smart_sync_review import SmartSyncReviewMixin
from ui.dialogs.video_refinement import VideoRefinementDialog
from ui.styles import audio_move_color, obter_estilo_pressao_botao, tema_cobalto_ativo
from ui.widgets.growing_splitter import GrowingSplitter
from ui.widgets.preview_controls import PreviewControlButton, _make_icon
from ui.widgets.activity_scroll_area import ActivityScrollArea
from ui.widgets.compact_preview import CollapsibleSection, CompactPreviewLayout
from ui.widgets.theme_chevron_button import ThemeChevronPushButton, ThemeChevronToolButton
from ui.widgets.video_time_edit import VideoTimeEdit
from ui.widgets.window_layout import place_analysis_centered, unify_analysis_horizontal_scroll
from utils.audio_move import (active_audio_moves, audio_move_marks, interval_move_value,
                              limit_initial_move, moved_audio, replace_interval_move)
from utils.core_logic import format_time
from utils.media_preview_texts import preview_text as _t
from utils.number_format import format_milliseconds
from utils.temporal_diagnostics import TemporalFreezeMonitor
from utils.translations import tr


FILL_BUTTON_LEFT_PADDING = 5
FILL_BUTTON_RIGHT_PADDING = 22  # Inclui a área reservada ao chevron.


def _step_correction_ms(value, steps, *, limit=None):
    """Aplica passos finos e arredonda ao múltiplo disponível mais próximo."""
    direction = 1 if steps > 0 else -1
    # Oriente o eixo no sentido da seta para que o empate seja sempre para cima.
    value *= direction
    for _ in range(abs(steps)):
        if -10 <= value < 10:
            value += 1
        elif remainder := value % 10:
            value += 10 - remainder if remainder >= 5 else -remainder
            if limit is not None and abs(value) > limit:
                value += -10 if value > 0 else 10
        else:
            value += 10
        if limit is not None and value > limit:
            return limit * direction
    return value * direction


class _CheckpointHeaderView(QHeaderView):
    """Centraliza os ícones sem ampliar as três colunas compactas."""

    def _has_control_icon(self, section):
        model = self.model()
        return model is not None and model.headerData(
            section, self.orientation(), Qt.ItemDataRole.UserRole) in ("trash", "power")

    def sectionSizeFromContents(self, section):
        size = super().sectionSizeFromContents(section)
        if self._has_control_icon(section):
            size.setWidth(self.minimumSectionSize())
        return size

    def paintSection(self, painter, rect, section):
        if not self._has_control_icon(section):
            super().paintSection(painter, rect, section)
            return
        option = QStyleOptionHeader()
        self.initStyleOption(option)
        self.initStyleOptionForIndex(option, section)
        option.rect = rect
        icon = self.model().headerData(section, self.orientation(), Qt.ItemDataRole.DecorationRole)
        option.icon = QIcon()
        option.text = ""
        painter.save()
        try:
            self.style().drawControl(QStyle.ControlElement.CE_Header, option, painter, self)
            side = min(16, rect.width() - 4, rect.height() - 4)
            area = QRect(0, 0, side, side)
            area.moveCenter(rect.center())
            mode = QIcon.Mode.Normal if self.isEnabled() else QIcon.Mode.Disabled
            icon.paint(painter, area, Qt.AlignmentFlag.AlignCenter, mode)
        finally:
            painter.restore()


class _BreakCorrectionSpinBox(QSpinBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.lineEdit().installEventFilter(self)

    def eventFilter(self, watched, event):
        if (watched is self.lineEdit()
                and event.type() in (QEvent.Type.MouseButtonPress,
                                     QEvent.Type.MouseButtonRelease,
                                     QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.LeftButton
                and not self.isReadOnly()):
            if event.type() != QEvent.Type.MouseButtonRelease:
                self.setFocus(Qt.FocusReason.MouseFocusReason)
            # QAbstractSpinBox.selectAll seleciona somente o valor, sem o sufixo.
            # Não deixe o QLineEdit reposicionar o cursor ao soltar o mouse.
            self.selectAll()
            event.accept()
            return True
        return super().eventFilter(watched, event)

    def stepBy(self, steps):
        self.interpretText()
        self.setValue(_step_correction_ms(self.value(), steps, limit=self.maximum()))
        self.lineEdit().deselect()

    def add_preset(self, milliseconds):
        self.interpretText()
        current = self.value()
        self.setValue(current - milliseconds if current < 0 else current + milliseconds)


class _ClickSelectionDelegate(QStyledItemDelegate):
    """Mostra o foco da célula somente após um clique na tabela."""

    def __init__(self, parent, review):
        super().__init__(parent)
        self.review = review
        self.preview = review.preview
        self.suppress_selection_highlight = False
        self.validate_reference_time = None
        self._value_editor = None

    def createEditor(self, parent, option, index):
        is_time = index.column() == 2
        is_move = index.column() == self.parent().property("audioMoveColumn")
        if not is_time and not is_move and index.column() != self.parent().property("correctionColumn"):
            return super().createEditor(parent, option, index)
        self.review._cancel_table_seek()
        self.preview._pause_player()
        editor = VideoTimeEdit(parent)
        self._value_editor = editor
        editor.setObjectName("checkpointValueEditor")
        editor.setProperty("analysisHelpColumn", index.column())
        editor.set_arrow_theme(*self.preview._time_arrow_palette)
        if not is_time and hasattr(self.preview, "set_correction_waveform_draft"):
            cell = QPersistentModelIndex(index)
            timer = QTimer(editor)
            timer.setSingleShot(True)
            timer.setInterval(150)
            editor._correction_preview_timer = timer

            def update_preview():
                if cell.isValid():
                    if is_move:
                        targets = self.review._move_targets(cell.row())
                        if len(targets) == 1:
                            self.review._preview_audio_move_value(targets[0], _parse_jump_text(editor.text()))
                    else:
                        self.review._preview_correction(cell.row(), editor.text())

            def step(direction, _section):
                timer.stop()
                self._step_value(editor, False, direction)
                update_preview()

            editor.textEdited.connect(lambda _text: timer.start())
            timer.timeout.connect(update_preview)
            editor.stepRequested.connect(step)
        else:
            editor.stepRequested.connect(
                lambda direction, section: self._step_value(editor, is_time, direction, section))
        return editor

    def setEditorData(self, editor, index):
        super().setEditorData(editor, index)
        if isinstance(editor, VideoTimeEdit):
            # A primeira digitação substitui o valor inteiro; as setas e
            # a seleção explícita de uma seção continuam disponíveis.
            editor.selectAll()

    def setModelData(self, editor, model, index):
        if (index.column() == 2 and self.validate_reference_time is not None
                and not self.validate_reference_time(editor.text())):
            return
        if index.column() == self.parent().property("audioMoveColumn"):
            editor._pending_correction = QPersistentModelIndex(index), editor.text()
            return
        if index.column() == self.parent().property("correctionColumn"):
            self.preview.dual_waveform.lower.remember_splices_before_edit()
            # Aplicar a correção recalcula a tabela e o player. Espera o Qt
            # remover o editor antes de disparar essas atualizações.
            editor._pending_correction = QPersistentModelIndex(index), editor.text()
            return
        super().setModelData(editor, model, index)

    def eventFilter(self, watched, event):
        if (watched is self._value_editor and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            self.finish_value_edit()
            return True
        return super().eventFilter(watched, event)

    def finish_value_edit(self, *, clicked=None):
        editor = self._value_editor
        if editor is None or not editor.isVisible():
            return False
        if clicked is not None and (clicked is editor or editor.isAncestorOf(clicked)):
            return False
        self.commitData.emit(editor)
        if self._value_editor is editor:
            self.closeEditor.emit(editor, QStyledItemDelegate.EndEditHint.NoHint)
        return True

    def destroyEditor(self, editor, index):
        if self._value_editor is editor:
            self._value_editor = None
        timer = getattr(editor, "_correction_preview_timer", None)
        if timer is not None:
            timer.stop()
        pending = getattr(editor, "_pending_correction", None)
        super().destroyEditor(editor, index)
        try:
            if pending is not None:
                cell, text = pending
                if cell.isValid():
                    cell.model().setData(QModelIndex(cell), text, Qt.ItemDataRole.EditRole)
        finally:
            if timer is not None:
                self.preview.clear_correction_waveform_draft()

    @staticmethod
    def _step_value(editor, is_time, direction, section=3):
        text = editor.text()
        parse = _parse_time_text if is_time else _parse_jump_text
        value = parse(text)
        if value is None or not math.isfinite(value):
            return
        milliseconds = round(value * 1000)
        if is_time:
            # Horários digitados sem horas ou minutos têm menos seções.
            section += 2 - text.count(":")
            if not 0 <= section < 4:
                return
            step = (3_600_000, 60_000, 1_000, 10)[section]
            editor.setText(format_time(max(0, milliseconds + direction * step) / 1000))
            editor.select_section(section)
        else:
            milliseconds = _step_correction_ms(milliseconds, direction)
            editor.setText(f"{format_milliseconds(milliseconds, always_sign=True)} ms")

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
        if (index.column() in (2, self.parent().property("correctionColumn"), self.parent().property("audioMoveColumn"))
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
    """Confirma o editor ativo e retira o destaque da tabela no fundo vazio."""

    def eventFilter(self, watched, event):
        kind = event.type()
        if (kind not in (QEvent.Type.KeyPress, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                or not isinstance(watched, QWidget)):
            return False
        dialog = self.parent()
        if not isValid(watched) or dialog is None or not isValid(dialog) or not dialog.isVisible():
            return False
        delegate = dialog._table_highlight_delegate
        if kind == QEvent.Type.KeyPress:
            if (event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)
                    and watched.window() is dialog.window() and delegate.finish_value_edit()):
                event.accept()
                return True
            return False
        if watched.window().objectName() == "helpCenter":
            return False
        if event.button() == Qt.MouseButton.LeftButton:
            delegate.finish_value_edit(clicked=watched)
        if watched is not dialog and not dialog.isAncestorOf(watched):
            return False
        if (event.button() == Qt.MouseButton.LeftButton
                and getattr(dialog, '_initial_move_edit_targets', ())
                and watched is not dialog.btn_move_audio
                and not dialog.btn_move_audio.isAncestorOf(watched)
                and watched is not dialog._initial_move_stack
                and not dialog._initial_move_stack.isAncestorOf(watched)):
            dialog._finish_initial_move_edit(commit=True)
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


class UnifiedTemporalPointDialog(AnalysisLayoutMixin, TemporalSynchronyMixin, SmartSyncReviewMixin,
                                 TemporalPointSelectionDialog):
    audioMoveChanged = Signal()
    TABLE_HEADER_CLASS = _CheckpointHeaderView
    COLUMN_SETTINGS_KEY = "segmented_preview/table_columns/temporal"

    def __init__(self, transitions, dubbed_dur, parent=None, is_dark=True, *,
                 file_path, audio_index, point_context, dubbed_path=None,
                 dubbed_audio_index=0, fixed_compact_mode=True,
                 preview_class=VideoRefinementDialog, reference_has_video=True, **kwargs):
        self._splice_move_origins = {}
        self._manual_breaks = []
        self._manual_break_rows = set()
        self._manual_openings = {}
        self._removed_detected_rows = []
        self._base_break_rows = []
        self._manual_break_initial_offset = None
        self.automatic_initial_offset = 0.
        self._automatic_initial_offset_applied = True
        self._initial_move_ms = 0
        self._initial_sync = None
        self._initial_delay_reviewed = False
        self._smart_initial_result = None
        self._audio_moves = ()
        self._audio_move_gesture = None
        self._audio_move_draft = None
        self._base_transitions = [dict(point) for point in transitions]
        self._fixed_compact_mode = bool(fixed_compact_mode)
        super().__init__(transitions, dubbed_dur, parent, is_dark,
                         reference_path=file_path, **kwargs)
        self._init_smart_sync()
        flags = self.windowFlags() | Qt.WindowType.WindowMaximizeButtonHint | Qt.WindowType.WindowMinimizeButtonHint
        if not self._embedded:
            self.setWindowFlags(Qt.WindowType(flags.value & ~Qt.WindowType.WindowContextHelpButtonHint.value))
        self._point_context = point_context
        self._active_row = 0 if transitions else -1
        self._changing_row = False
        self._pending_table_seek = None
        self._table_seek_timer = QTimer(self)
        self._table_seek_timer.setSingleShot(True)
        self._table_seek_timer.timeout.connect(self._seek_clicked_value_row)
        self._updating_table = False
        self._initial_sizes_set = False
        self._opening_layout_prepared = False
        self._preparing_initial_layout = False
        self._automatic_workspace_size = True
        self._waveform_resize_suspended_video_updates = False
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
        self._outside_table_click_filter = _OutsideTableClickFilter(self)

        layout = self.layout()
        margins = layout.contentsMargins()
        margins.setTop(0)
        layout.setContentsMargins(margins)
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
        banner_header = QHBoxLayout()
        banner_header.addWidget(self.no_breaks_title, 1)
        self.btn_dismiss_no_breaks = QToolButton(self.no_breaks_banner)
        self.btn_dismiss_no_breaks.setObjectName("dismissNoBreaksBanner")
        self.btn_dismiss_no_breaks.setText("×")
        self.btn_dismiss_no_breaks.setFixedSize(28, 28)
        self.btn_dismiss_no_breaks.clicked.connect(self._dismiss_no_breaks_banner)
        banner_header.addWidget(self.btn_dismiss_no_breaks, 0, Qt.AlignmentFlag.AlignTop)
        banner_layout.addLayout(banner_header)
        banner_layout.addWidget(self.no_breaks_detail)
        self.retranslate_no_breaks_banner()
        layout.insertWidget(0, self.no_breaks_banner)
        self.no_breaks_banner.hide()
        self.explanation_label.hide()
        self.hint_label.hide()
        layout.removeWidget(self.table)
        layout.removeWidget(self.footer_scroll)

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
            embedded=True, reference_has_video=reference_has_video,
        )
        self._video_refinement = self.preview
        self._freeze_monitor = TemporalFreezeMonitor(self)
        self.preview.btn_use.setText(_t("insert_break"))
        self.preview.btn_use.clicked.disconnect(self.preview._use_point)
        self.preview.btn_use.clicked.connect(self._request_break)

        self.workspace_splitter = GrowingSplitter()
        # Preserva a pintura da prévia ao crescer ou encolher pela base.
        self.workspace_splitter.setAttribute(Qt.WidgetAttribute.WA_StaticContents)
        self.workspace_splitter.setObjectName("checkpointWorkspaceSplitter")
        self.workspace_splitter.setChildrenCollapsible(False)
        self.workspace_splitter.setHandleWidth(4)
        self.workspace_splitter.addWidget(self.preview)
        self.points_panel = QWidget()
        self.points_panel.setObjectName("checkpointPointsPanel")
        self.points_panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        points_layout = QVBoxLayout(self.points_panel)
        points_layout.setContentsMargins(0, 0, 0, 0)
        # A alça termina na waveform; os controles auxiliares ficam abaixo dela.
        self.preview.layout().removeWidget(self.preview.control_panel)
        points_layout.addWidget(self.preview.control_panel)
        self.preview._update_minimum_size()
        panel_header = QHBoxLayout()
        self.points_header_layout = panel_header
        content_margin = VideoRefinementDialog.CONTENT_MARGIN
        panel_header.setContentsMargins(content_margin, 0, content_margin, 0)
        self.btn_points = ThemeChevronToolButton()
        self.btn_points.setFixedHeight(28)
        self.btn_points.setText(f"{_t('compact_points')} ({self.table.rowCount()})")
        self.btn_points.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.btn_points.setArrowType(Qt.ArrowType.DownArrow)
        self.btn_points.setCheckable(True)
        self.btn_points.setChecked(True)
        self.btn_points.setToolTip(_t("points_toggle_tip"))
        self.btn_points.toggled.connect(self._toggle_points)
        panel_header.addWidget(self.btn_points)
        self.preview._transport_layout.removeWidget(self.preview.btn_use)
        panel_header.addWidget(self.preview.btn_use)
        self.btn_move_audio = PreviewControlButton(_t("move_audio"), self.points_panel)
        self.btn_move_audio.setObjectName("previewMoveAudio")
        self.btn_move_audio.setFixedHeight(28)
        self.btn_move_audio.setToolTip(_t("move_audio_tip"))
        self.btn_move_audio.setCheckable(True)
        self.btn_move_audio.setAutoDefault(False)
        lower = self.preview.dual_waveform.lower
        lower.set_audio_move_handlers(self._begin_audio_move, self._draft_audio_move, self._finish_audio_move)
        self.btn_move_audio.toggled.connect(lower.set_audio_move_enabled)
        panel_header.addWidget(self.btn_move_audio)
        self._initial_move_stack = QStackedWidget(self.points_panel)
        self._initial_move_stack.setFixedHeight(28)
        self._initial_move_stack.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        self.btn_initial_audio_move = QPushButton(self._initial_move_stack)
        self.btn_initial_audio_move.setAutoDefault(False)
        self.btn_initial_audio_move.setFixedHeight(28)
        self.btn_initial_audio_move.clicked.connect(self._use_initial_audio_button)
        self.btn_initial_audio_move.installEventFilter(self)
        self._initial_move_stack.addWidget(self.btn_initial_audio_move)
        edit_panel = QWidget(self._initial_move_stack)
        edit_layout = QHBoxLayout(edit_panel)
        edit_layout.setContentsMargins(0, 0, 0, 0)
        edit_layout.setSpacing(4)
        self._initial_move_choice = QComboBox(edit_panel)
        self._initial_move_choice.hide()
        edit_layout.addWidget(self._initial_move_choice)
        self._initial_move_editor = VideoTimeEdit(edit_panel)
        self._initial_move_editor.setObjectName("checkpointValueEditor")
        self._initial_move_editor.installEventFilter(self)
        self._initial_move_preview_timer = QTimer(self._initial_move_editor)
        self._initial_move_preview_timer.setSingleShot(True)
        self._initial_move_preview_timer.setInterval(150)
        self._initial_move_preview_timer.timeout.connect(self._preview_initial_move_edit)
        self._initial_move_editor.textEdited.connect(lambda _text: self._initial_move_preview_timer.start())
        self._initial_move_editor.stepRequested.connect(self._step_initial_move_edit)
        self._initial_move_previewing = False
        self._initial_move_editor.editingFinished.connect(self._queue_initial_move_finish)
        self._initial_move_choice.activated.connect(self._select_initial_move_target)
        edit_layout.addWidget(self._initial_move_editor, 1)
        self._initial_move_stack.addWidget(edit_panel)
        self._initial_move_edit_targets = ()
        self._initial_move_reset = False
        initial_layout = QHBoxLayout()
        initial_layout.setContentsMargins(0, 0, 0, 0)
        initial_layout.setSpacing(0)
        self.btn_initial_smart_sync = self._create_initial_smart_button(self.points_panel)
        initial_layout.addWidget(self.btn_initial_smart_sync)
        initial_layout.addWidget(self._initial_move_stack)
        panel_header.addLayout(initial_layout)
        self.btn_move_audio.toggled.connect(self._refresh_audio_move_controls)
        panel_header.addStretch()
        self.points_count = QLabel()
        panel_header.addWidget(self.points_count)
        self.preview.show_waveform.setFixedHeight(self.btn_points.height())
        panel_header.addWidget(self.preview.show_waveform)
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
        self._table_highlight_delegate = _ClickSelectionDelegate(self.table, self)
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
        self._configure_break_table_columns()
        table_layout = QVBoxLayout()
        table_layout.setContentsMargins(content_margin, 0, content_margin, 0)
        table_layout.addWidget(self.table)
        points_layout.addLayout(table_layout)
        # A folga temporária durante o ajuste do splitter fica abaixo do
        # conteúdo, sem empurrar o cabeçalho e a tabela para baixo.
        points_layout.addStretch(1)
        self.workspace_splitter.addWidget(self.points_panel)
        self.workspace_splitter.setStretchFactor(0, 4)
        self.workspace_splitter.setStretchFactor(1, 1)
        self.workspace_splitter.handle(1).setCursor(Qt.CursorShape.SplitVCursor)
        self.workspace_splitter.handle(1).setToolTip(_t("resize_lower_waveform"))
        self.workspace_splitter.handle(1).widen_mouse_area()
        self.preview.preview_splitter.sectionHeightRequested.connect(self._resize_video)
        self.workspace_splitter.sectionHeightRequested.connect(self._resize_waveform)
        self.workspace_splitter.sectionDragFinished.connect(self._restore_waveform_resize_video_updates)
        tracks = self.preview.dual_waveform.splitter
        tracks.handle(1).setToolTip(_t("resize_upper_waveform"))
        tracks.handle(1).widen_mouse_area()
        tracks.sectionHeightRequested.connect(self._resize_waveform_lane)
        tracks.sectionDragFinished.connect(self._restore_waveform_resize_video_updates)
        self.preview.show_waveform.toggled.connect(self._update_workspace_height)
        self.workspace_scroll = ActivityScrollArea()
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
        self._install_project_menu()
        self._install_layout_menu()
        self.selection_buttons.insertStretch(self.selection_buttons.indexOf(self.btn_layout) + 1, 1)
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
        self.table.cellClicked.connect(self._on_checkpoint_clicked)
        self.table.cellDoubleClicked.connect(self._on_checkpoint_double_clicked)
        self.table.itemChanged.connect(self._on_table_changed)
        self._update_points_count()
        if transitions:
            self._select_table_row(0)
        if hasattr(parent, "theme_changed"):
            parent.theme_changed.connect(self.set_theme)
        self._setup_compact_mode()
        self._apply_initial_window_size()
        self._capture_break_rows()
        if self.HELP_ENGINE == "temporal":
            self._init_temporal_synchrony()
            self._smart_refresh_display()
        self._reset_review_history()
        self.audioMoveChanged.connect(self._refresh_audio_move_controls)
        self._refresh_audio_move_controls()
        from ui.dialogs.analysis_shortcuts import install_review_shortcuts
        install_review_shortcuts(self)

    def _move_targets(self, row):
        if row not in self._selected_jump_rows():
            return []
        time = self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))
        return self._move_targets_at(time)

    def _move_targets_at(self, time):
        boundaries = self._audio_move_boundaries()
        if time not in boundaries[:-1]:
            return []
        current = (time, boundaries[boundaries.index(time) + 1])
        existing = sorted({move[:2] for move in self._active_audio_moves() if move[0] == time})
        return existing or [current]

    def _move_text(self, target):
        value = self._initial_move_ms if target is None else interval_move_value(self._active_audio_moves(), target)
        return f"{format_milliseconds(value, always_sign=True)} ms"

    def _register_automatic_initial_offset(self, offset):
        if not offset or not math.isfinite(offset) or self.automatic_initial_offset:
            return
        self.automatic_initial_offset = float(offset)
        # A análise já chegou corrigida. Registra o estado anterior sem publicar uma prévia provisória.
        self._automatic_initial_offset_applied = False
        self._reset_review_history()
        self._automatic_initial_offset_applied = True
        self._review_history.push(self.review_state())
        self.mark_review_saved()
        if not self.table.rowCount():
            self._refresh_mapping()
        self._update_review_actions()
        self._refresh_audio_move_controls()

    def _can_reapply_initial_offset(self):
        return (self.automatic_initial_offset and not self._automatic_initial_offset_applied
                and not self.btn_move_audio.isChecked() and not self.table.rowCount()
                and self._initial_sync is None)

    def _use_initial_audio_button(self):
        if self._can_reapply_initial_offset():
            with self._review_edit():
                self._automatic_initial_offset_applied = True
                self._notify_preview_plan_changed()
            self.audioMoveChanged.emit()
        else:
            self._edit_initial_audio_move()

    def _whole_audio_sync_offset(self):
        if self._initial_sync is not None:
            return sum(self._initial_sync)
        if self.automatic_initial_offset:
            return self._initial_smart_base()
        return None

    def _refresh_audio_move_controls(self):
        if not hasattr(self, 'btn_initial_audio_move') or not hasattr(self, 'preview'):
            return
        column = self.table.property('audioMoveColumn')
        if not isinstance(column, int) or column >= self.table.columnCount():
            return
        selected = self._selected_jump_rows()
        targets = self._move_targets_at(0.) if selected else [None]
        enabled = self._review_enabled and not self._review_running and not self.preview._closed
        reapply = self._can_reapply_initial_offset()
        if reapply:
            milliseconds = self.automatic_initial_offset * 1000
            decimals = 3 if abs(milliseconds - round(milliseconds)) >= .0005 else 0
            value = format_milliseconds(milliseconds, decimals=decimals, always_sign=True)
            self.btn_initial_audio_move.setText(f"{_t('move_audio_initial')}: {value} ms")
        else:
            self.btn_initial_audio_move.setText(_t('move_audio_initial' if selected else 'move_audio_global') + ': ' +
                                                ' / '.join(self._move_text(t) for t in targets))
        initial_enabled = enabled and (reapply or self.btn_move_audio.isChecked() and bool(targets))
        initial_visible = None in self._smart_limits()
        if self._initial_move_edit_targets and (
                reapply or not initial_enabled or not initial_visible
                or tuple(targets) != self._initial_move_edit_targets):
            self._finish_initial_move_edit(commit=False)
        self._initial_move_stack.setEnabled(initial_enabled)
        self._initial_move_stack.setVisible(initial_visible)
        self.btn_initial_smart_sync.setVisible(initial_visible)
        self._refresh_initial_smart_button()
        self.btn_initial_audio_move.setToolTip(_t('reapply_initial_offset_tip' if reapply else 'move_audio_initial_value_tip'))
        with QSignalBlocker(self.table):
            for row in range(self.table.rowCount()):
                item = self.table.item(row, column)
                if item is None:
                    item = QTableWidgetItem()
                    self.table.setItem(row, column, item)
                targets = self._move_targets(row)
                item.setText(' / '.join(self._move_text(t) for t in targets) if targets else '—')
                flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if enabled and len(targets) == 1:
                    flags |= Qt.ItemFlag.ItemIsEditable
                item.setFlags(flags)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                changed = any(move[:2] in targets for move in self._active_audio_moves())
                if hasattr(self, '_default_fg'):
                    item.setForeground(QColor(audio_move_color(self._is_dark)) if changed else self._default_fg)
                item.setToolTip(_t('move_audio_value_tip') + ''.join(
                    f"\n{format_time(t[0])} → {format_time(t[1])}: {self._move_text(t)}" for t in targets))
        # Os valores guardados podem estar temporariamente fora do plano ativo
        # (por exemplo, um checkpoint desmarcado). Não ocultar essa intervenção.
        show_move = (self.btn_move_audio.isChecked() or bool(self._initial_move_ms)
                     or any(move[2] != 0 for move in self._audio_moves))
        # A análise segmentada reaproveita as seções temporais na montagem.
        if getattr(self, "_checkpoint_ready", True):
            self._fitting_columns.set_column_visible(column, show_move)
        provider = getattr(self.preview, '_audio_preview_plan', None)
        if provider is not None:
            try:
                plan = (self.preview._waveform_preview_plan if getattr(self.preview, "_waveform_preview_is_draft", False)
                        else provider())
                self._update_audio_move_marks(plan)
            except (ValueError, TypeError, IndexError, KeyError):
                self.preview.dual_waveform.lower.set_audio_move_marks(((), (), ()))

    def _update_audio_move_marks(self, plan):
        try:
            marks = audio_move_marks(plan, self._audio_move_boundaries()[-1])
        except (ValueError, TypeError, IndexError, KeyError):
            marks = ((), (), ())
        self.preview.dual_waveform.lower.set_audio_move_marks(marks)

    def _choose_move_target(self, targets):
        if len(targets) <= 1:
            return bool(targets), targets[0] if targets else None
        labels = [f"{format_time(t[0])} → {format_time(t[1])}: {self._move_text(t)}" for t in targets]
        label, ok = QInputDialog.getItem(self, _t('move_audio'), _t('move_audio_interval'), labels, 0, False)
        return ok, targets[labels.index(label)] if ok else None

    def _edit_move_targets(self, targets, *, reset=False):
        if not self._review_enabled or self._review_running or self.preview._closed:
            return
        ok, target = self._choose_move_target(targets)
        if not ok:
            return
        if reset:
            self._set_audio_move_value(target, 0)
            return
        text, ok = QInputDialog.getText(self, _t('move_audio'), _t('move_audio_value_tip'),
                                        text=self._move_text(target))
        if ok:
            value = _parse_jump_text(text)
            if value is not None and math.isfinite(value):
                self._set_audio_move_value(target, round(value * 1000))

    def _edit_initial_audio_move(self, *, reset=False):
        if not self.btn_initial_audio_move.isEnabled() or self._initial_move_edit_targets:
            return
        targets = tuple(self._move_targets_at(0.) if self._selected_jump_rows() else [None])
        if not targets:
            return
        if reset and len(targets) == 1:
            self._set_audio_move_value(targets[0], 0)
            return
        self._cancel_table_seek()
        self.preview._pause_player()
        self._initial_move_edit_targets = targets
        self._initial_move_reset = reset
        choice = self._initial_move_choice
        choice.clear()
        if len(targets) > 1:
            for start, end in targets:
                choice.addItem(f"{format_time(start)} → {format_time(end)}")
        choice.setVisible(len(targets) > 1)
        self._initial_move_editor.setMinimumWidth(self.btn_initial_audio_move.sizeHint().width() if len(targets) == 1 else 96)
        self._initial_move_stack.setCurrentIndex(1)
        self._select_initial_move_target(0)

    def _select_initial_move_target(self, index):
        if not 0 <= index < len(self._initial_move_edit_targets):
            return
        self._clear_initial_move_preview()
        editor = self._initial_move_editor
        editor.setText("0 ms" if self._initial_move_reset else self._move_text(self._initial_move_edit_targets[index]))
        editor.setFocus(Qt.FocusReason.OtherFocusReason)
        editor.selectAll()
        if self._initial_move_reset:
            self._preview_initial_move_edit()

    def _step_initial_move_edit(self, direction, section):
        self._initial_move_preview_timer.stop()
        _ClickSelectionDelegate._step_value(self._initial_move_editor, False, direction, section)
        self._preview_initial_move_edit()

    def _preview_initial_move_edit(self):
        targets = self._initial_move_edit_targets
        if (not targets or not self.btn_move_audio.isChecked() or not self._review_enabled
                or self._review_running or self.preview._closed or self.preview._audio_preview_plan is None):
            return
        index = self._initial_move_choice.currentIndex() if len(targets) > 1 else 0
        value = _parse_jump_text(self._initial_move_editor.text())
        if not 0 <= index < len(targets) or value is None or not math.isfinite(value):
            return
        if self._preview_audio_move_value(targets[index], value):
            self._initial_move_previewing = True

    def _preview_audio_move_value(self, target, value):
        """Prévia absoluta compartilhada pelo Trecho inicial e a coluna Mover áudio."""
        if (value is None or not math.isfinite(value) or not self._review_enabled
                or self._review_running or self.preview._closed or self.preview._audio_preview_plan is None):
            return False
        try:
            requested = round(value * 1000)
            plan = self.preview._audio_preview_plan()
            draft = dict(plan)
            if target is None:
                base = plan['first_offset'] - plan.get('initial_move_ms', 0) / 1000
                allowed = limit_initial_move(plan['duration'], base, requested)
                draft['first_offset'] = base + allowed / 1000
                draft.pop('initial_move_ms', None)
                if allowed:
                    draft['initial_move_ms'] = allowed
            else:
                _, moves = replace_interval_move(plan, plan.get('audio_moves', ()), target, requested)
                draft.pop('audio_moves', None)
                if moves:
                    draft['audio_moves'] = moves
            self.preview.set_correction_waveform_draft(draft, defer_listening=True)
            return True
        except (ValueError, TypeError, IndexError, KeyError, OverflowError):
            # Uma entrada incompleta ou inválida não substitui a última prévia válida.
            return False

    def _clear_initial_move_preview(self):
        self._initial_move_preview_timer.stop()
        if not self._initial_move_previewing:
            return
        self._initial_move_previewing = False
        if self.preview._closed:
            return
        self.preview.clear_correction_waveform_draft()

    def _queue_initial_move_finish(self):
        if self._initial_move_edit_targets:
            QTimer.singleShot(0, self, self._finish_initial_move_on_focus_out)

    def _finish_initial_move_on_focus_out(self):
        if not self._initial_move_edit_targets:
            return
        focus = QApplication.focusWidget()
        if (focus is not None and self._initial_move_stack.isAncestorOf(focus)
                or self._initial_move_choice.view().isVisible()):
            return
        self._finish_initial_move_edit(commit=True)

    def _finish_initial_move_edit(self, *, commit):
        targets = self._initial_move_edit_targets
        if not targets:
            return
        index = self._initial_move_choice.currentIndex() if len(targets) > 1 else 0
        value = _parse_jump_text(self._initial_move_editor.text()) if commit else None
        self._initial_move_preview_timer.stop()
        self._initial_move_edit_targets = ()
        self._initial_move_reset = False
        self._initial_move_editor.setMinimumWidth(0)
        self._initial_move_stack.setCurrentIndex(0)
        try:
            if (commit and self.btn_move_audio.isChecked() and self.btn_initial_audio_move.isEnabled()
                    and 0 <= index < len(targets) and value is not None and math.isfinite(value)):
                self._set_audio_move_value(targets[index], round(value * 1000))
        finally:
            self._clear_initial_move_preview()

    def _set_audio_move_value(self, target, value):
        provider = getattr(self.preview, '_audio_preview_plan', None)
        if provider is None or not self._review_enabled or self._review_running or self.preview._closed:
            self._refresh_audio_move_controls()
            return
        self._editing_audio_move_value = True
        try:
            plan = provider()
            with self._review_edit():
                self.preview._pause_player()
                if target is None:
                    base = plan['first_offset'] - plan.get('initial_move_ms', 0) / 1000
                    previous = self._initial_move_ms
                    self._initial_move_ms = limit_initial_move(plan['duration'], base, value)
                    initial_changed = previous != self._initial_move_ms
                else:
                    allowed, _ = replace_interval_move(plan, plan.get('audio_moves', ()), target, value)
                    initial_changed = (target[0] == 0.
                                       and allowed != interval_move_value(plan.get('audio_moves', ()), target))
                    # Preserve intervenções inativas e a ordem original das demais.
                    self._replace_saved_move(target, allowed)
                self._notify_preview_plan_changed(defer_listening=True)
                if initial_changed:
                    self._mark_initial_delay_reviewed()
            self.audioMoveChanged.emit()
        except (ValueError, TypeError, IndexError, KeyError, OverflowError):
            self._refresh_audio_move_controls()
        finally:
            self._editing_audio_move_value = False

    def _saved_move_entries(self):
        owners = {index: row for row, index in self._smart_move_rows.items()}
        limits = self._smart_limits() if owners else {}
        for index, move in enumerate(self._audio_moves):
            owner = owners.get(index)
            yield owner, move, move[:2] if owner is None else limits.get(owner)

    def _replace_saved_move(self, target, value, *, smart_row=None):
        entries = list(self._saved_move_entries())
        index = next((i for i, (_, _, interval) in enumerate(entries) if interval == target), len(entries))
        owner = entries[index][0] if index < len(entries) and smart_row is None else smart_row
        moves = [(row, move) for row, move, interval in entries if interval != target]
        if value:
            moves.insert(index, (owner, (*target, value)))
        self._audio_moves = tuple(move for _, move in moves)
        self._smart_move_rows = {row: i for i, (row, _) in enumerate(moves) if row is not None}

    def _notify_preview_plan_changed(self, *, defer_listening=False):
        if self.automatic_initial_offset and not self.table.rowCount():
            self._refresh_mapping()
        if hasattr(self.preview, "plan_changed"):
            self.preview.plan_changed(defer_listening=defer_listening)

    def _audio_move_boundaries(self, times=None):
        end = self._guide_dur or self.preview._duration
        if times is None:
            times = (self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))
                     for row in self._selected_jump_rows())
        return (0., *sorted({time for time in times if time is not None and 0. < time < end}), end)

    def _active_audio_moves(self, times=None):
        if times is None and not self._selected_jump_rows():
            return ()
        moves = ((*interval, move[2]) for _, move, interval in self._saved_move_entries() if interval is not None)
        return active_audio_moves(moves, self._audio_move_boundaries(times))

    def _plan_with_audio_moves(self, plan, *, times=None):
        if times is not None:
            moves = self._active_audio_moves(times)
        elif self._selected_jump_rows():
            moves = self._active_audio_moves()
        else:
            if self._initial_move_ms:
                delta = limit_initial_move(plan["duration"], plan["first_offset"], self._initial_move_ms)
                if delta:
                    plan["first_offset"] += delta / 1000
                    plan["initial_move_ms"] = delta
            return plan
        if moves:
            plan["audio_moves"] = moves
        return plan

    def _begin_audio_move(self, time):
        provider = getattr(self.preview, "_audio_preview_plan", None)
        if provider is None or not self._review_enabled or self._review_running:
            return False
        boundaries = self._audio_move_boundaries()
        index = min(len(boundaries) - 2, max(0, bisect_right(boundaries, time) - 1))
        try:
            plan = provider()
            pieces, offset = moved_audio(plan)
        except (ValueError, TypeError, IndexError, KeyError):
            return False
        interval = (boundaries[index], boundaries[index + 1]) if self._selected_jump_rows() else None
        self._audio_move_gesture = plan, pieces, offset, interval
        return True

    def _draft_audio_move(self, requested_ms):
        plan, pieces, offset, interval = self._audio_move_gesture
        if interval is None:
            allowed = limit_initial_move(plan["duration"], offset, requested_ms)
        else:
            opening = interval_move_value(plan.get('audio_moves', ()), interval)
            target, _ = replace_interval_move(plan, plan.get('audio_moves', ()), interval, opening + requested_ms)
            allowed = target - opening
        if allowed == self._audio_move_draft:
            return allowed
        if allowed:
            if not self._audio_move_draft and self.preview.audio_source.currentIndex() == 2:
                self.preview._pause_player()
            draft = dict(plan)
            if interval is None:
                draft["first_offset"] = offset + allowed / 1000
                draft["initial_move_ms"] = plan.get("initial_move_ms", 0) + allowed
            else:
                opening = interval_move_value(plan.get('audio_moves', ()), interval)
                _, draft['audio_moves'] = replace_interval_move(plan, plan.get('audio_moves', ()), interval, opening + allowed)
            self.preview.set_correction_waveform_draft(draft, defer_listening=True)
        elif self._audio_move_draft:
            self.preview.clear_correction_waveform_draft()
        self._audio_move_draft = allowed
        return allowed

    def _finish_audio_move(self, commit):
        _, _, _, interval = self._audio_move_gesture
        delta = self._audio_move_draft
        self._audio_move_gesture = self._audio_move_draft = None
        if commit and delta:
            with self._review_edit():
                if interval is None:
                    self._initial_move_ms += delta
                else:
                    self._replace_saved_move(interval, interval_move_value(self._active_audio_moves(), interval) + delta)
                self.preview.clear_correction_waveform_draft()
                self._notify_preview_plan_changed(defer_listening=True)
                if interval is None or interval[0] == 0.:
                    self._mark_initial_delay_reviewed()
            self.audioMoveChanged.emit()
        elif delta:
            self.preview.clear_correction_waveform_draft()

    def _apply_initial_window_size(self):
        """Prepara o tamanho antes da exibição; a análise embutida usa o pai."""
        if self.isWindow():
            self.setWindowState(Qt.WindowState.WindowNoState)
            place_analysis_centered(self)
        else:
            parent = self.parentWidget()
            if parent is not None:
                self.resize(parent.window().size())

    def _setup_compact_mode(self):
        self.compact_audio_controls = QWidget(self.preview.wave_panel)
        self.compact_audio_controls.setObjectName("checkpointCompactAudioControls")
        self.compact_audio_controls.hide()
        self.compact_layout = CompactPreviewLayout(
            self.preview, complete_option=True, compact_audio_controls=self.compact_audio_controls,
            fixed_compact=self._fixed_compact_mode)
        self.complete_mode = self.compact_layout.checkbox
        self.selection_buttons.insertWidget(0, self.complete_mode)
        self.compact_restore = ThemeChevronPushButton(_t("restore_menu"), self)
        self.compact_restore.setObjectName("compactRestoreMenu")
        self.compact_restore.setFixedHeight(28)
        self.compact_restore.setAutoDefault(False)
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
            self.selection_buttons.indexOf(self.btn_layout) + 1, self.compact_restore)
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
        for button in (self.btn_restore_point, self.btn_restore, self.btn_toggle_all):
            button.setVisible(not compact)
        self.compact_restore.setVisible(compact)
        self.preview.btn_use.setText(self._complete_use_text)
        self.points_count.setVisible(not compact)
        if self.analysis_panel is not None:
            self._set_analysis_compact(compact)
        self._update_workspace_height()

    def _set_analysis_compact(self, compact):
        panel = self.analysis_panel
        if compact:
            self._complete_chart_expanded = panel.btn_chart.isChecked()
            self._analysis_layout.removeWidget(panel)
            self.compact_analysis.body.layout().addWidget(panel)
            panel.btn_chart.hide()
            panel.btn_chart.setChecked(True)
            self.compact_analysis.show()
            self.compact_analysis.button.show()
        else:
            self.compact_analysis.body.layout().removeWidget(panel)
            self._analysis_layout.addWidget(panel)
            panel.btn_chart.show()
            panel.btn_chart.setChecked(self._complete_chart_expanded)
            self.compact_analysis.hide()
            self.compact_analysis.button.hide()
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
        arrow_fg, arrow_bg, arrow_border = self.preview._time_arrow_palette
        # The independent window no longer inherits these rules from MainWindow.
        # Local preview and checkpoint rules remain later/more specific.
        from ui.main_window import analysis_inherited_theme_qss
        theme = "cobalto" if cobalt else "escuro" if is_dark else "claro"
        self._smart_theme = theme
        self.setStyleSheet(analysis_inherited_theme_qss(theme) + self.preview.styleSheet() +
            f"QWidget#checkpointPointsPanel, QWidget#previewCompactAnalysis {{background:{bg};}}"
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
            "QTableWidget#unifiedCheckpointTable::indicator {width:16px; height:16px;}"
            "QTableWidget#unifiedCheckpointTable QToolButton {padding:1px 5px;}"
            f"QToolButton#checkpointFillHeader {{background:{header_bg};}}"
            "QToolButton#checkpointFillMode {background:transparent;}"
            "QTableWidget#unifiedCheckpointTable QToolButton#checkpointFillHeader, "
            "QTableWidget#unifiedCheckpointTable QToolButton#checkpointFillMode "
            f"{{border:none; border-radius:0; padding:0 {FILL_BUTTON_RIGHT_PADDING}px "
            f"0 {FILL_BUTTON_LEFT_PADDING}px;}}"
            "QTableWidget#unifiedCheckpointTable QToolButton#checkpointRemoveBreak "
            "{background:transparent; border:none; padding:0;}"
            "QTableWidget#unifiedCheckpointTable QComboBox {padding-top:1px; padding-bottom:1px;}"
            f"QLineEdit#checkpointValueEditor {{background:{arrow_bg}; color:{arrow_fg}; "
            f"border:1px solid {arrow_border}; border-radius:3px; padding:1px 4px;}}"
            f"QToolButton:checked {{background:{field};}} QToolButton:hover {{background:{header_bg};}}"
            + obter_estilo_pressao_botao("QToolButton", padding_vertical=5)
            + obter_estilo_pressao_botao("QTableWidget#unifiedCheckpointTable QToolButton", padding_vertical=1)
            + obter_estilo_pressao_botao(
                "QTableWidget#unifiedCheckpointTable QToolButton#checkpointFillHeader",
                "QTableWidget#unifiedCheckpointTable QToolButton#checkpointFillMode",
                "QTableWidget#unifiedCheckpointTable QToolButton#checkpointRemoveBreak",
            ))
        for editor in self.table.findChildren(VideoTimeEdit, "checkpointValueEditor"):
            editor.set_arrow_theme(*self.preview._time_arrow_palette)
        self._initial_move_editor.set_arrow_theme(*self.preview._time_arrow_palette)
        self.table.verticalHeader().setDefaultSectionSize(max(26, self.table.fontMetrics().height() + 10))
        for button, action in ((self.preview.btn_use, "insert_break"), (self.btn_move_audio, "move_audio")):
            button.configure_icons(*self.preview._control_icon_colors, compact=False)
            button.set_control_action(action, _t(action), _t(action + "_tip"))
        self._update_break_icons()
        normal, _, disabled = self.preview._control_icon_colors
        self._update_review_icons(normal, disabled)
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
        self._refresh_audio_move_controls()
        self._smart_refresh_display()
        self.table.viewport().update()
        banner_fg = fg if cobalt else "#f1fff6"
        self.no_breaks_banner.setStyleSheet(
            "QFrame#temporalNoBreaksBanner {background:#123d2c; border:1px solid #35865c;"
            "border-left:5px solid #65d497; border-radius:8px;}"
            f"QLabel {{background:transparent; border:none; color:{banner_fg};}}"
            f"QToolButton#dismissNoBreaksBanner {{background:transparent; color:{banner_fg};"
            "border:1px solid transparent; border-radius:4px; padding:0; font-size:21px;}"
            "QToolButton#dismissNoBreaksBanner:hover, QToolButton#dismissNoBreaksBanner:focus "
            "{background:#1b503a; border-color:#65d497;}"
            "QToolButton#dismissNoBreaksBanner:pressed {background:#0d3022;}"
            + obter_estilo_pressao_botao("QToolButton#dismissNoBreaksBanner"))
        self._style_manual_inconclusive_banner()

    def _analysis_title_label(self):
        return _t("unified_title")

    def retranslate_sync_menu(self):
        super().retranslate_sync_menu()
        self._smart_refresh_display()

    def set_manual_inconclusive_banner(self):
        self._manual_inconclusive_banner = True
        self.retranslate_no_breaks_banner()
        self._style_manual_inconclusive_banner()
        self.btn_dismiss_no_breaks.show()
        self.no_breaks_banner.show()
        self._queue_workspace_fit()

    def _style_manual_inconclusive_banner(self):
        if not getattr(self, "_manual_inconclusive_banner", False):
            return
        bg, fg = ("#3b311a", "#f1c40f") if self._is_dark else ("#fff4d4", "#795400")
        self.no_breaks_banner.setStyleSheet(
            f"QFrame#temporalNoBreaksBanner {{background:{bg}; border:1px solid #b8860b;"
            "border-left:5px solid #d6a51b; border-radius:8px;}"
            f"QLabel {{background:transparent; border:none; color:{fg};}}"
            f"QToolButton#dismissNoBreaksBanner {{background:transparent; color:{fg};"
            "border:1px solid transparent; border-radius:4px; padding:0; font-size:21px;}"
            "QToolButton#dismissNoBreaksBanner:hover, QToolButton#dismissNoBreaksBanner:focus "
            f"{{background:{'#51421d' if self._is_dark else '#f7e3a7'}; border-color:#d6a51b;}}"
            f"QToolButton#dismissNoBreaksBanner:pressed {{background:{'#2d2513' if self._is_dark else '#efd58d'};}}"
            + obter_estilo_pressao_botao("QToolButton#dismissNoBreaksBanner"))

    def retranslate_no_breaks_banner(self):
        manual = getattr(self, "_manual_inconclusive_banner", False)
        self.no_breaks_title.setText(tr("analysis_inconclusive_title") if manual else _t("no_breaks_title"))
        self.no_breaks_detail.setText(tr("analysis_manual_detail") if manual else _t("no_breaks_detail"))
        close_text = tr("btn_fechar")
        self.btn_dismiss_no_breaks.setAccessibleName(close_text)
        self.btn_dismiss_no_breaks.setToolTip(close_text)

    def _dismiss_no_breaks_banner(self):
        self.no_breaks_banner.hide()
        self._queue_workspace_fit()

    def _place_chart_button(self, button):
        parent = button.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().removeWidget(button)
        button.setFixedHeight(self.btn_points.height())
        button.setSectionSymbol(f"sync_{self.HELP_ENGINE}")
        self.points_header_layout.insertWidget(1, button)

    def attach_analysis(self, result):
        if not self.table.rowCount():
            self._refresh_mapping()
        panel = self._create_analysis_panel(result)
        self._place_chart_button(panel.btn_chart)
        no_breaks = bool(result.get("ok", False) and not result.get("transitions", []))
        self.no_breaks_banner.setVisible(no_breaks and not result.get("manual_review"))
        if result.get("manual_review"):
            self.set_manual_inconclusive_banner()
        panel.btn_chart.setChecked(False)
        content_margin = VideoRefinementDialog.CONTENT_MARGIN
        panel_layout = QVBoxLayout()
        panel_layout.setContentsMargins(content_margin, 0, content_margin, 0)
        panel_layout.addWidget(panel)
        self._analysis_layout = panel_layout
        points_layout = self.points_panel.layout()
        points_layout.insertLayout(points_layout.count() - 1, panel_layout)
        self.lbl_operation_status.setContentsMargins(content_margin, 0, content_margin, 0)
        panel.layoutChanged.connect(self._update_workspace_height)
        self.compact_analysis = CollapsibleSection(_t("analysis_title"), self.points_panel)
        self._analysis_help.associate(self.compact_analysis.button, "results.temporal")
        self.compact_analysis.setObjectName("previewCompactAnalysis")
        self.compact_analysis.layout().setContentsMargins(content_margin, 0, content_margin, 0)
        analysis_body = QVBoxLayout(self.compact_analysis.body)
        analysis_body.setContentsMargins(0, 0, 0, 0)
        points_layout.insertWidget(points_layout.count() - 1, self.compact_analysis)
        self.compact_analysis.hide()
        self._place_chart_button(self.compact_analysis.button)
        self.compact_analysis.button.hide()
        self.compact_analysis.layoutChanged.connect(self._update_workspace_height)
        if self.compact_layout.enabled:
            self._set_analysis_compact(True)
        self._update_workspace_height()
        self._queue_workspace_fit()
        manager = self._review_shortcuts
        def chart_button():
            return self.compact_analysis.button if self.compact_analysis.button.isVisible() else panel.btn_chart
        manager.bind('chart', lambda: chart_button().click(),
                     lambda: chart_button().isVisible() and chart_button().isEnabled())
        manager.tip(panel.btn_chart, 'chart')
        manager.tip(self.compact_analysis.button, 'chart')

    def set_review_enabled(self, enabled):
        self._review_enabled = bool(enabled)
        self.set_running(False)

    def set_running(self, running):
        super().set_running(running)
        self.preview.setEnabled(not running)
        self.btn_move_audio.setEnabled(self._review_enabled and not running)
        if running or not self._review_enabled:
            self.btn_move_audio.setChecked(False)
        self.preview.control_panel.setEnabled(not running)
        self.compact_audio_controls.setEnabled(not running)
        if running:
            self.preview.player.pause()
        self._update_use_button_availability()
        self._refresh_audio_move_controls()
        self._smart_refresh_display()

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
        if self.HELP_ENGINE == "temporal":
            self._smart_refresh_display()

    def prepare_for_show(self):
        """Finaliza a apresentação antes da primeira pintura da janela."""
        self.ensurePolished()
        if not self._initial_sizes_set:
            self._prepare_custom_layout()
        self._initial_sizes_set = True
        self.layout().activate()
        self._update_table_height()
        self._fit_workspace_to_window(allow_hidden=True)
        self._fitting_columns.fit(allow_hidden=True)
        self.workspace_scroll.verticalScrollBar().setValue(0)
        self.workspace_scroll.setFocus(Qt.FocusReason.OtherFocusReason)
        self.preview.prepare_initial_waveform()

    def finish_opening_layout(self):
        """Estabiliza as áreas já dimensionadas, antes da primeira pintura."""
        self._preparing_initial_layout = True
        try:
            if self._opening_custom_layout is not None:
                layout, self._opening_custom_layout = self._opening_custom_layout, None
                self._apply_analysis_layout(layout)
            root = self.window()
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
            if self._automatic_workspace_size and self.preview.show_waveform.isChecked():
                self._match_adjusted_waveform_height()
                self._sync_opening_scrollbars()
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
        if (not self._initial_sizes_set or not self._automatic_workspace_size
                or self._workspace_fit_pending or self._preparing_initial_layout):
            return
        self._workspace_fit_pending = True
        self._workspace_fit_timer.start(0)

    def _fit_workspace_to_window(self, allow_hidden=False):
        self._workspace_fit_timer.stop()
        self._workspace_fit_pending = False
        if (not self._automatic_workspace_size
                or not self.isVisible() and not allow_hidden):
            return
        self.points_panel.layout().activate()
        points_height = self._points_panel_height()
        splitter = self.preview.preview_splitter
        preview_extra = max(0, self.preview.minimumHeight() - splitter.height())
        available = (self.workspace_scroll.viewport().height() - points_height
                     - self.workspace_splitter.handleWidth() - splitter.handleWidth()
                     - preview_extra)
        if not self.preview._reference_has_video:
            # Nenhuma altura é reservada ao painel de vídeo oculto.
            minimum_wave = max(self.preview.wave_region.minimumHeight(),
                               self.preview.wave_region.minimumSizeHint().height())
            wave_height = max(minimum_wave, available + splitter.handleWidth())
            splitter.setSizes([0, wave_height if self.preview.show_waveform.isChecked() else minimum_wave])
            self._update_workspace_height()
            return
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
        if hasattr(self, "_synchrony_timer"):
            self._pause_temporal_synchrony()
        self._restore_waveform_resize_video_updates()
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
        tracks = self.preview.dual_waveform.splitter
        track_sizes = tracks.sizes()
        track = tracks.widget(index)
        minimum = max(track.minimumHeight(), track.minimumSizeHint().height())
        height = min(track.maximumHeight(), max(minimum, height))
        if height == track_sizes[index]:
            return
        video_stack = self.preview.video_stack
        if (height < track_sizes[index] and video_stack.currentWidget() is self.preview.frame_view
                and video_stack.updatesEnabled()):
            # Ao encolher, o Qt repinta o painel sob a janela nativa de vídeo.
            # Preserva esse fundo até soltar. O vídeo nativo segue apresentando quadros.
            video_stack.setUpdatesEnabled(False)
            self._waveform_resize_suspended_video_updates = True
        self._automatic_workspace_size = False
        preview_splitter = self.preview.preview_splitter
        sizes = preview_splitter.sizes()
        previous_total = sum(track_sizes)
        track_sizes[index] = height
        tracks.setSizes(track_sizes)
        # Descarta os mínimos calculados com a altura anterior antes que
        # o splitter externo limite a nova altura da região.
        panel = tracks.parentWidget()
        while panel is not preview_splitter:
            panel.layout().invalidate()
            panel.layout().activate()
            panel = panel.parentWidget()
        sizes[1] += sum(tracks.sizes()) - previous_total
        preview_splitter.setSizes(sizes)
        self._update_workspace_height()

    def _match_adjusted_waveform_height(self):
        dual = self.preview.dual_waveform
        upper, lower = self.preview.waveform, dual.lower
        # Mede os gráficos sem a régua e mantém intacta a altura da faixa azul.
        upper_inset = upper.height() - round(upper._plot_rect().height())
        lower_inset = lower.height() - round(lower._plot_rect().height())
        upper_size, lower_size = dual.splitter.sizes()
        adjusted = upper_size - upper_inset + lower_inset
        preview_splitter = self.preview.preview_splitter
        sizes = preview_splitter.sizes()
        lower.setMinimumHeight(upper.minimumHeight() - upper_inset + lower_inset)
        dual.splitter.refresh()
        panel = dual.splitter.parentWidget()
        while panel is not preview_splitter:
            panel.layout().invalidate()
            panel.layout().activate()
            panel = panel.parentWidget()
        sizes[1] += adjusted - lower_size
        preview_splitter.setSizes(sizes)
        # A distribuição inicial continua flexível até o primeiro arraste manual.
        QSplitter.setSizes(dual.splitter, [upper_size, adjusted])
        self._update_workspace_height()

    def _restore_waveform_resize_video_updates(self):
        if self._waveform_resize_suspended_video_updates:
            self._waveform_resize_suspended_video_updates = False
            self.preview.video_stack.setUpdatesEnabled(True)

    def _update_footer_margins(self):
        self._footer_margins_timer.stop()
        # O rodapé fica fora da rolagem vertical e segue a borda útil do conteúdo.
        content_margin = VideoRefinementDialog.CONTENT_MARGIN
        scrollbar_width = self.workspace_scroll.width() - self.workspace_scroll.viewport().width()
        self.selection_buttons.setContentsMargins(
            content_margin, 0, content_margin + max(0, scrollbar_width), 0)

    def eventFilter(self, watched, event):
        if (watched is getattr(self, 'btn_initial_audio_move', None)
                and event.type() == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.RightButton
                and self.btn_initial_audio_move.isEnabled() and self.btn_move_audio.isChecked()):
            self._edit_initial_audio_move(reset=True)
            event.accept()
            return True
        if (watched is getattr(self, '_initial_move_editor', None)
                and event.type() in (QEvent.Type.KeyPress, QEvent.Type.ShortcutOverride)
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Escape)):
            if event.type() == QEvent.Type.KeyPress:
                self._finish_initial_move_edit(commit=event.key() != Qt.Key.Key_Escape)
            event.accept()
            return True
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.LeftButton):
            self._cancel_table_seek()
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick)
                and event.button() == Qt.MouseButton.RightButton
                and not getattr(self, "_checkpoint_ready", False)
                and self.table.isEnabled() and not self.preview._closed):
            index = self.table.indexAt(event.position().toPoint())
            if index.isValid() and index.column() == 2:
                # O primeiro clique também não deve selecionar a linha.
                if event.type() == QEvent.Type.MouseButtonDblClick:
                    self._cancel_table_seek()
                    self._reset_video_reference_time(index.row())
                event.accept()
                return True
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() == QEvent.Type.MouseButtonDblClick
                and event.button() == Qt.MouseButton.RightButton):
            index = self.table.indexAt(event.position().toPoint())
            if index.isValid() and index.column() == self.table.property('audioMoveColumn'):
                self._cancel_table_seek()
                self._edit_move_targets(self._move_targets(index.row()), reset=True)
                event.accept()
                return True
            if (index.isValid() and getattr(self, "_checkpoint_ready", False) and index.column() == 3
                    and index.row() in self._manual_openings and self._can_align_waveform(index.row())):
                self._cancel_table_seek()
                self._reset_manual_delay(index.row())
                event.accept()
                return True
            if (index.isValid() and index.column() == self.table.property("correctionColumn")
                    and self._can_align_waveform(index.row()) and not self.preview._closed):
                self._cancel_table_seek()
                self._reset_waveform_alignment(index.row())
                event.accept()
                return True
            if index.isValid() and index in self.table.selectedIndexes():
                self._restore_selected_point()
                event.accept()
                return True
        if (hasattr(self, "table") and watched is self.table.viewport()
                and event.type() == QEvent.Type.MouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton):
            self._cancel_table_seek()
            index = self.table.indexAt(event.position().toPoint())
            if index.isValid():
                self.table.setProperty("clickSelectionVisible", True)
                self.table.viewport().update()
                if index.column() == 5 and index.row() == self._active_row:
                    # Uma linha já ativa também pode voltar ao tempo do checkpoint.
                    self._activate_row(index.row(), keep_waveform_zoom=True)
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
        self._cancel_table_seek()
        self.table.setProperty("clickSelectionVisible", False)
        self.table.clearSelection()
        self.table.viewport().update()

    def _update_use_button_availability(self, *args):
        if self.preview._closed or self._history_loading:
            return
        selected = bool(self._review_enabled and self.table.isEnabled()
                        and self.table.selectedIndexes())
        self.preview.btn_use.setToolTip(_t("insert_break_tip"))
        self.preview.set_use_button_allowed(self._review_enabled and self.table.isEnabled())
        if hasattr(self, "btn_restore_point"):
            self.btn_restore_point.setEnabled(selected)
            self.btn_restore_point.setToolTip(
                _t("restore_point_tip") if selected else _t("select_point_tip"))

    def _update_points_count(self):
        self.btn_points.setText(f"{_t('compact_points')} ({self.table.rowCount()})")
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

    def _request_break(self):
        preview = self.preview
        time = preview._wave_seek_target
        if time is None:
            time = preview._selected_time
        preview._pause_player()
        dialog = QDialog(self)
        dialog.setWindowTitle(_t("insert_break"))
        layout = QVBoxLayout(dialog)
        layout.addWidget(QLabel(_t("insert_break_at", time=preview._format_player_time(time))))
        amount_hint = QLabel(_t("insert_break_amount"))
        amount_hint.setWordWrap(True)
        layout.addWidget(amount_hint)
        amount = _BreakCorrectionSpinBox(dialog)
        amount.setRange(-round(self._dubbed_dur * 1000), round(self._dubbed_dur * 1000))
        amount.setSuffix(" ms")
        amount.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        values = QHBoxLayout()
        values.addWidget(amount)
        for value in (50, 100, 1000):
            preset = QPushButton(f"{value} ms", dialog)
            preset.setAutoDefault(False)
            preset.setEnabled(value <= amount.maximum())
            preset.clicked.connect(lambda checked=False, value=value: amount.add_preset(value))
            values.addWidget(preset)
        values.addStretch()
        layout.addLayout(values)
        through_end = QCheckBox(_t("insert_break_through_end"), dialog)
        through_end.setToolTip(_t("insert_break_through_end_tip"))
        layout.addWidget(through_end)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel)
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        layout.addWidget(buttons)
        original_view = preview.waveform.visible_range()

        def update_preview():
            value = amount.value()
            if hasattr(preview, "set_correction_waveform_draft"):
                if (self._preview_insert_break(time, value / 1000., through_end.isChecked())
                        and preview.show_waveform.isChecked()
                        and not original_view[0] <= time <= original_view[1]):
                    preview.waveform.center_on(time)

        amount.valueChanged.connect(update_preview)
        through_end.toggled.connect(update_preview)
        buttons.button(QDialogButtonBox.StandardButton.Cancel).setFocus()
        self._place_break_dialog(dialog)
        update_preview()
        inserted = False
        try:
            if dialog.exec() == QDialog.DialogCode.Accepted:
                self._insert_break(time, amount.value() / 1000., through_end.isChecked())
                inserted = True
        except ValueError as error:
            self._avisar(str(error))
        finally:
            if hasattr(preview, "clear_correction_waveform_draft"):
                preview.clear_correction_waveform_draft()
            if not inserted and preview.waveform.visible_range() != original_view:
                preview.waveform.set_visible_range(*original_view)
            dialog.deleteLater()

    def _place_break_dialog(self, dialog):
        window = self.window()
        available = window.screen().availableGeometry()
        dialog.adjustSize()
        # Cria a moldura nativa antes de medir o tamanho externo do diálogo.
        dialog.winId()
        frame = dialog.frameGeometry()
        frame.moveCenter(window.frameGeometry().center())
        dialog.move(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)),
                    max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))

    def _preview_insert_break(self, time, jump, through_end):
        try:
            row, state = self._insert_break_state(time, jump, through_end)
            plan = self._insert_break_waveform_plan(row, state)
        except (ValueError, TypeError, IndexError, KeyError):
            plan = None
        if plan is None:
            self.preview.clear_correction_waveform_draft()
        else:
            # A prévia inclui a nova linha antes de a tabela ser confirmada.
            # Esses números são somente de apresentação, sem alterar o plano.
            manual = {point + (point >= row) for point in self._manual_break_rows} | {row}
            plan = {**plan, "checkpoint_numbers": {
                point: f"{point + 1}{'*' if point in manual else ''}"
                for point in range(len(state["video_times"]))}}
            self.preview.set_correction_waveform_draft(plan)
        return plan is not None

    def _insert_break_waveform_plan(self, row, state):
        provider = getattr(self, "_break_waveform_plan_provider", None)
        if provider is None:
            return None
        original_jumps = list(self._original_jumps)
        original_jumps.insert(row, 0.)
        jumps = self._effective_jumps(state["selected"], drafts=state["jump_drafts"], original_jumps=original_jumps)
        selected = []
        times = {}
        for point, jump in jumps.items():
            time = state["video_refined_times"].get(point, _parse_time_text(state["video_times"][point]))
            times[point] = time
            if point == row:
                transition = {"time": time, "jump": 0., "manual_break": True}
            else:
                old_row = point - (point > row)
                source = self._break_source_rows[old_row]
                transition = (self._base_transitions[source] if source is not None else
                              {"time": self._original_video_times[old_row], "jump": 0., "manual_break": True})
            explicit_jump = abs(jump - original_jumps[point]) > 1e-9 or transition.get("manual_break")
            item = {"index": point, "transition": transition,
                    "jump": jump if explicit_jump else None, "loop": point in state["loops"],
                    "manual_break_initial_offset": state["manual_break_initial_offset"]}
            if "initial_sync" in state:
                item["initial_sync_offset"] = sum(state["initial_sync"])
            selected.append(item)
        return provider(selected=selected, reference_times=times)

    def _configure_break_table_columns(self):
        move_column = self.table.columnCount()
        self.table.setColumnCount(move_column + 1)
        self.table.setProperty('audioMoveColumn', move_column)
        self.table.setHorizontalHeaderItem(move_column, QTableWidgetItem(_t('move_audio')))
        self.table.horizontalHeaderItem(move_column).setToolTip(_t('move_audio_value_tip'))
        header = self.table.horizontalHeader()
        header.moveSection(header.visualIndex(move_column), header.visualIndex(self.table.property('correctionColumn')) + 1)
        self._refresh_audio_move_controls()
        if getattr(self, "_checkpoint_ready", True):
            self._add_smart_sync_column(8 if getattr(self, "_checkpoint_ready", False) else None)
        column = self.table.columnCount()
        self.table.setColumnCount(column + 1)
        remove_header = QTableWidgetItem()
        remove_header.setData(Qt.ItemDataRole.UserRole, "trash")
        self.table.setHorizontalHeaderItem(column, remove_header)
        self.table.setProperty("removeBreakColumn", column)
        self.table.setColumnHidden(column, True)
        header = self.table.horizontalHeader()
        header.moveSection(header.visualIndex(column), 0)
        # Preserve a ordem intermediária usada pela montagem segmentada.
        if getattr(self, "_checkpoint_ready", True):
            header.moveSection(header.visualIndex(5), 0)
        self._update_break_icons()
        self._fitting_columns.configure(
            fixed_columns=(0, 5, column), settings_key=self.COLUMN_SETTINGS_KEY,
            matching_widths={5: 0, column: 0})

    def _update_break_icons(self):
        normal, _, disabled = self.preview._control_icon_colors
        self.table.horizontalHeader().setIconSize(QSize(16, 16))
        self._remove_break_icon = _make_icon("remove", normal, disabled)
        for button in self.table.findChildren(QToolButton, "checkpointRemoveBreak"):
            button.setIcon(self._remove_break_icon)
        controls = [(0, "power", _t("checkpoint_mark_tip"))]
        remove_column = self.table.property("removeBreakColumn")
        if isinstance(remove_column, int):
            remove_header = self.table.horizontalHeaderItem(remove_column)
            # A análise segmentada recompõe suas colunas antes de recriar a
            # coluna de exclusão. Não aplique o ícone a uma coluna de dados.
            if remove_header is not None and remove_header.data(Qt.ItemDataRole.UserRole) == "trash":
                controls.append((remove_column, "trash", _t("remove_break")))
        for column, action, description in controls:
            item = self.table.horizontalHeaderItem(column)
            if item is not None:
                item.setText("")
                item.setIcon(_make_icon(action, normal, disabled))
                item.setData(Qt.ItemDataRole.UserRole, action)
                item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                item.setToolTip(description)
                item.setData(Qt.ItemDataRole.AccessibleTextRole, description)

    def _capture_break_rows(self):
        self._base_break_rows = list(zip(self._original_video_times, self._original_audio_cuts,
                                         self._original_jumps))
        self._base_break_items = [[(item.text(), item.flags(), item.toolTip(),
                                    item.data(Qt.ItemDataRole.TextAlignmentRole))
                                   if (item := self.table.item(row, column)) is not None else None
                                   for column in range(self.table.columnCount())]
                                  for row in range(self.table.rowCount())]
        self._break_source_rows = list(range(len(self._base_break_rows)))
        if getattr(self, "_checkpoint_ready", True):
            self._install_remove_break_buttons()

    def review_state(self):
        state = super().review_state()
        if not self._automatic_initial_offset_applied:
            state["automatic_initial_offset_applied"] = False
        if self._initial_sync is not None:
            state["initial_sync"] = self._initial_sync
        if self._initial_delay_reviewed:
            state["initial_delay_reviewed"] = True
        if self._smart_initial_result:
            state["smart_sync_initial_result"] = dict(self._smart_initial_result)
        if getattr(self, "_smart_results", None):
            state["smart_sync_results"] = dict(self._smart_results)
        if getattr(self, "_smart_move_rows", None):
            state["smart_sync_move_rows"] = dict(self._smart_move_rows)
        if self._splice_move_origins:
            state["splice_move_origins"] = dict(self._splice_move_origins)
        if self._manual_breaks:
            state["manual_breaks"] = [entry[:] for entry in self._manual_breaks]
        if self._removed_detected_rows:
            state["removed_detected_rows"] = list(self._removed_detected_rows)
        if self._manual_breaks or self._manual_break_initial_offset is not None:
            state["manual_break_initial_offset"] = self._manual_break_initial_offset
        return state

    def _restore_review_extra_state(self, state):
        self._automatic_initial_offset_applied = (
            not self.automatic_initial_offset or state.get("automatic_initial_offset_applied", True))

    def _restore_break_structure(self, entries, removed):
        self.preview.set_checkpoint_zoom_target(None)
        self._manual_breaks = [entry[:] for entry in entries]
        self._removed_detected_rows = list(removed)
        removed_rows = set(removed)
        rows = [(values, items, index) for index, (values, items) in
                enumerate(zip(self._base_break_rows, self._base_break_items))
                if index not in removed_rows]
        openings = [None] * len(rows)
        for entry in entries:
            row, time, cut = entry[:3]
            rows.insert(row, ((time, cut, 0.), None, None))
            openings.insert(row, tuple(entry[3:]) if len(entry) == 5 else None)
        self._manual_openings = {row: opening for row, opening in enumerate(openings) if opening is not None}
        self._original_video_times = [values[0] for values, _, _ in rows]
        self._original_audio_cuts = [values[1] for values, _, _ in rows]
        self._original_jumps = [values[2] for values, _, _ in rows]
        self._break_source_rows = [source for _, _, source in rows]
        self._manual_break_rows = {row for row, source in enumerate(self._break_source_rows) if source is None}
        self.preview.dual_waveform.lower.clear_splice_references()
        # O reset do modelo também limpa os controles que o Qt marcou como persistentes.
        self.table.clearContents()
        self.table.setRowCount(len(rows))
        remove_column = self.table.columnCount() - 1
        for row, (_, template, source) in enumerate(rows):
            manual = source is None
            for column in range(self.table.columnCount()):
                if column == remove_column:
                    continue
                item = QTableWidgetItem()
                if template is not None and template[column] is not None:
                    label, flags, tooltip, alignment = template[column]
                    item.setText(label)
                    item.setFlags(flags)
                    item.setToolTip(tooltip)
                    if alignment is not None:
                        item.setData(Qt.ItemDataRole.TextAlignmentRole, alignment)
                else:
                    item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
                    if column == 0:
                        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
                    if column == 2:
                        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsEditable)
                if column == 5:
                    item.setText(f"{row + 1}*" if manual else str(row + 1))
                    item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                    item.setToolTip(_t("insert_break_manual") if manual else _t("checkpoint_seek_tip"))
                self.table.setItem(row, column, item)
        self._install_remove_break_buttons()

    def _install_remove_break_buttons(self):
        column = self.table.columnCount() - 1
        count = self.table.rowCount()
        self.table.setColumnHidden(column, count == 0)
        for row in range(count):
            # O Qt torna a célula atual quando seu widget direto recebe foco.
            container = QWidget(self.table)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            button = QToolButton(container)
            button.setObjectName("checkpointRemoveBreak")
            button.setIcon(self._remove_break_icon)
            button.setIconSize(QSize(13, 13))
            remove_label = _t("remove_break")
            button.setAccessibleName(remove_label)
            button.setToolTip(remove_label)
            if hasattr(self, "_review_shortcuts"):
                self._review_shortcuts.tip(button, "delete")
            button.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
            button.clicked.connect(lambda checked=False, row=row: self._remove_break(row))
            layout.addWidget(button)
            self.table.setCellWidget(row, column, container)
        self._install_smart_sync_buttons()

    def _remove_break(self, row):
        if (not self._review_enabled or self._review_running or self.preview._closed
                or not 0 <= row < self.table.rowCount()):
            return
        state = self.review_state()
        entries = state.get("manual_breaks", [])
        source = self._break_source_rows[row]
        # As posições registradas valem no momento de cada inserção.
        if source is None:
            origins = [None] * (len(self._base_break_rows) - len(self._removed_detected_rows))
            for index, entry in enumerate(entries):
                origins.insert(entry[0], index)
            removed_index = origins[row]
            removed_position = entries.pop(removed_index)[0]
            later_entries = entries[removed_index:]
        else:
            removed_position = source - sum(index < source for index in self._removed_detected_rows)
            state.setdefault("removed_detected_rows", []).append(source)
            later_entries = entries
            if "delay_values" not in state:
                self._preserve_temporal_levels_after_removal(state, row)
        for entry in later_entries:
            if entry[0] > removed_position:
                entry[0] -= 1
            else:
                removed_position += 1

        del state["video_times"][row]
        smart_rows = state.get("smart_sync_move_rows", {})
        if row in smart_rows:
            move = smart_rows.pop(row)
            state["audio_moves"] = tuple(entry for i, entry in enumerate(state["audio_moves"]) if i != move)
            state["smart_sync_move_rows"] = {point: i - (i > move) for point, i in smart_rows.items()}
        for key in ("selected", "loops", "reviewed_rows"):
            if key in state:
                state[key] = [point - (point > row) for point in state[key] if point != row]
        for key in ("jump_drafts", "video_refined_times", "video_refined_cuts", "delay_values",
                    "correction_drafts", "fill_modes", "splice_move_origins", "preview_intervals",
                    "smart_sync_results", "smart_sync_move_rows"):
            if key in state:
                state[key] = {point - (point > row): value for point, value in state[key].items() if point != row}
        state.pop("audio_previews", None)
        if not entries and not state.get("removed_detected_rows"):
            state.pop("manual_break_initial_offset", None)
        with self._review_edit():
            try:
                self.restore_review_state(state, preserve_audio_preview=True)
            except ValueError as error:
                self._avisar(str(error))

    def _preserve_temporal_levels_after_removal(self, state, row):
        state["manual_break_initial_offset"] = self._temporal_break_initial_offset()
        if row not in state["selected"]:
            return
        level = self._initial_sync[1] if self._initial_sync is not None else 0.
        remaining_level = level
        for point, jump in self._effective_jumps(state["selected"]).items():
            level += jump
            if point > row:
                if abs(jump) >= 1e-9 and abs(level - remaining_level) < 1e-9:
                    state["selected"].remove(point)
                    if point in state["loops"]:
                        state["loops"].remove(point)
                    continue
                state["jump_drafts"][point] = level
            if point == row:
                continue
            remaining_level = level
            original_time = self._original_video_times[point]
            if state["video_times"][point] == format_time(original_time)[:12]:
                state["video_refined_times"].setdefault(point, original_time)

    def _insert_break_state(self, time, jump, through_end):
        state = self.review_state()
        times = [self._video_refined_times.get(row, _parse_time_text(value))
                 for row, value in enumerate(state["video_times"])]
        if (not self._review_enabled or self._review_running or self.preview._closed or not math.isfinite(time)
                or not 0 <= time < self._guide_dur or not math.isfinite(jump)
                or 0. < abs(jump) < .001 or any(value is None or abs(time - value) < .001 for value in times)
                or times != sorted(times)):
            raise ValueError(_t("insert_break_invalid"))
        row = bisect_left(times, time)
        selected = state["selected"]
        previous = next((point for point in reversed(selected) if point < row), None)
        following = next((point for point in selected if point >= row), None)
        cut, levels, drafts_key = self._break_levels(time, jump, previous, selected)
        base = levels[previous if previous is not None else -1]
        if drafts_key == "jump_drafts":
            base += self._temporal_break_initial_offset()
        in_initial_silence = time <= base and (time < base or jump > 0)
        if in_initial_silence:
            if time - min(0., jump) > base + 1e-9:
                raise ValueError(_t("outside_audio"))
            if abs(cut) < 1e-9:
                cut = 0.
        elif (time == 0 and jump != 0.) or not 0 <= cut < self._dubbed_dur:
            raise ValueError(_t("outside_audio"))
        if time + max(0., jump) >= (times[following] if following is not None else self._guide_dur):
            raise ValueError(_t("insert_break_invalid"))
        if previous is not None:
            preceding = next((point for point in reversed(selected) if point < previous), -1)
            if time < times[previous] + max(0., levels[previous] - levels[preceding]):
                raise ValueError(_t("insert_break_invalid"))
        for key in ("selected", "loops", "reviewed_rows"):
            if key in state:
                state[key] = [point + (point >= row) for point in state[key]]
        for key in ("jump_drafts", "video_refined_times", "video_refined_cuts", "delay_values",
                    "correction_drafts", "fill_modes", "splice_move_origins", "smart_sync_results",
                    "smart_sync_move_rows"):
            if key in state:
                state[key] = {point + (point >= row): value for point, value in state[key].items()}
        state.pop("audio_previews", None)
        preceding_level = levels[previous if previous is not None else -1]
        state.setdefault("manual_breaks", []).append([row, time, cut, jump, preceding_level + jump])
        if drafts_key == "jump_drafts":
            state["manual_break_initial_offset"] = self._temporal_break_initial_offset()
        state["video_times"].insert(row, format_time(time)[:12])
        state["video_refined_times"][row] = time
        state["video_refined_cuts"][row] = cut
        state["selected"].append(row)
        state["selected"].sort()
        if through_end:
            for point, level in levels.items():
                if point >= row:
                    state[drafts_key][point + 1] = level + jump
        state[drafts_key][row] = preceding_level + jump
        if "delay_values" in state:
            state["delay_values"][row] = preceding_level
            state["fill_modes"][row] = "silencio"
        return row, state

    def _insert_break(self, time, jump, through_end):
        row, state = self._insert_break_state(time, jump, through_end)
        with self._review_edit():
            self.restore_review_state(state, preserve_audio_preview=True)
            self.table.setProperty("clickSelectionVisible", True)
            self._activate_row(row, seek=False)

    def _break_levels(self, time, jump, previous, selected):
        adjustment = self._initial_sync[1] if self._initial_sync is not None else 0.
        levels = {-1: adjustment}
        level = adjustment
        for row, delta in self._effective_jumps(selected).items():
            level += delta
            levels[row] = level
        initial = self._temporal_break_initial_offset()
        before = levels.get(previous, adjustment) - adjustment
        return time - initial - before - min(0., jump), levels, "jump_drafts"

    def _temporal_break_initial_offset(self):
        selected = self._selected_jump_rows()
        if self._initial_sync is not None:
            offset = sum(self._initial_sync)
        elif self._manual_break_initial_offset is not None and (selected or not self._initial_move_ms):
            return self._manual_break_initial_offset
        else:
            offset = self._initial_smart_base()
        if not selected and self._initial_move_ms:
            offset += limit_initial_move(self._dubbed_dur, offset, self._initial_move_ms) / 1000
        return offset

    def _initial_smart_base(self):
        if self.automatic_initial_offset:
            return self.automatic_initial_offset if self._automatic_initial_offset_applied else 0.
        provider = getattr(self, "_break_initial_offset", None)
        return provider() if provider is not None else getattr(self.preview, "_initial_dubbed_offset", 0.)

    def get_point_selection(self, row):
        item = super().get_point_selection(row)
        if self._manual_breaks or self._removed_detected_rows:
            source = self._break_source_rows[row]
            if source is None:
                item["transition"] = {"time": self._original_video_times[row], "jump": 0., "manual_break": True}
                item["reference_time"] = self._video_refined_times.get(
                    row, _parse_time_text(self.table.item(row, 2).text()))
                if item["jump"] is None:
                    item["jump"] = 0.
            else:
                item["transition"] = self._base_transitions[source]
            item["manual_break_initial_offset"] = self._manual_break_initial_offset
        if self._initial_sync is not None:
            base, delta = self._initial_sync
            item["initial_sync_offset"] = base + delta
            selected = self._selected_jump_rows() | {row}
            if row == min(selected):
                time = self._video_refined_times.get(row)
                if time is not None:
                    jump = self._effective_jumps(selected)[row]
                    item["audio_cut"] = time - (base + delta + min(0., jump))
                elif self.table.item(row, 2).text().strip() == format_time(self._original_video_times[row])[:12]:
                    item["audio_cut"] = None
        return item

    def _on_current_cell_changed(self, row, column, previous_row, previous_column):
        if self._changing_row or row < 0 or row == self._active_row:
            return
        self._cancel_table_seek()
        if column in (2, self.table.property("correctionColumn"), self.table.property("audioMoveColumn")):
            # Seleciona a linha imediatamente, mas distingue o clique simples
            # do duplo clique de edição antes de navegar até o checkpoint.
            self._activate_row(row, seek=False, follow_waveform=False)
            self._pending_table_seek = QPersistentModelIndex(self.table.model().index(row, column))
            self._table_seek_timer.start(QApplication.doubleClickInterval())
        else:
            self._activate_row(row, follow_waveform=False)

    def _cancel_table_seek(self):
        self._table_seek_timer.stop()
        self._pending_table_seek = None

    def _seek_clicked_value_row(self):
        cell, self._pending_table_seek = self._pending_table_seek, None
        if (cell is not None and cell.isValid() and cell.row() == self._active_row
                and not self.preview._closed and self.isVisible()):
            self._activate_row(cell.row(), follow_waveform=False)

    def _checkpoint_zoom_time(self, row):
        return self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))

    def _on_checkpoint_clicked(self, row, _column):
        try:
            time = self._checkpoint_zoom_time(row)
        except (ValueError, TypeError, IndexError):
            time = None
        target = time if time is not None and 0 <= time <= self._guide_dur else None
        self.preview.set_checkpoint_zoom_target(target)

    def _on_checkpoint_double_clicked(self, row, column):
        self._cancel_table_seek()
        if column == self.table.property('audioMoveColumn') and len(self._move_targets(row)) > 1:
            self._edit_move_targets(self._move_targets(row))
            return
        if column in (2, self.table.property("correctionColumn"), self.table.property("audioMoveColumn")):
            self._activate_row(row, seek=False, follow_waveform=False)
        else:
            self._activate_row(row, keep_waveform_zoom=True)

    def _refresh_mapping(self):
        if not self.table.rowCount():
            if self.automatic_initial_offset:
                base = self._temporal_break_initial_offset()
            else:
                base = (sum(self._initial_sync) if self._initial_sync is not None
                        else getattr(self.preview, "_initial_dubbed_offset", 0.))
            self.preview.set_cut_mapping(lambda time: time - base, lambda cut: None)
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
        current, opening = self._waveform_correction_values(row)
        return current - opening

    def _opening_jump(self, row):
        if row in self._manual_openings:
            return self._manual_openings[row][0]
        return super()._opening_jump(row)

    def _waveform_correction_values(self, row):
        opening = self._opening_jump(row)
        return self._effective_jumps(self._selected_jump_rows()).get(row, opening), opening

    def _restore_point_values(self, row):
        super()._restore_point_values(row)
        selected = self._selected_jump_rows()
        if row in self._manual_openings and row in selected and not getattr(self, "_checkpoint_ready", False):
            self._jump_drafts = self._jump_drafts_for_value(
                row, self._opening_jump(row), self._effective_jumps(selected))

    def _preview_correction(self, row, text, *, exact_value=None):
        if self.preview._closed or not self._can_align_waveform(row) or self.preview._audio_preview_plan is None:
            return False
        value = _parse_jump_text(text) if exact_value is None else exact_value
        if value is None or not math.isfinite(value):
            return False
        try:
            plan = self._correction_waveform_plan(row, value)
        except (ValueError, TypeError, IndexError, KeyError):
            return False
        if plan is None:
            return False
        self.preview.set_correction_waveform_draft(plan, defer_listening=True)
        return True

    def _preview_waveform_alignment(self, row, delta):
        if self.preview._audio_preview_plan is None:
            return None
        if not self._can_align_waveform(row) or self.preview._closed:
            return False
        current, opening = self._waveform_correction_values(row)
        if not delta:
            return self._preview_correction(row, "", exact_value=current)
        if abs(current - opening + delta) <= 1e-9:
            return self._preview_correction(row, "", exact_value=opening)
        correction = self._waveform_alignment_text(row, delta)
        return correction is not None and self._preview_correction(row, correction)

    def _correction_waveform_plan(self, row, value):
        selected = self._selected_jump_rows()
        drafts = self._jump_drafts_for_value(row, value, self._effective_jumps(selected))
        previous_drafts, previous_cuts = self._jump_drafts, self._video_refined_cuts
        if drafts == previous_drafts:
            return self.preview._audio_preview_plan()
        # Calcula o plano com os mesmos cortes da confirmação, sem editar a tabela.
        self._jump_drafts, self._video_refined_cuts = drafts, dict(previous_cuts)
        try:
            for point in sorted(selected):
                text = self.table.item(point, 2).text()
                time = self._video_refined_times.get(point, _parse_time_text(text))
                if time is None or (not drafts and point not in self._video_refined_times
                                    and text == format_time(self._original_video_times[point])[:12]):
                    self._video_refined_cuts.pop(point, None)
                    continue
                try:
                    self._video_refined_cuts[point] = self._reference_audio_cut(point, time)
                except (ValueError, TypeError, IndexError):
                    self._video_refined_cuts.pop(point, None)
            error = self._jump_plan_error()
            if error:
                raise ValueError(error)
            return self.preview._audio_preview_plan()
        finally:
            self._jump_drafts, self._video_refined_cuts = previous_drafts, previous_cuts

    def _reset_waveform_alignment(self, row=None):
        row = self._active_row if row is None else row
        if not self._can_align_waveform(row):
            return
        current, opening = self._waveform_correction_values(row)
        if abs(current - opening) <= 1e-9:
            return
        self.preview._pause_player()
        self.preview._on_wave_navigation()
        self._set_waveform_correction(row, opening)

    def _set_waveform_correction(self, row, value):
        item = self.table.item(row, 3)
        with self._review_edit():
            self._edit_jump(item, exact_value=value)
            self._on_table_changed(item)

    def _waveform_correction_item(self, row):
        column = self.table.property("correctionColumn")
        return self.table.item(row, int(column) if column is not None else 3)

    def _waveform_alignment_text(self, row, delta):
        item = self._waveform_correction_item(row)
        current = _parse_jump_text(item.text())
        if current is not None:
            return f"{format_milliseconds((current + delta) * 1000.0, always_sign=True)} ms"

    def _apply_waveform_alignment(self, delta, row=None):
        """O arraste passa pelo mesmo campo, validação e histórico da edição manual."""
        row = self._active_row if row is None else row
        if not self._can_align_waveform(row):
            return
        correction = self._waveform_alignment_text(row, delta)
        if correction is None:
            return
        self.preview._pause_player()
        self.preview._on_wave_navigation()
        self._waveform_correction_item(row).setText(correction)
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

    def _preview_waveform_splice_move(self, row, cut, time):
        provider = self.preview._audio_preview_plan
        if provider is None:
            return None
        if not self._can_align_waveform(row) or not self._waveform_cut_is_valid(row, cut, time):
            return False
        previous_cuts, previous_times = self._video_refined_cuts, self._video_refined_times
        self._video_refined_cuts = {**previous_cuts, row: cut}
        self._video_refined_times = {**previous_times, row: time}
        try:
            plan = provider()
        except (ValueError, TypeError, IndexError, KeyError):
            return False
        finally:
            self._video_refined_cuts, self._video_refined_times = previous_cuts, previous_times
        self.preview.set_correction_waveform_draft(plan, defer_listening=True)
        return True

    def _move_waveform_splice(self, row, cut, time, *, origin):
        if not self._can_align_waveform(row) or not self._waveform_cut_is_valid(row, cut, time):
            return False
        with self._review_edit():
            if origin is None:
                self._splice_move_origins.pop(row, None)
                self.preview._pause_player()
            else:
                self._splice_move_origins.setdefault(row, origin)
            with QSignalBlocker(self.table):
                self._set_waveform_splice_cut(row, cut, time)
            if row == self._active_row:
                self._refresh_mapping()
        return True

    def _reset_waveform_splice_move(self, row, cut, time):
        origin = self._splice_move_origins.get(row)
        if origin is None or all(abs(a - b) <= 1e-9 for a, b in zip(origin, (cut, time))):
            return False
        return self._move_waveform_splice(row, *origin, origin=None)

    def _set_waveform_splice_cut(self, row, cut, time):
        self.set_video_cut(row, cut, time, defer_listening=True)

    def _activate_row(self, row, *, seek=True, follow_waveform=True, keep_waveform_zoom=False):
        if not 0 <= row < self.table.rowCount():
            return
        changed_row = row != self._active_row
        self._active_row = row
        if changed_row:
            self.preview.set_checkpoint_zoom_target(None)
        if not seek or not follow_waveform:
            self.preview._on_wave_navigation()
        if changed_row and hasattr(self.preview, "select_audio_preview_checkpoint"):
            self.preview.select_audio_preview_checkpoint(row)
        self._refresh_mapping()
        if not seek:
            self._select_table_row(row)
            return
        video_time = self._checkpoint_zoom_time(row)
        if video_time is not None and 0 <= video_time <= self._guide_dur:
            self.preview.set_checkpoint(
                video_time, self.preview._to_audio_cut, self.preview._validate_cut,
                preview_audio_offset=self.preview._preview_audio_offset,
                show_seek_target=follow_waveform, follow_waveform=follow_waveform)
            if follow_waveform:
                self.preview.waveform.center_on(video_time, keep_span=keep_waveform_zoom)
        else:
            self.preview.btn_use.setEnabled(False)
            self.preview.status.setText(_t("invalid_time"))
        self._select_table_row(row)


    def _on_table_changed(self, item):
        if self._formatting or self._updating_table or not hasattr(self, "preview") or self.preview._closed:
            return
        if item.column() == self.table.property('audioMoveColumn'):
            targets = self._move_targets(item.row())
            value = _parse_jump_text(item.text())
            if len(targets) == 1 and value is not None and math.isfinite(value):
                self._set_audio_move_value(targets[0], round(value * 1000))
            else:
                self._refresh_audio_move_controls()
            return
        self._update_points_count()
        if item.column() == 3 and self._allow_manual_jump:
            self.preview._pause_player()
            if not hasattr(self.preview, "plan_changed"):
                self.preview.audio_source.setCurrentIndex(1)
            self._activate_row(item.row(), seek=False)
            self._notify_preview_plan_changed(defer_listening=True)
            return
        self._refresh_mapping()
        if item.column() == 2 and item.row() == self._active_row:
            self._activate_row(self._active_row)
        if item.column() in (0, 2, 3, 4):
            self._notify_preview_plan_changed()

    def set_video_cut(self, row, audio_cut, video_time, *, defer_listening=False):
        super().set_video_cut(row, audio_cut, video_time)
        self._notify_preview_plan_changed(defer_listening=defer_listening)

    def _restore_selected_point(self):
        selected = self.table.selectedIndexes()
        if not selected or self.preview._closed:
            return
        row = selected[0].row()
        self._updating_table = True
        try:
            super()._restore_point(row)
        finally:
            self._updating_table = False
        self._activate_row(row)
        self._notify_preview_plan_changed()
        self._update_use_button_availability()

    def _reset_video_reference_time(self, row):
        item = self.table.item(row, 2)
        original = format_time(self._original_video_times[row])[:12]
        if (item.text().strip() == original and row not in self._video_refined_times
                and row not in self._video_refined_cuts):
            return
        previous_text = item.text()
        previous_times = self._video_refined_times.copy()
        previous_cuts = self._video_refined_cuts.copy()
        audio_items = [self.table.item(point, 1) for point in range(self.table.rowCount())]
        previous_audio = [audio_item.text() for audio_item in audio_items]
        with QSignalBlocker(self.table):
            self._video_refined_times.pop(row, None)
            self._video_refined_cuts.pop(row, None)
            item.setText(original)
            self._refresh_video_cuts()
            error = self._review_state_error()
            if error:
                self._video_refined_times = previous_times
                self._video_refined_cuts = previous_cuts
                item.setText(previous_text)
                for audio_item, text in zip(audio_items, previous_audio):
                    audio_item.setText(text)
            else:
                self._check_item_color(item)
        if error:
            self._avisar(error)
            return
        with self._review_edit():
            self._splice_move_origins.pop(row, None)
            self._on_table_changed(item)

    def _restore_times(self):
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

    def _cancel_drag_on_escape(self, event):
        if event.key() != Qt.Key.Key_Escape:
            return False
        # Após cancelar o arraste, a repetição do mesmo Esc não fecha a janela.
        if self.preview.dual_waveform.lower.cancel_drag() or (
                event.isAutoRepeat() and self.btn_move_audio.isChecked()):
            event.accept()
            return True
        return False

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self._cancel_smart_sync():
            event.accept()
            return
        if self._cancel_drag_on_escape(event):
            return
        if event.key() == Qt.Key.Key_Escape and self.isFullScreen():
            self.preview._toggle_fullscreen()
            event.accept()
            return
        if event.key() == Qt.Key.Key_Escape:
            if self._embedded:
                self.window().keyPressEvent(event)
            else:
                confirm_analysis_escape(self, self, event)
            return
        super().keyPressEvent(event)

    def accept(self):
        if self._smart_worker is None:
            super().accept()

    def done(self, result):
        stays_open = result == QDialog.DialogCode.Accepted and self.analysis_panel is not None
        if not stays_open and hasattr(self, "_synchrony_timer"):
            self._shutdown_temporal_synchrony()
        self._shutdown_smart_sync()
        super().done(result)

