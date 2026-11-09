"""Controles do player com ícones vetoriais nas cores do tema."""

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QLabel, QPushButton, QSizePolicy, QStyle,
    QStyleOptionToolButton, QToolButton,
)


PREVIEW_BUTTON_HEIGHT = 28

from ui.widgets.theme_arrows import draw_theme_chevron
from ui.widgets.combo_option_delegate import ComboOptionHighlightDelegate
from ui.widgets.tooltips import is_mpv_fullscreen_widget
from shiboken6 import isValid


class PreviewSettingsButton(QToolButton):
    """Desenha a expansão dos ajustes na mesma área lateral dos seletores."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("previewSettingsToggle")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def sizeHint(self):
        size = super().sizeHint()
        size.setWidth(self.fontMetrics().horizontalAdvance(self.text()) + 31)
        return size

    def minimumSizeHint(self):
        return self.sizeHint()

    def paintEvent(self, event):
        button_option = QStyleOptionToolButton()
        self.initStyleOption(button_option)
        button_option.features &= ~QStyleOptionToolButton.ToolButtonFeature.Arrow
        # Apenas o desenho usa a área de menu; o botão continua alternando
        # o painel pelo mesmo sinal toggled, sem criar um menu ou outra ação.
        button_option.features |= (QStyleOptionToolButton.ToolButtonFeature.HasMenu
                                   | QStyleOptionToolButton.ToolButtonFeature.MenuButtonPopup)
        button_option.arrowType = Qt.ArrowType.NoArrow
        button_option.toolButtonStyle = Qt.ToolButtonStyle.ToolButtonTextOnly
        button_option.subControls = (QStyle.SubControl.SC_ToolButton
                                     | QStyle.SubControl.SC_ToolButtonMenu)
        button_option.text = ""
        painter = QPainter(self)
        self.style().drawComplexControl(QStyle.ComplexControl.CC_ToolButton,
                                       button_option, painter, self)
        area = self.style().subControlRect(
            QStyle.ComplexControl.CC_ToolButton, button_option,
            QStyle.SubControl.SC_ToolButtonMenu, self,
        )
        # A legenda tem as mesmas margens dos seletores, sem a reserva
        # adicional de espaço que o estilo nativo faz para menus reais.
        text_rect = QRect(6, 1, max(0, area.left() - 11), self.height() - 2)
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        painter.setPen(button_option.palette.color(group, QPalette.ColorRole.ButtonText))
        painter.setFont(button_option.font)
        painter.drawText(text_rect, Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, self.text())
        arrow_rect = QRectF(area.center().x() - 6, area.center().y() - 6, 12, 12)
        draw_theme_chevron(painter, "down" if self.isChecked() else "right",
                           button_option.palette.color(group, QPalette.ColorRole.ButtonText),
                           arrow_rect)
        painter.end()


class PreviewComboBox(QComboBox):
    """Seletor compacto com espaço para os textos e a seta do tema."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        popup = self.view()
        popup.setItemDelegate(ComboOptionHighlightDelegate(popup))
        self._fullscreen_popup = None

    def showPopup(self):
        if not is_mpv_fullscreen_widget(self):
            popup = self._fullscreen_popup
            if popup is not None and isValid(popup) and popup.isVisible():
                self.hidePopup()
            super().showPopup()
            return
        if not self.count() or not self.isEnabled():
            return
        from ui.widgets.fullscreen_combo_popup import FullscreenComboPopup
        popup = self._fullscreen_popup
        if popup is None or not isValid(popup) or popup.parentWidget() is not self.window():
            if popup is not None and isValid(popup):
                popup.dismiss()
                popup.deleteLater()
            popup = self._fullscreen_popup = FullscreenComboPopup(self)
        super().hidePopup()
        popup.open()

    def hidePopup(self):
        popup = self._fullscreen_popup
        if popup is not None and isValid(popup):
            popup.dismiss()
        super().hidePopup()

    def set_popup_theme(self, background, text, border, accent, selected_text):
        self.view().setStyleSheet(
            f"QListView {{background:{background}; color:{text}; "
            f"border:1px solid {border}; outline:none; "
            f"selection-background-color:{accent}; selection-color:{selected_text};}}"
        )
        popup = self._fullscreen_popup
        if popup is not None and isValid(popup) and popup.isVisible():
            popup.list.setPalette(self.view().palette())
            popup.list.setStyleSheet(self.view().styleSheet())

    def sizeHint(self):
        size = super().sizeHint()
        text_width = max((self.fontMetrics().horizontalAdvance(self.itemText(index))
                          for index in range(self.count())
                          if not self.view().isRowHidden(index)), default=0)
        # Texto, margens e botão de seta de 24 px, como no campo de tempo.
        size.setWidth(text_width + 37)
        return size

    def minimumSizeHint(self):
        return self.sizeHint()

