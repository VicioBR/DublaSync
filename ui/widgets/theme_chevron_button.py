"""Botão de seção com a mesma seta fina dos campos da interface."""

from PySide6.QtCore import QRect, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPalette, QPixmap
from PySide6.QtWidgets import QPushButton, QStyle, QStyleOptionToolButton, QToolButton

from ui.styles import BUTTON_PRESS_OFFSET
from ui.widgets.batch_project_icons import project_action_icon
from ui.widgets.theme_arrows import draw_theme_chevron


class ThemeChevronToolButton(QToolButton):
    """Preserva o comportamento do QToolButton e substitui só a seta visual."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._chevron_direction = Qt.ArrowType.NoArrow
        self._section_symbol = None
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

    def setSectionSymbol(self, symbol: str) -> None:
        self._section_symbol = symbol
        self.setIconSize(QSize(34, 16))

    def paintEvent(self, event):
        option = QStyleOptionToolButton()
        self.initStyleOption(option)
        direction = "down" if self._chevron_direction == Qt.ArrowType.DownArrow else "right"
        group = (QPalette.ColorGroup.Active if self.isEnabled()
                 else QPalette.ColorGroup.Disabled)
        color = option.palette.color(group, QPalette.ColorRole.ButtonText)
        ratio = self.devicePixelRatioF()
        size = self.iconSize()
        pixmap = QPixmap(round(size.width() * ratio), round(size.height() * ratio))
        pixmap.setDevicePixelRatio(ratio)
        pixmap.fill(Qt.GlobalColor.transparent)
        arrow_painter = QPainter(pixmap)
        try:
            draw_theme_chevron(
                arrow_painter, direction, color, QRectF(1, (size.height() - 12) / 2, 12, 12),
            )
            if self._section_symbol is not None:
                tint = color.name()
                icon = project_action_icon(self._section_symbol, tint, tint, size=16, stroke_width=2.2)
                icon.paint(arrow_painter, QRect(17, 0, 16, 16))
        finally:
            arrow_painter.end()
        option.features &= ~QStyleOptionToolButton.ToolButtonFeature.Arrow
        option.arrowType = Qt.ArrowType.NoArrow
        option.icon = QIcon(pixmap)
        option.iconSize = size
        option.toolButtonStyle = Qt.ToolButtonStyle.ToolButtonTextBesideIcon
        painter = QPainter(self)
        try:
            self.style().drawComplexControl(QStyle.ComplexControl.CC_ToolButton,
                                            option, painter, self)
        finally:
            painter.end()


class ThemeChevronMenuButton(QToolButton):
    """Mantém o menu do botão e desenha seu indicador com o traço do tema."""

    def paintEvent(self, event):
        super().paintEvent(event)
        _draw_menu_chevron(self)


class ThemeChevronPushButton(QPushButton):
    """Mantém o botão de confirmação e aplica a seta do tema quando há menu."""

    def __init__(self, text, parent=None):
        super().__init__(text, parent)
        self.setStyleSheet(
            "QPushButton::menu-indicator {width:12px; height:12px; image:none;}"
        )

    def paintEvent(self, event):
        super().paintEvent(event)
        if self.menu() is not None:
            _draw_menu_chevron(self)


def _draw_menu_chevron(button):
    group = (QPalette.ColorGroup.Active if button.isEnabled()
             else QPalette.ColorGroup.Disabled)
    color = button.palette().color(group, QPalette.ColorRole.ButtonText)
    painter = QPainter(button)
    try:
        if button.isDown():
            painter.translate(0, BUTTON_PRESS_OFFSET)
        draw_theme_chevron(painter, "down", color,
                           QRectF(button.width() - 17, (button.height() - 12) / 2, 12, 12))
    finally:
        # Não dependa da coleta Python: um observador pode reter o painter.
        painter.end()
