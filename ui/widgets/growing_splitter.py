"""Alças que redimensionam o conteúdo sem retirar espaço da seção seguinte."""

from PySide6.QtCore import QEvent, Qt, Signal
from PySide6.QtGui import QColor, QPainter, QRegion
from PySide6.QtWidgets import QSplitter, QSplitterHandle


class _GrowingSplitterHandle(QSplitterHandle):
    _MOUSE_GRAB_MARGIN = 4

    def __init__(self, orientation, parent):
        super().__init__(orientation, parent)
        self._drag_origin = None
        self._light_theme = False
        self._wide_mouse_area = False

    def widen_mouse_area(self):
        self._wide_mouse_area = True
        self.setAttribute(Qt.WidgetAttribute.WA_MouseNoMask)
        self.setContentsMargins(0, self._MOUSE_GRAB_MARGIN, 0, self._MOUSE_GRAB_MARGIN)

    def resizeEvent(self, event):
        if not self._wide_mouse_area:
            super().resizeEvent(event)
            return
        # O splitter inclui as margens na geometria da alça, mas reserva
        # apenas a altura original no layout. A máscara recorta só a pintura.
        self.setMask(QRegion(self.contentsRect()))

    def set_light_theme(self, enabled):
        self._light_theme = bool(enabled)
        self.update()

    def paintEvent(self, event):
        super().paintEvent(event)
        if not self._light_theme or not self.isEnabled():
            return
        painter = QPainter(self)
        # Reforça os mesmos seis pontos da alça do estilo Fusion.
        x, y = self.width() // 2 - 7, self.height() // 2 - 1
        for index in range(6):
            painter.fillRect(x + index * 3, y, 2, 2, QColor("#786b5c"))
        painter.end()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            splitter = self.splitter()
            for index in range(1, splitter.count()):
                if splitter.handle(index) is self:
                    self._drag_origin = (index - 1, event.globalPosition().y(),
                                         splitter.sizes()[index - 1])
                    event.accept()
                    return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event):
        if self._drag_origin is not None:
            index, y, height = self._drag_origin
            splitter = self.splitter()
            requested = height + round(event.globalPosition().y() - y)
            if splitter.isCollapsible(index):
                widget = splitter.widget(index)
                minimum = max(widget.minimumHeight(), widget.minimumSizeHint().height())
                # Encaixa no estado recolhido ao ultrapassar o mínimo. Ao
                # começar recolhido, qualquer arraste para baixo o reabre.
                collapse_limit = minimum // 2 if height > 0 else 0
                if requested <= collapse_limit:
                    requested = 0
            splitter.sectionHeightRequested.emit(index, requested)
            event.accept()
            return
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self._drag_origin is not None:
            self._finish_drag()
            event.accept()
            return
        super().mouseReleaseEvent(event)

    def event(self, event):
        if (event.type() in (QEvent.Type.UngrabMouse, QEvent.Type.Hide)
                and getattr(self, "_drag_origin", None) is not None):
            self._finish_drag()
        return super().event(event)

    def _finish_drag(self):
        self._drag_origin = None
        self.splitter().sectionDragFinished.emit()


class GrowingSplitter(QSplitter):
    """Splitter vertical cuja altura acompanha a soma das alturas solicitadas."""

    sectionHeightRequested = Signal(int, int)
    sectionDragFinished = Signal()

    def __init__(self, parent=None):
        super().__init__(Qt.Orientation.Vertical, parent)
        self._requested_sizes = None
        self._natural_maximum_height = self.maximumHeight()
        self._setting_sizes = False
        self.setChildrenCollapsible(False)

    def createHandle(self):
        return _GrowingSplitterHandle(self.orientation(), self)

    def set_theme(self, is_dark):
        for index in range(1, self.count()):
            self.handle(index).set_light_theme(not is_dark)

    def resizeEvent(self, event):
        # setFixedHeight entrega Resize antes de setSizes aplicar as alturas.
        # Repartir esse Resize com a proporção anterior e depois aplicar as
        # alturas novas faz os filhos recuarem um pixel a cada arredondamento.
        # Durante essa atualização, setSizes fará a distribuição uma única vez.
        if not getattr(self, "_setting_sizes", False):
            super().resizeEvent(event)

    def event(self, event):
        handled = super().event(event)
        if (event.type() == QEvent.Type.LayoutRequest
                and getattr(self, "_requested_sizes", None) is not None):
            # O QSplitter recalcula seus limites quando os filhos mudam.
            # Reaplica a altura escolhida em vez de ocupar a folga da janela.
            self.setSizes(self._requested_sizes)
        return handled

    def setSizes(self, sizes):
        if self._setting_sizes:
            return
        heights = []
        visible_count = 0
        for index in range(self.count()):
            widget = self.widget(index)
            if widget.isHidden():
                heights.append(0)
                continue
            minimum = max(widget.minimumHeight(), widget.minimumSizeHint().height())
            requested = sizes[index] if index < len(sizes) else widget.height()
            heights.append(0 if self.isCollapsible(index) and requested <= 0
                           else min(widget.maximumHeight(), max(minimum, requested)))
            visible_count += 1
        margins = self.contentsMargins()
        self._requested_sizes = heights
        self._setting_sizes = True
        try:
            self.setFixedHeight(sum(heights) + max(0, visible_count - 1) * self.handleWidth()
                                + margins.top() + margins.bottom())
            super().setSizes(heights)
        finally:
            self._setting_sizes = False

    def release_requested_height(self):
        self._requested_sizes = None
        self.setMinimumHeight(0)
        self.setMaximumHeight(self._natural_maximum_height)
