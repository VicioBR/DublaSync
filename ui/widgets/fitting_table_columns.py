"""Redimensionamento das colunas de revisão com larguras persistentes."""

from PySide6.QtCore import QEvent, QObject, QRect, QSettings, QSignalBlocker, Qt, QTimer, Signal
from PySide6.QtWidgets import QHeaderView, QMenu

from ui.widgets.activity_scroll_area import install_horizontal_activity_scrollbar
from ui.widgets.tooltips import show_preview_tooltip
from utils.media_preview_texts import preview_text


class FittingTableColumns(QObject):
    columnsFitted = Signal()

    def __init__(self, table):
        super().__init__(table)
        self.table = table
        self._fitting = False
        self._manual_columns = set()
        self._fixed_columns = {0}
        self._settings_key = None
        self._saved_widths = {}
        self._content_widths = {}
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.fit)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setResizeContentsPrecision(-1)
        header.setTextElideMode(Qt.TextElideMode.ElideRight)
        header.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        header.customContextMenuRequested.connect(self._show_header_menu)
        header.sectionResized.connect(self._section_resized)
        header.sectionHandleDoubleClicked.connect(self._resize_column)
        header.sectionDoubleClicked.connect(self._resize_column)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._scroll_activity = install_horizontal_activity_scrollbar(table)
        table.horizontalScrollBar().rangeChanged.connect(self._scroll_range_changed)
        table.setTextElideMode(Qt.TextElideMode.ElideRight)
        table.setWordWrap(False)
        table.installEventFilter(self)
        table.viewport().setProperty("customPreviewTooltip", True)
        header.viewport().setProperty("customPreviewTooltip", True)
        table.viewport().installEventFilter(self)
        header.viewport().installEventFilter(self)
        header.sectionCountChanged.connect(self._invalidate_content_widths)
        model = table.model()
        model.dataChanged.connect(self._invalidate_content_widths)
        model.headerDataChanged.connect(self._invalidate_content_widths)
        model.rowsInserted.connect(self._invalidate_content_widths)
        model.rowsRemoved.connect(self._invalidate_content_widths)
        model.modelReset.connect(self._invalidate_content_widths)
        self.configure()
        self._queue_fit()

    def configure(self, *, fixed_columns=(0,), settings_key=None):
        """Finaliza os índices visuais sem alterar os índices usados pelo cálculo."""
        self._content_widths.clear()
        self._fixed_columns = set(fixed_columns)
        self._settings_key = settings_key
        saved = QSettings("Vicio", "DublaSync").value(settings_key, {}) if settings_key else {}
        self._saved_widths = saved if isinstance(saved, dict) else {}
        header = self.table.horizontalHeader()
        self._manual_columns = {
            c for c in range(header.count()) if c not in self._fixed_columns
            and isinstance(self._saved_widths.get(str(c)), int)
            and header.minimumSectionSize() <= self._saved_widths[str(c)] <= header.maximumSectionSize()
        }
        header.setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        for column in self._fixed_columns:
            if column < header.count():
                header.setSectionResizeMode(column, QHeaderView.ResizeMode.Fixed)
        self.fit(allow_hidden=True)

    def _save_widths(self):
        if self._settings_key:
            header = self.table.horizontalHeader()
            widths = {str(c): header.sectionSize(c) for c in range(header.count())
                      if c not in self._fixed_columns}
            QSettings("Vicio", "DublaSync").setValue(self._settings_key, widths)

    def _section_resized(self, column, old_size, new_size):
        if self._fitting:
            return
        if column not in self._fixed_columns:
            self._manual_columns.add(column)
            self._saved_widths[str(column)] = new_size
        if self.table.isVisible():
            self._save_widths()
            self._scroll_activity.reveal()
        self.columnsFitted.emit()

    def _scroll_range_changed(self, *args):
        self.columnsFitted.emit()

    def _resize_column(self, column):
        if column not in self._fixed_columns:
            self._manual_columns.add(column)
            self.table.resizeColumnToContents(column)

    def resize_to_contents(self):
        header = self.table.horizontalHeader()
        for column in range(header.count()):
            if not header.isSectionHidden(column):
                self._resize_column(column)
        self._save_widths()

    def _show_header_menu(self, position):
        header = self.table.horizontalHeader()
        menu = QMenu(header)
        action = menu.addAction(preview_text("resize_columns"))
        action.triggered.connect(self.resize_to_contents)
        menu.exec(header.mapToGlobal(position))

    def _queue_fit(self, *args):
        if not self._fitting:
            self._timer.start(0)

    def _invalidate_content_widths(self, *args):
        self._content_widths.clear()
        self._queue_fit()

    def fit(self, *, allow_hidden=False):
        if self._fitting or not self.table.isVisible() and not allow_hidden:
            return
        header = self.table.horizontalHeader()
        self.table.ensurePolished()
        header.ensurePolished()
        columns = [c for c in range(header.count())
                   if not header.isSectionHidden(c)]
        if not columns:
            return
        self._timer.stop()
        previous = {c: header.sectionSize(c) for c in columns}
        self._fitting = True
        try:
            minimum = header.minimumSectionSize()
            for c in columns:
                if c not in self._content_widths:
                    self._content_widths[c] = max(
                        minimum, header.sectionSizeHint(c), self.table.sizeHintForColumn(c))
            widths = {c: max(minimum, self._content_widths[c]) for c in columns}
            for c in columns:
                if c in self._manual_columns:
                    widths[c] = self._saved_widths.get(str(c), previous[c])
            # Notifica o layout uma vez, depois de ajustar todas as colunas.
            with QSignalBlocker(header):
                for c in columns:
                    header.resizeSection(c, widths[c])
            if any(previous[c] != widths[c] for c in columns):
                self.table.doItemsLayout()
        finally:
            self._fitting = False
        if any(previous[c] != widths[c] for c in columns):
            self.columnsFitted.emit()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.FontChange, QEvent.Type.StyleChange,
                            QEvent.Type.Polish):
            self._invalidate_content_widths()
        elif event.type() in (QEvent.Type.Resize, QEvent.Type.Show,
                              QEvent.Type.LayoutRequest):
            self._queue_fit()
        elif event.type() == QEvent.Type.ToolTip:
            header = self.table.horizontalHeader()
            if watched is header.viewport():
                column = header.logicalIndexAt(event.pos())
                item = self.table.horizontalHeaderItem(column) if column >= 0 else None
                width = header.sectionSize(column) - 16 if column >= 0 else 0
                rect = QRect(header.sectionViewportPosition(column), 0,
                             header.sectionSize(column), watched.height()) if column >= 0 else QRect()
            elif watched is self.table.viewport():
                item = self.table.itemAt(event.pos())
                width = self.table.columnWidth(item.column()) - 16 if item else 0
                rect = self.table.visualItemRect(item) if item else QRect()
            else:
                return super().eventFilter(watched, event)
            if item:
                tip = item.toolTip()
                if (item.text() and watched.fontMetrics().horizontalAdvance(item.text()) > width
                        and item.text() not in tip):
                    tip = f"{tip}\n\n{item.text()}" if tip else item.text()
                if tip:
                    show_preview_tooltip(event.globalPos(), tip, watched, rect)
                    event.accept()
                    return True
        return super().eventFilter(watched, event)
