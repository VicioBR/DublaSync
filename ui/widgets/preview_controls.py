"""Controles do player com ícones vetoriais nas cores do tema."""

from functools import lru_cache

from PySide6.QtCore import QEvent, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QCursor, QFont, QIcon, QPainter, QPainterPath, QPalette, QPen, QPixmap, QPolygonF
from PySide6.QtWidgets import (
    QApplication, QComboBox, QDoubleSpinBox, QLabel, QPushButton, QSizePolicy, QStyle,
    QStyleOptionToolButton, QToolButton,
)

from ui.styles import BUTTON_PRESS_OFFSET, obter_estilo_pressao_botao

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
        if self.isDown():
            painter.translate(0, BUTTON_PRESS_OFFSET)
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
    elif action == "scissors":
        # Mesma grade de 24 px e traço arredondado dos ícones do player.
        painter.drawEllipse(QRectF(3, 3, 6, 6))
        painter.drawEllipse(QRectF(3, 15, 6, 6))
        painter.drawLine(QPointF(8.1, 8.1), QPointF(21, 21))
        painter.drawLine(QPointF(8.1, 15.9), QPointF(21, 3))
    elif action == "smart_sync":
        painter.drawLine(QPointF(4, 20), QPointF(16, 8))
        painter.drawLine(QPointF(12, 12), QPointF(15, 15))
        painter.drawLine(QPointF(15, 15), QPointF(6, 23))
        painter.drawLine(QPointF(6, 23), QPointF(4, 20))
        for x, y, size in ((8, 6, 2.5), (19, 4, 2.5), (20, 14, 2.)):
            painter.drawLine(QPointF(x - size, y), QPointF(x + size, y))
            painter.drawLine(QPointF(x, y - size), QPointF(x, y + size))
    elif action.startswith("smart_sync_spin_"):
        phase = int(action.removeprefix("smart_sync_spin_"))
        painter.drawArc(QRectF(5, 5, 14, 14), phase * 30 * 16, 248 * 16)
    elif action == "trash":
        painter.drawLine(QPointF(4, 7), QPointF(20, 7))
        painter.drawPolyline(QPolygonF([QPointF(9, 7), QPointF(9, 3),
                                       QPointF(15, 3), QPointF(15, 7)]))
        painter.drawPolyline(QPolygonF([QPointF(6, 7), QPointF(7, 21),
                                       QPointF(17, 21), QPointF(18, 7)]))
        for x in (10, 14):
            painter.drawLine(QPointF(x, 11), QPointF(x, 17))
    elif action == "power":
        painter.drawArc(QRectF(4, 4, 16, 16), 135 * 16, 270 * 16)
        painter.drawLine(QPointF(12, 3), QPointF(12, 11))
    elif action == "insert_break":
        painter.drawLine(QPointF(12, 21), QPointF(12, 12))
        for x, direction in ((4, 1), (20, -1)):
            painter.drawLine(QPointF(12, 12), QPointF(x, 4))
            painter.drawPolyline(QPolygonF([
                QPointF(x, 9), QPointF(x, 4), QPointF(x + direction * 5, 4)]))
    elif action == "move_audio":
        painter.drawLine(QPointF(3.5, 12), QPointF(20.5, 12))
        for x, direction in ((3.5, 1), (20.5, -1)):
            painter.drawPolyline(QPolygonF([
                QPointF(x + direction * 4.5, 7.5), QPointF(x, 12),
                QPointF(x + direction * 4.5, 16.5)]))
    elif action == "remove":
        pen = painter.pen()
        pen.setWidthF(2.6)
        painter.setPen(pen)
        painter.drawLine(QPointF(6, 6), QPointF(18, 18))
        painter.drawLine(QPointF(18, 6), QPointF(6, 18))
    elif action in ("undo", "redo"):
        if action == "redo":
            painter.translate(24, 0)
            painter.scale(-1, 1)
        arrow = QPainterPath(QPointF(4, 9))
        arrow.lineTo(14, 9)
        arrow.cubicTo(22, 9, 22, 19, 14, 19)
        arrow.lineTo(10, 19)
        painter.drawPath(arrow)
        painter.drawPolyline(QPolygonF([QPointF(9, 4), QPointF(4, 9), QPointF(9, 14)]))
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
    elif action == "magnet":
        magnet = QPainterPath(QPointF(4, 4))
        magnet.lineTo(4, 12)
        magnet.cubicTo(4, 23, 20, 23, 20, 12)
        magnet.lineTo(20, 4)
        magnet.lineTo(15, 4)
        magnet.lineTo(15, 12)
        magnet.cubicTo(15, 16, 9, 16, 9, 12)
        magnet.lineTo(9, 4)
        magnet.closeSubpath()
        painter.drawPath(magnet)
        for x in (4, 15):
            painter.drawLine(QPointF(x, 9), QPointF(x + 5, 9))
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


