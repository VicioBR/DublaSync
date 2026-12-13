import re

from PySide6.QtWidgets import (
    QFrame, QVBoxLayout, QLabel, QDialog, QTableWidget,
    QTableWidgetItem, QPushButton, QHBoxLayout, QHeaderView, QFileDialog,
    QProgressBar, QTextEdit, QApplication, QSizePolicy, QCheckBox, QComboBox, QWidget
)
from PySide6.QtCore import Qt, QSize, Signal, QEvent, QTimer, QSignalBlocker
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from ui.styles import configurar_barra_progresso, tema_ativo, tema_cobalto_ativo
from utils.translations import tr
from utils.audio_track_language import audio_track_language
from ui.widgets.batch_project_icons import project_action_icon
from ui.widgets.combo_option_delegate import COMBO_OPTION_HOVER_COLORS, ComboOptionOutlineDelegate

class DragDropCard(QFrame):
    file_dropped = Signal(str)
    files_dropped = Signal(list)
    file_cleared = Signal()
    right_clicked = Signal()

    def __init__(self, title: str, icon_text: str, allow_multiple: bool = False,
                 file_filter_key: str = "filtro_midia_legendas", *, icon_name: str | None = None,
                 show_clear_tip: bool = False):
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("DDCard")
        self.setMaximumHeight(140)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._current_style = ""
        self._has_file = False
        self.allow_multiple = allow_multiple
        self.file_filter_key = file_filter_key
        self._icon_name = icon_name
        self._default_icon_name = icon_name
        self._show_clear_tip = show_clear_tip
        self._right_click_timer = QTimer(self)
        self._right_click_timer.setSingleShot(True)
        app = QApplication.instance()
        self._right_click_timer.setInterval(
            app.doubleClickInterval() if app else 400
        )
        self._right_click_timer.timeout.connect(self.right_clicked.emit)

        layout = QVBoxLayout(self)
        layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.setSpacing(5)

        self.icon_label = QLabel("" if icon_name else icon_text)
        self.icon_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if icon_name:
            self.icon_label.setFixedSize(24, 24)
        self.title_label = QLabel(title)
        self.title_label.setAlignment(Qt.AlignmentFlag.AlignVCenter)
        self.title_label.installEventFilter(self)
        self.info_label = QLabel(tr("card_hint"))
        self.info_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.info_label.setWordWrap(True)
        self.info_label.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)

        title_layout = QHBoxLayout()
        title_layout.setContentsMargins(0, 0, 0, 0)
        title_layout.setSpacing(6)
        title_layout.addStretch()
        title_layout.addWidget(self.icon_label)
        title_layout.addWidget(self.title_label)
        title_layout.addStretch()

        layout.addLayout(title_layout)
        layout.addWidget(self.info_label)
        self.set_texts(title, self.info_label.text())
        self.set_theme(True)

    def set_texts(self, title: str, hint: str) -> None:
        self.title_label.setText(title)
        if self._show_clear_tip:
            tooltip = tr("sync_card_clear_tip")
            self.setToolTip(tooltip)
            self.info_label.setToolTip(tooltip)
        if not self._has_file:
            self.info_label.setText(hint)

    def set_icon_name(self, icon_name: str) -> None:
        """Change a vector card icon without changing loaded media or theme."""
        if icon_name == self._icon_name:
            return
        self._icon_name = icon_name
        self._refresh_icon()

    def _refresh_icon(self):
        if self._icon_name:
            icon = project_action_icon(
                self._icon_name, self.title_color, self.title_color, size=24, stroke_width=1.8,
            )
            self.icon_label.setPixmap(icon.pixmap(QSize(24, 24), 3.0))

    def reset(self):
        self._has_file = False
        if self._default_icon_name:
            self.set_icon_name(self._default_icon_name)
        if not self._show_clear_tip:
            self.setToolTip("")
            self.info_label.setToolTip("")
        self.info_label.setText(tr("card_hint"))
        self.info_label.setStyleSheet(f"color: {self.info_color}; font-size: 12px;")
        hover_border = getattr(self, "border_hover", "#007acc")
        self._current_style = (
            f"#DDCard {{ border: 2px dashed {self.border_normal}; border-radius: 10px; "
            f"background-color: {self.bg_normal}; }}"
            f"#DDCard:hover {{ border: 2px dashed {hover_border}; background-color: {self.bg_hover}; }}"
        )
        self.setStyleSheet(self._current_style)

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        if is_dark and tema_cobalto_ativo():
            self.bg_normal, self.bg_hover, self.bg_active = "#101826", "#122d2c", "#101826"
            self.border_normal, self.title_color, self.info_color = "#202a3b", "#9aa8ba", "#9aa8ba"
            self.border_hover = "#22c55e"
            self.accent_color = "#22c55e"
        elif is_dark:
            self.bg_normal, self.bg_hover, self.bg_active = "#222223", "#2b2c30", "#222223"
            self.border_normal, self.title_color, self.info_color = "#665a43", "#e7d9b8", "#beb18f"
            self.border_hover = "#c9a968"
            self.accent_color = "#c9a968"
        else:
            self.bg_normal, self.bg_hover, self.bg_active = "#fffdf8", "#faf4e9", "#fffdf8"
            self.border_normal, self.title_color, self.info_color = "#e5d9c7", "#443b32", "#786b5c"
            self.border_hover = "#007acc"
            self.accent_color = "#007acc"

        self.title_label.setStyleSheet(f"font-size: 14px; font-weight: bold; color: {self.title_color};")
        self.icon_label.setStyleSheet(f"font-size: 20px; color: {self.title_color};")
        # A amostra 3x mantém o traço nítido também em telas de alta densidade.
        self._refresh_icon()

        if self._has_file:
            self.update_info(self.info_label.text(), self.info_label.toolTip())
        else:
            self._current_style = (
                f"#DDCard {{ border: 2px dashed {self.border_normal}; border-radius: 10px; "
                f"background-color: {self.bg_normal}; }}"
                f"#DDCard:hover {{ border: 2px dashed {self.border_hover}; background-color: {self.bg_hover}; }}"
            )
            self.setStyleSheet(self._current_style)
            self.info_label.setStyleSheet(f"color: {self.info_color}; font-size: 12px;")

    def update_info(self, text: str, tooltip: str = ""):
        self._has_file = True
        # Permite quebrar nomes extensos nos separadores, sem alargar o cartão.
        first_line, separator, details = text.partition("<br>")
        first_line = re.sub(
            r"<[^>]*>|[._/\\-](?!\u200b)",
            lambda match: (match.group(0) if match.group(0).startswith("<")
                           else match.group(0) + "\u200b"), first_line)
        text = first_line + separator + details
        self.info_label.setText(text)
        if not self._show_clear_tip:
            self.setToolTip("")
            self.info_label.setToolTip(tooltip)
        self.info_label.setStyleSheet(f"color: {self.accent_color}; font-weight: bold; font-size: 12px;")
        hover_border = getattr(self, "border_hover", "#007acc")
        self._current_style = (
            f"#DDCard {{ border: 2px dashed {self.accent_color}; border-radius: 10px; "
            f"background-color: {self.bg_active}; }}"
            f"#DDCard:hover {{ border: 2px dashed {hover_border}; background-color: {self.bg_hover}; }}"
        )
        self.setStyleSheet(self._current_style)

    def eventFilter(self, watched, event):
        if not self._show_clear_tip and watched is self.title_label and event.type() == QEvent.Type.ToolTip:
            return True
        return super().eventFilter(watched, event)

    def dragEnterEvent(self, event: QDragEnterEvent):
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
            hover_border = getattr(self, "border_hover", "#007acc")
            self.setStyleSheet(f"#DDCard {{ border: 2px dashed {hover_border}; background-color: {self.bg_hover}; border-radius: 10px; }}")

    def dragLeaveEvent(self, event):
        if self._has_file:
            self.setStyleSheet(self._current_style)
        else:
            self.setStyleSheet(f"#DDCard {{ border: 2px dashed {self.border_normal}; border-radius: 10px; background-color: {self.bg_normal}; }}")

    def dropEvent(self, event: QDropEvent):
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.toLocalFile()]
        if not paths:
            return
        if self.allow_multiple:
            self.files_dropped.emit(paths)
        else:
            self.file_dropped.emit(paths[0])

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.allow_multiple:
                paths, _ = QFileDialog.getOpenFileNames(
                    self,
                    tr("dlg_selecionar_arquivo"),
                    "",
                    tr(self.file_filter_key),
                )
                if paths:
                    self.files_dropped.emit(paths)
            else:
                file_path, _ = QFileDialog.getOpenFileName(self, tr("dlg_selecionar_arquivo"), "", tr("filtro_midia"))
                if file_path:
                    self.file_dropped.emit(file_path)
            event.accept()
            return
        if event.button() == Qt.MouseButton.RightButton and self._has_file:
            self._right_click_timer.start()
            event.accept()
            return
        super().mousePressEvent(event)

    def mouseDoubleClickEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton and self._has_file:
            self._right_click_timer.stop()
            self.file_cleared.emit()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

