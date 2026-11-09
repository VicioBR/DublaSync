"""Desenho compartilhado das setas triangulares da interface."""

from PySide6.QtCore import QPoint, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen, QPolygon, QPolygonF


def draw_theme_arrow(painter: QPainter, direction: str, color, rect: QRectF) -> None:
    points = {
        "up": [(5, 1), (9, 8), (1, 8)],
        "down": [(5, 9), (1, 2), (9, 2)],
        "left": [(1, 5), (8, 1), (8, 9)],
        "right": [(9, 5), (2, 1), (2, 9)],
    }[direction]
    painter.save()
    painter.translate(rect.left(), rect.top())
    painter.scale(rect.width() / 10, rect.height() / 10)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setBrush(QColor(color))
    painter.setPen(Qt.PenStyle.NoPen)
    painter.drawPolygon(QPolygon([QPoint(x, y) for x, y in points]))
    painter.restore()


def draw_theme_chevron(painter: QPainter, direction: str, color, rect: QRectF) -> None:
    """Desenha a seta fina dos campos numéricos e seletores."""
    center = rect.center()
    half_width = rect.width() * 0.35
    half_height = rect.height() * 0.2
    if direction == "up":
        points = [(-half_width, half_height), (0, -half_height),
                  (half_width, half_height)]
    elif direction == "down":
        points = [(-half_width, -half_height), (0, half_height),
                  (half_width, -half_height)]
    elif direction == "left":
        points = [(half_height, -half_width), (-half_height, 0),
                  (half_height, half_width)]
    elif direction == "right":
        points = [(-half_height, -half_width), (half_height, 0),
                  (-half_height, half_width)]
    else:
        raise ValueError(f"Direção de seta desconhecida: {direction}")
    painter.save()
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.setPen(QPen(QColor(color), 1.5, Qt.PenStyle.SolidLine,
                        Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.drawPolyline(QPolygonF([
        QPointF(center.x() + x, center.y() + y) for x, y in points
    ]))
    painter.restore()
