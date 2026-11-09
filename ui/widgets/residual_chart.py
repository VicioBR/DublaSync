"""Widget que mostra os resíduos da análise de sincronização."""

import math

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QPainter, QPen
from PySide6.QtWidgets import QApplication, QWidget

from ui.styles import tema_cobalto_ativo
from utils.translations import tr
from utils.number_format import format_milliseconds
from utils.translation_helpers import tr_or_fallback as _tr_temporal


class ResidualChartWidget(QWidget):
    def __init__(self, parent=None, is_dark: bool = True):
        super().__init__(parent)
        self.is_dark = is_dark
        self._caption = ""
        self._data = None
        self._pts = []
        self._selected = -1
        self._duration = 1.0
        self._view_start = 0.0
        self._view_span = self._duration
        self._plot_rect = QRectF()
        self._pan_origin = None
        self._dragging = False
        self._wheel_enabled = False
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.setMouseTracking(True)
        self.setProperty("checkpointLocalWheel", False)
        self.setToolTip(_tr_temporal(
            "temporal3_grafico_dica",
            "Clique nos pontos para ver os detalhes. Clique dentro do gráfico para ativar "
            "o zoom com a roda do mouse, centrado no cursor. Clique fora para desativar "
            "o zoom. Com o gráfico ampliado, segure o botão esquerdo e arraste para "
            "navegar pelo tempo."))
        self.setCursor(Qt.CursorShape.ArrowCursor)
        QApplication.instance().installEventFilter(self)

    def set_data(self, anchors: list, slope: float, intercept: float, scale: float):
        self._data = (anchors, slope, intercept, scale)
        self._selected = -1
        self._duration = max(1.0, max((a["t"] for a in anchors), default=0.0))
        self._view_start = 0.0
        self._view_span = self._duration
        self._plot_rect = QRectF()
        self._pts = []
        self._pan_origin = None
        self._dragging = False
        self._set_wheel_enabled(False)
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()

    def set_caption(self, text: str):
        """Título opcional na faixa superior, sem alterar a área dos pontos."""
        self._caption = str(text)
        self.update()

    def _nearest_point(self, pos):
        best, bestd = -1, 14.0
        for i, (x, y, _a, _ok) in enumerate(self._pts):
            if not self._plot_rect.contains(QPointF(x, y)):
                continue
            d = ((x - pos.x()) ** 2 + (y - pos.y()) ** 2) ** 0.5
            if d <= bestd:
                best, bestd = i, d
        return best

    def mousePressEvent(self, event):
        inside_plot = self._plot_rect.contains(event.position())
        if inside_plot:
            self.setFocus(Qt.FocusReason.MouseFocusReason)
        self._set_wheel_enabled(inside_plot)
        if event.button() != Qt.MouseButton.LeftButton:
            super().mousePressEvent(event)
            return
        if inside_plot:
            self._pan_origin = (event.position(), self._view_start,
                                self._view_span, self._plot_rect.width())
            self._dragging = False
            if self._view_span < self._duration:
                self.setCursor(Qt.CursorShape.ClosedHandCursor)
            event.accept()
            return
        selected = self._nearest_point(event.position())
        self._selected = selected if selected != self._selected else -1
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
            self._selected = selected if selected != self._selected else -1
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
        offset = (origin.x() - position.x()) / width * span
        self._view_start = max(0.0, min(self._duration - span, start + offset))
        self._pts = []
        self.setCursor(Qt.CursorShape.ClosedHandCursor)
        self.update()

    def wheelEvent(self, event):
        if (not self._wheel_enabled or not self.hasFocus()
                or not self._plot_rect.contains(event.position())):
            event.ignore()
            return
        delta = event.angleDelta().y() or event.pixelDelta().y()
        if not delta:
            event.ignore()
            return
        if self._pan_origin is not None:
            event.accept()
            return
        fraction = (event.position().x() - self._plot_rect.left()) / self._plot_rect.width()
        time = self._view_start + fraction * self._view_span
        factor = 1.25 ** (max(-1200, min(1200, delta)) / 120.0)
        span = max(1.0, min(self._duration, self._view_span / factor))
        self._view_start = max(0.0, min(self._duration - span, time - fraction * span))
        self._view_span = span
        self._pts = []
        self.setCursor(Qt.CursorShape.ArrowCursor)
        self.update()
        event.accept()

    def _set_wheel_enabled(self, enabled):
        self._wheel_enabled = bool(enabled)
        self.setProperty("checkpointLocalWheel", self._wheel_enabled)

    def focusOutEvent(self, event):
        self._set_wheel_enabled(False)
        super().focusOutEvent(event)

    def hideEvent(self, event):
        self._set_wheel_enabled(False)
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        # Rótulos sem foco também desativam o zoom quando recebem um clique.
        if self._wheel_enabled and event.type() == QEvent.Type.MouseButtonPress:
            if watched is not self and (not isinstance(watched, QWidget)
                                        or not self.isAncestorOf(watched)):
                self._set_wheel_enabled(False)
        return super().eventFilter(watched, event)

    @staticmethod
    def _fmt_t(t: float) -> str:
        t = int(t)
        h, rem = divmod(t, 3600)
        m, s = divmod(rem, 60)
        return f"{h:02d}:{m:02d}:{s:02d}"

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        try:
            self._draw(p)
        finally:
            p.end()

    def _draw(self, p: QPainter):
        w, h = self.width(), self.height()
        if self.is_dark and tema_cobalto_ativo():
            bg, grid, txt_dim, txt_hi = "#101826", "#202a3b", "#9aa8ba", "#9aa8ba"
            green, red, blue = "#22c55e", "#ef4444", "#38bdf8"
            tip_bg, tip_border = "#182233", "#22c55e"
        elif self.is_dark:
            bg, grid, txt_dim, txt_hi = "#1e1e1e", "#333333", "#e7d9b8", "#e7d9b8"
            green, red, blue = "#2ecc71", "#e74c3c", "#3b82f6"
            tip_bg, tip_border = "#252526", "#3b82f6"
        else:
            bg, grid, txt_dim, txt_hi = "#f0f0f0", "#cccccc", "#666666", "#222222"
            green, red, blue = "#27ae60", "#c0392b", "#007acc"
            tip_bg, tip_border = "#ffffff", "#007acc"
        p.fillRect(0, 0, w, h, QColor(bg))
        self._plot_rect = QRectF()
        self._pts = []
        if not self._data:
            return
        anchors, slope, intercept, scale = self._data
        ml, mr, mt, mb = 64, 14, 34, 28
        if self._caption:
            p.save()
            p.setFont(self.font())
            p.setPen(QColor(txt_dim))
            caption_width = max(0, w - ml - 214)
            caption = p.fontMetrics().elidedText(self._caption, Qt.TextElideMode.ElideRight, caption_width)
            p.drawText(ml, 0, caption_width, mt,
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter, caption)
            p.restore()
        iw, ih = w - ml - mr, h - mt - mb
        if not anchors or iw <= 0 or ih <= 0:
            return
        self._plot_rect = QRectF(ml, mt, iw, ih)
        pts = []
        for a in anchors:
            dev_ms = a["offset"] * 1000.0
            ok = bool(a.get("good", False) and a.get("inlier", False))
            pts.append((a["t"], dev_ms, ok, a))
        valid_ys = [y for _x, y, ok, _a in pts if ok]
        if valid_ys:
            valid_min, valid_max = min(valid_ys), max(valid_ys)
            mid = (valid_max + valid_min) / 2
            v_range = max(valid_max - valid_min, 300)
            ymin = mid - max(v_range * 1.5, 500)
            ymax = mid + max(v_range * 1.5, 500)
        else:
            ys = [y for _x, y, _o, _a in pts]
            ymin, ymax = min(ys + [0.0]), max(ys + [0.0])
        pad = max((ymax - ymin) * 0.10, 1.0 if ymax <= ymin else 0.0)
        ymin -= pad
        ymax += pad
        xmin, xmax = self._view_start, self._view_start + self._view_span

        def mx(t):
            return ml + (t - xmin) / (xmax - xmin) * iw

        def my(v):
            y_val = mt + (1 - (v - ymin) / (ymax - ymin)) * ih
            return max(mt, min(mt + ih, y_val))

        fnt = p.font()
        fnt.setPointSize(8)
        p.setFont(fnt)
        y0 = int(my(0))
        for i in range(3):
            v = ymin + (ymax - ymin) * i / 2
            y = int(my(v))
            p.setPen(QPen(QColor(grid), 1, Qt.PenStyle.DashLine))
            p.drawLine(ml, y, ml + iw, y)
            if mt <= y0 <= mt + ih and abs(y - y0) < 14:
                continue
            p.setPen(QPen(QColor(txt_dim), 1))
            lbl_v = (f"{v/1000:+.1f}s" if abs(v) >= 2000
                     else f"{format_milliseconds(v, always_sign=True)} ms")
            p.drawText(4, y + 4, lbl_v)
        if mt <= y0 <= mt + ih:
            p.setPen(QPen(QColor(grid), 1, Qt.PenStyle.DashLine))
            p.drawLine(ml, y0, ml + iw, y0)
            p.setPen(QPen(QColor(txt_dim), 1))
            p.drawText(4, y0 + 4, "0 ms")
        target_step = self._view_span / max(2, int(iw / 110))
        time_steps = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600)
        step = next((value for value in time_steps if value >= target_step),
                    3600 * math.ceil(target_step / 3600))
        t_val = math.ceil(xmin / step) * step
        while t_val <= xmax:
            x = int(mx(t_val))
            p.setPen(QPen(QColor(grid), 1, Qt.PenStyle.DashLine))
            p.drawLine(x, mt, x, mt + ih)
            lbl = self._fmt_t(t_val)
            lw = p.fontMetrics().horizontalAdvance(lbl) + 8
            lx = max(2, min(w - lw - 2, x - lw // 2))
            p.setPen(QPen(QColor(txt_dim), 1))
            p.drawText(lx, h - mb + 8, lw, 16, Qt.AlignmentFlag.AlignCenter, lbl)
            t_val += step
        p.save()
        p.setClipRect(self._plot_rect)
        p.setPen(QPen(QColor(blue), 2))
        valid_pts = [pt for pt in pts if pt[2]]
        if valid_pts:
            pts_sorted = sorted(valid_pts, key=lambda item: item[0])
            first_t, first_v, _, _ = pts_sorted[0]
            if first_t > 0:
                p.drawLine(QPointF(mx(0), my(first_v)), QPointF(mx(first_t), my(first_v)))
            for k in range(len(pts_sorted) - 1):
                t1, v1, _, _ = pts_sorted[k]
                t2, v2, _, _ = pts_sorted[k + 1]
                p.drawLine(QPointF(mx(t1), my(v1)), QPointF(mx(t2), my(v2)))
        else:
            p.drawLine(ml, int(my(0)), ml + iw, int(my(0)))
        p.restore()
        p.save()
        p.setClipRect(self._plot_rect.adjusted(-10, -10, 10, 10))
        self._pts = []
        for i, (t, v, ok, a) in enumerate(pts):
            x, y = mx(t), my(v)
            self._pts.append((x, y, a, ok))
            if not xmin <= t <= xmax:
                continue
            p.setPen(Qt.PenStyle.NoPen)
            glow = QColor(green if ok else red)
            glow.setAlpha(60)
            p.setBrush(glow)
            p.drawEllipse(QPointF(x, y), 8, 8)
            p.setBrush(QColor(green if ok else red))
            p.setPen(QPen(QColor("#ffffff"), 1.5))
            r = 6.5 if i == self._selected else 4.5
            p.drawEllipse(QPointF(x, y), r, r)
            if i == self._selected:
                p.setPen(QPen(QColor(txt_hi), 1.5))
                p.setBrush(Qt.BrushStyle.NoBrush)
                p.drawEllipse(QPointF(x, y), 9.5, 9.5)
        p.restore()
        p.setPen(QPen(QColor(txt_dim), 1))
        good_count = sum(1 for _x, _y, _a, ok in self._pts if ok)
        p.drawText(w - 200, 12, _tr_temporal("temporal2_inliers", "Válidos: {a}/{b}").format(a=good_count, b=len(self._pts)))
        p.drawText(w - 200, 24, _tr_temporal("temporal2_escala_lbl", "Escala: {v}").format(v=f"{scale:.6f}"))
        if (0 <= self._selected < len(self._pts)
                and xmin <= self._pts[self._selected][2]["t"] <= xmax):
            x, y, a, ok = self._pts[self._selected]
            linhas = [
                tr("chart_point_time").format(value0=self._fmt_t(a['t'])),
                tr("chart_point_offset").format(value0=format_milliseconds(a['offset'] * 1000, decimals=1, always_sign=True)),
                tr("chart_point_residual").format(value0=format_milliseconds((a['offset'] - (intercept + slope * a['t'])) * 1000, decimals=1, always_sign=True)),
            ]
            status_txt = _tr_temporal("temporal_status_valido", "Válido") if ok else _tr_temporal("temporal_status_anormal", "Anormal")
            fm = p.fontMetrics()
            line_h = fm.height()
            pad = 8
            todas = linhas + [tr("chart_point_status").format(value0=status_txt)]
            tw = max(fm.horizontalAdvance(t) for t in todas) + pad * 2
            th = line_h * len(todas) + pad * 2
            tx = max(4, min(w - tw - 4, x - tw / 2))
            ty = y - th - 10
            if ty < 4:
                ty = min(h - th - 4, y + 10)
            p.setPen(QPen(QColor(tip_border), 1.5))
            p.setBrush(QColor(tip_bg))
            p.drawRoundedRect(int(tx), int(ty), int(tw), int(th), 8, 8)
            for j, ln in enumerate(linhas):
                p.setPen(QPen(QColor(txt_hi), 1))
                p.drawText(int(tx) + pad, int(ty) + pad + line_h * j + fm.ascent(), ln)
            p.setPen(QPen(QColor(green if ok else red), 1))
            p.drawText(
                int(tx) + pad,
                int(ty) + pad + line_h * len(linhas) + fm.ascent(),
                tr("chart_point_status").format(value0=status_txt)
            )


# ====================== JANELA DE ANÁLISE TEMPORAL ======================