class PreviewDoubleSpinBox(QDoubleSpinBox):
    """Campo numérico compacto que herda as setas globais do tema."""

    def textFromValue(self, value):
        text = super().textFromValue(value)
        decimal = self.locale().decimalPoint()
        return text.rstrip("0").rstrip(decimal) if decimal in text else text

def _draw_symbol(painter, action, color):
    painter.setPen(QPen(QColor(color), 1.8, Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    if action in ("play", "pause", "previous", "next"):
        if action == "pause":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QColor(color))
            for x in (6.5, 14):
                painter.drawRoundedRect(QRectF(x, 4.5, 3.5, 15), 0.7, 0.7)
            return
        if action == "next":
            painter.translate(24, 0)
            painter.scale(-1, 1)
        if action in ("previous", "next"):
            painter.drawLine(QPointF(5, 5), QPointF(5, 19))
            points = ((18, 5), (8, 12), (18, 19))
        else:
            points = ((8, 4.5), (19, 12), (8, 19.5))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(color))
        painter.drawPolygon(QPolygonF([QPointF(x, y) for x, y in points]))
    elif action == "volume":
        painter.drawPolygon(QPolygonF([QPointF(3, 9), QPointF(7, 9), QPointF(12, 5),
                                      QPointF(12, 19), QPointF(7, 15), QPointF(3, 15)]))
        painter.drawArc(QRectF(9, 7, 10, 10), -55 * 16, 110 * 16)
        painter.drawArc(QRectF(7, 3, 18, 18), -55 * 16, 110 * 16)
    elif action == "wave_height":
        for x, height in ((3, 4), (6, 10), (9, 18), (12, 10), (15, 4)):
            painter.drawLine(QPointF(x, 12 - height / 2), QPointF(x, 12 + height / 2))
        painter.drawLine(QPointF(21, 3), QPointF(21, 21))
        for y, direction in ((3, 1), (21, -1)):
            painter.drawPolyline(QPolygonF([QPointF(18, y + direction * 3),
                                           QPointF(21, y), QPointF(24, y + direction * 3)]))
    elif action == "loop":
        painter.drawArc(QRectF(4, 4, 16, 16), 0, 150 * 16)
        painter.drawArc(QRectF(4, 4, 16, 16), 180 * 16, 150 * 16)
        painter.drawPolyline(QPolygonF([QPointF(16.5, 8.5), QPointF(20, 12), QPointF(23, 8.5)]))
        painter.drawPolyline(QPolygonF([QPointF(1, 15.5), QPointF(4, 12), QPointF(7.5, 15.5)]))
    elif action in ("zoom_in", "zoom_out"):
        painter.drawEllipse(QRectF(3, 3, 13, 13))
        painter.drawLine(QPointF(14.5, 14.5), QPointF(21, 21))
        painter.drawLine(QPointF(6.5, 9.5), QPointF(12.5, 9.5))
        if action == "zoom_in":
            painter.drawLine(QPointF(9.5, 6.5), QPointF(9.5, 12.5))
    elif action in ("fullscreen", "exit_fullscreen"):
        for x, y, dx, dy in ((4, 4, 1, 1), (20, 4, -1, 1),
                             (4, 20, 1, -1), (20, 20, -1, -1)):
            if action == "exit_fullscreen":
                x, y, dx, dy = x + dx * 5, y + dy * 5, -dx, -dy
            painter.drawPolyline(QPolygonF([
                QPointF(x, y + dy * 5), QPointF(x, y), QPointF(x + dx * 5, y)]))
    elif action.startswith("jump_"):
        amount = int(action.split("_", 1)[1])
        painter.save()
        if amount > 0:
            painter.translate(24, 0)
            painter.scale(-1, 1)
        arc = QPainterPath(QPointF(20, 9))
        arc.cubicTo(QPointF(18, 2), QPointF(9, 1), QPointF(4, 8.5))
        painter.drawPath(arc)
        painter.drawPolyline(QPolygonF([QPointF(4, 3.5), QPointF(4, 8.5), QPointF(9, 8.5)]))
        painter.restore()
        font = QFont(QApplication.font())
        font.setPixelSize(11)
        font.setBold(True)
        painter.setFont(font)
        label = ("−" if amount < 0 else "+") + str(abs(amount))
        painter.drawText(QRectF(0, 10, 24, 14), Qt.AlignmentFlag.AlignCenter, label)
    elif action in ("previous_timestamp", "next_timestamp"):
        direction = -1 if action == "previous_timestamp" else 1
        x = 12 + direction * 7
        painter.drawLine(QPointF(12 - direction * 7, 6), QPointF(x, 6))
        painter.drawPolyline(QPolygonF([QPointF(x - direction * 4, 2.5), QPointF(x, 6),
                                       QPointF(x - direction * 4, 9.5)]))
        font = QFont(QApplication.font())
        font.setPixelSize(8)
        font.setBold(True)
        painter.setFont(font)
        painter.drawText(QRectF(1, 11, 22, 11), Qt.AlignmentFlag.AlignCenter, "1 ms")
    else:
        raise ValueError(f"Ícone de prévia desconhecido: {action}")