def draw_preview_symbol(painter, action, color, rect):
    """Desenha um ícone dos controles em uma área lógica, inclusive em HiDPI."""
    side = min(rect.width(), rect.height())
    if side <= 0:
        return
    painter.save()
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.translate(rect.center().x() - side / 2, rect.center().y() - side / 2)
        painter.scale(side / 24, side / 24)
        _draw_symbol(painter, action, color)
    finally:
        painter.restore()


def _symbol_pixmap(action, color, scale):
    side = round(24 * scale)
    pixmap = QPixmap(side, side)
    pixmap.setDevicePixelRatio(scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        _draw_symbol(painter, action, color)
    finally:
        painter.end()
    return pixmap


def move_audio_cursor(color, outline, scale):
    """Cursor horizontal com pontas cheias e haste fina, como no divisor."""
    side = round(20 * scale)
    pixmap = QPixmap(side, side)
    pixmap.setDevicePixelRatio(scale)
    pixmap.fill(Qt.GlobalColor.transparent)
    arrow = QPainterPath()
    arrow.addPolygon(QPolygonF([
        QPointF(1.5, 10.5), QPointF(6, 6.5), QPointF(6, 10),
        QPointF(14, 10), QPointF(14, 6.5), QPointF(18.5, 10.5),
        QPointF(14, 14.5), QPointF(14, 11), QPointF(6, 11), QPointF(6, 14.5),
    ]))
    arrow.closeSubpath()
    pen = QPen(QColor(outline), 1.5)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter = QPainter(pixmap)
    try:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.strokePath(arrow, pen)
        painter.fillPath(arrow, QColor(color))
    finally:
        painter.end()
    return QCursor(pixmap, 10, 10)


def _make_icon(action, color, disabled_color):
    return QIcon(_cached_control_icon(action, QColor(color).rgba(), QColor(disabled_color).rgba()))


@lru_cache(maxsize=192)
def _cached_control_icon(action, color, disabled_color):
    """Reutiliza os pixmaps nas três escalas por símbolo e cores RGBA."""
    color, disabled_color = QColor.fromRgba(color), QColor.fromRgba(disabled_color)
    icon = QIcon()
    for mode, tint in ((QIcon.Mode.Normal, color), (QIcon.Mode.Active, color),
                       (QIcon.Mode.Disabled, disabled_color)):
        for scale in (1, 2, 3):
            icon.addPixmap(_symbol_pixmap(action, tint, scale), mode)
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
            side = min(self.width(), self.height()) - 2
            painter.translate((self.width() - side) / 2, (self.height() - side) / 2)
            painter.scale(side / 24, side / 24)
            _draw_symbol(painter, self._control_action, color)
        finally:
            painter.end()


class PreviewControlButton(QPushButton):
    """Botão com ícone do player, com ou sem texto visível."""

    def __init__(self, text="", parent=None):
        super().__init__(text, parent)
        self._control_action = None
        self._control_icons = {}
        self._icon_hovered = False
        self._compact_icon = True
        self.toggled.connect(self._refresh_icon)

    def configure_icons(self, normal, hover, disabled, *, compact=None):
        if compact is not None:
            self._compact_icon = compact
        self._icon_colors = (normal, hover, disabled)
        self._control_icons.clear()
        if self._compact_icon:
            self.setIconSize(QSize(24, 24))
            self.setFixedSize(40, PREVIEW_BUTTON_HEIGHT)
            self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            self.setStyleSheet(
                "QPushButton { padding: 1px 4px; }"
                + obter_estilo_pressao_botao("QPushButton", padding_vertical=1)
            )
        else:
            self.setIconSize(QSize(20, 20))

    def set_control_action(self, action, description, tooltip=None):
        if action not in self._control_icons:
            normal, hover, disabled = self._icon_colors
            self._control_icons[action] = (_make_icon(action, normal, disabled),
                                           _make_icon(action, hover, disabled))
        self._control_action = action
        self.setText("" if self._compact_icon else description)
        self.setAccessibleName(description)
        self.setToolTip(description if tooltip is None else tooltip)
        self._refresh_icon()

    def _refresh_icon(self):
        if self._control_action is not None:
            hover = (self.isChecked() or (self._icon_hovered and not self.property("hoverSuppressed"))) and self.isEnabled()
            self.setIcon(self._control_icons[self._control_action][int(hover)])

    def event(self, event):
        result = super().event(event)
        if (event.type() == QEvent.Type.DynamicPropertyChange
                and event.propertyName() == b"hoverSuppressed"
                and hasattr(self, "_control_action")):
            self._refresh_icon()
        return result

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
