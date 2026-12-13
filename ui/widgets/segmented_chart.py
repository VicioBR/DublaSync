"""Medições e degraus da análise segmentada."""

import math

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QFont, QLinearGradient, QPainter, QPainterPath, QPen, QPolygonF
from PySide6.QtWidgets import QApplication, QSizePolicy

from ui.styles import tema_cobalto_ativo
from ui.widgets.chart_view import ZoomableChart
from utils.core_logic import format_time
from utils.fps_catalog import FPS_CONVERSIONS, format_fps
from utils.number_format import format_milliseconds
from utils.segmented_texts import tr
from utils.translations import get_idioma


def speed_adjustment_text(diagnosis, reference_fps):
    confirmed = diagnosis.get("requires_speed_correction")
    factor = diagnosis.get("speed_factor") if confirmed else diagnosis.get("estimated_speed_factor")
    if factor is None or not math.isfinite(factor) or factor <= 0:
        return tr("segmentada_grafico_velocidade_inconclusiva") if diagnosis else ""
    decimal = "." if get_idioma() == "en" else ","
    percent = f"{(factor - 1) * 100:+.3f}".replace(".", decimal)
    # 23,976 e 24 ficam separados no FPS de referência. Na razão,
    # a tolerância é menor que a diferença entre 24/23,976 e 1.
    candidates = [conversion for conversion in FPS_CONVERSIONS
                  if abs(float(conversion.target_fps) - reference_fps) < .01
                  and (conversion.value - 1) * (factor - 1) > 0
                  and abs(conversion.value - factor) <= .0002]
    if len(candidates) == 1:
        conversion = candidates[0]
        return tr("segmentada_grafico_fps").format(
            reference=format_fps(conversion.target_fps).replace(".", decimal),
            dubbed=format_fps(conversion.source_fps).replace(".", decimal),
            percent=f"{(conversion.value - 1) * 100:+.3f}".replace(".", decimal))
    return tr("segmentada_grafico_fator").format(
        factor=f"{factor:.6f}".replace(".", decimal), percent=percent)


