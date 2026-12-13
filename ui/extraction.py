"""Interface independente da aba Extrair."""
from __future__ import annotations

from dataclasses import replace
from pathlib import Path

from PySide6.QtCore import QEvent, QPoint, QSettings, QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import (QColor, QDesktopServices, QDragEnterEvent, QDragMoveEvent,
                           QDropEvent, QPalette)
from PySide6.QtWidgets import (
    QCheckBox, QFileDialog, QHBoxLayout, QHeaderView, QLabel, QMessageBox, QProgressBar, QPushButton,
    QMenu, QStyle, QStyledItemDelegate, QStyleOptionViewItem, QTreeWidget,
    QTreeWidgetItem, QVBoxLayout, QWidget, QSizePolicy,
)

from ui.styles import configurar_barra_progresso, obter_estilo_btn_analyze, obter_estilo_btn_cancel, obter_estilo_btn_utilitario, tema_cobalto_ativo
from ui.widgets.batch_project_icons import set_sync_action_icon
from utils.core_logic import format_elapsed_time
from utils.extraction import (
    ExtractionItem, core_extraction_item, is_aac_codec, is_ac3_audio,
    is_truehd_audio,
)
from utils.translations import tr
from utils.extraction_language import configured_language, ietf_language_tag, language_name, preferred_track_indexes


MEDIA_EXTENSIONS = frozenset({
    ".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm", ".mpg", ".mpeg",
    ".ts", ".m2ts", ".mp3", ".aac", ".ac3", ".eac3", ".dts", ".flac",
    ".wav", ".mka", ".ogg", ".opus", ".wma",
})


class CheckableTreeCellFocusDelegate(QStyledItemDelegate):
    """Remove o contorno de foco das células de árvore com checkbox."""

    def paint(self, painter, option, index) -> None:
        if index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            clean_option = QStyleOptionViewItem(option)
            clean_option.state &= ~QStyle.StateFlag.State_HasFocus
            super().paint(painter, clean_option, index)
            return
        super().paint(painter, option, index)


