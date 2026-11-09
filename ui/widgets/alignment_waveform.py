"""Alças de correção sobre o renderizador de waveform existente."""

from dataclasses import dataclass
import math

from PySide6.QtCore import QPointF, QRectF, Qt, Signal
from PySide6.QtGui import QColor, QPen
from PySide6.QtWidgets import QApplication

from ui.widgets.waveform import WaveformWidget
from utils.media_preview_texts import preview_text as _t
from utils.number_format import format_milliseconds


@dataclass(frozen=True)
class WaveformSplice:
    row: int
    time: float
    jump: float
    rendered_end: float | None = None

    @property
    def end(self):
        return self.time + max(0.0, self.jump) if self.rendered_end is None else self.rendered_end

    def end_after(self, delta):
        if not delta:
            return self.end
        duration = max(0.0, self.jump + delta)
        rendered_duration = self.end - self.time
        if rendered_duration < self.jump - 0.001:
            duration = min(duration, rendered_duration)
        return self.time + duration


class AlignmentWaveformWidget(WaveformWidget):
    spliceSelected = Signal(int)
    alignmentStarted = Signal()
    alignmentChanged = Signal(int, float)
    alignmentFinished = Signal(int, float)
    alignmentCancelled = Signal()
    spliceMoveStarted = Signal(int, float, float)
    spliceMoveFinished = Signal(int, float)
    _HANDLE_HEIGHT = 13
    _MIN_SPLICE_GAP = 0.05

    def __init__(self, parent=None, is_dark=True):
        super().__init__(parent, is_dark)
        self._splices = ()
        self._editable_rows = frozenset()
        self._active_row = None
        self._dragged_splice = None
        self._splice_delta = 0.0
        self._moving_splice = False
        self._splice_move_limits = (0.0, 0.0)

    def set_splices(self, splices, editable_rows, active_row):
        state = (splices, editable_rows, active_row)
        if state == (self._splices, self._editable_rows, self._active_row):
            return
        self._splices, self._editable_rows, self._active_row = state
        if self._dragged_splice is not None:
            dragged = self._dragged_splice
            updated = next((point for point in splices if point.row == dragged.row), None)
            if updated is None or updated.jump != dragged.jump or dragged.row not in editable_rows:
                self._finish_drag()
                self.alignmentCancelled.emit()
            else:
                self._dragged_splice = updated
        self.update()

    def _visible_chunks(self):
        splice, delta = self._dragged_splice, self._splice_delta
        if splice is None or not delta:
            return super()._visible_chunks()
        if self._moving_splice:
            projected = self.moved_splice_chunks(splice, delta)
            return [projected.get(chunk["start"], (chunk, False))[0] for chunk in super()._visible_chunks()]

        # Desloca só o trecho após esta emenda até a próxima. As amostras
        # descobertas pelo gesto chegam do renderizador ao aplicar o plano.
        next_time = next((point.time for point in self._splices if point.time > splice.time), self._duration)
        new_end = splice.end_after(delta)
        delta = new_end - splice.end + min(0.0, splice.jump + delta) - min(0.0, splice.jump)
        sections = ((0.0, min(splice.end, new_end), 0.0),
                    (max(splice.end, new_end - delta), min(next_time, next_time - delta), delta),
                    (next_time, self._duration, 0.0))
        chunks = []
        for start, end, offset in sections:
            for chunk in self._chunks.values():
                left = max(start, chunk["start"], self._view_start - offset)
                right = min(end, chunk["end"], self._view_end - offset)
                if left >= right:
                    continue
                step = chunk["step"]
                first = math.floor((left - chunk["start"]) / step)
                last = math.ceil((right - chunk["start"]) / step)
                chunks.append({"start": left + offset, "end": right + offset, "step": step,
                               "peaks": chunk["peaks"][first:last]})
        return sorted(chunks, key=lambda chunk: chunk["start"])

    def moved_splice_chunks(self, splice, delta):
        """Reposiciona picos conhecidos sem ler mídia. Os bins ausentes ficam provisórios."""
        start, end = splice.time, splice.end
        shift = end - start + min(0.0, splice.jump)
        if delta > 0:
            audio = (max(end, start + shift), start + delta + shift, -shift)
        else:
            audio = (end + delta - shift, min(start, end - shift), shift)
        changed_start, changed_end = min(start, start + delta), max(end, end + delta)
        sections = (audio, (start, end, delta))
        projected = {}
        for chunk in self._chunks.values():
            origin, step = chunk["start"], chunk["step"]
            left, right = max(changed_start, origin), min(changed_end, chunk["end"])
            if left >= right:
                continue
            peaks = chunk["peaks"].copy()
            written = 0
            for source_start, source_end, offset in sections:
                for source in self._chunks.values():
                    begin = max(left, max(source_start, source["start"]) + offset)
                    stop = min(right, min(source_end, source["end"]) + offset)
                    if begin >= stop or source["step"] != step:
                        continue
                    first = math.ceil((begin - origin) / step - 1e-7)
                    last = min(len(peaks), math.ceil((stop - origin) / step - 1e-7))
                    source_first = round((origin + first * step - offset - source["start"]) / step)
                    count = min(last - first, len(source["peaks"]) - source_first)
                    if source_first >= 0 and count > 0:
                        peaks[first:first + count] = source["peaks"][source_first:source_first + count]
                        written += count
            bins = round((right - left) / step)
            aligned = all(abs(value / step - round(value / step)) < 1e-6
                          for value in (start, end, delta, left, right))
            projected[origin] = ({**chunk, "peaks": peaks}, aligned and written == bins)
        return projected

    def replace_peak_range(self, origin, result):
        chunk = self._chunks.get(origin)
        if chunk is None:
            return
        first = round((result["start"] - origin) / chunk["step"])
        peaks = chunk["peaks"].copy()
        count = min(len(result["peaks"]), len(peaks) - first)
        peaks[first:first + count] = result["peaks"][:count]
        self.add_chunk({**chunk, "peaks": peaks})

    def _draw(self, painter):
        super()._draw(painter)
        rect = self._plot_rect()
        painter.save()
        painter.setClipRect(rect)
        for point in self._splices:
            dragged = point == self._dragged_splice
            delta = self._splice_delta if dragged else 0.0
            movement = delta if self._moving_splice else 0.0
            correction = delta - movement
            jump = point.jump + correction
            left = self._x_at(point.time + movement)
            right = self._x_at(point.end_after(correction) + movement)
            if right < rect.left() or left > rect.right():
                continue
            active = dragged or point.row == self._active_row
            color = QColor("#ff6666" if self.is_dark else "#a71e2b")
            if right > left:
                shade = QColor(color)
                shade.setAlpha(72 if active else 46)
                painter.fillRect(QRectF(left, rect.top(), right - left, rect.height()), shade)
            painter.setPen(QPen(color, 2 if active else 1))
            for x in {left, right}:
                painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            if point.row in self._editable_rows:
                painter.fillRect(QRectF(right - 5, rect.top() + 2, 10, 7), color)
            label = f"{format_milliseconds(jump * 1000, always_sign=True)} ms"
            x = max(rect.left() + 2, min(left + 4, rect.right() - painter.fontMetrics().horizontalAdvance(label) - 3))
            painter.drawText(QPointF(x, rect.bottom() - 5), label)
        painter.restore()

    def _splice_at(self, position):
        rect = self._plot_rect()
        if self._loop_enabled or not rect.contains(position):
            return None
        x = position.x()
        near_top = position.y() <= rect.top() + self._HANDLE_HEIGHT
        hits = []
        for point in self._splices:
            if point.row not in self._editable_rows or point.end < self._view_start or point.time > self._view_end:
                continue
            left, right = self._x_at(point.time), self._x_at(point.end)
            distance = max(left - x, x - right, 0.0)
            if distance <= 6:
                moving = not (near_top and abs(x - right) <= 6)
                hits.append((point, moving, distance if moving else abs(x - right)))
        if hits:
            point, moving, _ = min(hits, key=lambda hit: (hit[1], hit[2], hit[0].row != self._active_row))
            return point, moving
        return None

    def _update_pointer(self, position):
        hit = self._splice_at(position)
        if hit is not None:
            _, moving = hit
            self.setCursor(Qt.CursorShape.OpenHandCursor if moving else Qt.CursorShape.SizeHorCursor)
            self.setToolTip(_t("wave_splice_move_tip" if moving else "wave_splice_handle_tip"))
        else:
            self.setToolTip(_t("loop_tip" if self._loop_enabled else "wave_alignment_tip"))
            super()._update_pointer(position)

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            hit = self._splice_at(event.position())
            if hit is not None:
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._wheel_enabled = True
                self._dragged_splice, self._moving_splice = hit
                self._press_position = event.position()
                self._pan_span = self._span()
                self._drag_mode = "alignment_pending"
                self.setCursor(Qt.CursorShape.ClosedHandCursor if self._moving_splice else Qt.CursorShape.SizeHorCursor)
                event.accept()
                return
        super().mousePressEvent(event)

    def _neighbor_limits(self):
        splice = self._dragged_splice
        index = self._splices.index(splice)
        previous_end = self._splices[index - 1].end if index else 0.0
        next_time = self._splices[index + 1].time if index + 1 < len(self._splices) else self._duration
        return (min(0.0, previous_end + self._MIN_SPLICE_GAP - splice.time),
                max(0.0, next_time - self._MIN_SPLICE_GAP - splice.end))

    def set_splice_move_limits(self, lower, upper):
        self._splice_move_limits = lower, upper

    def _alignment_at(self, x):
        delta = (x - self._press_position.x()) / self._plot_rect().width() * self._pan_span
        delta = round(delta * 1000.0) / 1000.0
        if self._moving_splice:
            lower, upper = self._neighbor_limits()
            lower = max(self._splice_move_limits[0], math.ceil(lower * 1000.0) / 1000.0)
            upper = min(self._splice_move_limits[1], math.floor(upper * 1000.0) / 1000.0)
            delta = min(max(delta, lower), upper)
        return delta

    def mouseMoveEvent(self, event):
        if self._drag_mode == "alignment_pending":
            if abs(event.position().x() - self._press_position.x()) >= QApplication.startDragDistance():
                self._drag_mode = "alignment"
                self.alignmentStarted.emit()
                if self._moving_splice:
                    self._splice_move_limits = self._neighbor_limits()
                    self.spliceMoveStarted.emit(self._dragged_splice.row, *self._splice_move_limits)
        if self._drag_mode == "alignment":
            self._splice_delta = self._alignment_at(event.position().x())
            self._envelope_key = None
            if not self._moving_splice:
                self.alignmentChanged.emit(self._dragged_splice.row, self._splice_delta)
            self.update()
        elif self._drag_mode != "alignment_pending":
            super().mouseMoveEvent(event)
            return
        event.accept()

    def _finish_drag(self):
        self._drag_mode = None
        self._dragged_splice = None
        self._splice_delta = 0.0
        self._moving_splice = False
        self._envelope_key = None
        self.update()

    def mouseReleaseEvent(self, event):
        if self._drag_mode not in ("alignment", "alignment_pending"):
            super().mouseReleaseEvent(event)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        row = self._dragged_splice.row
        dragging = self._drag_mode == "alignment"
        finished = self.spliceMoveFinished if self._moving_splice else self.alignmentFinished
        delta = self._alignment_at(event.position().x()) if dragging else 0.0
        self._finish_drag()
        if dragging:
            finished.emit(row, delta)
        else:
            self.spliceSelected.emit(row)
        self._update_pointer(event.position())
        event.accept()