def _audio_track_caption(index, stream):
    tags = stream.get("tags", {})
    parts = [tr("aux_track_number").format(number=index + 1), tags.get("language", "").upper(),
             tags.get("title", ""), stream.get("channel_layout", "")]
    return " - ".join(part for part in parts if part)


def _populate_auxiliary_choices(combo, streams, dubbing, *, confirm=False, language=None):
    combo.clear()
    if confirm:
        combo.addItem(tr("aux_choose"), None)
    if len(streams) == 2 and not confirm:
        combo.addItem(tr("aux_automatic"), -2)
    tracks = sorted(enumerate(streams), key=lambda track: bool(language and audio_track_language(track[1]) == language),
                    reverse=True)
    for index, stream in tracks:
        if index != dubbing:
            combo.addItem(_audio_track_caption(index, stream), index)
    combo.addItem(tr("aux_skip"), -1)


class _AuxiliaryTrackComboBox(QComboBox):
    def __init__(self, parent=None):
        super().__init__(parent)
        self._option_delegate = ComboOptionOutlineDelegate(self.view(), highlight_keyboard=True)
        self.view().setItemDelegate(self._option_delegate)
        self.installEventFilter(self._option_delegate)

    def showPopup(self):
        colors = COMBO_OPTION_HOVER_COLORS.get(tema_ativo(), COMBO_OPTION_HOVER_COLORS["escuro"])
        self._option_delegate.set_hover_colors(*colors)
        super().showPopup()