class ExtractionTab(QWidget):
    inspect_requested = Signal(list)
    extract_requested = Signal(object, str)
    cancel_requested = Signal()
    open_output_folder_requested = Signal(str)
    _AAC_FORMAT_PROMPT_HIDDEN_KEY = "extract_aac_format_prompt_hidden"
    _AAC_FORMAT_KEY = "extract_aac_format"
    _MKA_FORMAT_PROMPT_HIDDEN_KEY = "extract_mka_format_prompt_hidden"
    _MKA_FORMAT_KEY = "extract_mka_format"

    def __init__(self, is_dark: bool = True, parent=None):
        super().__init__(parent)
        self._is_dark = is_dark
        self._files: list[str] = []
        self._items_by_source: dict[str, list[ExtractionItem]] = {}
        self._processing = False
        self._columns_sized = False
        self._file_progress: dict[str, float] = {}
        self._file_elapsed: dict[str, float] = {}
        self._file_progress_indeterminate: set[str] = set()
        self._file_progress_widgets: dict[str, QWidget] = {}
        self._file_progress_roots: dict[str, QTreeWidgetItem] = {}
        self._tree_expanded = True
        self.setAcceptDrops(True)
        self._build()
        self.retranslate()
        self.set_theme(is_dark)
        self._refresh_actions()

    def _build(self) -> None:
        # Repete o recuo do painel inferior das abas Sincronizador e Em lote:
        # a aba mantém sua margem externa e este contêiner fornece a margem
        # interna que alinha lista, progresso e ações nas mesmas bordas.
        layout = QVBoxLayout(self)
        content = QWidget(self)
        content_layout = QVBoxLayout(content)
        layout.addWidget(content)

        top = QHBoxLayout()
        self.btn_toggle_all = QPushButton()
        self.btn_toggle_all.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_remove = QPushButton()
        self.btn_remove.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_expand = QPushButton()
        self.btn_expand.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_preferred_language = QPushButton()
        self.btn_preferred_language.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_output = QPushButton()
        self.btn_open_output.setObjectName("btnOutputFolder")
        self.btn_open_output.setCursor(Qt.CursorShape.PointingHandCursor)
        top.addWidget(self.btn_toggle_all)
        top.addWidget(self.btn_remove)
        top.addWidget(self.btn_expand)
        top.addWidget(self.btn_preferred_language)
        top.addWidget(self.btn_open_output)
        top.addStretch()
        content_layout.addLayout(top)

        self.tree = QTreeWidget()
        self.tree.setObjectName("extractContentsTree")
        self.tree.setColumnCount(4)
        self.tree.setRootIsDecorated(True)
        self.tree.setAcceptDrops(True)
        self.tree.viewport().setAcceptDrops(True)
        self.tree.setAlternatingRowColors(True)
        self.tree.setSelectionMode(QTreeWidget.SelectionMode.ExtendedSelection)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._checkable_tree_delegate = CheckableTreeCellFocusDelegate(self.tree)
        self.tree.setItemDelegateForColumn(0, self._checkable_tree_delegate)
        self.empty_hint = QLabel(self.tree.viewport())
        self.empty_hint.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty_hint.setWordWrap(True)
        self.empty_hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
        self.empty_hint.setContentsMargins(18, 18, 18, 18)
        hint_font = self.empty_hint.font()
        hint_font.setPixelSize(26)
        hint_font.setBold(True)
        self.empty_hint.setFont(hint_font)
        self.tree.viewport().installEventFilter(self)
        header = self.tree.header()
        header.setSectionsMovable(False)
        for column in range(self.tree.columnCount()):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        self.tree.setColumnWidth(1, 130)
        content_layout.addWidget(self.tree, 1)

        self.progress_label = QLabel()
        self.progress_label.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.progress_label.hide()
        self.progress_bar = QProgressBar()
        configurar_barra_progresso(self.progress_bar)
        self.progress_bar.setValue(0)
        content_layout.addWidget(self.progress_label)
        content_layout.addWidget(self.progress_bar)

        actions = QHBoxLayout()
        self.btn_extract = QPushButton()
        self.btn_extract.setMinimumHeight(40)
        self.btn_extract.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel = QPushButton()
        self.btn_cancel.setMinimumHeight(40)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.hide()
        actions.addWidget(self.btn_extract)
        actions.addWidget(self.btn_cancel)
        content_layout.addLayout(actions)

        self.btn_toggle_all.clicked.connect(self._toggle_all_tracks)
        self.btn_remove.clicked.connect(self._remove_all_files)
        self.btn_expand.clicked.connect(self._alternar_expansao_da_arvore)
        self.btn_preferred_language.clicked.connect(self._select_preferred_language_tracks)
        self.btn_open_output.clicked.connect(self._request_open_output_folder)
        self.btn_extract.clicked.connect(self._request_extract)
        self.btn_cancel.clicked.connect(self.cancel_requested)
        self.tree.itemChanged.connect(lambda *_: self._refresh_actions())
        self.tree.itemDoubleClicked.connect(self._toggle_item_selection)
        self.tree.itemSelectionChanged.connect(self._refresh_file_progress_bars)
        self.tree.itemExpanded.connect(
            lambda _item: self._refresh_file_progress_bars()
        )
        self.tree.itemCollapsed.connect(
            lambda _item: self._refresh_file_progress_bars()
        )
        self.tree.customContextMenuRequested.connect(self._show_context_menu)

    def retranslate(self) -> None:
        self._update_toggle_all_button()
        self.btn_remove.setText(tr("extract_remove_files"))
        self._atualizar_texto_botao_expansao()
        self.refresh_preferred_language()
        self.btn_open_output.setText(tr("output_folder_open"))
        self.btn_extract.setText(tr("extract_start"))
        self.btn_cancel.setText(tr("btn_cancelar"))
        self.tree.setHeaderLabels([
            tr("extract_col_content"), tr("extract_col_progress"),
            tr("extract_col_engine"), tr("extract_col_status"),
        ])
        self._update_empty_hint()
        self._columns_sized = False
        self._fit_columns_to_contents()
        if not self._processing:
            self.progress_label.hide()
        self._refresh_file_progress_bars()

    def _atualizar_texto_botao_expansao(self) -> None:
        key = "extract_collapse_all" if self._tree_expanded else "extract_expand_all"
        self.btn_expand.setText(tr(key))

    def _expandir_tudo(self) -> None:
        self.tree.expandAll()
        self._tree_expanded = True
        self._atualizar_texto_botao_expansao()

    def _recolher_tudo(self) -> None:
        self.tree.collapseAll()
        self._tree_expanded = False
        self._atualizar_texto_botao_expansao()

    def _alternar_expansao_da_arvore(self) -> None:
        if self._tree_expanded:
            self._recolher_tudo()
        else:
            self._expandir_tudo()

    def set_theme(self, is_dark: bool) -> None:
        self._is_dark = is_dark
        cobalt = is_dark and tema_cobalto_ativo()
        muted = "#9aa8ba" if cobalt else "#beb18f" if is_dark else "#625d56"
        hint_color = (
            "rgba(100, 116, 139, 128)" if cobalt
            else "rgba(113, 101, 77, 128)" if is_dark
            else "rgba(212, 198, 179, 128)"
        )
        empty_background = "#101826" if cobalt else "#222223" if is_dark else "#fffdf8"
        palette = self.tree.palette()
        palette.setColor(QPalette.ColorRole.Base, QColor("#101826" if cobalt else "#252526" if is_dark else "#fffdf8"))
        palette.setColor(QPalette.ColorRole.AlternateBase, QColor("#182233" if cobalt else "#343436" if is_dark else "#f1e9db"))
        self.tree.setPalette(palette)
        self.tree.viewport().setPalette(palette)
        self.empty_hint.setStyleSheet(
            f"color: {hint_color}; background-color: {empty_background}; padding: 18px;"
        )
        self._update_empty_hint()
        self.progress_label.setStyleSheet(f"color: {muted};")
        self._apply_progress_bar_theme(self.progress_bar)
        self._refresh_file_progress_bars()
        toolbar_text_style = (
            "QPushButton { color: #9aa8ba; } "
            "QPushButton:hover, QPushButton:pressed { color: #9aa8ba; } "
            "QPushButton:disabled { color: #64748b; }"
            if cobalt else ""
        )
        for button in (
            self.btn_toggle_all,
            self.btn_remove,
            self.btn_expand,
            self.btn_preferred_language,
        ):
            button.setStyleSheet(toolbar_text_style)
        self.btn_open_output.setStyleSheet(
            obter_estilo_btn_utilitario(is_dark) + toolbar_text_style
        )
        self.tree.header().setStyleSheet(
            "QHeaderView::section { color: #9aa8ba; }" if cobalt else ""
        )
        self.btn_extract.setStyleSheet(obter_estilo_btn_analyze(is_dark, enabled=self.btn_extract.isEnabled()))
        self.btn_cancel.setStyleSheet(obter_estilo_btn_cancel(is_dark))
        set_sync_action_icon(self.btn_extract, "extract", is_dark)
        set_sync_action_icon(self.btn_cancel, "cancel", is_dark)

    def _choose_files(self) -> None:
        paths, _ = QFileDialog.getOpenFileNames(self, tr("extract_add_files"), "", tr("filtro_midia"))
        self._add_paths(paths)

    @staticmethod
    def _media_files_in_folder(folder: Path) -> list[str]:
        """Retorna somente mídias no nível direto da pasta solta."""
        try:
            return sorted(
                str(path)
                for path in folder.iterdir()
                if path.is_file() and path.suffix.casefold() in MEDIA_EXTENSIONS
            )
        except OSError:
            return []

    def _expand_dropped_paths(self, paths: list[str]) -> list[str]:
        """Expande pastas soltas sem percorrer subpastas."""
        expanded: list[str] = []
        for raw_path in paths:
            path = Path(raw_path)
            if path.is_file():
                expanded.append(str(path))
            elif path.is_dir():
                expanded.extend(self._media_files_in_folder(path))
        return expanded

    def _handle_drop(self, event) -> bool:
        paths = [url.toLocalFile() for url in event.mimeData().urls() if url.isLocalFile()]
        expanded_paths = self._expand_dropped_paths(paths)
        self._add_paths(expanded_paths)
        if not expanded_paths:
            event.ignore()
            return False
        event.acceptProposedAction()
        return True

    def _add_paths(self, paths: list[str]) -> None:
        additions = [
            str(Path(path)) for path in paths
            if Path(path).is_file() and str(Path(path)) not in self._files
        ]
        if additions:
            self._files.extend(additions)
            self.set_progress(tr("extract_inspecting"), self.progress_bar.value())
            self.inspect_requested.emit(additions)
            self._refresh_actions()
            self._update_empty_hint()

    def eventFilter(self, watched, event) -> bool:
        if watched is self.tree.viewport():
            if event.type() == QEvent.Type.Resize:
                self._update_empty_hint()
            elif event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                if any(url.isLocalFile() for url in event.mimeData().urls()):
                    event.acceptProposedAction()
                else:
                    event.ignore()
                return True
            elif event.type() == QEvent.Type.Drop:
                self._handle_drop(event)
                return True
        return super().eventFilter(watched, event)

    def _update_empty_hint(self) -> None:
        is_empty = not self._files
        self.empty_hint.setText(tr("extract_empty_drop"))
        self.empty_hint.setVisible(is_empty)
        self.tree.header().setVisible(not is_empty)
        if is_empty:
            self.empty_hint.setGeometry(self.tree.viewport().rect())
            self.empty_hint.raise_()

    def dragEnterEvent(self, event: QDragEnterEvent) -> None:
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dragMoveEvent(self, event: QDragMoveEvent) -> None:
        if any(url.isLocalFile() for url in event.mimeData().urls()):
            event.acceptProposedAction()
        else:
            event.ignore()

    def dropEvent(self, event: QDropEvent) -> None:
        self._handle_drop(event)

    def _remove_selected_files(self) -> None:
        roots: list[QTreeWidgetItem] = []
        for item in self.tree.selectedItems():
            root = self._root_item(item)
            if root not in roots:
                roots.append(root)
        paths = {item.data(0, Qt.ItemDataRole.UserRole) for item in roots}
        self._files = [path for path in self._files if path not in paths]
        for path in paths:
            self._items_by_source.pop(path, None)
        self._render()

    def _remove_all_files(self) -> None:
        self._files.clear()
        self._items_by_source.clear()
        self._file_progress.clear()
        self._file_elapsed.clear()
        self._file_progress_indeterminate.clear()
        self.set_progress("", 0)
        self._render()
        self._update_empty_hint()

    def _show_context_menu(self, position) -> None:
        item = self.tree.itemAt(position)
        if item and not item.isSelected():
            self.tree.clearSelection()
            item.setSelected(True)
            self.tree.setCurrentItem(item)
        menu = self._create_context_menu(item)
        menu.exec(self._context_menu_position(menu, position))

    def _context_menu_position(self, menu: QMenu, position) -> QPoint:
        """Centraliza o menu no clique, sem deixá-lo sair da janela principal."""
        click = self.tree.viewport().mapToGlobal(position)
        size = menu.sizeHint()
        desired = click - QPoint(size.width() // 2, size.height() // 2)
        bounds = self.window().frameGeometry()
        max_x = max(bounds.left(), bounds.right() - size.width() + 1)
        max_y = max(bounds.top(), bounds.bottom() - size.height() + 1)
        return QPoint(
            min(max(desired.x(), bounds.left()), max_x),
            min(max(desired.y(), bounds.top()), max_y),
        )

    def _create_context_menu(self, context_item: QTreeWidgetItem | None) -> QMenu:
        menu = QMenu(self)
        allow_changes = not self._processing
        add_files = menu.addAction(tr("extract_context_add_files"), self._choose_files)
        add_files.setEnabled(allow_changes)

        entries = self._track_entries()
        checked = self._checked_track_count()
        select_all = menu.addAction(
            tr("extract_context_check_all").format(checked=checked, total=len(entries)),
            lambda _=False: self._set_checked(lambda _entry: True, True),
        )
        select_all.setEnabled(allow_changes and bool(entries))
        for kind in ("video", "audio", "subtitle", "chapters", "attachment"):
            self._add_kind_selection_menu(menu, kind, True)

        menu.addSeparator()
        clear_all = menu.addAction(
            tr("extract_context_uncheck_all").format(checked=checked, total=len(entries)),
            lambda _=False: self._set_checked(lambda _entry: True, False),
        )
        clear_all.setEnabled(allow_changes and bool(entries))
        for kind in ("video", "audio", "subtitle", "chapters", "attachment"):
            self._add_kind_selection_menu(menu, kind, False)

        menu.addSeparator()
        remove_all = menu.addAction(tr("extract_context_remove_all"), self._remove_all_files)
        remove_all.setEnabled(allow_changes and bool(self._files))
        remove_selected = menu.addAction(tr("extract_context_remove_selected"), self._remove_selected_files)
        remove_selected.setEnabled(allow_changes and self._context_source_path(context_item) is not None)

        source_path = self._context_source_path(context_item)
        open_file = menu.addAction(tr("extract_context_open_file"), self._open_context_file)
        open_folder = menu.addAction(tr("extract_context_open_folder"), self._open_context_folder)
        open_file.setEnabled(source_path is not None)
        open_folder.setEnabled(source_path is not None)

        menu.addSeparator()
        expand = menu.addAction(tr("extract_expand_all"), self._expandir_tudo)
        collapse = menu.addAction(tr("extract_collapse_all"), self._recolher_tudo)
        expand.setEnabled(bool(self._files))
        collapse.setEnabled(bool(self._files))
        return menu

    def _add_kind_selection_menu(self, parent: QMenu, kind: str, checked: bool) -> None:
        entries = self._track_entries(kind)
        selected_count = self._checked_track_count(kind)
        kind_label = self._kind_label(kind)
        action_key = "extract_context_check_kind" if checked else "extract_context_uncheck_kind"
        submenu = parent.addMenu(
            tr(action_key).format(kind=kind_label, checked=selected_count, total=len(entries))
        )
        submenu.setEnabled(not self._processing and bool(entries))
        all_key = "extract_context_check_all_kind" if checked else "extract_context_uncheck_all_kind"
        submenu.addAction(
            tr(all_key).format(kind=kind_label, total=len(entries)),
            lambda _=False, current_kind=kind: self._set_checked(
                lambda entry: entry.kind == current_kind, checked
            ),
        )
        self._add_grouped_selection_menu(
            submenu, kind, entries, tr("extract_context_by_language"),
            lambda entry: self._language_name(entry.language), checked,
        )
        self._add_grouped_selection_menu(
            submenu, kind, entries, tr("extract_context_by_ietf"),
            lambda entry: str(entry.language_ietf or "").strip(), checked,
        )
        self._add_grouped_selection_menu(
            submenu, kind, entries, tr("extract_context_by_codec"),
            lambda entry: str(entry.codec or "").upper(), checked,
        )
        if kind == "video":
            self._add_grouped_selection_menu(
                submenu, kind, entries, tr("extract_context_by_resolution"),
                lambda entry: str(entry.resolution or "").strip(), checked,
            )
        self._add_grouped_selection_menu(
            submenu, kind, entries, tr("extract_context_by_track_name"),
            lambda entry: str(entry.title or "").strip(), checked,
        )
        forced_entries = [entry for entry in entries if entry.forced]
        if forced_entries:
            forced_key = "extract_context_check_forced" if checked else "extract_context_uncheck_forced"
            submenu.addAction(
                tr(forced_key).format(count=len(forced_entries)),
                lambda _=False, current_kind=kind: self._set_checked(
                    lambda entry: entry.kind == current_kind and entry.forced, checked
                ),
            )

    def _add_grouped_selection_menu(self, parent, kind, entries, title, value_for, checked: bool) -> None:
        groups: dict[str, int] = {}
        for entry in entries:
            value = value_for(entry)
            if value:
                groups[value] = groups.get(value, 0) + 1
        if not groups:
            return
        submenu = parent.addMenu(title)
        for value, count in sorted(groups.items(), key=lambda group: group[0].casefold()):
            submenu.addAction(
                f"{value} ({count})",
                lambda _=False, selected=value: self._set_checked(
                    lambda entry: entry.kind == kind and value_for(entry) == selected, checked
                ),
            )

    def _track_entries(self, kind: str | None = None) -> list[ExtractionItem]:
        return [
            entry
            for _item, entry in self._selectable_track_items()
            if kind is None or entry.kind == kind
        ]

    def _checked_track_count(self, kind: str | None = None) -> int:
        return sum(1 for entry in self.selected_items() if kind is None or entry.kind == kind)

    @staticmethod
    def _kind_label(kind: str) -> str:
        labels = {
            "video": tr("extract_kind_video"), "audio": tr("extract_kind_audio"),
            "subtitle": tr("extract_kind_subtitle"), "attachment": tr("extract_kind_attachment"),
            "chapters": tr("extract_kind_chapters"), "tags": tr("extract_kind_tags"),
        }
        return labels.get(kind, kind.title())

    @staticmethod
    def _language_name(language: str) -> str:
        code = str(language or "").strip().lower()
        names = {
            "por": tr("language_portuguese"), "pt": tr("language_portuguese"), "pt-br": tr("language_portuguese_brazil"),
            "eng": tr("language_english"), "en": tr("language_english"), "en-us": tr("language_english_us"),
            "spa": tr("language_spanish"), "es": tr("language_spanish"), "es-419": tr("language_spanish_latam"),
            "fra": tr("language_french"), "fre": tr("language_french"), "fr": tr("language_french"), "deu": tr("language_german"),
            "ger": tr("language_german"), "de": tr("language_german"), "ita": tr("language_italian"), "it": tr("language_italian"),
            "jpn": tr("language_japanese"), "ja": tr("language_japanese"), "kor": tr("language_korean"), "ko": tr("language_korean"),
            "hun": tr("language_hungarian"), "hu": tr("language_hungarian"), "rus": tr("language_russian"), "ru": tr("language_russian"),
        }
        return "" if code in {"", "und"} else names.get(code, str(language))

    def _set_checked(self, predicate, checked: bool) -> None:
        target_state = Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
        self.tree.blockSignals(True)
        try:
            for item, entry in self._selectable_track_items():
                if predicate(entry):
                    item.setCheckState(0, target_state)
        finally:
            self.tree.blockSignals(False)
        self._update_empty_hint()
        self._refresh_actions()

    def _toggle_all_tracks(self) -> None:
        tracks = list(self._selectable_track_items())
        if not tracks:
            return
        all_checked = all(
            item.checkState(0) == Qt.CheckState.Checked
            for item, _entry in tracks
        )
        self._set_checked(lambda _entry: True, not all_checked)

    def refresh_preferred_language(self) -> None:
        code = configured_language()
        name = language_name(code)
        text = tr("extract_language_tracks_code").format(code=ietf_language_tag(code))
        self.btn_preferred_language.setText(text)
        tip = "extract_pt_br_tracks_tip" if code == "pt-br" else "extract_language_tracks_tip"
        self.btn_preferred_language.setToolTip(tr(tip).format(language=name))

    def _select_preferred_language_tracks(self) -> None:
        if self._processing:
            return
        tracks = list(self._selectable_track_items())
        preferred = configured_language()
        selected_indexes = preferred_track_indexes([entry for _item, entry in tracks], preferred)
        if not selected_indexes:
            QMessageBox.information(
                self, tr("extract_language_tracks").format(language=language_name(preferred)),
                tr("extract_language_tracks_missing").format(language=language_name(preferred)),
            )
            return
        with QSignalBlocker(self.tree):
            for index, (item, entry) in enumerate(tracks):
                selected = entry.kind == "chapters" or index in selected_indexes
                item.setCheckState(0, Qt.CheckState.Checked if selected else Qt.CheckState.Unchecked)
        self._refresh_actions()

    def _update_toggle_all_button(self) -> None:
        tracks = list(self._selectable_track_items())
        all_checked = bool(tracks) and all(
            item.checkState(0) == Qt.CheckState.Checked
            for item, _entry in tracks
        )
        self.btn_toggle_all.setText(
            tr("batch_unmark_all" if all_checked else "batch_mark_all")
        )
        self.btn_toggle_all.setEnabled(bool(tracks) and not self._processing)

    @staticmethod
    def _context_source_path(item: QTreeWidgetItem | None) -> str | None:
        if item is None:
            return None
        root = ExtractionTab._root_item(item)
        source_path = str(root.data(0, Qt.ItemDataRole.UserRole) or "")
        return source_path or None

    @staticmethod
    def _root_item(item: QTreeWidgetItem) -> QTreeWidgetItem:
        while item.parent() is not None:
            item = item.parent()
        return item

    @staticmethod
    def _descendants(item: QTreeWidgetItem):
        for index in range(item.childCount()):
            child = item.child(index)
            yield child
            yield from ExtractionTab._descendants(child)

    def _selectable_track_items(self):
        for root_index in range(self.tree.topLevelItemCount()):
            root = self.tree.topLevelItem(root_index)
            for item in self._descendants(root):
                entry = item.data(0, Qt.ItemDataRole.UserRole)
                if (
                    isinstance(entry, ExtractionItem)
                    and entry.supported
                    and bool(item.flags() & Qt.ItemFlag.ItemIsUserCheckable)
                ):
                    yield item, entry

    def _open_context_file(self) -> None:
        path = self._context_source_path(self.tree.currentItem())
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _open_context_folder(self) -> None:
        path = self._context_source_path(self.tree.currentItem())
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def _request_open_output_folder(self) -> None:
        selected = self.tree.currentItem()
        if selected:
            root = self._root_item(selected)
            source_path = str(root.data(0, Qt.ItemDataRole.UserRole) or "")
        else:
            source_path = self._files[0] if self._files else ""
        self.open_output_folder_requested.emit(source_path)

    def add_inspections(self, results: list[tuple[str, list[ExtractionItem], str]]) -> None:
        errors: list[str] = []
        for path, items, error in results:
            self._items_by_source[path] = items
            if error:
                errors.append(error)
        self._render()
        if errors:
            self.set_progress(errors[0], self.progress_bar.value())
        elif not self._processing:
            self.set_progress("", self.progress_bar.value())

    def _render(self) -> None:
        self.tree.blockSignals(True)
        try:
            self.tree.clear()
            self._file_progress_widgets.clear()
            self._file_progress_roots.clear()
            for path in self._files:
                root = QTreeWidgetItem([Path(path).name, "", "", ""])
                root.setData(0, Qt.ItemDataRole.UserRole, path)
                root.setFlags(root.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
                entries = self._items_by_source.get(path, [])
                embedded_core_orders: set[int] = set()
                for entry in entries:
                    if entry.order in embedded_core_orders and entry.kind == "audio":
                        continue
                    status = tr("extract_available") if entry.supported else tr("extract_unavailable")
                    core_item = self._truehd_embedded_core(entry, entries)
                    if core_item is not None:
                        embedded_core_orders.add(core_item.order)
                    else:
                        core_item = core_extraction_item(entry)
                    if core_item is not None:
                        self._add_expandable_audio_options(
                            root, entry, core_item, status
                        )
                    else:
                        self._add_track_item(root, entry, status)
                self.tree.addTopLevelItem(root)
                root.setExpanded(True)
                self._file_progress_roots[path] = root
                self._file_progress_widgets[path] = self._create_file_progress_bar(
                    path
                )
                self.tree.setItemWidget(root, 1, self._file_progress_widgets[path])
        finally:
            self.tree.blockSignals(False)
        self._tree_expanded = True
        self._atualizar_texto_botao_expansao()
        if not self._columns_sized:
            self._fit_columns_to_contents()
            self._columns_sized = True
        self._refresh_actions()

    def _add_track_item(
        self, parent: QTreeWidgetItem, entry: ExtractionItem, status: str,
    ) -> QTreeWidgetItem:
        child = QTreeWidgetItem([self._entry_label(entry), "", entry.engine, status])
        child.setData(0, Qt.ItemDataRole.UserRole, entry)
        flags = child.flags() | Qt.ItemFlag.ItemIsUserCheckable
        if entry.supported:
            child.setCheckState(0, Qt.CheckState.Unchecked)
        else:
            flags &= ~Qt.ItemFlag.ItemIsEnabled
            child.setToolTip(0, entry.reason)
        child.setFlags(flags)
        parent.addChild(child)
        return child

    @staticmethod
    def _truehd_embedded_core(
        entry: ExtractionItem, entries: list[ExtractionItem],
    ) -> ExtractionItem | None:
        """Relaciona o AC-3 que o MKVToolNix expõe ao lado do TrueHD."""
        if not is_truehd_audio(entry):
            return None
        for candidate in entries:
            if (
                candidate.kind == "audio"
                and candidate.order == entry.order + 1
                and is_ac3_audio(candidate)
                and candidate.supported
                and (
                    candidate.language == entry.language
                    or "und" in {candidate.language, entry.language}
                )
            ):
                return replace(candidate, embedded_core=True)
        return None

    def _add_expandable_audio_options(
        self,
        root: QTreeWidgetItem,
        entry: ExtractionItem,
        core_item: ExtractionItem,
        status: str,
    ) -> None:
        """Agrupa a faixa original e seu núcleo em escolhas independentes."""
        parent = QTreeWidgetItem([self._entry_label(entry), "", entry.engine, status])
        parent.setFlags(parent.flags() & ~Qt.ItemFlag.ItemIsUserCheckable)
        root.addChild(parent)

        codec = self._audio_option_codec(entry)
        complete = self._add_track_item(
            parent,
            entry,
            status,
        )
        complete.setText(0, tr("extract_full_track").format(codec=codec))

        core = self._add_track_item(parent, core_item, status)
        core.setText(
            0,
            tr("extract_core_track").format(
                codec=self._core_option_codec(core_item)
            ),
        )
        parent.setExpanded(True)

    @staticmethod
    def _audio_option_codec(entry: ExtractionItem) -> str:
        codec = str(entry.codec or "")
        profile = str(entry.profile or "")
        if entry.embedded_core or "truehd" in codec.casefold():
            return "TrueHD"
        if entry.bitstream_filter == "dca_core":
            return "DTS-HD"
        if "dts" in codec.casefold() and "dts" in profile.casefold():
            return profile
        return codec.upper()

    @staticmethod
    def _core_option_codec(entry: ExtractionItem) -> str:
        if entry.embedded_core:
            return "TrueHD Core (AC3)"
        if entry.bitstream_filter == "eac3_core":
            return "EAC3 Core"
        return "DTS Core"

    def _create_file_progress_bar(self, source_path: str = "") -> QProgressBar:
        progress_bar = QProgressBar(self.tree)
        progress_bar.setRange(0, 100)
        configurar_barra_progresso(progress_bar)
        progress_bar.setMinimumWidth(130)
        progress_bar.setValue(0)
        self._apply_progress_bar_theme(
            progress_bar, individual=True, source_path=source_path
        )
        return progress_bar

    def _apply_progress_bar_theme(
        self,
        progress_bar: QProgressBar,
        individual: bool = False,
        source_path: str = "",
    ) -> None:
        cobalt = self._is_dark and tema_cobalto_ativo()
        progress_palette = progress_bar.palette()
        progress_palette.setColor(
            QPalette.ColorRole.Text,
            QColor("#9aa8ba" if cobalt else "#e7d9b8" if self._is_dark else "#007acc"),
        )
        progress_palette.setColor(
            QPalette.ColorRole.HighlightedText,
            QColor("#101826" if cobalt and individual else "#080c12" if cobalt else "#1e1e1e" if self._is_dark else "#ffffff"),
        )
        if individual and source_path:
            row_color = self._progress_row_color(source_path)
            # Widgets inseridos pela árvore não recebem automaticamente o
            # fundo Base/AlternateBase da linha. Ao aplicar os mesmos papéis
            # de paleta, a célula de Progresso acompanha o zebra da tabela.
            progress_palette.setColor(QPalette.ColorRole.Base, row_color)
            progress_palette.setColor(QPalette.ColorRole.Window, row_color)
            progress_palette.setColor(QPalette.ColorRole.AlternateBase, row_color)
        progress_bar.setPalette(progress_palette)

    def _create_elapsed_label(self, source_path: str, elapsed: float) -> QLabel:
        label = QLabel(
            tr("extract_progress_completed").format(
                time=format_elapsed_time(elapsed)
            ),
            self.tree,
        )
        label.setMinimumWidth(130)
        label.setWordWrap(False)
        label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._apply_elapsed_label_theme(label, source_path)
        return label

    def _apply_elapsed_label_theme(self, label: QLabel, source_path: str) -> None:
        root = self._file_progress_roots.get(source_path)
        if root is not None and root.isSelected():
            selected_color = "#ffffff" if not self._is_dark else "#101826"
            label.setStyleSheet(
                f"color: {selected_color}; background: {self._progress_row_color(source_path).name()};"
            )
            return
        cobalt = self._is_dark and tema_cobalto_ativo()
        color = "#9aa8ba" if cobalt else "#e7d9b8" if self._is_dark else "#443b32"
        label.setStyleSheet(
            f"color: {color}; background: {self._progress_row_color(source_path).name()};"
        )

    def _progress_row_color(self, source_path: str) -> QColor:
        root = self._file_progress_roots.get(source_path)
        if root is not None and root.isSelected():
            return self.tree.palette().color(QPalette.ColorRole.Highlight)
        visible_index = self._visible_tree_item_index(root)
        role = (
            QPalette.ColorRole.AlternateBase
            if visible_index % 2
            else QPalette.ColorRole.Base
        )
        return self.tree.palette().color(role)

    def _visible_tree_item_index(self, target: QTreeWidgetItem | None) -> int:
        """Retorna a posição da linha visível, incluindo filhos expandidos."""
        index = 0

        def visit(item: QTreeWidgetItem):
            nonlocal index
            if item is target:
                return index
            index += 1
            if item.isExpanded():
                for child_index in range(item.childCount()):
                    found = visit(item.child(child_index))
                    if found is not None:
                        return found
            return None

        for root_index in range(self.tree.topLevelItemCount()):
            found = visit(self.tree.topLevelItem(root_index))
            if found is not None:
                return found
        return 0

    def _replace_file_progress_widget(self, source_path: str, widget: QWidget) -> None:
        root = self._file_progress_roots.get(source_path)
        if root is None:
            return
        previous = self.tree.itemWidget(root, 1)
        if previous is not None:
            previous.hide()
            self.tree.removeItemWidget(root, 1)
            previous.setParent(None)
            previous.deleteLater()
        self.tree.setItemWidget(root, 1, widget)
        self._file_progress_widgets[source_path] = widget

    def _refresh_file_progress_bars(self) -> None:
        for source_path, widget in list(self._file_progress_widgets.items()):
            elapsed = self._file_elapsed.get(source_path)
            if elapsed is not None:
                if not isinstance(widget, QLabel):
                    widget = self._create_elapsed_label(source_path, elapsed)
                    self._replace_file_progress_widget(source_path, widget)
                else:
                    widget.setText(
                        tr("extract_progress_completed").format(
                            time=format_elapsed_time(elapsed)
                        )
                    )
                    self._apply_elapsed_label_theme(widget, source_path)
                continue
            if not isinstance(widget, QProgressBar):
                widget = self._create_file_progress_bar(source_path)
                self._replace_file_progress_widget(source_path, widget)
            self._apply_progress_bar_theme(
                widget, individual=True, source_path=source_path
            )
            if source_path in self._file_progress_indeterminate:
                widget.setRange(0, 0)
                widget.setFormat(tr("extract_progress_running"))
                continue
            widget.setRange(0, 100)
            if source_path in self._file_progress:
                widget.setValue(int(self._file_progress[source_path]))
                widget.setFormat("%p%")
            elif self._processing:
                widget.setValue(0)
                widget.setFormat(tr("extract_progress_waiting"))
            else:
                widget.setValue(0)
                widget.setFormat("")

    def _fit_columns_to_contents(self) -> None:
        for column in range(self.tree.columnCount()):
            self.tree.resizeColumnToContents(column)

    @staticmethod
    def _entry_label(entry: ExtractionItem) -> str:
        labels = {
            "video": tr("extract_kind_video"), "audio": tr("extract_kind_audio"),
            "subtitle": tr("extract_kind_subtitle"), "attachment": tr("extract_kind_attachment"),
            "chapters": tr("extract_kind_chapters"), "tags": tr("extract_kind_tags"),
        }
        details = [labels.get(entry.kind, entry.kind.title())]
        if entry.codec:
            details.append(entry.codec.upper())
        if entry.profile and entry.profile.casefold() != entry.codec.casefold():
            details.append(entry.profile)
        if entry.language and entry.language != "und":
            details.append(entry.language)
        if entry.title:
            details.append(entry.title)
        if entry.channels:
            details.append(tr("extract_channels").format(count=entry.channels))
        if entry.forced:
            details.append(tr("extract_forced"))
        elif entry.default:
            details.append(tr("extract_default"))
        return " - ".join(details)

    def selected_items(self) -> list[ExtractionItem]:
        return [
            entry
            for item, entry in self._selectable_track_items()
            if item.checkState(0) == Qt.CheckState.Checked
        ]

    def _request_extract(self) -> None:
        selected = self.selected_items()
        if not selected:
            return
        mka_sources = self._mka_eligible_sources(selected)
        if mka_sources:
            mka_choice = self._choose_mka_format()
            if not mka_choice:
                return
            if mka_choice == "mka":
                selected = self._replace_with_mka_bundles(selected, mka_sources)
        if any(item.kind == "audio" and is_aac_codec(item.codec) for item in selected):
            extension = self._choose_aac_extension()
            if not extension:
                return
            selected = [
                replace(item, extension=extension)
                if item.kind == "audio" and is_aac_codec(item.codec) else item
                for item in selected
            ]
        # O destino é a preferência global configurada no menu Configurações.
        self.extract_requested.emit(selected, "")

    @staticmethod
    def _preference_is_enabled(value) -> bool:
        return str(value).strip().lower() in {"1", "true", "yes"}

    def _mka_eligible_sources(self, selected: list[ExtractionItem]) -> set[str]:
        """Retorna fontes que podem agrupar áudio/legendas em um MKA."""
        grouped: dict[str, list[ExtractionItem]] = {}
        for item in selected:
            grouped.setdefault(item.source_path, []).append(item)
        eligible = set()
        for source, items in grouped.items():
            tracks = [item for item in items if item.kind in {"audio", "subtitle"}]
            has_audio = any(item.kind == "audio" for item in tracks)
            has_subtitle = any(item.kind == "subtitle" for item in tracks)
            has_video = any(item.kind == "video" for item in items)
            if (
                has_audio and has_subtitle and not has_video
                and all(
                    item.supported
                    and not item.bitstream_filter
                    # Esses codecs de legenda precisam ser convertidos para
                    # SRT e, portanto, não podem entrar no MKA por cópia.
                    and str(item.codec or "").strip().lower() not in {"mov_text", "tx3g"}
                    for item in tracks
                )
            ):
                eligible.add(source)
        return eligible

    @staticmethod
    def _replace_with_mka_bundles(
        selected: list[ExtractionItem], sources: set[str]
    ) -> list[ExtractionItem]:
        grouped: dict[str, list[ExtractionItem]] = {}
        for item in selected:
            grouped.setdefault(item.source_path, []).append(item)
        bundled_sources: set[str] = set()
        result: list[ExtractionItem] = []
        for item in selected:
            if item.source_path not in sources:
                result.append(item)
                continue
            bundle_items = tuple(
                entry for entry in grouped[item.source_path]
                if entry.kind in {"audio", "subtitle", "chapters"}
            )
            if item.kind in {"audio", "subtitle", "chapters"}:
                if item.source_path in bundled_sources:
                    continue
                anchor = next(
                    entry for entry in bundle_items if entry.kind == "audio"
                )
                result.append(replace(
                    anchor,
                    kind="mka",
                    stream_index=None,
                    codec="matroska",
                    title="",
                    engine="ffmpeg",
                    extension="mka",
                    bundle_items=bundle_items,
                ))
                bundled_sources.add(item.source_path)
                continue
            result.append(item)
        return result

    def _toggle_item_selection(self, item: QTreeWidgetItem, _column: int) -> None:
        """Permite marcar uma faixa diretamente com duplo clique."""
        entry = item.data(0, Qt.ItemDataRole.UserRole)
        if self._processing or not isinstance(entry, ExtractionItem) or not entry.supported:
            return
        checked = item.checkState(0) == Qt.CheckState.Checked
        item.setCheckState(
            0, Qt.CheckState.Unchecked if checked else Qt.CheckState.Checked
        )

    def _choose_aac_extension(self) -> str:
        """Pergunta uma vez por envio, mesmo havendo várias faixas AAC."""
        settings = QSettings("Vicio", "DublaSync")
        if self._preference_is_enabled(
            settings.value(self._AAC_FORMAT_PROMPT_HIDDEN_KEY, False)
        ):
            saved = str(settings.value(self._AAC_FORMAT_KEY, "m4a") or "m4a")
            return saved if saved in {"m4a", "aac"} else "m4a"
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle(tr("extract_aac_title"))
        dialog.setText(tr("extract_aac_prompt"))
        m4a_button = dialog.addButton(tr("extract_aac_m4a"), QMessageBox.ButtonRole.AcceptRole)
        aac_button = dialog.addButton(tr("extract_aac_raw"), QMessageBox.ButtonRole.ActionRole)
        dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(m4a_button)
        dont_show_again = QCheckBox(tr("extract_dont_show_again"), dialog)
        dialog.setCheckBox(dont_show_again)
        dialog.exec()
        choice = ""
        if dialog.clickedButton() is m4a_button:
            choice = "m4a"
        elif dialog.clickedButton() is aac_button:
            choice = "aac"
        if choice and dont_show_again.isChecked():
            settings.setValue(self._AAC_FORMAT_PROMPT_HIDDEN_KEY, True)
            settings.setValue(self._AAC_FORMAT_KEY, choice)
            settings.sync()
        return choice

    def _choose_mka_format(self) -> str:
        """Escolhe entre a extração atual e um MKA combinado."""
        settings = QSettings("Vicio", "DublaSync")
        if self._preference_is_enabled(
            settings.value(self._MKA_FORMAT_PROMPT_HIDDEN_KEY, False)
        ):
            saved = str(settings.value(self._MKA_FORMAT_KEY, "separate") or "separate")
            return saved if saved in {"separate", "mka"} else "separate"
        dialog = QMessageBox(self)
        dialog.setIcon(QMessageBox.Icon.Question)
        dialog.setWindowTitle(tr("extract_mka_title"))
        dialog.setText(tr("extract_mka_prompt"))
        separate_button = dialog.addButton(
            tr("extract_mka_separate"), QMessageBox.ButtonRole.AcceptRole
        )
        mka_button = dialog.addButton(
            tr("extract_mka_container"), QMessageBox.ButtonRole.ActionRole
        )
        dialog.addButton(QMessageBox.StandardButton.Cancel)
        dialog.setDefaultButton(separate_button)
        dont_show_again = QCheckBox(tr("extract_dont_show_again"), dialog)
        dialog.setCheckBox(dont_show_again)
        dialog.exec()
        choice = ""
        if dialog.clickedButton() is separate_button:
            choice = "separate"
        elif dialog.clickedButton() is mka_button:
            choice = "mka"
        if choice and dont_show_again.isChecked():
            settings.setValue(self._MKA_FORMAT_PROMPT_HIDDEN_KEY, True)
            settings.setValue(self._MKA_FORMAT_KEY, choice)
            settings.sync()
        return choice

    def set_processing(self, processing: bool) -> None:
        self._processing = processing
        # A árvore continua navegável durante a extração: isso permite conferir
        # cada episódio e expandir/recolher seus conteúdos sem alterar a fila.
        for widget in (
            self.btn_toggle_all,
            self.btn_remove,
            self.btn_extract,
        ):
            widget.setEnabled(not processing)
        for root_index in range(self.tree.topLevelItemCount()):
            root = self.tree.topLevelItem(root_index)
            for child in self._descendants(root):
                entry = child.data(0, Qt.ItemDataRole.UserRole)
                if not isinstance(entry, ExtractionItem):
                    continue
                flags = child.flags()
                if processing or not isinstance(entry, ExtractionItem) or not entry.supported:
                    flags &= ~Qt.ItemFlag.ItemIsEnabled
                else:
                    flags |= Qt.ItemFlag.ItemIsEnabled
                child.setFlags(flags)
        if processing:
            self._file_progress.clear()
            self._file_elapsed.clear()
            self._file_progress_indeterminate.clear()
        self._refresh_file_progress_bars()
        self.btn_cancel.setVisible(processing)
        self._refresh_actions()

    def set_progress(self, text: str, percent: float) -> None:
        self.progress_label.setText(text)
        self.progress_label.setVisible(bool(text))
        self.progress_bar.setValue(max(0, min(100, int(percent))))

    def set_file_progress(self, source_path: str, percent: float) -> None:
        source_path = str(source_path or "")
        if not source_path:
            return
        self._file_progress_indeterminate.discard(source_path)
        self._file_progress[source_path] = max(0, min(100, int(percent)))
        self._file_elapsed.pop(source_path, None)
        self._refresh_file_progress_bars()

    def set_file_completed(self, source_path: str, elapsed_seconds: float) -> None:
        source_path = str(source_path or "")
        if not source_path:
            return
        self._file_progress_indeterminate.discard(source_path)
        self._file_progress[source_path] = 100
        self._file_elapsed[source_path] = max(0.0, float(elapsed_seconds))
        self._refresh_file_progress_bars()

    def set_file_indeterminate(self, source_path: str, active: bool) -> None:
        source_path = str(source_path or "")
        if not source_path:
            return
        if active:
            self._file_progress_indeterminate.add(source_path)
        else:
            self._file_progress_indeterminate.discard(source_path)
        self._refresh_file_progress_bars()

    def _refresh_actions(self) -> None:
        enabled = bool(self.selected_items()) and not self._processing
        self.btn_remove.setEnabled(bool(self._files) and not self._processing)
        self.btn_expand.setEnabled(bool(self._files))
        self.btn_preferred_language.setEnabled(not self._processing and any(
            entry.kind in {"audio", "subtitle", "chapters"}
            for _item, entry in self._selectable_track_items()
        ))
        self.btn_extract.setEnabled(enabled)
        self.btn_extract.setStyleSheet(obter_estilo_btn_analyze(self._is_dark, enabled=enabled))
        self._update_toggle_all_button()
