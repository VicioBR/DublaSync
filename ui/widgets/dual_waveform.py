"""Áudio original e dublagem ajustada com régua e agulha compartilhadas."""

from pathlib import Path
import math

from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QPushButton, QVBoxLayout, QWidget

from ui.widgets.alignment_waveform import AlignmentWaveformWidget, WaveformSplice
from ui.widgets.joined_waveform import JoinedWaveformSplitter, SharedWaveformNeedle
from ui.widgets.preview_controls import PREVIEW_BUTTON_HEIGHT, PreviewComboBox
from utils.media_preview_texts import preview_text as _t
from utils.number_format import format_milliseconds
from workers.media_preview_worker import AlignedWaveformPreviewWorker, WaveformPreviewWorker


class _WaveformLane(QObject):
    """Um leitor por faixa, com cancelamento e descarte de respostas antigas."""

    def __init__(self, controller, waveform, index, source=None):
        super().__init__(controller)
        self.controller = controller
        self.waveform = waveform
        self.index = index
        self.source = source
        self.signature = None
        self.worker = None
        self.reader = None
        self.start = None
        self.partial = False
        self.errors = {}
        self.splice_times = {}
        self.dirty_ranges = {}
        self.pending_fill_times = set()
        waveform.chunkEvicted.connect(self._chunk_evicted)

    def _chunk_evicted(self, start):
        self.dirty_ranges.pop(start, None)
        self.errors.pop(start, None)

    def cancel(self):
        if self.worker is not None:
            self.worker.cancel()
        self.worker = None
        self.start = None

    def source_index(self):
        return self.source.currentIndex() if self.source is not None else self.index

    def refresh(self):
        signature, message = self.controller.source_data(self.source_index())
        if signature != self.signature:
            self.cancel()
            self.signature = signature
            self.waveform.clear_chunks()
            self.errors.clear()
            self.splice_times.clear()
            self.dirty_ranges.clear()
            self.pending_fill_times.clear()
        self.waveform.set_message(message)
        index = self.source_index()
        self.waveform.set_audio_watermark(_t(
            "wave_adjusted_dub" if index == 2 and self.controller.owner._embedded else
            "preview_watermark" if index == 2 else
            "audio_dubbed_short" if index == 1 else "audio_original_short"))
        self.waveform.set_preview_highlight(index == 2)
        name = _t("wave_lower" if self is self.controller.lanes[-1] else "wave_upper")
        source_text = self.source.currentText() if self.source is not None else _t(
            "wave_adjusted_dub" if index == 2 else "audio_original")
        self.waveform.setAccessibleName(f"{name} - {source_text}")

    def _dirty_interval(self, left, right, *, except_chunks=()):
        for start, chunk in self.waveform._chunks.items():
            if start in except_chunks or left >= chunk["end"] or right <= start or right <= left:
                continue
            step = chunk["step"]
            first = max(0, math.floor((left - start) / step + 1e-7))
            last = min(len(chunk["peaks"]), math.ceil((right - start) / step - 1e-7))
            old_left, old_right = self.dirty_ranges.get(start, (math.inf, -math.inf))
            self.dirty_ranges[start] = (min(old_left, start + first * step),
                                        max(old_right, start + last * step))
            self.errors.pop(start, None)

    def retain_splice_move(self, signature, splice, delta, *, silence, variable_fill):
        self.cancel()
        self.signature = signature
        self.errors.clear()
        projected = self.waveform.moved_splice_chunks(splice, delta)
        exact = []
        for origin, (chunk, complete) in projected.items():
            self.waveform.add_chunk(chunk)
            if silence and complete and not self.dirty_ranges and not self.pending_fill_times:
                exact.append(origin)
        self._dirty_interval(min(splice.time, splice.time + delta), max(splice.end, splice.end + delta),
                             except_chunks=exact)
        self.splice_times[splice.row] = (splice.time + delta, splice.end + delta)
        if variable_fill:
            self.pending_fill_times.add(splice.row)

    def retain_plan(self, signature, refresh_start):
        self.cancel()
        self.signature = signature
        self.errors.clear()
        self.pending_fill_times.clear()
        self.splice_times = {row: (start, end) for row, (start, end) in self.splice_times.items()
                             if end < refresh_start}
        self._dirty_interval(refresh_start, self.controller.owner._duration)

    def _update_rendered_splice_times(self, result):
        times = result["splice_times"]
        for row, (start, end) in times.items():
            if row not in self.pending_fill_times:
                continue
            self.pending_fill_times.remove(row)
            old_start, old_end = self.splice_times[row]
            shift = end - start - (old_end - old_start)
            if abs(shift) >= 1e-6:
                affected = min(old_end, end)
                self._dirty_interval(affected, result["start"])
                self._dirty_interval(max(affected, result["end"]), self.controller.owner._duration)
                for splice in self.waveform._splices:
                    left, right = self.splice_times.get(splice.row, (splice.time, splice.end))
                    if left > old_start:
                        self.splice_times[splice.row] = (left + shift, right + shift)
        self.splice_times.update(times)
        self.controller.refresh_splices()

    def load(self):
        self.refresh()
        if self.signature is None:
            return
        start, end = self.waveform.visible_range()
        size = self.controller.owner.WAVE_CHUNK_SECONDS
        native_start, native_end = max(0.0, start), max(0.0, end)
        first = math.floor(native_start / size)
        last = math.floor(max(native_start, native_end - 1e-9) / size)
        missing = [i * size for i in range(first, last + 1)
                   if native_end > native_start and (not self.waveform.has_chunk(i * size)
                                                     or i * size in self.dirty_ranges)]
        needed = [value for value in missing if value not in self.errors]
        if self.worker is not None:
            if self.start in needed:
                return
            self.cancel()
        if self.reader is not None:
            return
        if not needed:
            failed = next((value for value in missing if value in self.errors), None)
            if failed is not None:
                self.waveform.set_message(_t("wave_error", error=self.errors[failed]))
            return
        start = min(needed, key=lambda value: abs(value - self.controller.owner._selected_time))
        duration = min(self.controller.owner.WAVE_CHUNK_SECONDS,
                       self.controller.owner._duration - start)
        if duration <= 0:
            return
        self.partial = False
        if self.source_index() == 2:
            if self.waveform.has_chunk(start) and start in self.dirty_ranges:
                left, right = self.dirty_ranges[start]
                self.partial = True
            else:
                self.dirty_ranges.pop(start, None)
                left, right = start, start + duration
            worker = self.controller.owner._create_adjusted_waveform_worker(left, right - left)
            if worker is None:
                return
        else:
            path, index, alignment = self.signature
            worker = (WaveformPreviewWorker(path, index, start, duration) if alignment is None else
                      AlignedWaveformPreviewWorker(path, index, start, duration, alignment))
        self.worker = self.reader = worker
        self.start = start
        worker.ready.connect(lambda result: self._ready(worker, result))
        worker.failed.connect(lambda error: self._failed(worker, start, error))
        worker.finished.connect(self._finished)
        self.controller.retain_worker(worker)
        worker.start()

    def _ready(self, worker, result):
        if self.worker is worker and not self.controller.owner._closed:
            self.worker = None
            self.dirty_ranges.pop(self.start, None)
            if self.partial:
                self.waveform.replace_peak_range(self.start, result)
            else:
                self.waveform.add_chunk(result)
            if result.get("splice_times"):
                self._update_rendered_splice_times(result)
            self.controller.queue()

    def _failed(self, worker, start, error):
        if self.worker is worker and not self.controller.owner._closed:
            self.worker = None
            self.errors[start] = str(error)
            self.waveform.set_message(_t("wave_error", error=error))
            self.controller.queue()

    def _finished(self):
        worker = self.sender()
        if self.reader is worker:
            self.reader = None
            if self.worker is worker:
                self.worker = None
            self.controller.queue()