class AuxiliaryAudioControl(QWidget):
    """Controles compactos do card de Dublagem."""

    def __init__(self, parent):
        super().__init__(parent)
        self.checkbox = QCheckBox()
        self.choice = _AuxiliaryTrackComboBox()
        self.choice.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.choice.setMinimumContentsLength(15)
        self.status = QLabel()
        self.status.setWordWrap(True)
        self.status.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._streams, self._dubbing, self._language = (), 0, None
        self._status = "aux_unavailable"
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        layout.addWidget(self.checkbox, alignment=Qt.AlignmentFlag.AlignHCenter)
        layout.addWidget(self.choice)
        layout.addWidget(self.status)
        self.set_state(False, (), 0, -1, self._status)

    def set_state(self, enabled, streams, dubbing, selection, status, language=None):
        self._streams, self._dubbing, self._language = streams, dubbing, language
        with QSignalBlocker(self.checkbox), QSignalBlocker(self.choice):
            self.checkbox.setChecked(enabled)
            _populate_auxiliary_choices(self.choice, streams, dubbing, confirm=len(streams) > 2, language=language)
            self.choice.setCurrentIndex(self.choice.findData(selection))
        self.choice.setVisible(enabled and len(streams) > 1)
        self.status.setVisible(enabled)
        self.parentWidget().setMaximumHeight(175 if enabled else 140)
        self.set_status(status)

    def set_status(self, status):
        self._status = status
        self.status.setText(tr(status))

    def retranslate(self):
        self.checkbox.setText(tr("aux_audio_reference"))
        self.choice.setAccessibleName(tr("aux_audio_reference"))
        self.set_state(self.checkbox.isChecked(), self._streams, self._dubbing,
                       self.choice.currentData(), self._status, self._language)


