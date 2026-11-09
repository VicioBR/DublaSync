"""Seleção e revisão de pares para a sincronização em lote."""

from __future__ import annotations

import re
import unicodedata
from copy import deepcopy
from collections import defaultdict
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QRectF, QSize, Qt, Signal
from PySide6.QtGui import (
    QColor, QFontMetrics, QIcon, QPainter, QPalette, QPen, QPixmap,
)
from PySide6.QtWidgets import (
    QAbstractItemView, QApplication, QComboBox, QDialog, QDialogButtonBox,
    QHBoxLayout, QHeaderView, QLabel, QListWidget, QListWidgetItem, QMenu, QMessageBox,
    QProgressBar, QPushButton, QSplitter, QStyle, QStyledItemDelegate,
    QStyleOptionViewItem, QSizePolicy, QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from ui.components import DragDropCard
from ui.widgets.theme_arrows import draw_theme_chevron
from ui.widgets.batch_project_icons import project_action_icon
from ui.styles import (
    configurar_barra_progresso,
    obter_estilo_btn_analyze, obter_estilo_btn_cancel, obter_estilo_btn_mux,
    obter_estilo_btn_sync_audio, obter_estilo_btn_utilitario, tema_cobalto_ativo,
)
from utils.subtitles import SubtitleManager, SubtitleTrack, is_subtitle_path
from utils.batch_project_texts import project_text as pt
from utils.ffmpeg_tools import has_audio_stream
from utils.number_format import format_milliseconds
from utils.translations import get_idioma, tr


MEDIA_EXTENSIONS = {
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".mp3", ".aac", ".ac3", ".eac3", ".dts", ".flac",
    ".wav", ".mka", ".ogg", ".opus", ".wma",
}
IGNORED_NAME_TOKENS = {
    "1080p", "720p", "2160p", "480p", "4k", "8k", "web", "webrip", "webdl",
    "bluray", "brrip", "remux", "hdtv", "hdr", "dv", "dolby", "vision", "x264",
    "x265", "h264", "h265", "hevc", "avc", "ac3", "eac3", "aac", "dts", "flac",
    "truehd", "atmos", "dual", "audio", "dublado", "dublada", "dub", "dubbed",
    "forced", "forcada", "forcado", "sdh", "cc", "hi", "hearingimpaired",
    "portugues", "portuguese", "pt", "ptbr", "por", "brazil", "brasil", "br", "eng", "en",
    "spa", "es", "latino", "lat", "5", "1", "7", "2", "10bit", "proper", "repack",
}
EPISODE_PATTERNS = (
    re.compile(r"\b[st](\d{1,2})\s*[-_. ]*e(\d{1,3})\b", re.IGNORECASE),
    re.compile(r"\b(\d{1,2})\s*x\s*(\d{1,3})\b", re.IGNORECASE),
)


def pair_key(path: str) -> str:
    """Gera uma chave segura para filmes e episódios, sem usar a ordem dos arquivos."""
    name = Path(path).stem
    normalized = unicodedata.normalize("NFKD", name).encode("ascii", "ignore").decode()
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(normalized)
        if match:
            prefix = normalized[:match.start()]
            tokens = re.findall(r"[a-z0-9]+", prefix.lower())
            series = " ".join(token for token in tokens if token not in IGNORED_NAME_TOKENS)
            if not series:
                return ""
            return f"{series} episode-s{int(match.group(1)):02d}e{int(match.group(2)):03d}"

    tokens = re.findall(r"[a-z0-9]+", normalized.lower())
    return " ".join(token for token in tokens if token not in IGNORED_NAME_TOKENS)


def episode_label(path: str, language: str | None = None) -> str:
    """Exibe somente temporada/episódio; filmes não recebem identificador."""
    normalized = unicodedata.normalize("NFKD", Path(path).stem).encode("ascii", "ignore").decode()
    for pattern in EPISODE_PATTERNS:
        match = pattern.search(normalized)
        if match:
            prefix = "S" if (language or get_idioma()) == "en" else "T"
            return f"{prefix}{int(match.group(1)):02d}E{int(match.group(2)):02d}"
    return ""


class BatchPairingTable(QTableWidget):
    """Tabela que apresenta o estado vazio dentro da própria área de pares."""

    def __init__(self, parent=None):
        super().__init__(0, 8, parent)
        self._empty_message = ""
        self._empty_background = QColor("#222223")
        self._empty_text_color = QColor("#71654d")

    def set_empty_state(self, message: str, is_dark: bool) -> None:
        self._empty_message = message
        cobalt = is_dark and tema_cobalto_ativo()
        self._empty_background = QColor("#101826" if cobalt else "#222223" if is_dark else "#fffdf8")
        self._empty_text_color = QColor("#64748b" if cobalt else "#71654d" if is_dark else "#d4c6b3")
        self._empty_text_color.setAlphaF(0.5)
        self.viewport().update()

    def scrollTo(
        self,
        index,
        hint=QAbstractItemView.ScrollHint.EnsureVisible,
    ) -> None:
        """Permite rolagem vertical automática sem deslocar a barra horizontal."""
        horizontal_scrollbar = self.horizontalScrollBar()
        horizontal_position = horizontal_scrollbar.value()
        super().scrollTo(index, hint)
        horizontal_scrollbar.setValue(horizontal_position)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        if not self._empty_message:
            return
        painter = QPainter(self.viewport())
        painter.fillRect(self.viewport().rect(), self._empty_background)
        painter.setPen(self._empty_text_color)
        font = painter.font()
        # Padrão compartilhado pelos painéis vazios das três abas principais.
        font.setPixelSize(26)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(
            self.viewport().rect().adjusted(18, 18, -18, -18),
            Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap,
            self._empty_message,
        )
        painter.end()


class CheckableCellFocusDelegate(QStyledItemDelegate):
    """Remove somente o contorno de foco das células com checkbox."""

    def paint(self, painter, option, index) -> None:
        if index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            clean_option = QStyleOptionViewItem(option)
            clean_option.state &= ~QStyle.StateFlag.State_HasFocus
            super().paint(painter, clean_option, index)
            return
        super().paint(painter, option, index)


class DubbingOptionDelegate(QStyledItemDelegate):
    """Desenha um hover confiável em todas as opções do seletor."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._hover_background = QColor("#3b3427")
        self._hover_border = QColor("#c9a968")
        self._hover_text = QColor("#e7d9b8")

    def set_hover_colors(self, background: str, border: str, text: str) -> None:
        self._hover_background = QColor(background)
        self._hover_border = QColor(border)
        self._hover_text = QColor(text)

    def paint(self, painter, option, index) -> None:
        if not (option.state & QStyle.StateFlag.State_MouseOver):
            super().paint(painter, option, index)
            return

        painter.save()
        painter.fillRect(option.rect, self._hover_background)
        painter.setPen(QPen(self._hover_border, 1))
        painter.drawRect(option.rect.adjusted(0, 0, -1, -1))
        painter.restore()

        text_option = QStyleOptionViewItem(option)
        text_option.state &= ~(
            QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver
        )
        text_option.palette.setColor(QPalette.ColorRole.Text, self._hover_text)
        super().paint(painter, text_option, index)


class DubbingComboBox(QComboBox):
    """Seletor integrado à célula, com indicador próximo ao texto."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._indicator_color = QColor("#9f947d")
        self.view().setMouseTracking(True)
        self.view().viewport().setMouseTracking(True)
        self._option_delegate = DubbingOptionDelegate(self.view())
        self.view().setItemDelegate(self._option_delegate)

    def set_indicator_color(self, color: str) -> None:
        self._indicator_color = QColor(color)
        self.update()

    def set_hover_colors(self, background: str, border: str, text: str) -> None:
        self._option_delegate.set_hover_colors(background, border, text)

    def paintEvent(self, event) -> None:
        super().paintEvent(event)
        text_width = QFontMetrics(self.font()).horizontalAdvance(self.currentText())
        center_x = min(4 + text_width + 8, self.width() - 10)
        center_y = self.height() // 2
        painter = QPainter(self)
        draw_theme_chevron(painter, "down", self._indicator_color,
                           QRectF(center_x - 5, center_y - 5, 10, 10))
        painter.end()


class BatchRemovalItemDelegate(QStyledItemDelegate):
    """Destaca uma linha somente quando ela está sob o mouse ou marcada."""

    def __init__(self, is_dark: bool, parent=None):
        super().__init__(parent)
        cobalt = is_dark and tema_cobalto_ativo()
        if cobalt:
            hover_background, hover_text = "#22c55e", "#080c12"
        elif is_dark:
            hover_background, hover_text = "#c9a968", "#1e1e1e"
        else:
            hover_background, hover_text = "#007acc", "#ffffff"
        self._hover_background = QColor(hover_background)
        self._hover_text = QColor(hover_text)

    @staticmethod
    def _is_checked(index) -> bool:
        state = index.data(Qt.ItemDataRole.CheckStateRole)
        state_value = getattr(state, "value", state)
        return state_value == Qt.CheckState.Checked.value

    @classmethod
    def _should_highlight(cls, option, index) -> bool:
        hovered = bool(option.state & QStyle.StateFlag.State_MouseOver)
        return hovered or cls._is_checked(index)

    @classmethod
    def _visual_state(cls, option, index) -> str | None:
        if option.state & QStyle.StateFlag.State_MouseOver:
            return "hover"
        if cls._is_checked(index):
            return "active"
        return None

    def _apply_visual_state(self, option, index) -> str | None:
        visual_state = self._visual_state(option, index)
        option.state &= ~(
            QStyle.StateFlag.State_Selected
            | QStyle.StateFlag.State_MouseOver
            | QStyle.StateFlag.State_HasFocus
        )
        if visual_state in {"hover", "active"}:
            option.backgroundBrush = self._hover_background
            option.palette.setColor(QPalette.ColorRole.Text, self._hover_text)
        return visual_state

    def initStyleOption(self, option, index) -> None:
        super().initStyleOption(option, index)
        self._apply_visual_state(option, index)

    def paint(self, painter, option, index) -> None:
        super().paint(painter, option, index)


class BatchFileRemovalDialog(QDialog):
    """Seleciona um ou vários arquivos para retirar de um card do lote."""

    def __init__(
        self,
        title: str,
        prompt: str,
        paths: list[str],
        parent=None,
        is_dark: bool = True,
    ):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setSizeGripEnabled(True)
        layout = QVBoxLayout(self)
        prompt_label = QLabel(prompt)
        layout.addWidget(prompt_label)

        self.file_list = QListWidget()
        self.file_list.setObjectName("batchRemovalFiles")
        self.file_list.setAlternatingRowColors(True)
        self.file_list.setMouseTracking(True)
        self.file_list.viewport().setMouseTracking(True)
        self.file_list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        removal_delegate = BatchRemovalItemDelegate(is_dark, self.file_list)
        self.file_list.setItemDelegate(removal_delegate)
        for path in paths:
            item = QListWidgetItem(Path(path).name)
            item.setToolTip(path)
            item.setData(Qt.ItemDataRole.UserRole, path)
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(Qt.CheckState.Unchecked)
            self.file_list.addItem(item)
        layout.addWidget(self.file_list, 1)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel)
        self.btn_toggle_all = buttons.addButton(
            tr("batch_mark_all"),
            QDialogButtonBox.ButtonRole.ActionRole,
        )
        self.btn_remove = buttons.addButton(
            tr("batch_remove_selected"),
            QDialogButtonBox.ButtonRole.AcceptRole,
        )
        self.btn_remove.setEnabled(False)
        cancel_button = buttons.button(QDialogButtonBox.StandardButton.Cancel)
        if cancel_button:
            cancel_button.setText(tr("btn_cancelar"))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.btn_toggle_all.clicked.connect(self._toggle_all_items)
        self.file_list.itemChanged.connect(self._update_remove_button)
        self.file_list.viewport().installEventFilter(self)
        layout.addWidget(buttons)
        self._resize_to_content(paths, prompt_label, buttons, layout)

    def eventFilter(self, watched, event) -> bool:
        if (
            watched is self.file_list.viewport()
            and event.type() == QEvent.Type.MouseButtonDblClick
        ):
            item = self.file_list.itemAt(event.position().toPoint())
            if item:
                self._toggle_item_check(item)
                return True
        return super().eventFilter(watched, event)

    def _resize_to_content(
        self,
        paths: list[str],
        prompt_label: QLabel,
        buttons: QDialogButtonBox,
        layout: QVBoxLayout,
    ) -> None:
        """Define um tamanho inicial compacto sem impedir ajustes manuais."""
        row_height = max(
            self.file_list.sizeHintForRow(0),
            self.file_list.fontMetrics().height() + 6,
        )
        visible_rows = max(1, min(len(paths), 10))
        list_height = visible_rows * row_height + (self.file_list.frameWidth() * 2)
        margins = layout.contentsMargins()
        content_height = (
            margins.top()
            + margins.bottom()
            + prompt_label.sizeHint().height()
            + buttons.sizeHint().height()
            + list_height
            + (layout.spacing() * 2)
        )

        file_width = max(
            (self.file_list.fontMetrics().horizontalAdvance(Path(path).name) for path in paths),
            default=0,
        )
        content_width = max(
            520,
            file_width + 70,
            prompt_label.sizeHint().width() + 30,
            buttons.sizeHint().width() + 30,
        )
        screen = QApplication.primaryScreen()
        if screen:
            available = screen.availableGeometry()
            max_width = min(900, int(available.width() * 0.85))
            max_height = int(available.height() * 0.75)
        else:
            max_width, max_height = 900, 700

        self.setMinimumSize(min(460, max_width), 160)
        self.resize(
            min(content_width, max_width),
            min(max(content_height, 160), max_height),
        )

    @staticmethod
    def _toggle_item_check(item: QListWidgetItem) -> None:
        item.setCheckState(
            Qt.CheckState.Unchecked
            if item.checkState() == Qt.CheckState.Checked
            else Qt.CheckState.Checked
        )

    def _update_remove_button(self) -> None:
        checked_count = sum(
            self.file_list.item(index).checkState() == Qt.CheckState.Checked
            for index in range(self.file_list.count())
        )
        self.btn_remove.setEnabled(checked_count > 0)
        all_checked = (
            self.file_list.count() > 0
            and checked_count == self.file_list.count()
        )
        self.btn_toggle_all.setText(
            tr("batch_unmark_all") if all_checked else tr("batch_mark_all")
        )

    def _toggle_all_items(self) -> None:
        all_checked = all(
            self.file_list.item(index).checkState() == Qt.CheckState.Checked
            for index in range(self.file_list.count())
        )
        target_state = (
            Qt.CheckState.Unchecked if all_checked else Qt.CheckState.Checked
        )
        was_blocked = self.file_list.blockSignals(True)
        try:
            for index in range(self.file_list.count()):
                self.file_list.item(index).setCheckState(target_state)
        finally:
            self.file_list.blockSignals(was_blocked)
        self._update_remove_button()

    def selected_paths(self) -> list[str]:
        return [
            item.data(Qt.ItemDataRole.UserRole)
            for index in range(self.file_list.count())
            for item in [self.file_list.item(index)]
            if item.checkState() == Qt.CheckState.Checked
        ]


