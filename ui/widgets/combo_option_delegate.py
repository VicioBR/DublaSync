"""Destaque compartilhado das opções abertas dos seletores."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import QStyle, QStyledItemDelegate


class ComboOptionHighlightDelegate(QStyledItemDelegate):
    """Destaca uma única opção disponível com as cores do tema."""

    def __init__(self, view):
        super().__init__(view)
        view.viewport().setMouseTracking(True)
        view.viewport().installEventFilter(self)

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.MouseMove, QEvent.Type.Enter, QEvent.Type.Leave):
            watched.update()
        return super().eventFilter(watched, event)

    def paint(self, painter, option, index):
        view = self.parent()
        viewport = view.viewport()
        hovered = None
        if view.isVisible():
            position = viewport.mapFromGlobal(QCursor.pos())
            if viewport.rect().contains(position):
                candidate = view.indexAt(position)
                if candidate.isValid() and candidate.flags() & Qt.ItemFlag.ItemIsEnabled:
                    hovered = candidate
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        highlighted = (hovered == index if hovered is not None else selected)
        if highlighted and index.flags() & Qt.ItemFlag.ItemIsEnabled:
            palette = view.palette()
            painter.save()
            painter.fillRect(option.rect, palette.highlight())
            painter.setPen(palette.highlightedText().color())
            painter.setFont(option.font)
            painter.drawText(
                option.rect.adjusted(8, 0, -8, 0),
                Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                str(index.data()),
            )
            painter.restore()
            return
        super().paint(painter, option, index)