class TrackSelectionDialog(QDialog):
    def __init__(self, streams: list, parent=None, *, allow_remember_language: bool = False,
                 choose_auxiliary: bool = False, auxiliary_language=None):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_faixa_titulo"))
        self.setMinimumWidth(500)
        self.resize(540, 170)
        self.selected_index = 0
        self.auxiliary_choice = None
        self._auxiliary_language = auxiliary_language

        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        self.table = QTableWidget(len(streams), 5)
        self.table.setHorizontalHeaderLabels([
            tr("col_faixa"), tr("col_idioma"), tr("col_codec"), tr("col_canais"), tr("col_titulo")
        ])
        header = self.table.horizontalHeader()
        compact_column_widths = (72, 88, 70, 82)
        for column, width in enumerate(compact_column_widths):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
            self.table.setColumnWidth(column, width)
        header.setSectionResizeMode(4, QHeaderView.ResizeMode.Stretch)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(26)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QTableWidget.SelectionMode.SingleSelection)
        self.table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)

        for row, stream in enumerate(streams):
            idx = stream.get('index', row) # Índice global apenas para exibição na UI
            tags = stream.get('tags', {})
            self.table.setItem(row, 0, QTableWidgetItem(str(idx)))
            self.table.setItem(row, 1, QTableWidgetItem(tags.get('language', 'und').upper()))
            self.table.setItem(row, 2, QTableWidgetItem(stream.get('codec_name', '???').upper()))
            self.table.setItem(row, 3, QTableWidgetItem(str(stream.get('channels', 2))))
            self.table.setItem(row, 4, QTableWidgetItem(tags.get('title', '')))

        visible_rows = min(max(len(streams), 1), 6)
        table_height = (
            self.table.horizontalHeader().height()
            + visible_rows * self.table.verticalHeader().defaultSectionSize()
            + 2
        )
        self.table.setMinimumHeight(table_height)
        self.table.cellDoubleClicked.connect(self._select_row)
        layout.addWidget(self.table, 1)

        if choose_auxiliary and len(streams) > 2:
            label = QLabel(tr("aux_audio_reference"))
            self.auxiliary_choice = _AuxiliaryTrackComboBox()
            self.auxiliary_choice.setAccessibleName(label.text())
            label.setBuddy(self.auxiliary_choice)
            layout.addWidget(label)
            layout.addWidget(self.auxiliary_choice)
            self.table.currentCellChanged.connect(lambda *_: self._reset_auxiliary_choices(streams))
            self.auxiliary_choice.currentIndexChanged.connect(self._update_auxiliary_button)

        self.remember_language_checkbox = None
        if allow_remember_language:
            self.remember_language_checkbox = QCheckBox(tr("batch_remember_reference_language"))
            self.remember_language_checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
            self.remember_language_checkbox.setMinimumWidth(
                self.remember_language_checkbox.sizeHint().width()
            )
            layout.addWidget(self.remember_language_checkbox)
            self.table.currentCellChanged.connect(
                lambda *_: self._update_remember_language(streams)
            )
            self._update_remember_language(streams)

        btn_layout = QHBoxLayout()
        self.btn_select = QPushButton(tr("btn_selecionar_faixa"))
        self.btn_select.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_select.clicked.connect(self.accept)
        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_select)
        layout.addLayout(btn_layout)
        if self.auxiliary_choice is not None:
            self._reset_auxiliary_choices(streams)

    def _reset_auxiliary_choices(self, streams):
        combo = self.auxiliary_choice
        if combo.property("dubbingIndex") == self.get_selected_index():
            return
        combo.setProperty("dubbingIndex", self.get_selected_index())
        with QSignalBlocker(combo):
            _populate_auxiliary_choices(combo, streams, self.get_selected_index(), confirm=True,
                                        language=self._auxiliary_language)
        self._update_auxiliary_button()

    def _update_auxiliary_button(self):
        self.btn_select.setEnabled(self.get_auxiliary_index() is not None)

    def get_auxiliary_index(self):
        return self.auxiliary_choice.currentData() if self.auxiliary_choice is not None else None

    def accept(self):
        if self.auxiliary_choice is None or self.get_auxiliary_index() is not None:
            super().accept()

    def _update_remember_language(self, streams: list) -> None:
        known_language = bool(streams and audio_track_language(streams[self.get_selected_index()]))
        self.remember_language_checkbox.setEnabled(known_language)
        if not known_language:
            self.remember_language_checkbox.setChecked(False)
        self.remember_language_checkbox.setToolTip(tr(
            "batch_remember_reference_language_hint" if known_language
            else "batch_remember_reference_language_unavailable"
        ))

    def get_remember_language(self) -> bool:
        checkbox = self.remember_language_checkbox
        return bool(checkbox and checkbox.isEnabled() and checkbox.isChecked())

    def _select_row(self, row: int, column: int) -> None:
        """Confirma a faixa clicada duas vezes, como alternativa ao botão."""
        self.table.setCurrentCell(row, column)
        self.table.selectRow(row)
        self.accept()

    def get_selected_index(self):
        row = self.table.currentRow()
        if row >= 0:
            return row  # <--- CORRIGIDO: Retorna o índice relativo (0, 1, 2...) em vez do índice global
        return 0

class FFmpegInstallerDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_ffmpeg_titulo"))
        self.resize(680, 400)

        layout = QVBoxLayout(self)
        self.progress_lbl = QLabel(tr("dlg_ffmpeg_preparando"))
        self.progress_lbl.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.progress_bar = QProgressBar()
        configurar_barra_progresso(self.progress_bar)
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)

        btn_layout = QHBoxLayout()
        self.btn_reset = QPushButton(tr("btn_redefinir_config_ffmpeg"))
        self.btn_reset.setFixedWidth(190)
        self.btn_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_reset.setToolTip(tr("tooltip_redefinir_config_ffmpeg"))
        self.btn_reset.setEnabled(False)
        self.btn_cancel = QPushButton(tr("btn_cancelar"))
        self.btn_cancel.setFixedWidth(100)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close = QPushButton(tr("btn_fechar"))
        self.btn_close.setFixedWidth(100)
        self.btn_close.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_close.setEnabled(False)
        self.btn_close.clicked.connect(self.accept)

        btn_layout.addStretch()
        btn_layout.addWidget(self.btn_reset)
        btn_layout.addWidget(self.btn_cancel)
        btn_layout.addWidget(self.btn_close)

        layout.addWidget(self.progress_lbl)
        layout.addWidget(self.progress_bar)
        layout.addWidget(self.log_text)
        layout.addLayout(btn_layout)

    def append_log(self, message: str) -> None:
        self.log_text.append(message)

    def set_progress(self, message: str, value: int) -> None:
        self.progress_lbl.setText(message)
        self.progress_bar.setValue(max(0, min(100, int(value))))
        self.log_text.append(message)

    def set_working(self) -> None:
        self.btn_reset.setEnabled(False)
        self.btn_cancel.setEnabled(True)
        self.btn_close.setEnabled(False)

    def set_finished(self) -> None:
        self.btn_reset.setEnabled(True)
        self.btn_cancel.setEnabled(False)
        self.btn_close.setEnabled(True)
