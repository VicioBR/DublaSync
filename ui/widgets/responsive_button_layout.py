"""Rodapé responsivo com linhas de botões gerenciadas pelos layouts nativos Qt."""

from PySide6.QtCore import QEvent, QObject
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QVBoxLayout


class _ButtonEntry:
    def __init__(self, widget):
        self._widget = widget

    def widget(self):
        return self._widget


class ResponsiveButtonLayout(QObject):
    """Preserva a ordem das ações e reorganiza as linhas pela largura disponível."""

    def __init__(self):
        super().__init__()
        self.qt_layout = QVBoxLayout()
        self.qt_layout.setSpacing(8)
        self._entries = []
        self._row_signature = None

    def count(self):
        return len(self._entries)

    def itemAt(self, index):
        return self._entries[index] if 0 <= index < self.count() else None

    def indexOf(self, widget):
        return next((i for i, entry in enumerate(self._entries) if entry.widget() is widget), -1)

    def addWidget(self, widget, stretch=0):
        self.insertWidget(self.count(), widget, stretch)

    def insertWidget(self, index, widget, stretch=0):
        if self.indexOf(widget) >= 0:
            self.removeWidget(widget)
        policy = widget.sizePolicy()
        policy.setHorizontalPolicy(QSizePolicy.Policy.MinimumExpanding)
        widget.setSizePolicy(policy)
        widget.installEventFilter(self)
        self._entries.insert(max(0, min(index, self.count())), _ButtonEntry(widget))
        self.qt_layout.addWidget(widget)
        self._row_signature = None
        self.qt_layout.invalidate()

    def removeWidget(self, widget):
        index = self.indexOf(widget)
        if index < 0:
            return
        del self._entries[index]
        widget.removeEventFilter(self)
        self.qt_layout.removeWidget(widget)
        for i in range(self.qt_layout.count()):
            row = self.qt_layout.itemAt(i).layout()
            if row is not None:
                row.removeWidget(widget)
        self._row_signature = None
        self.qt_layout.invalidate()

    def insertStretch(self, index, stretch=0):
        # Mantém os índices existentes sem criar buracos entre os botões.
        self._entries.insert(max(0, min(index, self.count())), _ButtonEntry(None))
        self.qt_layout.invalidate()

    def spacing(self):
        return self.qt_layout.spacing()

    def setContentsMargins(self, *margins):
        self.qt_layout.setContentsMargins(*margins)

    @staticmethod
    def _width(widget):
        return widget.sizeHint().expandedTo(widget.minimumSizeHint()).expandedTo(widget.minimumSize()).width()

    def reflow(self, width):
        margins = self.qt_layout.contentsMargins()
        width = max(1, width - margins.left() - margins.right())
        widgets = [entry.widget() for entry in self._entries
                   if entry.widget() is not None and not entry.widget().isHidden()]
        groups = [[widget] for widget in widgets]
        if (len(widgets) >= 2 and all(widget.property("footerPrimaryAction") for widget in widgets[-2:])
                and sum(self._width(widget) for widget in widgets[-2:]) + self.spacing() <= width):
            groups = groups[:-2] + [widgets[-2:]]
        rows, current, used = [], [], 0
        for group in groups:
            needed = sum(self._width(widget) for widget in group) + self.spacing() * (len(group) - 1)
            if current and used + self.spacing() + needed > width:
                rows.append(current)
                current, used = [], 0
            used += (self.spacing() if current else 0) + needed
            current.extend(group)
        if current:
            rows.append(current)
        signature = tuple(tuple(id(widget) for widget in row) for row in rows)
        if signature == self._row_signature:
            return
        # Os widgets mantêm pai e sinais. Apenas as linhas nativas são trocadas.
        while self.qt_layout.count():
            item = self.qt_layout.takeAt(0)
            row = item.layout()
            if row is not None:
                while row.count():
                    row.takeAt(0)
                row.deleteLater()
        for widgets in rows:
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(self.spacing())
            for widget in widgets:
                row.addWidget(widget, 1)
            self.qt_layout.addLayout(row)
        self._row_signature = signature

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.Show, QEvent.Type.Hide,
                            QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self.qt_layout.invalidate()
        return super().eventFilter(watched, event)