class DualWaveformController(QObject):
    def __init__(self, owner, retain_worker):
        super().__init__(owner)
        self.owner = owner
        self.retain_worker = retain_worker
        self._syncing = False
        self.lanes = []
        self.panel = QWidget(owner.wave_panel)
        self.panel.setObjectName("dualWaveformPanel")
        self.panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        self.controls = QWidget(self.panel)
        self.controls.setObjectName("waveformSourceControls")
        row = QHBoxLayout(self.controls)
        row.setContentsMargins(owner.CONTENT_MARGIN, 0, owner.CONTENT_MARGIN, 0)
        label = QLabel(_t("audio_original" if owner._embedded else "wave_upper"))
        row.addWidget(label)
        self.upper_source = None
        if not owner._embedded:
            self.upper_source = PreviewComboBox()
            self.upper_source.setObjectName("waveformUpperSource")
            self.upper_source.setAccessibleName(label.text())
            self.upper_source.setToolTip(_t("wave_source_tip"))
            for key in ("audio_original", "wave_dubbed_original"):
                self.upper_source.addItem(_t(key))
            self.upper_source.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
            self.upper_source.currentIndexChanged.connect(self.sources_changed)
            row.addWidget(self.upper_source)
        row.addStretch()
        self.offset_label = QLabel()
        self.offset_label.setObjectName("waveformManualOffset")
        row.addWidget(self.offset_label)
        self.reset = QPushButton(_t("wave_alignment_reset"))
        self.reset.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
        self.reset.setToolTip(_t("wave_alignment_reset_tip"))
        self.reset.clicked.connect(self.reset_alignment)
        row.addWidget(self.reset)
        layout.addWidget(self.controls)
        self.plot_panel = QWidget(self.panel)
        plots = QVBoxLayout(self.plot_panel)
        plots.setContentsMargins(0, 0, 0, 0)
        plots.setSpacing(0)
        self.splitter = JoinedWaveformSplitter(independent=owner._embedded)
        self.splitter.setObjectName("waveformTracksSplitter")
        plots.addWidget(self.splitter)
        layout.addWidget(self.plot_panel, 1)
        self.lower = AlignmentWaveformWidget(is_dark=owner.is_dark)
        self.lower.setObjectName("lowerWaveform")
        self.lower.set_footer_visible(False)
        self.lower.set_ruler_visible(False)
        self.lower.setMinimumHeight(96)
        for number, waveform in enumerate((owner.waveform, self.lower)):
            source = self.upper_source if number == 0 else None
            self.splitter.addWidget(waveform)
            waveform.set_needle_visible(False)
            waveform.set_duration(owner._duration)
            waveform.set_position(owner._selected_time, follow=False)
            waveform.viewChanged.connect(lambda start, end, wave=waveform: self.sync_view(wave, start, end))
            self.lanes.append(_WaveformLane(self, waveform, 0 if number == 0 else 2, source))
        self.shared_needle = SharedWaveformNeedle(self.plot_panel, owner.waveform, self.lower)
        owner.wave_panel.layout().removeWidget(owner.waveform)
        owner.wave_panel.layout().addWidget(self.panel, 1)
        owner.wave_tracks_panel = self.panel
        self.lower.set_visible_range(*owner.waveform.visible_range())
        self.lower.seekRequested.connect(owner._on_wave_seek_requested)
        self.lower.seekFinished.connect(owner._on_wave_seek_finished)
        self.lower.navigationStarted.connect(owner._on_wave_navigation)
        self.lower.loopSelectionStarted.connect(owner._on_loop_selection_started)
        self.lower.loopSelectionChanged.connect(self.sync_loop)
        owner.waveform.loopSelectionChanged.connect(self.sync_loop)
        self.lower.alignmentStarted.connect(owner._pause_player)
        self.lower.alignmentChanged.connect(self.preview_alignment)
        self.lower.alignmentFinished.connect(self.apply_alignment)
        self.lower.alignmentCancelled.connect(self.refresh_alignment_controls)
        self.lower.spliceMoveStarted.connect(self.limit_splice_move)
        self.lower.spliceMoveFinished.connect(self.apply_splice_move)
        self.lower.spliceSelected.connect(self.select_splice)
        owner.gain.valueChanged.connect(lambda value: self.lower.set_gain(value / 10.0))
        self.set_theme()
        self.refresh()

    def review(self):
        review = self.owner.parentWidget()
        while review is not None:
            if hasattr(review, "_waveform_alignment_value"):
                return review
            review = review.parentWidget()
        return None

    def committed_shift(self):
        review = self.review()
        return review._waveform_alignment_value() if review is not None else 0.0

    def shows_preview(self):
        return self.owner.show_waveform.isChecked()

    def source_data(self, index):
        owner = self.owner
        if index == 0:
            return (owner.file_path, owner.audio_index, None), ""
        if index == 1:
            if owner.dubbed_path and Path(owner.dubbed_path).is_file():
                return (owner.dubbed_path, owner.dubbed_audio_index, owner._dubbed_waveform_offset()), ""
            return None, _t("wave_dubbed_unavailable")
        plan_key = getattr(owner, "_waveform_preview_key", None)
        if plan_key is not None:
            return ("adjusted_plan", plan_key), ""
        key = ("preview_adjusted_preparing" if getattr(owner, "_render_worker", None) is not None
               else "wave_preview_unavailable")
        return None, getattr(owner, "_adjusted_waveform_message", "") or _t(key)

    def refresh(self):
        if self.owner._closed:
            return
        for lane in self.lanes:
            lane.refresh()
        self.refresh_splices()
        self.refresh_alignment_controls()

    def refresh_splices(self):
        review = self.review()
        plan = getattr(self.owner, "_waveform_preview_plan", None)
        lane = self.lanes[1]
        splices = []
        if review is not None and plan is not None and lane.signature is not None:
            for point in plan["transitions"]:
                if "row" in point:
                    row = point["row"]
                    start, end = lane.splice_times.get(row, (point["time"], None))
                    splices.append(WaveformSplice(row, start, point["jump"], end))
        active_row = review._active_row if review is not None else None
        editable_rows = frozenset(point.row for point in splices if review._can_align_waveform(point.row))
        self.lower.set_splices(tuple(splices), editable_rows, active_row)

    def refresh_alignment_controls(self):
        review = self.review()
        enabled = (review is not None and review._can_align_waveform()
                   and self.lanes[1].signature is not None)
        shift = self.committed_shift()
        if self.lower._dragged_splice is None:
            self.show_alignment_offset(shift)
        self.reset.setEnabled(enabled and abs(shift) >= 0.0005)
        self.lower.setToolTip(_t("loop_tip" if self.lower._loop_enabled else "wave_alignment_tip"))

    def show_alignment_offset(self, shift):
        self.offset_label.setText(_t("wave_alignment", value=format_milliseconds(
            shift * 1000.0, always_sign=True)))

    def queue(self):
        if not self.owner._closed and self.owner.show_waveform.isChecked():
            self.owner._wave_timer.start()

    def load(self):
        if self.owner._closed or not self.owner.show_waveform.isChecked():
            return
        self.refresh()
        for lane in self.lanes:
            lane.load()

    def sources_changed(self):
        self.owner._accept_after_seek = False
        self.owner.selectionEdited.emit()
        self.refresh()
        self.owner._display_position()
        self.queue()
        if self.shows_preview() and hasattr(self.owner, "_live_refresh_timer"):
            self.owner._live_refresh_timer.start(0)

    def sync_view(self, source, start, end):
        if self._syncing:
            return
        self._syncing = True
        try:
            for lane in self.lanes:
                if lane.waveform is not source:
                    lane.waveform.set_visible_range(start, end)
        finally:
            self._syncing = False
        self.queue()

    def sync_loop(self, start, end):
        if self._syncing:
            return
        self._syncing = True
        try:
            for lane in self.lanes:
                lane.waveform._set_loop_selection(start, end)
        finally:
            self._syncing = False
        self.owner._update_loop_ui()

    def set_position(self, position):
        self.lower.set_position(position, follow=False)

    def select_splice(self, row):
        review = self.review()
        if review is not None:
            review._activate_row(row)

    def _plan_splice(self, row):
        plan = getattr(self.owner, "_waveform_preview_plan", None)
        return next((point for point in plan["transitions"] if point.get("row") == row), None) if plan else None

    def limit_splice_move(self, row, lower, upper):
        review = self.review()
        point = self._plan_splice(row)
        if review is None or point is None:
            self.lower.set_splice_move_limits(0.0, 0.0)
            return
        limits = review._waveform_splice_move_limits(row, point["cut"], point["time"], lower, upper)
        self.lower.set_splice_move_limits(*limits)

    def apply_splice_move(self, row, delta):
        review = self.review()
        point = self._plan_splice(row)
        if review is not None and point is not None and delta:
            review._move_waveform_splice(row, point["cut"] + delta, point["time"] + delta)
        self.refresh()
        self.queue()

    def preview_alignment(self, row, delta):
        review = self.review()
        if review is not None:
            self.show_alignment_offset(review._waveform_alignment_value(row) + delta)

    def apply_alignment(self, row, delta):
        review = self.review()
        if review is not None and abs(delta) >= 0.0005:
            review._apply_waveform_alignment(delta, row)
        self.refresh()
        self.queue()

    def reset_alignment(self):
        review = self.review()
        if review is not None:
            self.apply_alignment(review._active_row, -self.committed_shift())

    def set_theme(self):
        self.lower.is_dark = self.owner.is_dark
        self.lower.update()
        self.splitter.set_divider_color(self.owner.waveform._palette()["grid"])
        self.shared_needle.update()
        for lane in self.lanes:
            if lane.source is not None:
                lane.source.set_popup_theme(*self.owner._popup_theme_colors)

    def cancel(self):
        for lane in self.lanes:
            lane.cancel()
