"""Alças de correção sobre o renderizador de waveform existente."""

from dataclasses import dataclass
import math

from PySide6.QtCore import QEvent, QPointF, QRectF, Qt, QTimer, Signal
from PySide6.QtGui import QColor, QPainter, QPainterPath, QPen
from PySide6.QtWidgets import QApplication

from ui.styles import audio_move_color
from ui.widgets.preview_controls import draw_preview_symbol, move_audio_cursor
from ui.widgets.tooltips import show_preview_tooltip
from ui.widgets.waveform import WaveformWidget
from utils.media_preview_texts import preview_text as _t
from utils.number_format import format_milliseconds


@dataclass(frozen=True)
class WaveformSplice:
    row: int
    time: float
    jump: float
    rendered_end: float | None = None
    audio_fill: bool = False
    checkpoint_label: str = ""
    silent_fill: bool = False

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
    editGestureChanged = Signal(bool)
    alignmentFinished = Signal(int, float)
    alignmentResetRequested = Signal(int)
    spliceMoveResetRequested = Signal(int)
    spliceMoveStarted = Signal(int, float, float)
    spliceMoveFinished = Signal(int, float)
    _SPLICE_HIT_MARGIN = 6
    _MIN_SPLICE_GAP = 0.05
    _ALIGNMENT_PENDING_MODES = ("alignment_pending", "interval_alignment_pending")
    _ALIGNMENT_MODES = ("alignment", *_ALIGNMENT_PENDING_MODES)

    def __init__(self, parent=None, is_dark=True, *, snap_splice_move=None, splice_move_prefix=None,
                 loading_text_key="wave_loading"):
        super().__init__(parent, is_dark, loading_text_key=loading_text_key)
        self._snap_splice_move = snap_splice_move
        self._splice_move_prefix = splice_move_prefix
        self._splices = ()
        self._editable_rows = frozenset()
        self._active_row = None
        self._dragged_splice = None
        self._splice_delta = 0.0
        self._moving_splice = False
        self._resized_before_drag = False
        self._splice_move_limits = (0.0, 0.0)
        self._splice_references = {}
        self._splice_drag_reference = None
        self._alignment_preview_handlers = None
        self._splice_move_preview = None
        self._alignment_uses_plan = False
        self._locked_pause = None
        self._pending_peak_ranges = {}
        self._local_peaks = None
        self._splice_geometry_before_edit = None
        self._audio_move_marks = ((), (), ())
        self._audio_move_enabled = False
        self._audio_move_handlers = None
        self._audio_move_width = 0.
        self._audio_move_feedback = ""
        self._audio_move_display_snapshot = ()
        self._audio_move_cursor = None

    def set_theme(self, is_dark):
        self.is_dark = is_dark
        self._refresh_audio_move_cursor()
        self.update()

    def _refresh_audio_move_cursor(self):
        self._audio_move_cursor = None
        if self.cursor().shape() == Qt.CursorShape.BitmapCursor:
            self._set_audio_move_cursor()

    def _set_audio_move_cursor(self):
        if self._audio_move_cursor is None:
            colors = self._theme_palette()
            outline = colors["plot"] if self.is_dark else colors["text"]
            self._audio_move_cursor = move_audio_cursor("#ffffff", outline, self.devicePixelRatioF())
        self.setCursor(self._audio_move_cursor)

    def set_audio_move_handlers(self, begin, update, finish):
        self._audio_move_handlers = begin, update, finish

    def set_alignment_preview_handlers(self, update, clear, *, move=None):
        self._alignment_preview_handlers = update, clear
        self._splice_move_preview = move

    def set_audio_move_enabled(self, enabled):
        self._audio_move_enabled = enabled
        if not enabled:
            self.cancel_audio_move()
        self._update_pointer(QPointF(self.mapFromGlobal(self.cursor().pos())))

    def _can_start_audio_move(self, point):
        return (self._audio_move_enabled and self._audio_move_handlers is not None
                and self._plot_rect().contains(point) and not self._over_needle_head(point)
                and not self._over_needle(point)
                and not (self._loop_enabled and self._loop_part_at(point) is not None))

    def _audio_move_active(self):
        return getattr(self, "_drag_mode", None) in ("audio_move_pending", "audio_move")

    def cancel_audio_move(self):
        if not self._audio_move_active():
            return False
        self._finish_audio_move(commit=False)
        return True

    def cancel_drag(self):
        if self._drag_mode not in self._ALIGNMENT_MODES:
            return self.cancel_audio_move()
        self._finish_drag()
        self._update_pointer(QPointF(self.mapFromGlobal(self.cursor().pos())))
        return True

    def _finish_audio_move(self, *, commit):
        self._drag_mode = None
        self._audio_move_feedback = ""
        try:
            self._audio_move_handlers[2](commit)
        finally:
            self._audio_move_display_snapshot = ()
            self._envelope_key = None
            self.editGestureChanged.emit(False)
            self.update()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and self.cancel_drag():
            event.accept()
            return
        super().keyPressEvent(event)

    def remember_splices_before_edit(self):
        # A perda de foco pode confirmar a célula antes de entregar o clique à onda.
        self._splice_geometry_before_edit = (self._splices, self.visible_range(), self._plot_rect())
        QTimer.singleShot(0, self, self._clear_splice_geometry_before_edit)

    def _clear_splice_geometry_before_edit(self):
        self._splice_geometry_before_edit = None

    def _audio_fill_pending(self, splice, movement=0.0):
        return splice.audio_fill and (bool(movement) or any(
            left < splice.end and splice.time < right for left, right in self._pending_peak_ranges.values()))

    def pending_audio_fills(self):
        return [splice for splice in self._splices if self._audio_fill_pending(splice)]

    def set_pending_peak_ranges(self, ranges):
        if self._pending_peak_ranges != ranges:
            self._pending_peak_ranges = dict(ranges)
            self._envelope_key = None
            self.update()

    def set_local_peaks(self, chunk):
        if chunk is not None or self._local_peaks is not None:
            self._local_peaks = self._peak_chunk(chunk) if chunk is not None else None
            self._peaks_changed()

    def clear_chunks(self):
        self._audio_move_display_snapshot = ()
        self._local_peaks = None
        super().clear_chunks()

    def set_splices(self, splices, editable_rows, active_row):
        state = (splices, editable_rows, active_row)
        if state == (self._splices, self._editable_rows, self._active_row):
            return
        self._splices, self._editable_rows, self._active_row = state
        if self._dragged_splice is not None and not self._alignment_uses_plan:
            dragged = self._dragged_splice
            updated = next((point for point in splices if point.row == dragged.row), None)
            if updated is None or updated.jump != dragged.jump or dragged.row not in editable_rows:
                self._finish_drag()
            else:
                self._dragged_splice = updated
        self.update()

    def clear_splice_references(self):
        self._splice_references.clear()
        self.update()

    def _visible_chunks(self):
        chunks = self._projected_chunks()
        for splice in self._splices:
            movement = (self._splice_delta if self._moving_splice and not self._alignment_uses_plan
                        and splice == self._dragged_splice else 0.)
            if self._audio_fill_pending(splice, movement):
                left, right = splice.time + movement, splice.end + movement
                visible = []
                for chunk in chunks:
                    start, end, step = chunk["start"], chunk["end"], chunk["step"]
                    if chunk is self._local_peaks or end <= left or start >= right:
                        visible.append(chunk)
                        continue
                    if start < left:
                        count = math.floor((left - start) / step + 1e-7)
                        if count:
                            visible.append({**chunk, "end": start + count * step, "peaks": chunk["peaks"][:count]})
                    if right < end:
                        first = math.ceil((right - start) / step - 1e-7)
                        if first < len(chunk["peaks"]):
                            visible.append({**chunk, "start": start + first * step, "peaks": chunk["peaks"][first:]})
                chunks = visible
        return chunks

    def _display_chunks(self, chunks):
        """Durante o arraste, conserva apenas uma imagem provisória nas lacunas.

        Os leitores e o cache continuam usando exclusivamente _visible_chunks;
        picos antigos nunca passam a ser dados confirmados do novo plano.
        """
        if not self._audio_move_active() or not self._audio_move_display_snapshot:
            # Não desenhe picos de visão geral durante um gesto que projeta
            # o áudio antigo para outra posição ou em uma região pendente.
            if self._dragged_splice is not None or self._pending_peak_ranges:
                return chunks
            return super()._display_chunks(chunks)
        gaps = self._missing_ranges(chunks)
        if not gaps:
            return chunks
        provisional = []
        for chunk in self._audio_move_display_snapshot:
            step = chunk["step"]
            for left, right in gaps:
                start = max(0, math.ceil((left - chunk["start"]) / step - 1e-7))
                end = min(len(chunk["peaks"]), math.floor((right - chunk["start"]) / step + 1e-7))
                if start < end:
                    provisional.append({**chunk, "start": chunk["start"] + start * step,
                                        "end": min(chunk["end"], chunk["start"] + end * step),
                                        "peaks": chunk["peaks"][start:end]})
        return sorted([*chunks, *provisional], key=lambda chunk: chunk["start"])

    @staticmethod
    def _without_pending_peaks(chunk, pending):
        if pending is None:
            return [chunk]
        start, end, step = chunk["start"], chunk["end"], chunk["step"]
        left, right = pending
        if end <= left or right <= start:
            return [chunk]
        chunks = []
        if start < left:
            count = round((left - start) / step)
            chunks.append({**chunk, "end": left, "peaks": chunk["peaks"][:count]})
        if right < end:
            first = round((right - start) / step)
            chunks.append({**chunk, "start": right, "peaks": chunk["peaks"][first:]})
        return chunks

    def _projected_chunks(self):
        splice, delta = self._dragged_splice, self._splice_delta
        chunks = [visible for chunk in super()._visible_chunks()
                  for visible in self._without_pending_peaks(
                      chunk, self._pending_peak_ranges.get(chunk["start"]))]
        local = self._local_peaks
        if local is not None and local["start"] < self._view_end and self._view_start < local["end"]:
            interval = local["start"], local["end"]
            chunks = [visible for chunk in chunks
                      for visible in self._without_pending_peaks(chunk, interval)]
            chunks.append(local)
            chunks.sort(key=lambda chunk: chunk["start"])
        if splice is None or not delta or self._alignment_uses_plan:
            return chunks
        if self._splice_move_prefix is not None:
            prefix = self._splice_move_prefix(splice, delta) if self._moving_splice else splice.time
            valid = []
            for chunk in chunks:
                start, end, step = chunk["start"], chunk["end"], chunk["step"]
                if end <= prefix:
                    valid.append(chunk)
                elif start < prefix:
                    count = math.floor((prefix - start) / step)
                    if count:
                        valid.append({**chunk, "end": start + count * step, "peaks": chunk["peaks"][:count]})
            return valid
        # Desloca só o trecho após esta emenda até a próxima. As amostras
        # descobertas pelo gesto chegam do renderizador ao aplicar o plano.
        next_time = next((point.time for point in self._splices if point.time > splice.time), self._duration)
        new_end = splice.end_after(delta)
        delta = new_end - splice.end + min(0.0, splice.jump + delta) - min(0.0, splice.jump)
        sections = ((0.0, min(splice.end, new_end), 0.0),
                    (max(splice.end, new_end - delta), min(next_time, next_time - delta), delta),
                    (next_time, self._duration, 0.0))
        return sorted(self._slice_peaks(self._chunks.values(), sections, self._view_start, self._view_end),
                      key=lambda chunk: chunk["start"])

    @staticmethod
    def _slice_peaks(chunks, sections, view_start, view_end):
        for start, end, offset in sections:
            left = max(start, view_start - offset)
            right = min(end, view_end - offset)
            if left >= right:
                continue
            for chunk in chunks:
                origin, step = chunk["start"], chunk["step"]
                if chunk["end"] <= left or origin >= right:
                    continue
                first = max(0, math.ceil((left - origin) / step - 1e-7))
                last = math.ceil((min(right, chunk["end"]) - origin) / step - 1e-7)
                if first < last:
                    yield {"start": origin + first * step + offset,
                           "end": min(right, origin + last * step) + offset,
                           "step": step, "peaks": chunk["peaks"][first:last]}

    def _visible_peak_detail(self):
        if ((self._dragged_splice is None or self._alignment_uses_plan)
                and not self._pending_peak_ranges):
            return super()._visible_peak_detail()

    def set_audio_move_marks(self, marks):
        if marks != self._audio_move_marks:
            self._audio_move_marks = marks
            self.update()

    def _draw_envelopes(self, painter, rect, envelopes, color):
        self._draw_base_envelopes(painter, rect, envelopes, color)
        moved, silence, _ = self._audio_move_marks
        if not moved and not silence:
            return
        painter.save()
        tint = audio_move_color(self.is_dark)
        for ranges in (moved, silence):
            path = QPainterPath()
            path.setFillRule(Qt.FillRule.WindingFill)
            for start, end in ranges:
                left, right = max(rect.left(), self._x_at(start)), min(rect.right(), self._x_at(end))
                if right > left:
                    path.addRect(QRectF(left, rect.top(), right-left, rect.height()))
            if path.isEmpty():
                continue
            painter.save()
            painter.setClipPath(path, Qt.ClipOperation.IntersectClip)
            if ranges is moved:
                super()._draw_envelopes(painter, rect, envelopes, QColor(tint))
            else:
                painter.setPen(QPen(QColor(tint), 1))
                painter.drawLine(QPointF(rect.left(), rect.center().y()), QPointF(rect.right(), rect.center().y()))
            painter.restore()
        painter.restore()

    def _draw_base_envelopes(self, painter, rect, envelopes, color):
        fills = QPainterPath()
        silence = QPainterPath()
        silence.setFillRule(Qt.FillRule.WindingFill)
        for point in self._splices:
            start, end, jump = self._splice_interval(point)
            if jump > 0 and end > start and end > self._view_start and start < self._view_end:
                left = max(rect.left(), self._x_at(start))
                right = min(rect.right(), self._x_at(end))
                if point.silent_fill and self._splice_move_prefix is not None:
                    continue
                path = silence if point.silent_fill else fills
                path.addRect(QRectF(left, rect.top(), right - left, rect.height()))

        if self._dragged_splice is not None and not self._alignment_uses_plan:
            fills = QPainterPath()
        if fills.isEmpty() and silence.isEmpty():
            super()._draw_envelopes(painter, rect, envelopes, color)
            return

        plot = QPainterPath()
        plot.addRect(rect)
        painter.save()
        painter.setClipPath(plot.subtracted(fills.united(silence)), Qt.ClipOperation.IntersectClip)
        super()._draw_envelopes(painter, rect, envelopes, color)
        painter.restore()
        if not fills.isEmpty():
            painter.save()
            painter.setClipPath(fills.subtracted(silence), Qt.ClipOperation.IntersectClip)
            fill_color = QColor("#edba81" if self.is_dark else "#89501e")
            super()._draw_envelopes(painter, rect, envelopes, fill_color)
            painter.restore()
        if not silence.isEmpty():
            # O silêncio do plano prevalece sobre picos provisórios ou de outra resolução.
            painter.save()
            painter.setClipPath(silence, Qt.ClipOperation.IntersectClip)
            painter.setPen(QPen(color, 0))
            y = rect.center().y()
            painter.drawLine(QPointF(rect.left(), y), QPointF(rect.right(), y))
            painter.restore()

    def _splice_interval(self, point):
        if self._alignment_uses_plan:
            return point.time, point.end, point.jump
        dragged = point == self._dragged_splice
        delta = self._splice_delta if dragged else 0.0
        movement = delta if self._moving_splice else 0.0
        correction = delta - movement
        end = point.end_after(correction) + movement
        reference = self._splice_drag_reference
        if reference is not None and dragged and not self._moving_splice:
            reference_end, reference_jump = reference
            if correction == reference_jump - point.jump:
                end = reference_end
        return point.time + movement, end, point.jump + correction

    def _draw(self, painter):
        super()._draw(painter)
        if self._audio_move_feedback:
            plot = self._plot_rect()
            feedback = self._audio_move_feedback
            width = min(plot.width(), painter.fontMetrics().horizontalAdvance(feedback) + 16)
            area = QRectF(plot.center().x() - width / 2, plot.top() + 5, width, 22)
            painter.save()
            painter.fillRect(area, self.palette().base())
            painter.setPen(self.palette().text().color())
            painter.drawText(area, Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                             feedback)
            painter.restore()
        rect = self._plot_rect()
        painter.save()
        painter.setClipRect(rect)
        for point in self._splices:
            dragged = point == self._dragged_splice
            if self._alignment_uses_plan:
                dragged = point.row == self._dragged_splice.row
            start, end, jump = self._splice_interval(point)
            left = self._x_at(start)
            right = self._x_at(end)
            if right < rect.left() or left > rect.right():
                continue
            active = dragged or point.row == self._active_row
            color = QColor("#ff6666" if self.is_dark else "#a71e2b")
            snapped = dragged and self._locked_pause is not None
            if right > left:
                shade = QColor(color)
                shade.setAlpha(110 if snapped else 72 if active else 46)
                painter.fillRect(QRectF(left, rect.top(), right - left, rect.height()), shade)
            painter.setPen(QPen(color, 2.0 if snapped else 1.0, Qt.PenStyle.DashLine))
            for x in {left, right}:
                painter.drawLine(QPointF(x, rect.top()), QPointF(x, rect.bottom()))
            handle_y = rect.top() + 6
            if point.row in self._editable_rows:
                self._draw_round_handle(painter, QPointF(left, handle_y))
            painter.setPen(color)
            painter.drawText(*self._correction_label(painter, rect, left, jump))
            if point.checkpoint_label:
                metrics = painter.fontMetrics()
                anchor = left + self.HANDLE_RADIUS + 2
                x = self._splice_label_x(rect, anchor, metrics.horizontalAdvance(point.checkpoint_label))
                baseline = handle_y + metrics.ascent() - metrics.height() / 2
                painter.drawText(QPointF(x, baseline), point.checkpoint_label)
            if right > left and self._audio_fill_pending(point, start - point.time):
                metrics = painter.fontMetrics()
                start = max(left, rect.left()) + 3
                width = max(0, int(min(right, rect.right()) - start - 3))
                status = metrics.elidedText(_t("wave_splice_fill_pending"), Qt.TextElideMode.ElideRight, width)
                painter.drawText(QPointF(start, rect.top() + metrics.height() + 8), status)
        # A mesma geometria é usada para pintura e tooltip.
        for area, tint, key, duration in self._scissor_badges(rect):
            painter.save()
            try:
                painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                stroke = min(1.5, area.width() / 8)
                painter.setPen(QPen(QColor(tint), stroke))
                painter.setBrush(QColor(self._theme_palette()["plot"]))
                inset = stroke / 2
                painter.drawEllipse(area.adjusted(inset, inset, -inset, -inset))
                padding = area.width() * 3 / 22
                draw_preview_symbol(painter, "scissors", tint,
                                    area.adjusted(padding, padding, -padding, -padding))
            finally:
                painter.restore()
        painter.restore()

    def _audio_move_cut_rect(self, plot, time, *, upper=False):
        """Mantém o centro da waveform livre e reserva espaço para as alças e valores."""
        x = self._x_at(time)
        if not plot.left() <= x <= plot.right():
            return None
        half_height = plot.height() / 2
        if upper:
            margin = min(6 + self.HANDLE_RADIUS + 3, half_height * .65)
        else:
            margin = min(8 + self.fontMetrics().ascent(), half_height * .65)
        side = min(22., plot.width(), half_height - margin - min(1., half_height * .1))
        if side <= 0:
            return None
        half = side / 2
        x = max(plot.left() + half, min(x, plot.right() - half))
        top = plot.top() + margin if upper else plot.bottom() - margin - side
        return QRectF(x - half, top, side, side)

    def _scissor_badges(self, plot):
        """Usa duas alturas quando as duas modalidades estiverem visíveis."""
        cuts = [(time, duration) for time, duration in self._audio_move_marks[2]
                if plot.left() <= self._x_at(time) <= plot.right()]
        corrections = [(time, -jump) for time, _, jump in map(self._splice_interval, self._splices)
                       if jump < 0 and plot.left() <= self._x_at(time) <= plot.right()]
        result = []
        for marks, tint, key, upper in (
            (cuts, audio_move_color(self.is_dark), "move_audio_cut_tip", False),
            (corrections, self._palette()["wave"], "correction_negative_tip", bool(cuts)),
        ):
            areas = [(self._audio_move_cut_rect(plot, time, upper=upper), duration)
                     for time, duration in sorted(marks)]
            groups = []
            for area, duration in areas:
                if area is None:
                    continue
                if groups and area.left() < groups[-1][-1][0].right() + 4:
                    groups[-1].append((area, duration))
                else:
                    groups.append([(area, duration)])
            for index, group in enumerate(groups):
                if len(group) == 1:
                    area, duration = group[0]
                    result.append((area, tint, key, duration))
                    continue
                # Tesouras da mesma modalidade próximas dividem a própria linha.
                left = plot.left() if index == 0 else (groups[index - 1][-1][0].right() + group[0][0].left()) / 2
                right = plot.right() if index + 1 == len(groups) else (group[-1][0].right() + groups[index + 1][0][0].left()) / 2
                count = len(group)
                side = min(group[0][0].width(), (right - left) / count)
                gap = min(4., (right - left - count * side) / (count - 1))
                width = count * side + (count - 1) * gap
                center = sum(area.center().x() for area, _ in group) / count
                start = max(left, min(center - width / 2, right - width))
                for offset, (area, duration) in enumerate(group):
                    area = QRectF(start + offset * (side + gap), area.center().y() - side / 2, side, side)
                    result.append((area, tint, key, duration))
        return result

    @staticmethod
    def _splice_label_x(rect, left, width):
        return max(rect.left() + 2, min(left + 4, rect.right() - width - 3))

    def _correction_label(self, painter, rect, left, jump):
        label = f"{format_milliseconds(jump * 1000, always_sign=True)} ms"
        width = painter.fontMetrics().horizontalAdvance(label)
        x = self._splice_label_x(rect, left, width)
        return QPointF(x, rect.bottom() - 5), label

    def _draw_initial_delay(self, painter, rect, colors):
        if not self._initial_delay_text:
            return
        labels = QPainterPath()
        labels.setFillRule(Qt.FillRule.WindingFill)
        metrics = painter.fontMetrics()
        for point in self._splices:
            start, end, jump = self._splice_interval(point)
            left = self._x_at(start)
            if self._x_at(end) < rect.left() or left > rect.right():
                continue
            position, label = self._correction_label(painter, rect, left, jump)
            bounds = QRectF(position.x(), position.y() - metrics.ascent(),
                            metrics.horizontalAdvance(label), metrics.height())
            labels.addRect(bounds.adjusted(-2, -1, 2, 1))
        clip = QPainterPath()
        clip.addRect(rect)
        painter.save()
        try:
            painter.setClipPath(clip.subtracted(labels), Qt.ClipOperation.IntersectClip)
            super()._draw_initial_delay(painter, rect, colors)
        finally:
            painter.restore()

    def _splice_left_handle(self, point, position, *, center=None):
        if center is None:
            center = QPointF(self._x_at(point.time), self._plot_rect().top() + 6)
        radius = self.HANDLE_RADIUS + 1
        if math.hypot(position.x() - center.x(), position.y() - center.y()) <= radius:
            return QRectF(center.x() - radius, center.y() - radius, 2 * radius, 2 * radius)
        return None

    def _splice_at(self, position, *, geometry=None, move_single=False):
        splices, (start, end), rect = geometry or (self._splices, self.visible_range(), self._plot_rect())
        if self._loop_enabled or not rect.contains(position):
            return None
        x = position.x()
        scale = rect.width() / max(1e-9, end - start)
        margin = self._SPLICE_HIT_MARGIN
        hits = []
        for point in splices:
            if point.row not in self._editable_rows or point.end < start or point.time > end:
                continue
            left = rect.left() + (point.time - start) * scale
            right = rect.left() + (point.end - start) * scale
            distance = max(left - x, x - right, 0.0)
            if distance <= margin:
                over_left_handle = self._splice_left_handle(
                    point, position, center=QPointF(left, rect.top() + 6)) is not None
                # Em uma agulha única, a bolinha move a quebra e a haste ajusta a correção.
                moving = over_left_handle or (move_single if right <= left else abs(x - right) > margin)
                hits.append((point, moving, distance if moving else abs(x - right)))
        if hits:
            point, moving, _ = min(hits, key=lambda hit: (hit[1], hit[2], hit[0].row != self._active_row))
            return point, moving
        return None

    def _interval_splice_at(self, position):
        if (not self._editable_rows or self._audio_move_enabled or self._loop_enabled
                or not self._plot_rect().contains(position) or self._over_needle(position)):
            return None
        time = self._time_at(position.x())
        splice = max((point for point in self._splices if point.time <= time),
                     key=lambda point: point.time, default=None)
        return splice if splice is not None and splice.row in self._editable_rows else None

    def _update_pointer(self, position):
        hit = self._splice_at(position, move_single=bool(
            QApplication.keyboardModifiers() & Qt.KeyboardModifier.ControlModifier))
        if hit is not None:
            point, moving = hit
            if moving:
                self._clear_resize_hover()
                self.setCursor(Qt.CursorShape.OpenHandCursor)
            else:
                self._wait_for_resize_hover(("checkpoint", point.row), position)
        elif self._can_start_audio_move(position) or self._interval_splice_at(position) is not None:
            self._clear_resize_hover()
            self._set_audio_move_cursor()
        else:
            super()._update_pointer(position)

    def event(self, event):
        if event.type() == QEvent.Type.DevicePixelRatioChange:
            self._refresh_audio_move_cursor()
        if (event.type() == QEvent.Type.ShortcutOverride and event.key() == Qt.Key.Key_Escape
                and (self._audio_move_active() or self._drag_mode in self._ALIGNMENT_MODES)):
            event.accept()
            return True
        if event.type() in (QEvent.Type.Hide, QEvent.Type.WindowDeactivate, QEvent.Type.UngrabMouse):
            self.cancel_audio_move()
            if getattr(self, "_alignment_uses_plan", False):
                self.cancel_drag()
        if event.type() == QEvent.Type.ToolTip and self._drag_mode is None:
            position = QPointF(event.pos())
            plot = self._plot_rect()
            for area, _tint, key, duration in self._scissor_badges(plot):
                if area.contains(position):
                    correction = key == "correction_negative_tip"
                    value = -duration if correction else duration
                    show_preview_tooltip(event.globalPos(), _t(key,
                        duration=format_milliseconds(value * 1000, always_sign=correction)), self, area.toAlignedRect())
                    event.accept()
                    return True
            hit = self._splice_at(position)
            if hit is not None:
                point, moving = hit
                handle = self._splice_left_handle(point, position)
                if handle is not None:
                    show_preview_tooltip(
                        event.globalPos(), self.format_time(point.time), self, handle.toAlignedRect(),
                    )
                    event.accept()
                    return True
                if not moving or point.end > point.time:
                    if moving and self._audio_fill_pending(point):
                        key = "wave_splice_fill_pending"
                    else:
                        key = ("wave_splice_move_tip" if moving else
                               "wave_splice_single_handle_tip" if point.jump < 0 and point.end <= point.time else
                               "wave_splice_handle_tip")
                    plot = self._plot_rect()
                    left, right = self._x_at(point.time), self._x_at(point.end)
                    margin = self._SPLICE_HIT_MARGIN
                    start = left - margin if moving else right - margin
                    end = right - margin if moving and position.x() < right - margin else right + margin
                    area = QRectF(start, plot.top(), end - start, plot.height()).intersected(plot)
                    show_preview_tooltip(event.globalPos(), _t(key), self, area.toAlignedRect())
                    event.accept()
                    return True
        return super().event(event)

    def mousePressEvent(self, event):
        if (event.button() == Qt.MouseButton.LeftButton
                and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            geometry = self._splice_geometry_before_edit
            move_single = bool(event.modifiers() & Qt.KeyboardModifier.ControlModifier)
            hit = self._splice_at(event.position(), geometry=geometry, move_single=move_single)
            if hit is None and geometry is not None:
                hit = self._splice_at(event.position(), move_single=move_single)
            self._clear_splice_geometry_before_edit()
            if hit is not None:
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._clear_splice_geometry_before_edit()
                point, moving = hit
                current = next((splice for splice in self._splices if splice.row == point.row), None)
                if current is None or current.row not in self._editable_rows:
                    super().mousePressEvent(event)
                    return
                self._set_wheel_enabled(True)
                self._dragged_splice, self._moving_splice = current, moving
                self._resized_before_drag = not math.isclose(point.end, current.end, rel_tol=0.0, abs_tol=1e-6)
                self._press_position = event.position()
                self._pan_span = self._span()
                self._drag_mode = "alignment_pending"
                self.setCursor(Qt.CursorShape.ClosedHandCursor if self._moving_splice else Qt.CursorShape.SplitHCursor)
                event.accept()
                return
            if self._can_start_audio_move(event.position()):
                self.setFocus(Qt.FocusReason.MouseFocusReason)
                self._set_wheel_enabled(True)
                if self._audio_move_handlers[0](self._time_at(event.position().x())):
                    self._press_position = event.position()
                    self._pan_span = self._span()
                    self._audio_move_width = self._plot_rect().width()
                    self._audio_move_display_snapshot = tuple(self._visible_chunks())
                    self._drag_mode = "audio_move_pending"
                    self._set_audio_move_cursor()
                event.accept()
                return
        super().mousePressEvent(event)
        if event.button() == Qt.MouseButton.LeftButton and self._drag_mode == "pending":
            point = self._interval_splice_at(event.position())
            if point is not None:
                self._dragged_splice = point
                self._drag_mode = "interval_alignment_pending"
                self._set_audio_move_cursor()

    def mouseDoubleClickEvent(self, event):
        button = event.button()
        if (button == Qt.MouseButton.RightButton
                or button == Qt.MouseButton.LeftButton
                and not event.modifiers() & Qt.KeyboardModifier.ShiftModifier):
            hit = self._splice_at(event.position())
            if hit is not None:
                point, _ = hit
                if (point.end > point.time
                        and self._x_at(point.time) <= event.position().x() <= self._x_at(point.end)):
                    if button == Qt.MouseButton.LeftButton:
                        self._finish_drag()
                        self.spliceMoveResetRequested.emit(point.row)
                        self._update_pointer(event.position())
                    else:
                        self.alignmentResetRequested.emit(point.row)
                    event.accept()
                    return
        super().mouseDoubleClickEvent(event)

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
        pixels = x - self._press_position.x()
        delta = pixels / self._plot_rect().width() * self._pan_span
        if not self._moving_splice:
            splice = self._dragged_splice
            reference, jump = self._splice_drag_reference
            reference_x = self._x_at(reference)
            # A duração renderizada do preenchimento pode diferir da correção.
            edge_x = self._x_at(splice.end)
            projected = edge_x + pixels
            grabbed_edge = abs(self._press_position.x() - edge_x) <= self._SPLICE_HIT_MARGIN
            if (abs(projected - reference_x) <= 1.0
                    or grabbed_edge and not self._resized_before_drag and abs(x - reference_x) <= 1.0):
                return jump - splice.jump
        delta = round(delta * 1000.0) / 1000.0
        if self._moving_splice:
            lower = math.ceil(self._splice_move_limits[0] * 1000.0 - 1e-7) / 1000.0
            upper = math.floor(self._splice_move_limits[1] * 1000.0 + 1e-7) / 1000.0
            delta = min(max(delta, lower), upper)
            if self._snap_splice_move is not None:
                delta, self._locked_pause = self._snap_splice_move(
                    self._dragged_splice.row, delta, lower, upper, self._locked_pause)
        return delta

    def _preview_alignment(self, delta):
        if self._alignment_preview_handlers is None:
            return True
        update = self._splice_move_preview if self._moving_splice else self._alignment_preview_handlers[0]
        if update is None:
            return True
        # O plano provisório troca as marcas desenhadas, mas o gesto mantém
        # a emenda de partida como referência para calcular o deslocamento.
        previous = self._alignment_uses_plan
        self._alignment_uses_plan = True
        accepted = update(self._dragged_splice.row, delta)
        if not accepted:
            self._alignment_uses_plan = previous
        return accepted is None or accepted

    def mouseMoveEvent(self, event):
        if self._audio_move_active():
            pixels = event.position().x() - self._press_position.x()
            if self._drag_mode == "audio_move_pending" and abs(pixels) >= QApplication.startDragDistance():
                self._drag_mode = "audio_move"
                self.editGestureChanged.emit(True)
                self.navigationStarted.emit()
            if self._drag_mode == "audio_move":
                requested = round(pixels * self._pan_span * 1000 / self._audio_move_width)
                allowed = self._audio_move_handlers[1](requested)
                offset = format_milliseconds(allowed, always_sign=True)
                self._audio_move_feedback = (_t("move_audio_limit", offset=offset)
                                             if allowed != requested else f"{offset} ms")
                self.update()
            event.accept()
            return
        if self._drag_mode in self._ALIGNMENT_PENDING_MODES:
            if abs(event.position().x() - self._press_position.x()) >= QApplication.startDragDistance():
                self._drag_mode = "alignment"
                self.editGestureChanged.emit(True)
                self.alignmentStarted.emit()
                if self._moving_splice:
                    self._splice_move_limits = self._neighbor_limits()
                    self.spliceMoveStarted.emit(self._dragged_splice.row, *self._splice_move_limits)
                    self.update()
                else:
                    splice = self._dragged_splice
                    self._splice_drag_reference = self._splice_references.get(splice.row, (splice.end, splice.jump))
        if self._drag_mode == "alignment":
            was_snapped = self._locked_pause is not None
            delta = self._alignment_at(event.position().x())
            if self._alignment_uses_plan and delta == self._splice_delta:
                event.accept()
                return
            if (not self._moving_splice or delta != self._splice_delta
                    or was_snapped != (self._locked_pause is not None)):
                if self._preview_alignment(delta):
                    self._splice_delta = delta
                    self._envelope_key = None
                    self.update()
        elif self._drag_mode not in self._ALIGNMENT_PENDING_MODES:
            super().mouseMoveEvent(event)
            return
        event.accept()

    def _finish_drag(self, *, keep_preview=False, notify=True):
        restore_preview = (self._alignment_uses_plan or self._moving_splice
                           and self._splice_move_preview is not None) and not keep_preview
        self._drag_mode = None
        self._dragged_splice = None
        self._splice_delta = 0.0
        self._moving_splice = False
        self._resized_before_drag = False
        self._splice_drag_reference = None
        self._alignment_uses_plan = False
        self._locked_pause = None
        self._envelope_key = None
        try:
            if restore_preview:
                self._alignment_preview_handlers[1]()
        finally:
            if notify:
                self.editGestureChanged.emit(False)
            self.update()

    def mouseReleaseEvent(self, event):
        if self._audio_move_active() and event.button() == Qt.MouseButton.LeftButton:
            self._finish_audio_move(commit=self._drag_mode == "audio_move")
            self._update_pointer(event.position())
            event.accept()
            return
        if self._drag_mode not in self._ALIGNMENT_MODES:
            super().mouseReleaseEvent(event)
            return
        if event.button() != Qt.MouseButton.LeftButton:
            event.ignore()
            return
        if self._drag_mode == "interval_alignment_pending":
            self._finish_drag()
            self._drag_mode = "pending"
            super().mouseReleaseEvent(event)
            return
        row = self._dragged_splice.row
        dragging = self._drag_mode == "alignment"
        finished = self.spliceMoveFinished if self._moving_splice else self.alignmentFinished
        used_plan = self._alignment_uses_plan
        delta = 0.0
        if dragging:
            # Confirma o último deslocamento mostrado pelo plano ou pelo ímã.
            delta = (self._splice_delta if self._moving_splice or used_plan
                     else self._alignment_at(event.position().x()))
            if delta and not self._moving_splice:
                self._splice_references.setdefault(row, self._splice_drag_reference)
        self._finish_drag(keep_preview=used_plan, notify=False)
        try:
            if dragging:
                finished.emit(row, delta)
            else:
                self.spliceSelected.emit(row)
            if used_plan:
                self._alignment_preview_handlers[1]()
        finally:
            self.editGestureChanged.emit(False)
        self._update_pointer(event.position())
        event.accept()