def _make_icon(action, color, disabled_color):
    icon = QIcon()
    for mode, tint in ((QIcon.Mode.Normal, color), (QIcon.Mode.Active, color),
                       (QIcon.Mode.Disabled, disabled_color)):
        for scale in (1, 2, 3):
            pixmap = QPixmap(24 * scale, 24 * scale)
            pixmap.setDevicePixelRatio(scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                _draw_symbol(painter, action, tint)
            finally:
                painter.end()
            icon.addPixmap(pixmap, mode)
    return icon


class PreviewControlIcon(QLabel):
    """Rótulo compacto com o mesmo desenho vetorial dos controles do player."""

    def __init__(self, action, description, parent=None):
        super().__init__(parent)
        self._control_action = action
        self.setFixedSize(16, 16)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setToolTip(description)
        self.setAccessibleName(description)

    def paintEvent(self, event):
        group = QPalette.ColorGroup.Active if self.isEnabled() else QPalette.ColorGroup.Disabled
        color = self.palette().color(group, QPalette.ColorRole.WindowText)
        painter = QPainter(self)
        try:
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            # A margem mantém os traços e as pontas das setas dentro do rótulo.
            painter.translate(1, 1)
            painter.scale((self.width() - 2) / 24, (self.height() - 2) / 24)
            _draw_symbol(painter, self._control_action, color)
        finally:
            painter.end()


class PreviewControlButton(QPushButton):
    """Botão compacto; o texto da ação fica no tooltip e na acessibilidade."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._control_action = None
        self._control_icons = {}
        self._icon_hovered = False
        self.toggled.connect(self._refresh_icon)

    def configure_icons(self, normal, hover, disabled):
        self._icon_colors = (normal, hover, disabled)
        self._control_icons.clear()
        self.setIconSize(QSize(24, 24))
        self.setFixedSize(40, PREVIEW_BUTTON_HEIGHT)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.setStyleSheet("QPushButton { padding: 1px 4px; }")

    def set_control_action(self, action, description, tooltip=None):
        if action not in self._control_icons:
            normal, hover, disabled = self._icon_colors
            self._control_icons[action] = (_make_icon(action, normal, disabled),
                                           _make_icon(action, hover, disabled))
        self._control_action = action
        self.setText("")
        self.setAccessibleName(description)
        self.setToolTip(description if tooltip is None else tooltip)
        self._refresh_icon()

    def _refresh_icon(self):
        if self._control_action is not None:
            hover = (self._icon_hovered or self.isChecked()) and self.isEnabled()
            self.setIcon(self._control_icons[self._control_action][int(hover)])

    def enterEvent(self, event):
        super().enterEvent(event)
        self._icon_hovered = True
        self._refresh_icon()

    def leaveEvent(self, event):
        super().leaveEvent(event)
        self._icon_hovered = False
        self._refresh_icon()

    def changeEvent(self, event):
        super().changeEvent(event)
        if event.type() == QEvent.Type.EnabledChange:
            self._refresh_icon()
