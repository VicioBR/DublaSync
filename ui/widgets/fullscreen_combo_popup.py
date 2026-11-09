"""Lista do seletor na mesma composição da janela em tela cheia com MPV."""

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtWidgets import QApplication, QComboBox, QFrame, QListView, QVBoxLayout, QWidget
from shiboken6 import isValid

from ui.widgets.combo_option_delegate import ComboOptionHighlightDelegate


class FullscreenComboPopup(QFrame):
    def __init__(self, combo):
        super().__init__(combo.window())
        self.combo = combo
        self.setObjectName("previewFullscreenComboPopup")
        self.setAutoFillBackground(True)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.list = QListView(self)
        self.list.setProperty("previewComboPopup", True)
        self.list.setEditTriggers(QListView.EditTrigger.NoEditTriggers)
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.list.setItemDelegate(ComboOptionHighlightDelegate(self.list))
        self.list.clicked.connect(self._accept)
        layout.addWidget(self.list)
        self.list.installEventFilter(self)
        self.list.viewport().installEventFilter(self)
        combo.destroyed.connect(self._owner_destroyed)
        self.hide()

    def open(self):
        combo = self.combo
        source = combo.view()
        source.ensurePolished()
        self.list.setModel(combo.model())
        self.list.setRootIndex(combo.rootModelIndex())
        self.list.setModelColumn(combo.modelColumn())
        self.list.setFont(source.font())
        self.list.setPalette(source.palette())
        self.list.setStyleSheet(source.styleSheet())
        for row in range(combo.count()):
            self.list.setRowHidden(row, source.isRowHidden(row))
        index = combo.model().index(combo.currentIndex(), combo.modelColumn(), combo.rootModelIndex())
        self.list.setCurrentIndex(index)
        self.list.ensurePolished()
        self.list.doItemsLayout()
        rows = [row for row in range(combo.count()) if not source.isRowHidden(row)]
        if not rows:
            return
        bounds = self.parentWidget().rect().adjusted(4, 4, -4, -4)
        frame = 2 * self.list.frameWidth()
        height = sum(max(1, self.list.sizeHintForRow(row))
                     for row in rows[:combo.maxVisibleItems()]) + frame
        width = max(combo.width(), self.list.sizeHintForColumn(combo.modelColumn()) + frame + 24)
        self.resize(min(width, bounds.width()), min(height, bounds.height()))
        position = combo.mapTo(self.parentWidget(), QPoint(0, combo.height()))
        if position.y() + self.height() > bounds.bottom() + 1:
            position.setY(combo.mapTo(self.parentWidget(), QPoint()).y() - self.height())
        self.move(max(bounds.left(), min(position.x(), bounds.right() - self.width() + 1)),
                  max(bounds.top(), min(position.y(), bounds.bottom() - self.height() + 1)))
        self.show()
        self.raise_()
        self.list.scrollTo(index)
        self.list.setFocus(Qt.FocusReason.PopupFocusReason)
        QApplication.instance().installEventFilter(self)

    def dismiss(self):
        if not self.isVisible():
            return
        self.hide()
        combo = self.combo
        if combo is not None and isValid(combo) and combo.isVisible() and combo.window().isActiveWindow():
            combo.setFocus(Qt.FocusReason.PopupFocusReason)

    def _accept(self, index):
        flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
        if not index.isValid() or index.flags() & flags != flags or self.list.isRowHidden(index.row()):
            return
        combo = self.combo
        row = index.row()
        combo.hidePopup()
        combo.setCurrentIndex(row)
        # activated registra a escolha manual, inclusive quando o índice já era o mesmo.
        if isValid(combo):
            combo.activated.emit(row)
            combo.textActivated.emit(combo.itemText(row))

    def eventFilter(self, watched, event):
        if not self.isVisible():
            return False
        kind = event.type()
        if kind == QEvent.Type.KeyPress and watched in (self.list, self.list.viewport()):
            key = event.key()
            if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Space):
                self._accept(self.list.currentIndex())
                return True
            if key == Qt.Key.Key_Escape:
                self.combo.hidePopup()
                return True
            if key in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
                combo = self.combo
                combo.hidePopup()
                combo.focusNextPrevChild(key == Qt.Key.Key_Tab)
                return True
        if kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick):
            if isinstance(watched, QWidget) and watched is not self and not self.isAncestorOf(watched):
                combo = self.combo
                combo.hidePopup()
                return watched is combo
        if ((watched is self.parentWidget() and kind in (
                QEvent.Type.WindowDeactivate, QEvent.Type.WindowStateChange,
                QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.Hide, QEvent.Type.Close))
                or watched is self.combo and kind in (QEvent.Type.Hide, QEvent.Type.EnabledChange)
                or kind == QEvent.Type.ApplicationDeactivate):
            self.combo.hidePopup()
        return False

    def hideEvent(self, event):
        QApplication.instance().removeEventFilter(self)
        if self.combo is not None and isValid(self.combo):
            QComboBox.hidePopup(self.combo)
        super().hideEvent(event)

    def _owner_destroyed(self):
        self.combo = None
        self.hide()
        self.deleteLater()