class BatchSyncTab(QWidget):
    """Módulo independente que recebe, associa e revisa arquivos em lote."""

    COL_ENABLED = 0
    COL_EPISODE = 1
    COL_REFERENCE = 2
    COL_DUBBING = 3
    COL_SUBTITLES = 4
    COL_FPS = 5
    COL_DELAY = 6
    COL_STATUS = 7
    CHECKBOX_COLUMN_WIDTH = 27

    reference_files_selected = Signal(list)
    dubbed_files_selected = Signal(list)
    analysis_requested = Signal(list)
    sync_video_requested = Signal(list)
    sync_audio_requested = Signal(list)
    cancel_requested = Signal()
    open_output_folder_requested = Signal(str)
    open_project_requested = Signal()
    save_project_requested = Signal()
    export_report_requested = Signal()

    def __init__(self, is_dark: bool = True, parent=None):
        super().__init__(parent)
        self._is_dark = is_dark
        self.reference_files: list[str] = []
        self.dubbed_files: list[str] = []
        self.subtitle_files: list[str] = []
        self._manual_assignments: dict[str, str] = {}
        self._manual_subtitle_assignments: dict[str, str] = {}
        self._excluded_automatic_references: set[str] = set()
        self._matches: dict[str, str] = {}
        self._subtitles_by_dubbing: dict[str, list[str]] = {}
        self._unmatched_subtitles: list[str] = []
        self._disabled_references: set[str] = set()
        self._analysis_cache: dict[str, dict] = {}
        self._pending_analysis_references: set[str] = set()
        self._analysis_needed = True
        self._analysis_completed = False
        self._analyzed_pairs: list[dict] = []
        self._runtime_statuses: dict[str, str] = {}
        self._runtime_status_kinds: dict[str, str] = {}
        self._fps_labels: dict[str, str] = {}
        self._fps_required_references: set[str] = set()
        self._delay_labels: dict[str, int] = {}
        self._user_column_widths: dict[int, int] = {}
        self._sizing_columns = False
        self._processing = False
        self._build_ui()
        self.retranslate()
        self.set_theme(is_dark)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        splitter = QSplitter(Qt.Orientation.Vertical)

        top_widget = QWidget()
        cards_layout = QHBoxLayout(top_widget)
        cards_layout.setSpacing(12)
        self.card_references = DragDropCard("", "", allow_multiple=True, icon_name="film")
        self.card_dubbings = DragDropCard(
            "", "", allow_multiple=True, file_filter_key="filtro_midia", icon_name="mic",
        )
        cards_layout.addWidget(self.card_references)
        cards_layout.addWidget(self.card_dubbings)

        bottom_widget = QWidget()
        bottom_layout = QVBoxLayout(bottom_widget)
        bottom_layout.setSpacing(3)
        self.pairing_table = BatchPairingTable()
        self.pairing_table.setColumnCount(8)
        self.pairing_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.pairing_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.pairing_table.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu
        )
        self.pairing_table.setAlternatingRowColors(True)
        self.pairing_table.verticalHeader().setVisible(False)
        self._checkable_cell_delegate = CheckableCellFocusDelegate(
            self.pairing_table
        )
        self.pairing_table.setItemDelegateForColumn(
            self.COL_ENABLED,
            self._checkable_cell_delegate,
        )
        header = self.pairing_table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        header.setSectionResizeMode(
            self.COL_ENABLED, QHeaderView.ResizeMode.Fixed
        )
        header.setMinimumSectionSize(24)
        header_font = header.font()
        header_font.setBold(True)
        header.setFont(header_font)
        header.sectionResized.connect(self._remember_column_width)
        self._user_column_widths[self.COL_ENABLED] = self.CHECKBOX_COLUMN_WIDTH
        self.pairing_table.setColumnWidth(
            self.COL_ENABLED, self.CHECKBOX_COLUMN_WIDTH
        )
        self.pairing_table.itemChanged.connect(self._selection_changed)
        self.pairing_table.customContextMenuRequested.connect(
            self._show_context_menu
        )
        # Mantém o painel de espera visível, mas sem os cabeçalhos enquanto
        # nenhum arquivo tiver sido carregado.
        self.pairing_table.horizontalHeader().setVisible(False)
        self._set_fps_column_visible(False)
        self._set_subtitles_column_visible(False)

        self.progress_label = QLabel()
        self.progress_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.btn_output_folder = QPushButton()
        self.btn_output_folder.setObjectName("btnOutputFolder")
        self.btn_output_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_output_folder.setVisible(False)
        self._output_folder_path = ""
        self.progress_bar = QProgressBar()
        configurar_barra_progresso(self.progress_bar)
        self.progress_bar.setValue(0)

        progress_header_layout = QHBoxLayout()
        progress_header_layout.setContentsMargins(0, 0, 0, 0)
        progress_header_layout.setSpacing(3)
        progress_header_layout.addWidget(self.progress_label)
        progress_header_layout.addStretch()
        progress_header_layout.addWidget(self.btn_output_folder)
        self.btn_open_project = self._project_button("open")
        self.btn_save_project = self._project_button("save")
        self.btn_export_report = self._project_button("report")
        for button in (self.btn_open_project, self.btn_save_project, self.btn_export_report):
            progress_header_layout.addWidget(button)

        buttons_layout = QHBoxLayout()
        self.btn_analyze_sync = QPushButton()
        self.btn_analyze_sync.setMinimumHeight(40)
        self.btn_analyze_sync.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_analyze_sync.setEnabled(False)
        self.btn_sync_video = QPushButton()
        self.btn_sync_video.setMinimumHeight(40)
        self.btn_sync_video.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_video.setEnabled(False)
        self.btn_sync_video.setVisible(False)
        self.btn_sync_audio = QPushButton()
        self.btn_sync_audio.setMinimumHeight(40)
        self.btn_sync_audio.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_sync_audio.setEnabled(False)
        self.btn_sync_audio.setVisible(False)
        self.btn_cancel = QPushButton()
        self.btn_cancel.setMinimumHeight(40)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.setVisible(False)
        buttons_layout.addWidget(self.btn_analyze_sync)
        buttons_layout.addWidget(self.btn_sync_video)
        buttons_layout.addWidget(self.btn_sync_audio)
        buttons_layout.addWidget(self.btn_cancel)

        bottom_layout.addWidget(self.pairing_table, 1)
        bottom_layout.addLayout(progress_header_layout)
        bottom_layout.addWidget(self.progress_bar)
        bottom_layout.addLayout(buttons_layout)
        splitter.addWidget(top_widget)
        splitter.addWidget(bottom_widget)
        splitter.setSizes([150, 600])
        layout.addWidget(splitter)

        self.card_references.files_dropped.connect(self._set_reference_files)
        self.card_dubbings.files_dropped.connect(self._set_dubbed_files)
        self.card_references.file_cleared.connect(self._clear_reference_files)
        self.card_dubbings.file_cleared.connect(self._clear_dubbed_files)
        self.card_references.right_clicked.connect(
            lambda: self._show_remove_files_dialog("references")
        )
        self.card_dubbings.right_clicked.connect(
            lambda: self._show_remove_files_dialog("dubbings")
        )
        self.btn_analyze_sync.clicked.connect(self._request_analysis)
        self.btn_sync_video.clicked.connect(
            lambda: self.sync_video_requested.emit(list(self._analyzed_pairs))
        )
        self.btn_sync_audio.clicked.connect(
            lambda: self.sync_audio_requested.emit(list(self._analyzed_pairs))
        )
        self.btn_cancel.clicked.connect(self.cancel_requested)
        self.btn_output_folder.clicked.connect(self._request_output_folder)
        self.btn_open_project.clicked.connect(self.open_project_requested)
        self.btn_save_project.clicked.connect(self.save_project_requested)
        self.btn_export_report.clicked.connect(self.export_report_requested)

    def _project_button(self, action: str) -> QPushButton:
        button = QPushButton()
        button.setObjectName("batchProjectButton")
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setProperty("projectActionIcon", action)
        button.setIconSize(QSize(14, 14))
        button.setMaximumHeight(22)
        button.setSizePolicy(QSizePolicy.Policy.Maximum, QSizePolicy.Policy.Fixed)
        return button

    def _update_project_actions(self) -> None:
        self.btn_open_project.setEnabled(not self._processing)
        self.btn_save_project.setEnabled(not self._processing and bool(
            self.reference_files or self.dubbed_files or self.subtitle_files
        ))
        self.btn_export_report.setEnabled(not self._processing and bool(self._analysis_cache))

    def project_state(self) -> dict:
        """Captura pares e análises completos, inclusive os itens desmarcados."""
        return deepcopy({
            "references": self.reference_files, "dubbings": self.dubbed_files,
            "subtitles": self.subtitle_files, "assignments": self._matches,
            "subtitle_assignments": {
                subtitle: dubbing for dubbing, subtitles in self._subtitles_by_dubbing.items()
                for subtitle in subtitles
            },
            "disabled_references": sorted(self._disabled_references),
            "excluded_references": sorted(self._excluded_automatic_references),
            "analyses": list(self._analysis_cache.values()), "fps_labels": self._fps_labels,
            "fps_required": sorted(self._fps_required_references),
            "delay_labels": self._delay_labels, "statuses": self._runtime_statuses,
        })

    def restore_project_state(self, state: dict) -> None:
        """Restaura somente um estado já validado, sem disparar processamento."""
        self.reset_session()
        self.reference_files = list(state["references"])
        self.dubbed_files = list(state["dubbings"])
        self.subtitle_files = list(state["subtitles"])
        self._manual_assignments = dict(state["assignments"])
        self._manual_subtitle_assignments = dict(state["subtitle_assignments"])
        self._disabled_references = set(state["disabled_references"])
        self._excluded_automatic_references = set(state["excluded_references"])
        self._analysis_cache = {}
        for saved in state["analyses"]:
            pair = deepcopy(saved)
            tracks = pair.get("subtitle_tracks")
            pair["subtitle_tracks"] = [
                SubtitleTrack(track["path"], track["category"], track.get("language", "por"), track.get("title", ""))
                for track in tracks
            ] if tracks is not None else SubtitleManager.create_tracks(pair.get("subtitles", []))
            self._analysis_cache[pair["reference"]] = pair
        self._runtime_statuses = dict(state["statuses"])
        self._fps_labels = dict(state["fps_labels"])
        self._fps_required_references = set(state["fps_required"])
        self._delay_labels = dict(state["delay_labels"])
        self._update_card(self.card_references, self.reference_files)
        self._update_dubbing_card()
        self._refresh_pairs()
        self._analysis_completed = bool(self._analysis_cache)
        self._analysis_needed = any(reference not in self._analysis_cache for reference in self._active_references())
        self._refresh_active_analysis()
        self._update_status()
        self.progress_bar.hide()

    def retranslate(self) -> None:
        """Atualiza os textos da aba ao trocar o idioma da aplicação."""
        hint = tr("batch_card_hint")
        self.card_references.set_texts(tr("batch_card_references"), hint)
        self.card_dubbings.set_texts(tr("batch_card_dubbings"), hint)
        self.pairing_table.setHorizontalHeaderLabels([
            "#", tr("batch_col_episode"),
            tr("batch_col_reference"), tr("batch_col_dubbing"),
            tr("batch_col_subtitles"), tr("batch_col_fps"),
            tr("batch_col_delay"), tr("batch_col_status"),
        ])
        self.pairing_table.horizontalHeaderItem(
            self.COL_ENABLED
        ).setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.btn_analyze_sync.setText(tr("batch_btn_analyze_sync"))
        self.btn_analyze_sync.setToolTip(tr("batch_tooltip_analyze_sync"))
        self.btn_sync_video.setText(tr("btn_sincronizar_video"))
        self.btn_sync_video.setToolTip(tr("tooltip_sincronizar_mkv"))
        self.btn_sync_audio.setText(tr("batch_btn_sync_audio"))
        self.btn_sync_audio.setToolTip(tr("tooltip_sincronizar_audio"))
        self.btn_cancel.setText(tr("btn_cancelar"))
        self.btn_output_folder.setText(tr("batch_btn_output_folder"))
        self.btn_output_folder.setToolTip(tr("output_folder_open"))
        for button, label, hint in (
            (self.btn_open_project, "open", "open_title"),
            (self.btn_save_project, "save", "save_title"),
            (self.btn_export_report, "report", "report_title"),
        ):
            button.setText(pt(label))
            button.setToolTip(pt(hint))
            button.setAccessibleName(pt(hint))
        self._set_progress_status(tr("batch_status_waiting"))
        self._refresh_pairs()

    def _request_output_folder(self) -> None:
        if self._output_folder_path:
            self.open_output_folder_requested.emit(self._output_folder_path)

    def set_output_folder_path(self, output_path: str) -> None:
        """Exibe o atalho somente quando uma sincronização gerou uma saída."""
        self._output_folder_path = str(output_path or "")
        available = bool(self._output_folder_path)
        self.btn_output_folder.setEnabled(available)
        self.btn_output_folder.setVisible(available)

    def clear_output_folder(self) -> None:
        self.set_output_folder_path("")

    def reset_session(self) -> None:
        """Restaura a aba em lote ao estado vazio de uma nova execução."""
        self.reference_files.clear()
        self.dubbed_files.clear()
        self.subtitle_files.clear()
        self._manual_assignments.clear()
        self._manual_subtitle_assignments.clear()
        self._excluded_automatic_references.clear()
        self._matches.clear()
        self._subtitles_by_dubbing.clear()
        self._unmatched_subtitles.clear()
        self._disabled_references.clear()
        self._analysis_cache.clear()
        self._pending_analysis_references.clear()
        self._analyzed_pairs.clear()
        self._runtime_statuses.clear()
        self._runtime_status_kinds.clear()
        self._fps_labels.clear()
        self._fps_required_references.clear()
        self._delay_labels.clear()
        self._analysis_needed = True
        self._analysis_completed = False
        self._processing = False

        self.card_references.setEnabled(True)
        self.card_dubbings.setEnabled(True)
        self.card_references.reset()
        self.card_dubbings.reset()
        self.clear_output_folder()
        self.pairing_table.clearContents()
        self.pairing_table.setRowCount(0)
        self.pairing_table.setVisible(True)
        self.pairing_table.horizontalHeader().setVisible(False)
        self.pairing_table.set_empty_state(tr("batch_status_empty"), self._is_dark)
        self._set_fps_column_visible(False)
        self._set_subtitles_column_visible(False)
        self.progress_bar.setValue(0)
        self._set_progress_status(tr("batch_status_waiting"))
        self.btn_analyze_sync.setEnabled(False)
        self.btn_analyze_sync.setStyleSheet(
            obter_estilo_btn_analyze(self._is_dark, enabled=False)
        )
        self.btn_sync_video.setEnabled(False)
        self.btn_sync_audio.setEnabled(False)
        self.btn_sync_video.setVisible(False)
        self.btn_sync_audio.setVisible(False)
        self.btn_cancel.setVisible(False)
        self._update_project_actions()

    def set_theme(self, is_dark: bool) -> None:
        """Aplica o tema sem depender da aba de sincronização individual."""
        self._is_dark = is_dark
        cobalt = is_dark and tema_cobalto_ativo()
        muted_color = "#9aa8ba" if cobalt else "#beb18f" if is_dark else "#786b5c"
        table_palette = self.pairing_table.palette()
        table_palette.setColor(
            QPalette.ColorRole.Base,
            QColor("#101826" if cobalt else "#252526" if is_dark else "#fffdf8"),
        )
        table_palette.setColor(
            QPalette.ColorRole.AlternateBase,
            QColor("#182233" if cobalt else "#343436" if is_dark else "#f1e9db"),
        )
        self.pairing_table.setPalette(table_palette)
        self.pairing_table.viewport().setPalette(table_palette)
        progress_palette = self.progress_bar.palette()
        progress_palette.setColor(
            QPalette.ColorRole.Text,
            QColor("#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#007acc"),
        )
        progress_palette.setColor(
            QPalette.ColorRole.HighlightedText,
            QColor("#080c12" if cobalt else "#1e1e1e" if is_dark else "#ffffff"),
        )
        self.progress_bar.setPalette(progress_palette)
        self.progress_label.setStyleSheet(f"color: {muted_color};")
        self.pairing_table.set_empty_state(self.pairing_table._empty_message, is_dark)
        self.card_references.set_theme(is_dark)
        self.card_dubbings.set_theme(is_dark)
        if cobalt:
            self.pairing_table.horizontalHeader().setStyleSheet(
                "QHeaderView::section { color: #22c55e; }"
            )
        elif not is_dark:
            self.pairing_table.horizontalHeader().setStyleSheet(
                "QHeaderView::section { color: #007acc; }"
            )
        else:
            self.pairing_table.horizontalHeader().setStyleSheet("")
        self.btn_analyze_sync.setStyleSheet(
            obter_estilo_btn_analyze(is_dark, enabled=self.btn_analyze_sync.isEnabled())
        )
        self.btn_sync_video.setStyleSheet(obter_estilo_btn_mux(is_dark))
        self.btn_sync_audio.setStyleSheet(obter_estilo_btn_sync_audio(is_dark))
        self.btn_cancel.setStyleSheet(obter_estilo_btn_cancel(is_dark))
        self.btn_output_folder.setStyleSheet(obter_estilo_btn_utilitario(is_dark))
        hover = "#122d2c" if cobalt else "#2c2c2e" if is_dark else "#f1e9db"
        focus = "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc"
        action_color = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        disabled_color = "#64748b" if cobalt else "#666666" if is_dark else "#a39483"
        for button in (self.btn_open_project, self.btn_save_project, self.btn_export_report):
            button.setIcon(project_action_icon(button.property("projectActionIcon"), action_color, disabled_color))
            button.setStyleSheet(f"""
                QPushButton#batchProjectButton {{
                    background: transparent; color: {action_color}; border: 1px solid transparent;
                    border-radius: 3px; padding: 1px 3px; font-size: 12px; min-height: 0;
                }}
                QPushButton#batchProjectButton:hover {{ background: {hover}; }}
                QPushButton#batchProjectButton:focus {{ border-color: {focus}; }}
                QPushButton#batchProjectButton:disabled {{ color: {disabled_color}; background: transparent; }}
            """)
        self._render_pairing_table()

    def _set_reference_files(self, paths: list[str]) -> None:
        self._invalidate_analysis()
        self.reference_files = self._merge_paths(
            self.reference_files, self._collect_media_files(paths)
        )
        self._update_card(self.card_references, self.reference_files)
        self.reference_files_selected.emit(self.reference_files)
        self._refresh_pairs()

    def _set_dubbed_files(self, paths: list[str]) -> None:
        try:
            media_files, subtitle_files = self._collect_dubbing_files(paths)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr("popup_aviso"), str(exc))
            return
        self._invalidate_analysis()
        self.dubbed_files = self._merge_paths(self.dubbed_files, media_files)
        self.subtitle_files = self._merge_paths(self.subtitle_files, subtitle_files)
        self._update_dubbing_card()
        self.dubbed_files_selected.emit(self.dubbed_files)
        self._refresh_pairs()

    @staticmethod
    def _collect_media_files(paths: list[str]) -> list[str]:
        files: set[str] = set()
        for raw_path in paths:
            path = Path(raw_path)
            if path.is_file() and path.suffix.lower() in MEDIA_EXTENSIONS:
                files.add(str(path.resolve()))
            elif path.is_dir():
                files.update(
                    str(item.resolve()) for item in path.rglob("*")
                    if item.is_file() and item.suffix.lower() in MEDIA_EXTENSIONS
                )
        return sorted(files, key=lambda item: (Path(item).name.casefold(), item.casefold()))

    @staticmethod
    def _collect_dubbing_files(paths: list[str]) -> tuple[list[str], list[str]]:
        media_files: set[str] = set()
        subtitle_files: set[str] = set()
        inspected: set[str] = set()
        for raw_path in paths:
            path = Path(raw_path)
            candidates = [path] if path.is_file() else path.rglob("*") if path.is_dir() else []
            for item in candidates:
                if not item.is_file():
                    continue
                resolved = str(item.resolve())
                if resolved in inspected:
                    continue
                inspected.add(resolved)
                if is_subtitle_path(resolved):
                    subtitle_files.add(resolved)
                elif item.suffix.lower() in MEDIA_EXTENSIONS or has_audio_stream(resolved):
                    media_files.add(resolved)
        sort_key = lambda item: (Path(item).name.casefold(), item.casefold())
        return sorted(media_files, key=sort_key), sorted(
            SubtitleManager.normalize_paths(sorted(subtitle_files, key=sort_key)), key=sort_key,
        )

    @staticmethod
    def _merge_paths(existing_paths: list[str], new_paths: list[str]) -> list[str]:
        return sorted(
            set(existing_paths).union(new_paths),
            key=lambda item: (Path(item).name.casefold(), item.casefold()),
        )

    def _update_card(self, card: DragDropCard, files: list[str]) -> None:
        card.update_info(tr("batch_card_count").format(count=len(files)), "\n".join(files))

    def _update_dubbing_card(self) -> None:
        all_paths = [*self.dubbed_files, *self.subtitle_files]
        if self.subtitle_files:
            info = tr("batch_card_count_with_subtitles").format(
                media=len(self.dubbed_files), subtitles=len(self.subtitle_files)
            )
        else:
            info = tr("batch_card_count").format(count=len(self.dubbed_files))
        self.card_dubbings.update_info(info, "\n".join(all_paths))

    def _clear_reference_files(self) -> None:
        self._invalidate_analysis()
        self.reference_files = []
        self._manual_assignments.clear()
        self._excluded_automatic_references.clear()
        self._disabled_references.clear()
        self.card_references.reset()
        self._refresh_pairs()

    def _clear_dubbed_files(self) -> None:
        self._invalidate_analysis()
        self.dubbed_files = []
        self.subtitle_files = []
        self._manual_assignments.clear()
        self._manual_subtitle_assignments.clear()
        self._excluded_automatic_references.clear()
        self.card_dubbings.reset()
        self._refresh_pairs()

    def _automatic_matches(self) -> dict[str, str]:
        references_by_key: dict[str, list[str]] = defaultdict(list)
        dubs_by_key: dict[str, list[str]] = defaultdict(list)
        for path in self.reference_files:
            references_by_key[pair_key(path)].append(path)
        for path in self.dubbed_files:
            dubs_by_key[pair_key(path)].append(path)
        return {
            references[0]: dubs[0]
            for key, references in references_by_key.items()
            for dubs in [dubs_by_key.get(key, [])]
            if key and len(references) == 1 and len(dubs) == 1
            and references[0] not in self._excluded_automatic_references
        }

    def _refresh_pairs(self) -> None:
        available_references, available_dubs = set(self.reference_files), set(self.dubbed_files)
        self._manual_assignments = {
            reference: dubbing for reference, dubbing in self._manual_assignments.items()
            if reference in available_references and dubbing in available_dubs
        }
        available_subtitles = set(self.subtitle_files)
        self._manual_subtitle_assignments = {
            subtitle: dubbing
            for subtitle, dubbing in self._manual_subtitle_assignments.items()
            if subtitle in available_subtitles and dubbing in available_dubs
        }
        self._excluded_automatic_references.intersection_update(available_references)
        self._disabled_references.intersection_update(available_references)
        matches = self._automatic_matches()
        manually_used_dubs = set(self._manual_assignments.values())
        for reference, dubbing in self._manual_assignments.items():
            matches[reference] = dubbing
        self._matches = {
            reference: dubbing for reference, dubbing in matches.items()
            if reference in self._manual_assignments or dubbing not in manually_used_dubs
        }
        self._build_subtitle_assignments()
        self._render_pairing_table()
        self._update_status()
        self._reset_progress_if_empty()

    def _reset_progress_if_empty(self) -> None:
        """Remove o resultado visual da execução anterior quando não há arquivos."""
        if self._processing:
            return
        has_loaded_files = bool(
            self.reference_files or self.dubbed_files or self.subtitle_files
        )
        if not has_loaded_files and self.pairing_table.rowCount() == 0:
            self.progress_bar.setValue(0)
            self._set_progress_status(tr("batch_status_waiting"))

    def _set_progress_status(self, text: str) -> None:
        """Oculta somente o rótulo redundante do estado ocioso."""
        self.progress_label.setToolTip("")
        self.progress_label.setText(text)
        self.progress_label.setVisible(text != tr("batch_status_waiting"))

    def _build_subtitle_assignments(self) -> None:
        dubs_by_key: dict[str, list[str]] = defaultdict(list)
        for dubbing in self.dubbed_files:
            dubs_by_key[pair_key(dubbing)].append(dubbing)
        self._subtitles_by_dubbing = defaultdict(list)
        self._unmatched_subtitles = []
        for subtitle in self.subtitle_files:
            manual_dubbing = self._manual_subtitle_assignments.get(subtitle)
            if manual_dubbing:
                self._subtitles_by_dubbing[manual_dubbing].append(subtitle)
                continue
            candidates = dubs_by_key.get(pair_key(subtitle), [])
            if len(candidates) == 1:
                self._subtitles_by_dubbing[candidates[0]].append(subtitle)
            else:
                self._unmatched_subtitles.append(subtitle)

    def _render_pairing_table(self) -> None:
        has_loaded_files = bool(
            self.reference_files or self.dubbed_files or self.subtitle_files
        )
        self.pairing_table.setVisible(True)
        self.pairing_table.horizontalHeader().setVisible(has_loaded_files)
        self._set_subtitles_column_visible(bool(self.subtitle_files))
        was_blocked = self.pairing_table.blockSignals(True)
        try:
            self.pairing_table.setRowCount(0)
            self.pairing_table.set_empty_state("", self._is_dark)
            assigned_dubs = set(self._matches.values())
            for reference in self.reference_files:
                row = self.pairing_table.rowCount()
                self.pairing_table.insertRow(row)
                enabled_item = QTableWidgetItem()
                enabled_item.setData(Qt.ItemDataRole.UserRole, reference)
                enabled_flags = Qt.ItemFlag.ItemIsUserCheckable
                if not self._processing:
                    enabled_flags |= Qt.ItemFlag.ItemIsEnabled
                enabled_item.setFlags(enabled_flags)
                enabled_item.setCheckState(
                    Qt.CheckState.Unchecked
                    if reference in self._disabled_references
                    else Qt.CheckState.Checked
                )
                enabled_item.setTextAlignment(Qt.AlignmentFlag.AlignCenter)
                self.pairing_table.setItem(row, self.COL_ENABLED, enabled_item)
                self.pairing_table.setItem(
                    row, self.COL_EPISODE, QTableWidgetItem(episode_label(reference))
                )
                self.pairing_table.setItem(
                    row, self.COL_REFERENCE, QTableWidgetItem(Path(reference).name)
                )
                combo = DubbingComboBox()
                combo.setEnabled(not self._processing)
                self._style_dubbing_combo(combo, row)
                combo.addItem(tr("batch_unassigned"), None)
                current_dub = self._matches.get(reference)
                for dubbing in self.dubbed_files:
                    if dubbing not in assigned_dubs or dubbing == current_dub:
                        combo.addItem(Path(dubbing).name, dubbing)
                        if dubbing == current_dub:
                            combo.setCurrentIndex(combo.count() - 1)
                combo.currentIndexChanged.connect(
                    lambda _index, ref=reference, widget=combo: self._assign_dubbing(
                        ref, widget.currentData()
                    )
                )
                self.pairing_table.setCellWidget(row, self.COL_DUBBING, combo)
                if current_dub:
                    subtitle_paths = self._subtitles_by_dubbing.get(current_dub, [])
                    status = ""
                    status_kind = None
                else:
                    subtitle_paths = []
                    status = tr("batch_status_missing_dubbing")
                    status_kind = "error"
                self.pairing_table.setItem(
                    row, self.COL_SUBTITLES, self._subtitle_item(subtitle_paths)
                )
                self.pairing_table.setItem(
                    row, self.COL_FPS,
                    QTableWidgetItem(self._fps_labels.get(reference, "")),
                )
                self.pairing_table.setItem(
                    row, self.COL_DELAY,
                    QTableWidgetItem(
                        f"{format_milliseconds(self._delay_labels[reference], always_sign=self._delay_labels[reference] > 0)} ms"
                        if reference in self._delay_labels else ""
                    ),
                )
                self.pairing_table.setItem(
                    row, self.COL_STATUS,
                    self._status_item(
                        self._runtime_statuses.get(reference, status),
                        self._runtime_status_kinds.get(reference, status_kind),
                    ),
                )
            for dubbing in self.dubbed_files:
                if dubbing in assigned_dubs:
                    continue
                row = self.pairing_table.rowCount()
                self.pairing_table.insertRow(row)
                self.pairing_table.setItem(row, self.COL_ENABLED, QTableWidgetItem())
                self.pairing_table.setItem(
                    row, self.COL_EPISODE, QTableWidgetItem(episode_label(dubbing))
                )
                self.pairing_table.setItem(row, self.COL_REFERENCE, QTableWidgetItem("-"))
                self.pairing_table.setItem(
                    row, self.COL_DUBBING, QTableWidgetItem(Path(dubbing).name)
                )
                self.pairing_table.setItem(
                    row, self.COL_SUBTITLES,
                    self._subtitle_item(self._subtitles_by_dubbing.get(dubbing, [])),
                )
                self.pairing_table.setItem(row, self.COL_FPS, QTableWidgetItem(""))
                self.pairing_table.setItem(row, self.COL_DELAY, QTableWidgetItem(""))
                self.pairing_table.setItem(
                    row, self.COL_STATUS,
                    self._status_item(tr("batch_status_missing_reference"), "error"),
                )
            for subtitle in self._unmatched_subtitles:
                row = self.pairing_table.rowCount()
                self.pairing_table.insertRow(row)
                self.pairing_table.setItem(row, self.COL_ENABLED, QTableWidgetItem())
                self.pairing_table.setItem(
                    row, self.COL_EPISODE, QTableWidgetItem(episode_label(subtitle))
                )
                self.pairing_table.setItem(row, self.COL_REFERENCE, QTableWidgetItem("-"))
                combo = DubbingComboBox()
                combo.setEnabled(not self._processing)
                self._style_dubbing_combo(combo, row)
                combo.addItem(tr("batch_unassigned"), None)
                for dubbing in self.dubbed_files:
                    combo.addItem(Path(dubbing).name, dubbing)
                combo.currentIndexChanged.connect(
                    lambda _index, sub=subtitle, widget=combo: self._assign_subtitle(
                        sub, widget.currentData()
                    )
                )
                self.pairing_table.setCellWidget(row, self.COL_DUBBING, combo)
                self.pairing_table.setItem(
                    row, self.COL_SUBTITLES, self._subtitle_item([subtitle])
                )
                self.pairing_table.setItem(row, self.COL_FPS, QTableWidgetItem(""))
                self.pairing_table.setItem(row, self.COL_DELAY, QTableWidgetItem(""))
                self.pairing_table.setItem(
                    row, self.COL_STATUS,
                    self._status_item(tr("batch_status_unmatched_subtitle"), "error"),
                )
            if self.pairing_table.rowCount() == 0:
                self.pairing_table.set_empty_state(tr("batch_status_empty"), self._is_dark)
        finally:
            self.pairing_table.blockSignals(was_blocked)
        self._auto_size_columns()

    def _status_item(self, text: str, kind: str | None = None) -> QTableWidgetItem:
        item = QTableWidgetItem(text)
        cobalt = self._is_dark and tema_cobalto_ativo()
        if kind == "success":
            item.setForeground(QColor("#22c55e" if cobalt else "#69db7c" if self._is_dark else "#2b8a3e"))
        elif kind == "error":
            item.setForeground(QColor("#ef4444" if cobalt else "#783d35" if self._is_dark else "#d32f2f"))
        return item

    def _style_dubbing_combo(self, combo: QComboBox, row: int) -> None:
        """Integra o seletor de dublagem ao visual das demais células."""
        if self._is_dark and tema_cobalto_ativo():
            background = "#101826" if row % 2 == 0 else "#182233"
            text = "#9aa8ba"
            disabled_text = "#64748b"
            indicator = "#9aa8ba"
            popup_background = "#101826"
            popup_border = "#202a3b"
            selection_background = "#15803d"
            selection_text = "#ffffff"
            hover_background = "#122d2c"
            hover_border = "#22c55e"
            hover_text = "#ffffff"
        elif self._is_dark:
            background = "#252526" if row % 2 == 0 else "#343436"
            text = "#e7d9b8"
            disabled_text = "#817967"
            indicator = "#9f947d"
            popup_background = "#252526"
            popup_border = "#665a43"
            selection_background = "#c9a968"
            selection_text = "#1e1e1e"
            hover_background = "#3b3427"
            hover_border = "#c9a968"
            hover_text = "#e7d9b8"
        else:
            background = "#fffdf8" if row % 2 == 0 else "#f1e9db"
            text = "#443b32"
            disabled_text = "#a39483"
            indicator = "#8a7a68"
            popup_background = "#fffdf8"
            popup_border = "#e5d9c7"
            selection_background = "#007acc"
            selection_text = "#ffffff"
            hover_background = "#e6f3fb"
            hover_border = "#007acc"
            hover_text = "#443b32"

        combo.setFrame(False)
        if isinstance(combo, DubbingComboBox):
            combo.set_indicator_color(indicator)
            combo.set_hover_colors(hover_background, hover_border, hover_text)
        combo.setStyleSheet(f"""
            QComboBox {{
                background-color: {background};
                color: {text};
                border: none;
                border-radius: 0;
                padding: 0 16px 0 4px;
            }}
            QComboBox:disabled {{
                background-color: {background};
                color: {disabled_text};
            }}
            QComboBox::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 0;
                background-color: transparent;
                border: none;
            }}
            QComboBox::down-arrow {{
                image: none;
            }}
            QComboBox QAbstractItemView {{
                background-color: {popup_background};
                color: {text};
                border: 1px solid {popup_border};
                outline: none;
                selection-background-color: {selection_background};
                selection-color: {selection_text};
            }}
        """)

    @staticmethod
    def _subtitle_item(paths: list[str]) -> QTableWidgetItem:
        count = len(paths)
        if count == 0:
            return QTableWidgetItem("")
        text_key = "batch_subtitle_one" if count == 1 else "batch_subtitle_many"
        item = QTableWidgetItem(tr(text_key).format(count=count))
        item.setToolTip("\n".join(Path(path).name for path in paths))
        return item

    def _remember_column_width(self, logical_index: int, _old_size: int, new_size: int) -> None:
        if (
            not self._sizing_columns
            and new_size > 0
            and not self.pairing_table.isColumnHidden(logical_index)
        ):
            self._user_column_widths[logical_index] = new_size

    def _set_fps_column_visible(self, visible: bool) -> None:
        previous_state = self._sizing_columns
        self._sizing_columns = True
        try:
            self.pairing_table.setColumnHidden(self.COL_FPS, not visible)
        finally:
            self._sizing_columns = previous_state

    def _set_subtitles_column_visible(self, visible: bool) -> None:
        previous_state = self._sizing_columns
        self._sizing_columns = True
        try:
            self.pairing_table.setColumnHidden(self.COL_SUBTITLES, not visible)
        finally:
            self._sizing_columns = previous_state

    def _auto_size_columns(self) -> None:
        self._sizing_columns = True
        try:
            for column in range(self.pairing_table.columnCount()):
                if self.pairing_table.isColumnHidden(column):
                    continue
                if column in self._user_column_widths:
                    self.pairing_table.setColumnWidth(
                        column, self._user_column_widths[column]
                    )
                else:
                    self.pairing_table.resizeColumnToContents(column)
        finally:
            self._sizing_columns = False

    def _selection_changed(self, item: QTableWidgetItem) -> None:
        if self._processing or item.column() != self.COL_ENABLED:
            return
        reference = item.data(Qt.ItemDataRole.UserRole)
        if not reference:
            return
        if item.checkState() == Qt.CheckState.Checked:
            self._disabled_references.discard(reference)
        else:
            self._disabled_references.add(reference)
        self._analysis_needed = True
        self._refresh_active_analysis()
        self._render_pairing_table()
        self._update_status()

    def _show_context_menu(self, position) -> None:
        menu = self._create_context_menu()
        menu.exec(self.pairing_table.viewport().mapToGlobal(position))

    def _create_context_menu(self) -> QMenu:
        menu = QMenu(self)
        activate_action = menu.addAction(
            self._context_action_icon(True),
            tr("batch_context_activate_all"),
            lambda: self._set_all_items_enabled(True),
        )
        deactivate_action = menu.addAction(
            self._context_action_icon(False),
            tr("batch_context_deactivate_all"),
            lambda: self._set_all_items_enabled(False),
        )
        activate_action.setEnabled(not self._processing)
        deactivate_action.setEnabled(not self._processing)
        menu.addSeparator()
        remove_menu = menu.addMenu(tr("batch_context_remove_files"))
        remove_references = remove_menu.addAction(
            tr("batch_context_remove_references"),
            lambda: self._show_remove_files_dialog("references"),
        )
        remove_dubbings = remove_menu.addAction(
            tr("batch_context_remove_dubbings"),
            lambda: self._show_remove_files_dialog("dubbings"),
        )
        remove_references.setEnabled(
            not self._processing and bool(self.reference_files)
        )
        remove_dubbings.setEnabled(
            not self._processing and bool(self.dubbed_files or self.subtitle_files)
        )
        return menu

    def _context_action_icon(self, activate: bool) -> QIcon:
        """Cria indicadores pequenos e discretos para as ações do lote."""
        cobalt = self._is_dark and tema_cobalto_ativo()
        color = QColor(
            "#22c55e" if cobalt else "#63b77a" if self._is_dark else "#2b8a3e"
        ) if activate else QColor(
            "#ef4444" if cobalt else "#c36a61" if self._is_dark else "#d32f2f"
        )
        pixmap = QPixmap(14, 14)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)
        pen = QPen(color, 1.7 if activate else 1.4)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
        painter.setPen(pen)
        if activate:
            painter.drawLine(QPoint(3, 7), QPoint(6, 10))
            painter.drawLine(QPoint(6, 10), QPoint(11, 4))
        else:
            painter.drawEllipse(3, 3, 8, 8)
            painter.drawLine(QPoint(4, 10), QPoint(10, 4))
        painter.end()
        return QIcon(pixmap)

    def _show_remove_files_dialog(self, card: str) -> None:
        if self._processing:
            return
        if card == "references":
            paths = list(self.reference_files)
            title = tr("batch_remove_references_title")
            prompt = tr("batch_remove_references_prompt")
        else:
            paths = [*self.dubbed_files, *self.subtitle_files]
            title = tr("batch_remove_dubbings_title")
            prompt = tr("batch_remove_dubbings_prompt")
        if not paths:
            return

        dialog = BatchFileRemovalDialog(
            title,
            prompt,
            paths,
            self,
            is_dark=self._is_dark,
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        selected_paths = dialog.selected_paths()
        if card == "references":
            self._remove_reference_files(selected_paths)
        else:
            self._remove_dubbing_card_files(selected_paths)

    def _remove_reference_files(self, paths: list[str]) -> None:
        targets = set(paths).intersection(self.reference_files)
        if not targets:
            return
        for reference in targets:
            self._invalidate_reference_analysis(reference)
            self._manual_assignments.pop(reference, None)
            self._excluded_automatic_references.discard(reference)
            self._disabled_references.discard(reference)
        self.reference_files = [
            path for path in self.reference_files if path not in targets
        ]
        if self.reference_files:
            self._update_card(self.card_references, self.reference_files)
        else:
            self.card_references.reset()
        self.reference_files_selected.emit(self.reference_files)
        self._refresh_pairs()
        self._refresh_active_analysis()

    def _remove_dubbing_card_files(self, paths: list[str]) -> None:
        card_paths = set(self.dubbed_files).union(self.subtitle_files)
        targets = set(paths).intersection(card_paths)
        if not targets:
            return
        removed_dubbings = targets.intersection(self.dubbed_files)
        affected_references = {
            reference for reference, dubbing in self._matches.items()
            if dubbing in removed_dubbings
        }
        for reference in affected_references:
            self._invalidate_reference_analysis(reference)
            self._manual_assignments.pop(reference, None)
            self._excluded_automatic_references.discard(reference)
            self._disabled_references.add(reference)

        self.dubbed_files = [
            path for path in self.dubbed_files if path not in targets
        ]
        self.subtitle_files = [
            path for path in self.subtitle_files if path not in targets
        ]
        if self.dubbed_files or self.subtitle_files:
            self._update_dubbing_card()
        else:
            self.card_dubbings.reset()
        self.dubbed_files_selected.emit(self.dubbed_files)
        self._refresh_pairs()
        self._refresh_cached_subtitle_tracks()
        self._refresh_active_analysis()

    def _refresh_cached_subtitle_tracks(self) -> None:
        for reference, cached in self._analysis_cache.items():
            dubbing = self._matches.get(reference)
            if not dubbing:
                continue
            subtitles = list(self._subtitles_by_dubbing.get(dubbing, []))
            cached["subtitles"] = subtitles
            cached["subtitle_tracks"] = SubtitleManager.create_tracks(subtitles)

    def _set_all_items_enabled(self, enabled: bool) -> None:
        if self._processing or not self.reference_files:
            return
        previous_disabled = set(self._disabled_references)
        if enabled:
            self._disabled_references.clear()
        else:
            self._disabled_references = set(self.reference_files)
        if self._disabled_references == previous_disabled:
            return
        self._analysis_needed = True
        self._refresh_active_analysis()
        self._render_pairing_table()
        self._update_status()

    def _assign_dubbing(self, reference: str, dubbing: str | None) -> None:
        current_dub = self._matches.get(reference)
        if dubbing == current_dub:
            return
        if dubbing and dubbing in self._matches.values():
            self._set_progress_status(tr("batch_status_dubbing_in_use"))
            self._render_pairing_table()
            return
        if dubbing:
            self._invalidate_reference_analysis(reference)
            self._excluded_automatic_references.discard(reference)
            self._manual_assignments[reference] = dubbing
            self._disabled_references.discard(reference)
        else:
            self._manual_assignments.pop(reference, None)
            self._excluded_automatic_references.add(reference)
            self._disabled_references.add(reference)
            self._analysis_needed = True
        self._refresh_pairs()
        self._refresh_active_analysis()

    def _assign_subtitle(self, subtitle: str, dubbing: str | None) -> None:
        """Vincula manualmente uma legenda pendente à dublagem escolhida."""
        if not dubbing or self._manual_subtitle_assignments.get(subtitle) == dubbing:
            return
        self._manual_subtitle_assignments[subtitle] = dubbing
        for reference, matched_dubbing in self._matches.items():
            if matched_dubbing == dubbing:
                self._invalidate_reference_analysis(reference)
        self._refresh_pairs()
        self._refresh_active_analysis()

    def _invalidate_reference_analysis(self, reference: str) -> None:
        """Descarta somente a análise cuja associação será substituída."""
        self._analysis_needed = True
        self._analysis_cache.pop(reference, None)
        self._pending_analysis_references.discard(reference)
        self._runtime_statuses.pop(reference, None)
        self._runtime_status_kinds.pop(reference, None)
        self._fps_labels.pop(reference, None)
        self._fps_required_references.discard(reference)
        self._delay_labels.pop(reference, None)
        self._analysis_completed = bool(self._analysis_cache)

    def _update_status(self) -> None:
        self._update_project_actions()
        active_references = self._active_references()
        complete = self._can_analyze()
        analyze_enabled = complete and self._analysis_needed and not self._processing
        self.btn_analyze_sync.setEnabled(analyze_enabled)
        self.btn_analyze_sync.setStyleSheet(
            obter_estilo_btn_analyze(self._is_dark, enabled=analyze_enabled)
        )
        if not self.reference_files and not self.dubbed_files:
            self._set_progress_status(tr("batch_status_waiting"))
        elif not self.reference_files or not self.dubbed_files:
            self._set_progress_status(tr("batch_status_need_both"))
        elif self._unmatched_subtitles:
            self._set_progress_status(
                tr("batch_status_unmatched_subtitles").format(count=len(self._unmatched_subtitles))
            )
        elif complete:
            self._set_progress_status(
                tr("batch_status_ready").format(count=len(active_references))
            )
        else:
            self._set_progress_status(
                tr("batch_status_selected").format(
                    references=len(active_references), dubs=len(self.dubbed_files)
                )
            )

    def _active_references(self) -> list[str]:
        return [
            reference for reference in self.reference_files
            if reference not in self._disabled_references
        ]

    def _can_analyze(self) -> bool:
        active_references = self._active_references()
        return (
            bool(active_references)
            and all(reference in self._matches for reference in active_references)
            and not self._unmatched_subtitles
        )

    def _build_analysis_queue(self) -> list[dict]:
        return [
            {
                "reference": reference,
                "dubbing": self._matches[reference],
                "subtitles": self._subtitles_by_dubbing.get(self._matches[reference], []),
                "subtitle_tracks": SubtitleManager.create_tracks(
                    self._subtitles_by_dubbing.get(self._matches[reference], [])
                ),
            }
            for reference in self.reference_files
            if reference not in self._disabled_references and reference in self._matches
        ]

    def _request_analysis(self) -> None:
        active_pairs = self._build_analysis_queue()
        if not self._can_analyze() or len(active_pairs) != len(self._active_references()):
            self._set_progress_status(tr("batch_status_review_required"))
            return
        pending_pairs = [
            pair for pair in active_pairs
            if pair["reference"] not in self._analysis_cache
        ]
        pairs = pending_pairs or active_pairs
        self._pending_analysis_references = {
            pair["reference"] for pair in pairs
        }
        for reference in self._pending_analysis_references:
            self._analysis_cache.pop(reference, None)
        self._analysis_needed = False
        self._analysis_completed = False
        self._refresh_active_analysis()
        self.btn_analyze_sync.setEnabled(False)
        self.btn_analyze_sync.setStyleSheet(
            obter_estilo_btn_analyze(self._is_dark, enabled=False)
        )
        self.analysis_requested.emit(pairs)

    def _invalidate_analysis(self) -> None:
        self.clear_output_folder()
        self._analysis_needed = True
        self._analysis_completed = False
        self._analysis_cache.clear()
        self._pending_analysis_references.clear()
        self._analyzed_pairs = []
        self._runtime_statuses.clear()
        self._runtime_status_kinds.clear()
        self._fps_labels.clear()
        self._fps_required_references.clear()
        self._delay_labels.clear()
        self._set_fps_column_visible(False)
        if hasattr(self, "btn_sync_video"):
            self.btn_sync_video.setEnabled(False)
            self.btn_sync_audio.setEnabled(False)
            self.btn_sync_video.setVisible(False)
            self.btn_sync_audio.setVisible(False)

    def set_analysis_results(self, pairs: list[dict]) -> None:
        self._analysis_needed = False
        self._analysis_completed = True
        for pair in pairs:
            self._analysis_cache[pair["reference"]] = dict(pair)
        self._pending_analysis_references.clear()
        self._refresh_active_analysis()

    def set_analysis_cancelled(self) -> None:
        self._analysis_needed = True
        self._analysis_completed = bool(self._analysis_cache)
        self._pending_analysis_references.clear()
        self._refresh_active_analysis()

    def _refresh_active_analysis(self) -> None:
        self._update_project_actions()
        active_references = set(self._active_references())
        self._analyzed_pairs = [
            self._analysis_cache[reference]
            for reference in self.reference_files
            if reference in active_references and reference in self._analysis_cache
        ]
        available = self._analysis_completed and bool(self._analyzed_pairs)
        self.btn_sync_video.setVisible(available)
        self.btn_sync_audio.setVisible(available)
        enabled = not self._processing and available
        self.btn_sync_video.setEnabled(enabled)
        self.btn_sync_audio.setEnabled(enabled)
        self._set_fps_column_visible(bool(
            self._fps_required_references.intersection(active_references)
        ))

    def set_job_status(self, reference: str, status: str, kind: str | None = None) -> None:
        self._runtime_statuses[reference] = status
        if kind:
            self._runtime_status_kinds[reference] = kind
        else:
            self._runtime_status_kinds.pop(reference, None)
        self._render_pairing_table()

    def reset_processing_results(self, references: list[str] | None = None) -> None:
        if references is None:
            self._runtime_statuses.clear()
            self._runtime_status_kinds.clear()
            self._fps_labels.clear()
            self._fps_required_references.clear()
            self._delay_labels.clear()
        else:
            for reference in references:
                self._runtime_statuses.pop(reference, None)
                self._runtime_status_kinds.pop(reference, None)
                self._fps_labels.pop(reference, None)
                self._fps_required_references.discard(reference)
                self._delay_labels.pop(reference, None)
        self._set_fps_column_visible(bool(
            self._fps_required_references.intersection(self._active_references())
        ))
        self._render_pairing_table()

    def set_job_fps(self, reference: str, conversion: str, required: bool) -> None:
        if conversion:
            self._fps_labels[reference] = conversion
        else:
            self._fps_labels.pop(reference, None)
        if required:
            self._fps_required_references.add(reference)
        else:
            self._fps_required_references.discard(reference)
        self._set_fps_column_visible(bool(
            self._fps_required_references.intersection(self._active_references())
        ))
        self._render_pairing_table()

    def set_job_delay(self, reference: str, delay_seconds: float) -> None:
        delay_ms = int(round(float(delay_seconds) * 1000.0))
        self._delay_labels[reference] = delay_ms
        self._render_pairing_table()

    def set_batch_progress(self, text: str, percent: float) -> None:
        self._set_progress_status(text)
        self.progress_bar.show()
        self.progress_bar.setValue(max(0, min(100, int(percent))))

    def set_processing(self, running: bool) -> None:
        self._processing = running
        self._update_project_actions()
        self.card_references.setEnabled(not running)
        self.card_dubbings.setEnabled(not running)
        was_blocked = self.pairing_table.blockSignals(True)
        try:
            for row in range(self.pairing_table.rowCount()):
                enabled_item = self.pairing_table.item(row, self.COL_ENABLED)
                if enabled_item and enabled_item.data(Qt.ItemDataRole.UserRole):
                    flags = Qt.ItemFlag.ItemIsUserCheckable
                    if not running:
                        flags |= Qt.ItemFlag.ItemIsEnabled
                    enabled_item.setFlags(flags)
                combo = self.pairing_table.cellWidget(row, self.COL_DUBBING)
                if combo:
                    combo.setEnabled(not running)
        finally:
            self.pairing_table.blockSignals(was_blocked)
        analyze_enabled = (
            not running and self._analysis_needed and self._can_analyze()
        )
        self.btn_analyze_sync.setEnabled(analyze_enabled)
        self.btn_analyze_sync.setStyleSheet(
            obter_estilo_btn_analyze(self._is_dark, enabled=analyze_enabled)
        )
        actions_available = self._analysis_completed and bool(self._analyzed_pairs)
        self.btn_sync_video.setVisible(actions_available)
        self.btn_sync_audio.setVisible(actions_available)
        actions_enabled = not running and actions_available
        self.btn_sync_video.setEnabled(actions_enabled)
        self.btn_sync_audio.setEnabled(actions_enabled)
        self.btn_cancel.setVisible(running)
