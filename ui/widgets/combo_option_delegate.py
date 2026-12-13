"""Destaque compartilhado das opções abertas dos seletores."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QColor, QCursor, QPalette, QPen
from PySide6.QtWidgets import QAbstractItemView, QStyle, QStyledItemDelegate, QStyleOptionViewItem


COMBO_OPTION_HOVER_COLORS = {
    "claro": ("#e6f3fb", "#007acc", "#443b32"),
    "escuro": ("#3b3427", "#c9a968", "#e7d9b8"),
    "cobalto": ("#122d2c", "#22c55e", "#ffffff"),
}


class ComboOptionOutlineDelegate(QStyledItemDelegate):
    """Realce com fundo e contorno usado nos seletores de faixas."""

    def __init__(self, view, *, highlight_keyboard=False):
        super().__init__(view)
        self._highlight_keyboard = highlight_keyboard
        self._keyboard_navigation = False
        view.setMouseTracking(True)
        view.viewport().setMouseTracking(True)
        self.set_hover_colors(*COMBO_OPTION_HOVER_COLORS["escuro"])
        if highlight_keyboard:
            view.installEventFilter(self)
            view.viewport().installEventFilter(self)

    def set_hover_colors(self, background, border, text):
        self._hover_background = QColor(background)
        self._hover_border = QColor(border)
        self._hover_text = QColor(text)
        self.parent().viewport().update()

    def eventFilter(self, watched, event):
        kind = event.type()
        if kind not in (QEvent.Type.MouseMove, QEvent.Type.Leave, QEvent.Type.Show, QEvent.Type.KeyPress):
            return super().eventFilter(watched, event)
        view = self.parent()
        if not isinstance(view, QAbstractItemView):
            return super().eventFilter(watched, event)
        viewport = view.viewport()
        if (watched is viewport and kind == QEvent.Type.MouseMove) or (watched is view and kind == QEvent.Type.Show):
            self._keyboard_navigation = False
            viewport.update()
        elif kind == QEvent.Type.KeyPress and event.key() in (
                Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_Home, Qt.Key.Key_End,
                Qt.Key.Key_PageUp, Qt.Key.Key_PageDown):
            self._keyboard_navigation = True
            viewport.update()
        elif watched is viewport and kind == QEvent.Type.Leave:
            viewport.update()
        return super().eventFilter(watched, event)

    def paint(self, painter, option, index):
        if self._highlight_keyboard:
            view = self.parent()
            focused = view.currentIndex()
            if view.isVisible() and not self._keyboard_navigation:
                viewport = view.viewport()
                position = viewport.mapFromGlobal(QCursor.pos())
                if viewport.rect().contains(position):
                    hover = view.indexAt(position)
                    if hover.isValid() and hover.flags() & Qt.ItemFlag.ItemIsEnabled:
                        focused = hover
            highlighted = focused == index and bool(index.flags() & Qt.ItemFlag.ItemIsEnabled)
        else:
            highlighted = bool(option.state & QStyle.StateFlag.State_MouseOver)
            if not highlighted:
                super().paint(painter, option, index)
                return

        text_option = QStyleOptionViewItem(option)
        text_option.state &= ~(QStyle.StateFlag.State_Selected | QStyle.StateFlag.State_MouseOver)
        if self._highlight_keyboard:
            text_option.state &= ~QStyle.StateFlag.State_HasFocus
        if highlighted:
            painter.save()
            painter.fillRect(option.rect, self._hover_background)
            painter.setPen(QPen(self._hover_border, 1))
            painter.drawRect(option.rect.adjusted(0, 0, -1, -1))
            painter.restore()
            text_option.palette.setColor(QPalette.ColorRole.Text, self._hover_text)
        super().paint(painter, text_option, index)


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