class SegmentedChartWidget(ZoomableChart):
    def __init__(self, parent=None, is_dark=True):
        super().__init__(parent, is_dark)
        self._points = []
        self._speed_diagnosis = {}
        self._reference_fps = 0.0
        self._point_validity = []
        self._anchors = []
        self._initial_delay = None
        self._duration = 1.0
        self._view_start = 0.0
        self._view_span = self._duration
        self._plot_rect = QRectF()
        self._hit_points = []
        self._selected = None
        self._pan_origin = None
        self._dragging = False
        self.setMinimumSize(560, 260)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.setMouseTracking(True)
        self.setToolTip(tr("segmentada_grafico_dica"))
        self.setAccessibleName(tr("segmentada_grafico_titulo"))

    def set_data(self, result, *, reference_fps=0.0):
        """Conserva as medições e os níveis detectados, inclusive após revisão manual."""
        self._speed_diagnosis = result.get("diagnostico", {})
        self._reference_fps = reference_fps or 0.0
        speed = self.speed_adjustment()
        self.setAccessibleDescription(speed)
        reference_start = float(result.get("inicio_ref", 0.0))
        segments = result.get("trechos", [])
        points = result.get("pontos", [])
        validity = result.get("pontos_validos")
        accepted_times = {float(time) for segment in segments
                          for time, _delay in segment.get("pts", [])}
        if not points:
            points = [point for segment in segments for point in segment.get("pts", [])]
            validity = [True] * len(points)
        entries = []
        for index, (time, delay) in enumerate(points):
            if not math.isfinite(time) or not math.isfinite(delay):
                continue
            if validity is not None:
                status = validity[index] if index < len(validity) else None
                status = status if isinstance(status, bool) else None
            else:
                # Resultados antigos só têm classificação se ainda guardam pts.
                status = float(time) in accepted_times if accepted_times else None
            entries.append((float(time) + reference_start, float(delay) + reference_start, status))
        entries.sort(key=lambda entry: entry[0])
        self._points = [(time, delay) for time, delay, _status in entries]
        self._point_validity = [status for _time, _delay, status in entries]
        self._initial_delay = (
            float(segments[0]["nivel"]) + reference_start if segments else None)
        self.set_zoom_available(self._initial_delay is not None or bool(self._points))
        self._anchors = []
        for row, ((cut, _jump), before, after) in enumerate(
                zip(result.get("ops", []), segments, segments[1:])):
            correction_time = float(cut) + float(before["nivel"]) + reference_start
            detected_time = after.get("quebra_detectada")
            self._anchors.append({
                "time": (float(detected_time) + reference_start
                         if detected_time is not None else correction_time),
                "detected_time": (float(detected_time) + reference_start
                                  if detected_time is not None else None),
                "correction_time": correction_time,
                "before": float(before["nivel"]) + reference_start,
                "after": float(after["nivel"]) + reference_start,
                "number": row + 1,
            })
        self._duration = max(1.0, float(result.get("dur", 0.0)) + reference_start,
                             *(time for time, _delay in self._points),
                             *(anchor["time"] for anchor in self._anchors))
        self._view_start = 0.0
        self._view_span = self._duration
        self._plot_rect = QRectF()
        self._selected = None
        self._pan_origin = None
        self._dragging = False
        self._set_wheel_enabled(False)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self._hit_points = []
        tip = tr("segmentada_grafico_dica")
        if speed:
            tip = f"{speed}\n\n{tip}"
        if None in self._point_validity:
            tip += "\n\n" + tr("segmentada_grafico_reanalisar")
        self.setToolTip(tip)
        self.update()

    def speed_adjustment(self):
        return speed_adjustment_text(self._speed_diagnosis, self._reference_fps)

    def _nearest_point(self, position):
        # As referências de quebra têm prioridade quando coincidem com uma medição.
        for kind in ("checkpoint", "measurement"):
            candidates = [(math.hypot(x - position.x(), y - position.y()), (kind, index))
                          for x, y, hit_kind, index in self._hit_points if hit_kind == kind]
            if candidates:
                distance, selected = min(candidates)
                if distance <= 14.0:
                    return selected
        return None

    def mousePressEvent(self, event):
        inside_plot = self._plot_rect.contains(event.position())
        if inside_plot:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._set_wheel_enabled(inside_plot)
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        if inside_plot:
            self.stop_zoom_animation()
            self._pan_origin = (event.position(), self._view_start,
                                self._view_span, self._plot_rect.width())
            self._dragging = False
            if self._view_span < self._duration:
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        selected = self._nearest_point(event.position())
        self._selected = selected if selected != self._selected else None
        self.update()

    def mouseMoveEvent(self, event):
        if self._pan_origin is not None:
            if event.buttons() & Qt.MouseButton.LeftButton:
                self._pan_to(event.position())
                event.accept()
                return
            self._pan_origin = None
            self._dragging = False
        self._update_pointer(event.position())
        super().mouseMoveEvent(event)

    def mouseReleaseEvent(self, event):
        if event.button() != Qt.MouseButton.LeftButton or self._pan_origin is None:
            super().mouseReleaseEvent(event)
            return
        self._pan_to(event.position())
        if not self._dragging:
            selected = self._nearest_point(self._pan_origin[0])
            self._selected = selected if selected != self._selected else None
        self._pan_origin = None
        self._dragging = False
        self._update_pointer(event.position())
        self.update()
        event.accept()

    def _update_pointer(self, position):
        self.setCursor(Qt.CursorShape.OpenHandCursor
                       if self._view_span < self._duration and self._plot_rect.contains(position)
                       else Qt.CursorShape.ArrowCursor)

    def _pan_to(self, position):
        origin, start, span, width = self._pan_origin
        if not self._dragging:
            if (position - origin).manhattanLength() < QApplication.startDragDistance():
                return
            self._dragging = True
        if span >= self._duration:
            return
        offset = (origin.x() - position.x()) / width * span
        self._view_start = max(0.0, min(self._duration - span, start + offset))
        self._clear_chart_hits()
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.update()

    def _clear_chart_hits(self):
        self._hit_points.clear()

    @staticmethod
    def _delay_text(delay):
        return f"{format_milliseconds(delay * 1000, decimals=1, always_sign=True)} ms"

    def _validation_counts(self):
        return tuple(sum(value is status for value in self._point_validity)
                     for status in (True, False, None))

    def _status_text(self, index):
        status = self._point_validity[index]
        key = ("segmentada_grafico_valida" if status is True else
               "segmentada_grafico_descartada" if status is False else "segmentada_grafico_nao_avaliada")
        return tr("segmentada_grafico_status").format(value=tr(key))

    def _details(self, selected):
        kind, index = selected
        if kind == "measurement":
            time, delay = self._points[index]
            lines = [tr("segmentada_grafico_medicao"),
                     tr("segmentada_grafico_tempo").format(time=format_time(time)[:12]),
                     tr("segmentada_grafico_delay").format(value=self._delay_text(delay))]
            if self._point_validity[index] is False:
                lines.append(tr("segmentada_grafico_descarte_motivo"))
            lines.append(self._status_text(index))
            return lines
        anchor = self._anchors[index]
        detected = anchor["detected_time"]
        return [tr("segmentada_grafico_checkpoint").format(n=anchor["number"]),
                tr("segmentada_grafico_quebra").format(
                    time=f"~{format_time(detected)[:12]}" if detected is not None else "-"),
                tr("segmentada_grafico_correcao").format(
                    time=format_time(anchor["correction_time"])[:12]),
                tr("segmentada_grafico_antes").format(value=self._delay_text(anchor["before"])),
                tr("segmentada_grafico_depois").format(value=self._delay_text(anchor["after"]))]

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        try:
            self._draw(painter)
        finally:
            painter.end()

    def _draw(self, painter):
        if self.is_dark and tema_cobalto_ativo():
            bg, grid, text, green, red, line, anchor = (
                "#101826", "#202a3b", "#9aa8ba", "#22c55e", "#ef4444", "#38bdf8", "#facc15")
            unknown = "#64748b"
            tip_bg = "#182233"
        elif self.is_dark:
            bg, grid, text, green, red, line, anchor = (
                "#1e1e1e", "#333333", "#e7d9b8", "#2ecc71", "#e74c3c", "#3b82f6", "#e5b75b")
            unknown = "#817967"
            tip_bg = "#252526"
        else:
            bg, grid, text, green, red, line, anchor = (
                "#f0f0f0", "#cccccc", "#222222", "#27ae60", "#c0392b", "#007acc", "#a66d00")
            unknown = "#8a8a8a"
            tip_bg = "#ffffff"
        painter.fillRect(self.rect(), QColor(bg))
        self._hit_points = []
        self._plot_rect = QRectF()
        font = self.font()
        font.setPointSize(8)
        painter.setFont(font)
        metrics = painter.fontMetrics()
        valid, rejected, unclassified = self._validation_counts()
        if unclassified == len(self._points) and unclassified:
            stats = [(tr("segmentada_grafico_validacao_indisponivel"), text),
                     (tr("segmentada_grafico_nao_avaliadas").format(n=unclassified), unknown)]
        else:
            discarded = tr("segmentada_grafico_descartadas_contagem").format(n=rejected)
            if unclassified:
                discarded += " | " + tr("segmentada_grafico_nao_avaliadas").format(n=unclassified)
            stats = [(tr("segmentada_grafico_validas_contagem").format(
                n=valid, total=len(self._points)), green), (discarded, red)]
        stats_width = max(metrics.horizontalAdvance(label) for label, _color in stats) + 4
        stats_right = self.width() - 14 - self.zoom_header_width()
        for row, (label, color) in enumerate(stats):
            painter.setPen(QColor(color))
            painter.drawText(QRectF(stats_right - stats_width, 2 + row * 15, stats_width, 15),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)
        title_font = QFont(font)
        title_font.setPointSize(9)
        title_font.setWeight(QFont.Weight.DemiBold)
        painter.setFont(title_font)
        painter.setPen(QColor(text))
        title_width = max(0, stats_right - stats_width - 26)
        title = painter.fontMetrics().elidedText(
            tr("segmentada_grafico_titulo"), Qt.TextElideMode.ElideRight, title_width)
        painter.drawText(QRectF(12, 2, title_width, 26), Qt.AlignmentFlag.AlignVCenter, title)
        painter.setFont(font)
        legend = [(green, tr("segmentada_grafico_validas"), "point"),
                  (red, tr("segmentada_grafico_descartadas"), "point"),
                  (line, tr("segmentada_grafico_niveis"), "line"),
                  (anchor, tr("segmentada_grafico_ancoras"), "checkpoint")]
        x = 12
        for color, label, symbol in legend:
            center = QPointF(x + 6, 43)
            if symbol == "point":
                self._draw_measurement(painter, center, color, False)
            elif symbol == "checkpoint":
                self._draw_checkpoint(painter, center, color, False)
            else:
                painter.setPen(QPen(QColor(color), 2))
                painter.drawLines([QPointF(x, center.y() + 2), QPointF(x + 6, center.y() + 2),
                                   QPointF(x + 6, center.y() + 2), QPointF(x + 6, center.y() - 3),
                                   QPointF(x + 6, center.y() - 3), QPointF(x + 12, center.y() - 3)])
            painter.setPen(QColor(text))
            width = metrics.horizontalAdvance(label)
            painter.drawText(QRectF(x + 18, 33, width + 2, 20),
                             Qt.AlignmentFlag.AlignVCenter, label)
            x += width + 36
        speed = self.speed_adjustment()
        available = self.width() - x - 14
        if speed and available > 0:
            painter.drawText(QRectF(x, 33, available, 20), Qt.AlignmentFlag.AlignVCenter,
                             metrics.elidedText(speed, Qt.TextElideMode.ElideRight, available))
        if self._initial_delay is None and not self._points:
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter, tr("segmentada_grafico_vazio"))
            return
        values = [delay for _time, delay in self._points]
        if self._initial_delay is not None:
            values.append(self._initial_delay)
        values.extend(a["after"] for a in self._anchors)
        low, high = min(values), max(values)
        padding = max(0.1, (high - low) * 0.12)
        low, high = low - padding, high + padding
        target_step = (high - low) / 5
        magnitude = 10 ** math.floor(math.log10(target_step))
        y_step = next(v * magnitude for v in (1, 2, 5, 10) if v * magnitude >= target_step)
        low = math.floor(low / y_step) * y_step
        high = math.ceil(high / y_step) * y_step
        ticks = [low + y_step * i for i in range(round((high - low) / y_step) + 1)]
        use_seconds = max(abs(low), abs(high)) >= 2.0

        def axis_label(value):
            number = value if use_seconds else value * 1000
            if abs(number) < 1e-9:
                number = 0.0
            label = format_milliseconds(number, decimals=1 if use_seconds else 0,
                                        always_sign=bool(number))
            return f"{label} {'s' if use_seconds else 'ms'}"

        left = max(64, max(metrics.horizontalAdvance(axis_label(v)) for v in ticks) + 14)
        plot = QRectF(left, 62, self.width() - left - 14, self.height() - 92)
        if plot.width() <= 0 or plot.height() <= 0:
            return
        self._plot_rect = plot
        view_end = self._view_start + self._view_span
        visible_start, visible_end = max(0.0, self._view_start), min(self._duration, view_end)

        def mx(time):
            return plot.left() + (time - self._view_start) / self._view_span * plot.width()

        def my(delay):
            return plot.bottom() - (delay - low) / (high - low) * plot.height()

        for value in ticks:
            y = my(value)
            grid_color = QColor(grid)
            grid_color.setAlpha(180 if abs(value) < 1e-9 else 130)
            painter.setPen(QPen(grid_color, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(plot.left(), y), QPointF(plot.right(), y))
            painter.setPen(QColor(text))
            painter.drawText(QRectF(2, y - 9, left - 10, 18),
                             Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                             axis_label(value))
        target_step = self._view_span / max(2, int(plot.width() / 110))
        time_steps = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
        step = next((value for value in time_steps if value >= target_step),
                    3600 * math.ceil(target_step / 3600))
        time = math.ceil(visible_start / step) * step
        while time <= visible_end:
            x = mx(time)
            grid_color = QColor(grid)
            grid_color.setAlpha(100)
            painter.setPen(QPen(grid_color, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            painter.setPen(QColor(text))
            label = format_time(time)[:8]
            width = metrics.horizontalAdvance(label) + 8
            label_x = max(2, min(self.width() - width - 2, x - width / 2))
            painter.drawText(QRectF(label_x, plot.bottom() + 6, width, 20),
                             Qt.AlignmentFlag.AlignCenter, label)
            time += step
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.setPen(QPen(QColor(grid), 1))
        painter.drawRoundedRect(plot, 4, 4)
        painter.save()
        painter.setClipRect(plot.adjusted(-11, -11, 11, 11))
        if self._initial_delay is not None:
            level = self._initial_delay
            ordered_anchors = sorted(self._anchors, key=lambda a: a["time"])
            for item in ordered_anchors:
                if item["time"] <= visible_start:
                    level = item["after"]
            left_edge, right_edge = mx(visible_start), mx(visible_end)
            path = QPainterPath(QPointF(left_edge, my(level)))
            for item in ordered_anchors:
                if not visible_start < item["time"] <= visible_end:
                    continue
                x = mx(item["time"])
                path.lineTo(x, my(level))
                level = item["after"]
                path.lineTo(x, my(level))
            path.lineTo(right_edge, my(level))
            area = QPainterPath(path)
            area.lineTo(right_edge, plot.bottom())
            area.lineTo(left_edge, plot.bottom())
            area.closeSubpath()
            gradient = QLinearGradient(plot.topLeft(), plot.bottomLeft())
            top_color, bottom_color = QColor(line), QColor(line)
            top_color.setAlpha(32)
            bottom_color.setAlpha(3)
            gradient.setColorAt(0, top_color)
            gradient.setColorAt(1, bottom_color)
            painter.fillPath(area, gradient)
            painter.setBrush(Qt.BrushStyle.NoBrush)
            glow = QColor(line)
            glow.setAlpha(24)
            painter.setPen(QPen(glow, 6))
            painter.drawPath(path)
            painter.setPen(QPen(QColor(line), 2.2))
            painter.drawPath(path)
        for index, (time, delay) in enumerate(self._points):
            if not visible_start <= time <= visible_end:
                continue
            x, y = mx(time), my(delay)
            self._hit_points.append((x, y, "measurement", index))
            status = self._point_validity[index]
            color = green if status is True else red if status is False else unknown
            self._draw_measurement(painter, QPointF(x, y), color,
                                   self._selected == ("measurement", index))
        for index, item in enumerate(self._anchors):
            if not visible_start <= item["time"] <= visible_end:
                continue
            x, y = mx(item["time"]), my(item["after"])
            self._hit_points.append((x, y, "checkpoint", index))
            marker = QColor(anchor)
            marker.setAlpha(95)
            painter.setPen(QPen(marker, 1, Qt.PenStyle.DashLine))
            painter.drawLine(QPointF(x, plot.top()), QPointF(x, plot.bottom()))
            self._draw_checkpoint(painter, QPointF(x, y), anchor,
                                  self._selected == ("checkpoint", index))
        painter.restore()
        if not self._points:
            painter.setPen(QColor(text))
            painter.drawText(QRectF(plot.left() + 8, plot.top() + 4, plot.width() - 16, 20),
                             Qt.AlignmentFlag.AlignLeft, tr("segmentada_grafico_sem_medicoes"))
        if self._selected is not None:
            kind, index = self._selected
            status = self._point_validity[index] if kind == "measurement" else None
            accent = (anchor if kind == "checkpoint" else
                      green if status is True else red if status is False else unknown)
            self._draw_details(painter, plot, text, tip_bg, accent)

    @staticmethod
    def _draw_measurement(painter, center, color, selected):
        glow = QColor(color)
        glow.setAlpha(60)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(center, 8, 8)
        painter.setPen(QPen(QColor("#ffffff"), 1.3))
        painter.setBrush(QColor(color))
        radius = 6.5 if selected else 4.5
        painter.drawEllipse(center, radius, radius)
        if selected:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(color), 1.4))
            painter.drawEllipse(center, 10, 10)

    @staticmethod
    def _draw_checkpoint(painter, center, color, selected):
        glow = QColor(color)
        glow.setAlpha(45)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(glow)
        painter.drawEllipse(center, 9, 9)
        painter.setBrush(QColor(color))
        painter.setPen(QPen(QColor("#ffffff"), 1.2))
        radius = 7.5 if selected else 5.5
        x, y = center.x(), center.y()
        painter.drawPolygon(QPolygonF([QPointF(x, y - radius), QPointF(x + radius, y),
                                      QPointF(x, y + radius), QPointF(x - radius, y)]))
        if selected:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(color), 1.4))
            painter.drawEllipse(center, 11, 11)

    def _draw_details(self, painter, plot, text, background, border):
        lines = self._details(self._selected)
        metrics = painter.fontMetrics()
        width = max(metrics.horizontalAdvance(line) for line in lines) + 16
        height = metrics.height() * len(lines) + 22
        selected = next((hit for hit in self._hit_points if hit[2:] == self._selected), None)
        if selected is None:
            return
        x, y = selected[:2]
        left = max(4, min(self.width() - width - 4, x - width / 2))
        top = y - height - 12
        if top < plot.top():
            top = min(self.height() - height - 4, y + 12)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(0, 0, 0, 35))
        painter.drawRoundedRect(QRectF(left + 2, top + 3, width, height), 8, 8)
        painter.setPen(QPen(QColor(border), 1.3))
        painter.setBrush(QColor(background))
        painter.drawRoundedRect(QRectF(left, top, width, height), 8, 8)
        regular_font = painter.font()
        for row, line in enumerate(lines):
            font = QFont(regular_font)
            font.setBold(row == 0)
            painter.setFont(font)
            is_status = self._selected[0] == "measurement" and row == len(lines) - 1
            painter.setPen(QColor(border if row == 0 or is_status else text))
            painter.drawText(QPointF(left + 8, top + 8 + metrics.ascent()
                                    + row * metrics.height() + (6 if row else 0)), line)
        painter.setFont(regular_font)
