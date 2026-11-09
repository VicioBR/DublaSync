"""Botão de seção com a mesma seta fina dos campos da interface."""

from PySide6.QtCore import QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QStyle, QStyleOptionToolButton, QToolButton

from ui.widgets.theme_arrows import draw_theme_chevron


class ThemeChevronToolButton(QToolButton):
    """Preserva o comportamento do QToolButton e substitui só a seta visual."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._chevron_direction = Qt.ArrowType.NoArrow
        placeholder = QPixmap(14, 14)
        placeholder.fill(Qt.GlobalColor.transparent)
        self.setIcon(QIcon(placeholder))
        self.setIconSize(QSize(14, 14))

    def setArrowType(self, direction):
        self._chevron_direction = direction
        super().setArrowType(Qt.ArrowType.NoArrow)
        self.updateGeometry()
        self.update()

    def arrowType(self):
        return self._chevron_direction

    def paintEvent(self, event):
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        direction = "down" if self._chevron_direction == Qt.ArrowType.DownArrow else "right"
        group = (QPalette.ColorGroup.Active if self.isEnabled()
                 else QPalette.ColorGroup.Disabled)
        color = option.palette.color(group, QPalette.ColorRole.ButtonText)
        pixmap = QPixmap(14, 14)
        pixmap.fill(Qt.GlobalColor.transparent)
        arrow_painter = QPainter(pixmap)
        draw_theme_chevron(arrow_painter, direction, color, QRectF(1, 1, 12, 12))
        arrow_painter.end()
        option.features &= ~QStyleOptionToolButton.ToolButtonFeature.Arrow
        option.arrowType = Qt.ArrowType.NoArrow
        option.icon = QIcon(pixmap)
        option.iconSize = QSize(14, 14)
        option.toolButtonStyle = Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        painter = QPainter(self)
        self.style().drawComplexControl(QStyle.ComplexControl.CC_ToolButton,
                                        option, painter, self)


class ThemeChevronMenuButton(QToolButton):
    """Mantém o menu do botão e desenha seu indicador com o traço do tema."""

    def paintEvent(self, event):
        super().paintEvent(event)
        group = (QPalette.ColorGroup.Active if self.isEnabled()
                 else QPalette.ColorGroup.Disabled)
        color = self.palette().color(group, QPalette.ColorRole.ButtonText)
        painter = QPainter(self)
        draw_theme_chevron(painter, "down", color,
                           QRectF(self.width() - 17, (self.height() - 12) / 2, 12, 12))
