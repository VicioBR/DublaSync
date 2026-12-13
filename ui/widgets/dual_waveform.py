"""Áudio original e dublagem ajustada com régua e agulha compartilhadas."""

from pathlib import Path
import math

import numpy as np
from PySide6.QtCore import QObject, Qt
from PySide6.QtWidgets import QHBoxLayout, QLabel, QSizePolicy, QSlider, QVBoxLayout, QWidget

from ui.styles import configurar_cor_slider_preview
from ui.widgets.alignment_waveform import AlignmentWaveformWidget, WaveformSplice
from ui.widgets.joined_waveform import JoinedWaveformSplitter, SharedWaveformNeedle
from ui.widgets.preview_controls import PREVIEW_BUTTON_HEIGHT, PreviewComboBox, PreviewControlIcon
from utils.audio_move import moved_audio
from utils.media_preview_texts import preview_text as _t
from utils.preview_audio_plan import preview_sources, unchanged_preview_prefix
from utils.waveform_memory import MIB, PEAK_BYTES_PER_BIN, PEAK_CHUNK_OVERHEAD, peak_chunk_bytes, waveform_peak_budget
from utils.waveform_overview import coarsen, overview_samples
from utils.waveform_pcm import (
    EDIT_PCM_MAX_BYTES, NATIVE_RATES, PCM_BLOCK_SECONDS, PCM_CACHE_MAX_BYTES, PCM_RENDER_SOURCE_SECONDS,
    RATE, WaveformPCMBlocks, pcm_prefetch_blocks, preview_interval, source_interval,
)
from workers.media_preview_worker import AlignedWaveformPreviewWorker, WaveformPreviewWorker, _SAMPLES_PER_BIN
from workers.waveform_pcm_worker import WaveformPCMWorker


class _WaveformLane(QObject):
    """Um leitor por faixa, com cancelamento e descarte de respostas antigas."""

    LOCAL_SECONDS = 6.
    LOCAL_DELAY_MS = 30
    REGIONAL_CHUNKS = 60

    def __init__(self, controller, waveform, index, source=None):
        super().__init__(controller)
        self.controller = controller
        self.waveform = waveform
        self.index = index
        self.source = source
        self.signature = None
        self.worker = None
        self.reader = None
        self.background_request = False
        self.overview_request = False
        self.overview_config = None
        self.overview_errors = set()
        self.peak_stage = None
        self.start = None
        self.detail_request = None
        self.detail_loaded = None
        self.detail_error = None
        self.local_request = None
        self.prioritize_local = False
        self._pcm_blocks = {}
        self._pcm_failed = set()
        self._pcm_key = None
        self._pcm_reader = None
        self._pcm_request = None
        self._pcm_overlay = False
        self.errors = {}
        self.splice_times = {}
        self.dirty_ranges = {}
        self.revision = 0
        self.recent_plans = []
        waveform.chunkEvicted.connect(self._chunk_evicted)

    def _chunk_evicted(self, start):
        self.dirty_ranges.pop(start, None)
        self.errors.pop(start, None)
        self._update_pending_peaks()

    def _update_pending_peaks(self):
        if isinstance(self.waveform, AlignmentWaveformWidget):
            self.waveform.set_pending_peak_ranges(self.dirty_ranges)

    def cancel(self):
        self.revision += 1
        if self.worker is not None:
            self.worker.cancel()
        self.worker = None
        self.start = None
        self.detail_request = None
        self.local_request = None
        self.overview_request = False
        self.peak_stage = None
        self.waveform.set_loading_stage(None)

    def _reset_overview(self):
        self.overview_config = None
        self.overview_errors.clear()
        self.waveform.clear_overview()

    def cancel_pcm(self):
        if self._pcm_reader is not None:
            self._pcm_reader.cancel()
        self._pcm_key = self._pcm_request = None
        self._pcm_blocks.clear()
        self._pcm_failed.clear()
        self._pcm_overlay = False

    def stop_background(self):
        if self.worker is not None and self.background_request:
            self.cancel()
        if self._pcm_reader is not None and self._pcm_request is not None:
            self._pcm_reader.cancel()
            self._pcm_request = None

    def release(self):
        self.waveform.clear_chunks()
        self._reset_overview()
        self._invalidate_detail()
        self.signature = None
        self.recent_plans.clear()
        self.splice_times.clear()
        self.dirty_ranges.clear()
        self.errors.clear()
        self._update_pending_peaks()

    def retry(self):
        self.errors.clear()
        self.overview_errors.clear()
        self.detail_error = None
        self._pcm_failed.clear()

    def _invalidate_detail(self):
        self.detail_loaded = None
        self.detail_error = None
        self.waveform.set_peak_detail(None)

    def source_index(self):
        return self.source.currentIndex() if self.source is not None else self.index

    def refresh(self):
        signature, message = self.controller.source_data(self.source_index())
        if signature != self.signature:
            self.cancel()
            self.cancel_pcm()
            self.signature = signature
            self.waveform.clear_chunks()
            self._reset_overview()
            self.prioritize_local = False
            self._pcm_overlay = False
            self.retry()
            self.detail_loaded = None
            self.splice_times.clear()
            self.dirty_ranges.clear()
            self._update_pending_peaks()
            self.recent_plans.clear()
        if message == _t("preview_adjusted_preparing"):
            self.waveform.set_message("")
            self.waveform.set_loading_stage("wave_updating")
        else:
            self.waveform.set_message(message)
            self.waveform.set_loading_stage(self.peak_stage)
        index = self.source_index()
        self.waveform.set_audio_watermark(_t(
            "wave_adjusted_dub" if index == 2 and self.controller.owner._embedded else
            "preview_watermark" if index == 2 else
            "audio_dubbed_short" if index == 1 else "audio_original_short"), original=index == 0)
        self.waveform.set_preview_highlight(index == 2)
        plan = getattr(self.controller.owner, "_waveform_preview_plan", None)
        offset = (moved_audio(plan)[1] if plan is not None and plan.get("audio_moves") else
                  plan["first_offset"] if plan is not None else
                  getattr(self.controller.owner, "_initial_dubbed_offset", None))
        self.waveform.set_initial_delay(
            offset if index == 2 else None,
            uncertain=getattr(self.controller.owner, "_initial_dubbed_offset_uncertain", False))
        name = _t("wave_lower" if self is self.controller.lanes[-1] else "wave_upper")
        source_text = self.source.currentText() if self.source is not None else _t(
            "wave_adjusted_dub" if index == 2 else "audio_original")
        self.waveform.setAccessibleName(f"{name} - {source_text}")

    def remember_plan_chunks(self):
        """Guarda blocos válidos da área visível para restauração imediata."""
        if self.signature is None:
            return
        left, right = self.waveform.visible_range()
        center = (left + right) / 2
        chunks = []
        for start, chunk in self.waveform._chunks.items():
            valid_to, _ = self.dirty_ranges.get(start, (chunk["end"], 0.))
            if valid_to > start:
                chunks.append((chunk, valid_to))
        chunks.sort(key=lambda entry: abs((entry[0]["start"] + entry[0]["end"]) / 2 - center))
        if chunks:
            self.recent_plans = [entry for entry in self.recent_plans if entry[0] != self.signature]
            self.recent_plans.insert(0, (self.signature, chunks[:self.waveform.MAX_CHUNKS],
                                         self.splice_times.copy()))
            del self.recent_plans[2:]
            budget = self.controller.peak_budget // 16
            for _, retained, _ in self.recent_plans:
                keep = 0
                for chunk, _ in retained:
                    budget -= peak_chunk_bytes(chunk)
                    if budget < 0:
                        break
                    keep += 1
                del retained[keep:]

    def restore_plan_chunks(self):
        for signature, chunks, splice_times in self.recent_plans:
            if signature == self.signature:
                for chunk, valid_to in chunks:
                    start = chunk["start"]
                    loaded = self.waveform._chunks.get(start)
                    if loaded is not None:
                        current_end, _ = self.dirty_ranges.get(start, (loaded["end"], 0.))
                        if current_end >= valid_to:
                            continue
                    if valid_to < chunk["end"]:
                        self.dirty_ranges[start] = valid_to, chunk["end"]
                    else:
                        self.dirty_ranges.pop(start, None)
                    self.errors.pop(start, None)
                    self.waveform.store_peak_chunk(chunk)
                self.splice_times.update(splice_times)
                self._update_pending_peaks()
                break

    def retain_plan(self, signature, prefix, suffix=float("inf"), *, prioritize_local=False):
        self.cancel()
        self._reset_overview()
        self._invalidate_detail()
        self.waveform.set_local_peaks(None)
        self._pcm_overlay = False
        self.prioritize_local = prioritize_local
        self.signature = signature
        self.errors.clear()
        self.splice_times = {row: times for row, times in self.splice_times.items()
                             if times[1] <= prefix or times[0] >= suffix}
        for start, chunk in self.waveform._chunks.items():
            if chunk["end"] > prefix and start < suffix:
                step = chunk["step"]
                valid = max(0, math.floor((prefix - start) / step + 1e-7))
                limit = min(chunk["end"], start + math.ceil((suffix - start) / step - 1e-7) * step
                            if math.isfinite(suffix) else chunk["end"])
                left, right = self.dirty_ranges.get(start, (math.inf, 0.))
                self.dirty_ranges[start] = min(left, start + valid * step), max(right, limit)
        self._update_pending_peaks()

    def _editing_interval(self):
        start, end = self.waveform.visible_range()
        needle = self.waveform._position
        if not start <= needle <= end:
            needle = (start + end) / 2
        return preview_interval(start, end, needle, self.controller.owner._duration)

    def _editing_source(self, plan):
        if self.source_index() != 2 or self.signature is None:
            return None
        identity = self.signature[1][1][0]
        if not identity[1]:
            return None
        moved = bool(plan.get("audio_moves") or plan.get("initial_move_ms"))
        return identity, plan["audio_index"], plan["sample_rate"], moved

    @staticmethod
    def _pcm_keys_match(current, cached, pcm):
        if current is None or cached is None or pcm is None:
            return False
        return (current == cached or (current[:-1] == cached[:-1]
                and pcm.track_origin_matches_media))

    def _prepare_pcm(self, plan):
        owner = self.controller.owner
        if owner._closed or owner._playing or plan is None:
            return
        key = self._editing_source(plan)
        if key is None or key[-2] not in NATIVE_RATES:
            return
        if self._pcm_key != key:
            if not self._pcm_keys_match(key, self._pcm_key, self._cached_pcm()):
                self.cancel_pcm()
            self._pcm_key = key
        size = PCM_BLOCK_SECONDS * key[-2]
        block_limit = self.controller.pcm_budget // (size * 4)
        starts, editing_blocks = pcm_prefetch_blocks(
            plan, self._editing_interval(), self.waveform.visible_range(), block_limit)
        self._pcm_failed.intersection_update(starts)
        needed = next((start for start in starts
                       if start not in self._pcm_blocks and start not in self._pcm_failed), None)
        if self._pcm_reader is not None:
            if self._pcm_request is not None:
                _, requested = self._pcm_request
                if (requested not in starts
                        or needed in editing_blocks and requested not in editing_blocks):
                    self._pcm_reader.cancel()
                    self._pcm_request = None
            return
        if needed is None:
            return

        # Cada entrada tem no máximo um bloco de PCM estéreo de 16 bits.
        # Reserve espaço para o resultado antes de iniciar a leitura.
        wanted = set(starts)
        while len(self._pcm_blocks) >= block_limit:
            farthest = max(self._pcm_blocks, key=lambda start: (
                start not in wanted, abs(start - starts[0])))
            del self._pcm_blocks[farthest]
        self._pcm_request = key, needed
        worker = WaveformPCMWorker(plan["path"], plan["audio_index"], needed, needed + size,
                                   rate=plan["sample_rate"], relative_to_track=key[-1])
        self._pcm_reader = worker
        worker.ready.connect(lambda pcm: self._pcm_ready(worker, key, needed, pcm))
        worker.finished.connect(self._pcm_finished)
        self.controller.retain_worker(worker)
        worker.start()

    def _pcm_ready(self, worker, key, start, pcm):
        owner = self.controller.owner
        plan = getattr(owner, "_waveform_preview_plan", None)
        if (self._pcm_reader is worker and self._pcm_request == (key, start)
                and not owner._closed and not owner._playing and plan is not None
                and pcm is not None and pcm.rate == key[-2]
                and start <= pcm.start < pcm.end <= start + PCM_BLOCK_SECONDS * pcm.rate
                and self._pcm_keys_match(self._editing_source(plan), key, pcm)):
            self._pcm_blocks[start] = pcm
            if self.prioritize_local or owner._waveform_preview_is_draft and not self._pcm_overlay:
                self.render_editing_peaks(plan)

    def _pcm_finished(self):
        if self._pcm_reader is self.sender():
            self._pcm_reader = None
            if self._pcm_request is not None:
                _, start = self._pcm_request
                if start not in self._pcm_blocks:
                    self._pcm_failed.add(start)
            self._pcm_request = None
            self.controller.queue(continuing=True, background=True)

    def _cached_pcm(self):
        if not self._pcm_blocks:
            return None
        blocks = tuple(self._pcm_blocks[start] for start in sorted(self._pcm_blocks))
        return WaveformPCMBlocks(blocks, blocks[0].rate, blocks[0].track_origin_matches_media)

    def editing_pcm(self, plan, *, interval=None):
        active = self.controller.owner._waveform_preview_plan
        if active is None or active["path"] != plan["path"]:
            return None
        pcm = self._cached_pcm()
        if not self._pcm_keys_match(self._editing_source(plan), self._pcm_key, pcm):
            return None
        if interval is None:
            return pcm
        bounds = source_interval(plan, *interval, margin=0., limit=PCM_RENDER_SOURCE_SECONDS)
        return pcm.window(*bounds) if bounds is not None else None

    def render_editing_peaks(self, plan):
        pcm = self.editing_pcm(plan)
        if pcm is None:
            return False
        start, end = self._editing_interval()
        size = 1 if self.waveform.detail_range() is not None else _SAMPLES_PER_BIN
        needle = self.waveform._position
        peaks = pcm.render(plan, start, end, size, focus=max(start, min(needle, end)))
        if peaks is None:
            return False
        self.waveform.set_local_peaks(peaks)
        self._pcm_overlay = True
        self.prioritize_local = False
        return True

    def _local_interval(self, start, end, needed, size):
        """Centraliza a leitura curta na lacuna visível mais próxima da agulha."""
        if not self.prioritize_local or not needed:
            return None
        owner = self.controller.owner
        needle = self.waveform._position
        if not start <= needle <= end:
            checkpoint = next((mark.end for mark in self.waveform._splices
                               if mark.row == self.waveform._active_row), None)
            needle = checkpoint if checkpoint is not None and start <= checkpoint <= end else (start + end) / 2
        gaps = []
        for origin in needed:
            left, right = self.dirty_ranges.get(origin, (origin, origin + size))
            if max(start, left) < min(end, right):
                gaps.append((max(start, left), min(end, right)))
        if not gaps:
            return None
        focus = min((min(right, max(left, needle)) for left, right in gaps),
                    key=lambda point: abs(point - needle))
        length = min(self.LOCAL_SECONDS, end - start)
        left = max(start, min(focus - length / 2, end - length))
        right = min(owner._duration, math.ceil((left + length) * 1000) / 1000)
        return math.floor(left * 1000) / 1000, right

    def _prefetch_ranges(self, first, last, total, size):
        wave = self.waveform
        byte_limit = 7 * self.controller.peak_budget // 16
        block_bytes = round(1000 * size) * PEAK_BYTES_PER_BIN + PEAK_CHUNK_OVERHEAD
        total_bytes = math.ceil(self.controller.owner._duration * 1000) * PEAK_BYTES_PER_BIN
        total_bytes += total * PEAK_CHUNK_OVERHEAD
        full = total_bytes <= byte_limit
        samples = None if full else overview_samples(self.controller.owner._duration, size,
                                                     self.controller.peak_budget // 16)
        config = (total, self.controller.owner._duration, samples) if samples else None
        if config != self.overview_config:
            if self.overview_request:
                self.cancel()
            self._reset_overview()
            self.overview_config = config
        if samples:
            # Reserva os picos globais sem ampliar o orçamento original,
            # inclusive a reserva de histórico de planos.
            byte_limit = 6 * self.controller.peak_budget // 16
        wave.chunk_byte_limit = byte_limit
        visible_count = last - first + 1
        regional = max(visible_count, min(self.REGIONAL_CHUNKS, byte_limit // block_bytes))
        wave.chunk_limit = total if full else regional
        priorities = self.controller.checkpoint_times()
        if (first - 1) * size <= wave._position < (last + 2) * size:
            priorities.insert(0, wave._position)
        priority_blocks = tuple(dict.fromkeys(
            min(total - 1, math.floor(time / size)) * size
            for time in priorities if 0 <= time <= total * size))
        outside_view = [value for value in priority_blocks if not first * size <= value < (last + 1) * size]
        pinned = outside_view[:min(3, regional - visible_count)]
        window = min(total, regional)
        while True:
            left_context = (window - visible_count) * (2 - self.controller.view_direction) // 4
            lower = max(0, min(first - left_context, total - window))
            upper = lower + window
            outside_window = sum(not lower * size <= value < upper * size for value in pinned)
            adjusted_window = min(total, regional - outside_window)
            if adjusted_window == window:
                break
            window = adjusted_window
        wave.chunk_keep_range = lower * size, upper * size
        wave.chunk_keep_points = frozenset(pinned)
        if wave.trim_peak_chunks():
            wave._peaks_changed()
        return (priority_blocks, 0, total) if full else (pinned, lower, upper)

    def _seed_overview(self, start, chunk):
        if (self.overview_config is None or start in self.waveform._overview_chunks
                or start in self.dirty_ranges):
            return
        end = min(self.controller.owner._duration, start + self.controller.owner.WAVE_CHUNK_SECONDS)
        if abs(chunk["end"] - end) > 1e-8:
            return
        reduced = coarsen(chunk, self.overview_config[2])
        if reduced is not None:
            self.waveform.add_overview_chunk(reduced)

    def _next_overview(self, priorities, size):
        if self.overview_config is None:
            return None
        total, _, _ = self.overview_config
        for start, chunk in self.waveform._chunks.items():
            self._seed_overview(start, chunk)
        for start in (*priorities, *(i * size for i in range(total))):
            if start not in self.waveform._overview_chunks and start not in self.overview_errors:
                return start
        return None

    def load(self):
        self.refresh()
        if self.signature is None:
            return
        owner = self.controller.owner
        start, end = self.waveform.visible_range()
        size = owner.WAVE_CHUNK_SECONDS
        first = math.floor(start / size)
        total = math.ceil(owner._duration / size)
        last = min(total - 1, math.floor((end - 1e-9) / size))
        if first > last:
            return
        priorities, lower, upper = (self._prefetch_ranges(first, last, total, size)
                                    if owner._embedded else ((), first, last + 1))
        if not owner._embedded:
            self.waveform.chunk_keep_range = lower * size, upper * size
        missing = [i * size for i in range(first, last + 1)
                   if not self.waveform.has_chunk(i * size) or i * size in self.dirty_ranges]
        needed = [value for value in missing if value not in self.errors]
        draft = getattr(owner, "_waveform_preview_is_draft", False)
        if self.source_index() == 2 and owner._embedded:
            moving = isinstance(self.waveform, AlignmentWaveformWidget) and self.waveform._audio_move_active()
            if (not draft or moving) and not owner._playing:
                self._prepare_pcm(owner._waveform_preview_plan)
            overlay = self.waveform._local_peaks
            if (draft and self._pcm_overlay and overlay is not None
                    and overlay["start"] <= start and end <= overlay["end"]):
                return
        local = self._local_interval(start, end, needed, size)
        detail = self.waveform.detail_range() if owner._embedded and not missing else None
        if detail is not None:
            loaded = self.waveform._peak_detail
            if (detail in (self.detail_error, self.detail_loaded)
                    or loaded is not None and loaded["start"] <= start and loaded["end"] >= end - 1e-8):
                detail = None
        if self.worker is not None:
            if self.local_request is not None:
                if self.local_request != local:
                    self.cancel()
                return
            if self.detail_request is not None:
                if self.detail_request != detail:
                    self.cancel()
                return
            if (not self.overview_request and self.start in needed) or owner._embedded and not needed and detail is None and not (
                    self.background_request and (owner._playing or draft)):
                return
            self.cancel()
        if self.reader is not None:
            return
        if missing and not needed:
            self.waveform.set_message(_t("wave_error", error=self.errors[missing[0]]))
        if local is None:
            self.prioritize_local = False
        background = not needed and detail is None and local is None
        overview = False
        if background and owner._embedded and not owner._playing and not draft:
            def needs_read(value):
                return value not in self.errors and (
                    value not in self.waveform._chunks or value in self.dirty_ranges)

            overview_start = self._next_overview(priorities, size)
            if overview_start is not None:
                needed = [overview_start]
                overview = True
            else:
                priority = next((value for value in priorities if needs_read(value)), None)
                needed = ([priority] if priority is not None else
                          [i * size for i in range(lower, upper) if needs_read(i * size)])
        if local is not None:
            start, end = local
            duration = end - start
        elif detail is None:
            if not needed:
                return
            pending_fills = (self.waveform.pending_audio_fills()
                             if isinstance(self.waveform, AlignmentWaveformWidget) else [])
            fill_chunks = [value for value in needed if any(
                value < splice.end and splice.time < value + size for splice in pending_fills)]
            center = (start + end) / 2
            start = min(fill_chunks or needed, key=lambda value: (
                abs(value + size / 2 - center), -value * self.controller.view_direction))
            duration = min(size, owner._duration - start)
        else:
            start, end = detail
            duration = end - start
        if duration <= 0:
            return
        fine = detail is not None or local is not None and self.waveform.detail_range() is not None
        options = ({"samples_per_bin": self.overview_config[2]} if overview else
                   {"samples_per_bin": 1} if fine else {})
        if self.source_index() == 2:
            worker = owner._create_adjusted_waveform_worker(start, duration, **options)
            if worker is None:
                return
            plan = owner._waveform_preview_plan
            if owner._embedded and local is None and (not fine or plan["sample_rate"] == RATE):
                worker.peak_cache_key = (preview_sources(plan), ("pcm-render-1", self.signature, start, duration,
                                                                 options.get("samples_per_bin", _SAMPLES_PER_BIN)))
        else:
            path, index, alignment = self.signature
            worker = (WaveformPreviewWorker(path, index, start, duration, **options) if alignment is None else
                      AlignedWaveformPreviewWorker(path, index, start, duration, alignment, **options))
            if owner._embedded:
                worker.keep_window = True
                parameters = index, start, duration, alignment
                if detail is not None or overview:
                    parameters += (options["samples_per_bin"],)
                worker.peak_cache_key = ((path,), parameters)
        self.worker = self.reader = worker
        self.background_request = background
        self.overview_request = overview
        self.peak_stage = None
        self.start = start
        self.detail_request = detail
        self.local_request = local
        version = self.revision, self.signature
        if hasattr(worker, "peak_stage"):
            worker.peak_stage.connect(lambda stage: self._stage(worker, stage, version))
        worker.ready.connect(lambda result: self._ready(worker, result, version))
        worker.failed.connect(lambda error: self._failed(worker, start, error, version))
        worker.finished.connect(self._finished)
        self.controller.retain_worker(worker)
        worker.start()

    def _current_request(self, worker, version):
        return (self.worker is worker and not self.controller.owner._closed
                and version == (self.revision, self.signature))

    def _stage(self, worker, stage, version):
        if self._current_request(worker, version) and not self.background_request:
            self.peak_stage = ("wave_refining" if self.detail_request is not None or
                               self.start in self.waveform._overview_chunks and stage == "wave_generating"
                               else stage)
            self.waveform.set_loading_stage(self.peak_stage)

    def _ready(self, worker, result, version):
        if self._current_request(worker, version):
            self.worker = None
            self.peak_stage = None
            self.waveform.set_loading_stage(None)
            if self.overview_request:
                expected = self.overview_config[2] / 48000
                end = min(self.controller.owner._duration, self.start + self.controller.owner.WAVE_CHUNK_SECONDS)
                if (abs(result["start"] - self.start) < 1e-8 and abs(result["end"] - end) < 1e-8
                        and abs(result["step"] - expected) < 1e-8
                        and abs(len(result["peaks"]) - (end - self.start) / expected) <= 1.01
                        and len(result["peaks"])):
                    self.waveform.add_overview_chunk(result)
                else:
                    self.overview_errors.add(self.start)
            elif self.local_request is not None:
                self.prioritize_local = False
                start, end = self.local_request
                if (abs(result["start"] - start) < 1e-8 and abs(result["end"] - end) < 1e-8):
                    if not self._pcm_overlay:
                        self.waveform.set_local_peaks(result)
                    if result.get("splice_times"):
                        self.splice_times.update(result["splice_times"])
                        self.controller.refresh_splices()
            elif self.detail_request is not None:
                self.detail_loaded = self.detail_request
                self.waveform.set_peak_detail(result)
            else:
                self.dirty_ranges.pop(self.start, None)
                self.waveform.add_chunk(result)
                chunk = self.waveform._chunks.get(self.start)
                if chunk is not None:
                    self._seed_overview(self.start, chunk)
                if result.get("splice_times"):
                    self.splice_times.update(result["splice_times"])
                    self.controller.refresh_splices()
                self._update_pending_peaks()
                local = getattr(self.waveform, "_local_peaks", None)
                if local is not None:
                    size = self.controller.owner.WAVE_CHUNK_SECONDS
                    first = math.floor(local["start"] / size)
                    last = math.floor((local["end"] - 1e-9) / size)
                    if all(self.waveform.has_chunk(i * size) and i * size not in self.dirty_ranges
                           for i in range(first, last + 1)):
                        self.waveform.set_local_peaks(None)
                        self._pcm_overlay = False

    def _failed(self, worker, start, error, version):
        if self._current_request(worker, version):
            self.worker = None
            self.peak_stage = None
            self.waveform.set_loading_stage(None)
            if self.overview_request:
                self.overview_errors.add(start)
            elif self.local_request is not None:
                self.prioritize_local = False
            elif self.detail_request is not None:
                self.detail_error = self.detail_request
            else:
                self.errors[start] = str(error)

    def _finished(self):
        worker = self.sender()
        if self.reader is worker:
            self.reader = None
            self.detail_request = None
            self.local_request = None
            self.overview_request = False
            self.peak_stage = None
            self.waveform.set_loading_stage(None)
            if self.worker is worker:
                self.worker = None
            self.controller.queue(continuing=True, background=self.background_request)


class DualWaveformController(QObject):
    _PAUSE_RADIUS = 0.4
    _PAUSE_RELEASE_RADIUS = 0.5
    _PAUSE_READ_MARGIN = 3.0

    def __init__(self, owner, retain_worker):
        super().__init__(owner)
        self.owner = owner
        self.retain_worker = retain_worker
        self.peak_budget = waveform_peak_budget() if owner._embedded else 64 * MIB
        self.pcm_budget = max(EDIT_PCM_MAX_BYTES, min(PCM_CACHE_MAX_BYTES, self.peak_budget))
        self._checkpoint_focus = None
        self._syncing = False
        self.view_direction = 0
        self._view_center = sum(owner.waveform.visible_range()) / 2
        self._pause_worker = None
        self._pause_request = None
        self._pause_source = None
        self._pause_envelope = None
        self._splice_move_origin = None
        self.lanes = []
        self.gain_sliders = []
        self.panel = QWidget(owner.wave_panel)
        self.panel.setObjectName("dualWaveformPanel")
        self.panel.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        layout = QVBoxLayout(self.panel)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        upper_source = None
        if not owner._embedded:
            controls = QWidget(self.panel)
            row = QHBoxLayout(controls)
            row.setContentsMargins(owner.CONTENT_MARGIN, 0, owner.CONTENT_MARGIN, 0)
            label = QLabel(_t("wave_upper"))
            row.addWidget(label)
            upper_source = PreviewComboBox()
            upper_source.setObjectName("waveformUpperSource")
            upper_source.setAccessibleName(label.text())
            upper_source.setToolTip(_t("wave_source_tip"))
            for key in ("audio_original", "wave_dubbed_original"):
                upper_source.addItem(_t(key))
            upper_source.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
            upper_source.currentIndexChanged.connect(self.sources_changed)
            row.addWidget(upper_source)
            row.addStretch()
            layout.addWidget(controls)
        self.plot_panel = QWidget(self.panel)
        plots = QVBoxLayout(self.plot_panel)
        plots.setContentsMargins(0, 0, 0, 0)
        plots.setSpacing(0)
        self.splitter = JoinedWaveformSplitter(owner.waveform, independent=owner._embedded)
        self.splitter.setObjectName("waveformTracksSplitter")
        plots.addWidget(self.splitter)
        layout.addWidget(self.plot_panel, 1)
        self.lower = AlignmentWaveformWidget(
            is_dark=owner.is_dark, snap_splice_move=self.snap_splice_move,
            loading_text_key="wave_adjusted_loading", splice_move_prefix=self._splice_move_prefix,
        )
        self.lower.setObjectName("lowerWaveform")
        owner.waveform.pair_wheel_with(self.lower)
        self.lower.set_footer_visible(False)
        self.lower.set_ruler_visible(False)
        self.lower.setMinimumHeight(96)
        for number, waveform in enumerate((owner.waveform, self.lower)):
            source = upper_source if number == 0 else None
            track = QWidget(self.splitter)
            track_layout = QHBoxLayout(track)
            track_layout.setContentsMargins(0, 0, 0, 0)
            track_layout.setSpacing(2)
            track_layout.addWidget(waveform, 1)
            gain_column = QVBoxLayout()
            gain_column.setContentsMargins(0, 6, 0, 6)
            gain = QSlider(Qt.Orientation.Vertical)
            gain.setObjectName("previewWaveGain")
            name = _t("wave_upper" if number == 0 else "wave_lower")
            gain.setAccessibleName(f'{_t("gain")} - {name}')
            gain.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
            gain.setRange(10, 100)
            gain.setValue(10)
            configurar_cor_slider_preview(gain)
            gain.installEventFilter(owner)
            gain.valueChanged.connect(lambda value, wave=waveform: wave.set_gain(value / 10.0))
            gain_column.addWidget(gain, 1, Qt.AlignmentFlag.AlignHCenter)
            track_layout.addLayout(gain_column)
            self.gain_sliders.append(gain)
            self.splitter.addWidget(track)
            waveform.enable_stable_loading()
            waveform.set_needle_visible(False)
            waveform.set_duration(owner._duration)
            waveform.set_position(owner._selected_time, follow=False)
            waveform.viewChanged.connect(lambda start, end, wave=waveform: self.sync_view(wave, start, end))
            waveform.resolutionChanged.connect(self.queue)
            self.lanes.append(_WaveformLane(self, waveform, 0 if number == 0 else 2, source))
        self.gain_icon = PreviewControlIcon("wave_height", _t("gain"))
        self.gain_icon.setToolTip("")
        if owner._embedded:
            gain_column.setContentsMargins(0, 6, 0, 0)
            gain_column.setSpacing(5)
            gain_column.addWidget(self.gain_icon, 0, Qt.AlignmentFlag.AlignHCenter)
        else:
            icon_row = QHBoxLayout()
            icon_row.setContentsMargins(0, 0, 0, 0)
            icon_row.addStretch()
            icon_row.addWidget(self.gain_icon)
            layout.addLayout(icon_row)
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
        self.lower.editGestureChanged.connect(self._edit_gesture_changed)
        self.lower.alignmentStarted.connect(owner._pause_player)
        if hasattr(owner, "clear_correction_waveform_draft"):
            self.lower.set_alignment_preview_handlers(self.preview_alignment, self._clear_alignment_preview,
                                                      move=self.preview_splice_move)
        self.lower.alignmentFinished.connect(self.apply_alignment)
        self.lower.alignmentResetRequested.connect(self.reset_splice_alignment)
        self.lower.spliceMoveStarted.connect(self.limit_splice_move)
        self.lower.spliceMoveFinished.connect(self.apply_splice_move)
        self.lower.spliceMoveResetRequested.connect(self.reset_splice_move)
        self.lower.spliceSelected.connect(self.select_splice)
        self.set_theme()
        self.refresh()

    def _edit_gesture_changed(self, active):
        for lane in self.lanes:
            lane.waveform.set_loading_suppressed(active, editing=lane.waveform is self.lower)

    def review(self):
        review = self.owner.parentWidget()
        while review is not None:
            if hasattr(review, "_waveform_alignment_value"):
                return review
            review = review.parentWidget()
        return None

    def shows_preview(self):
        return self.owner.show_waveform.isChecked()

    def focus_checkpoint(self, seconds):
        review = self.review()
        self._checkpoint_focus = (review._active_row if review is not None else None, seconds)

    def checkpoint_times(self):
        review = self.review()
        row = review._active_row if review is not None else None
        points = [(point.row, point.time) for point in self.lower._splices]
        focus = next((time for index, time in points if index == row), None)
        if self._checkpoint_focus is not None and self._checkpoint_focus[0] == row:
            focus = self._checkpoint_focus[1]
        times = sorted({time for _, time in points})
        if focus is None:
            return times
        before = [time for time in times if time < focus]
        after = [time for time in times if time > focus]
        neighbors = sorted(before[-1:] + after[:1], key=lambda time: abs(time - focus))
        return [focus, *neighbors, *reversed(before[:-1]), *after[1:]]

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

    def refresh_splices(self):
        review = self.review()
        plan = getattr(self.owner, "_waveform_preview_plan", None)
        lane = self.lanes[1]
        splices = []
        editable_rows = set()
        if review is not None and plan is not None and lane.signature is not None:
            for point in plan.get("initial_splices", ()):
                splices.append(WaveformSplice(
                    point["row"], point["time"], point["jump"],
                    checkpoint_label=self._checkpoint_label(review, point["row"], plan)))
            for point in plan["transitions"]:
                if "row" in point:
                    row = point["row"]
                    start, end = lane.splice_times.get(row, (point["time"], None))
                    mode = point.get("fill_mode")
                    fill_end = end if end is not None else start + max(0., point["jump"])
                    if any(left < fill_end and start < right
                           for left, right, _ in plan.get("audio_moves", ())):
                        mode = None
                    splices.append(WaveformSplice(row, start, point["jump"], end,
                                                 audio_fill=mode in ("loop", "auto") and point["jump"] > 0,
                                                 checkpoint_label=self._checkpoint_label(review, row, plan),
                                                 silent_fill=mode in ("silence", "silencio") and point["jump"] > 0))
                    if review._can_align_waveform(row):
                        editable_rows.add(row)
            for row, point in plan.get("neutral_checkpoints", {}).items():
                splices.append(WaveformSplice(row, point["time"], 0.,
                                             checkpoint_label=self._checkpoint_label(review, row, plan)))
                if review._can_align_waveform(row):
                    editable_rows.add(row)
            if plan.get("neutral_checkpoints"):
                splices.sort(key=lambda point: point.time)
            dragged = self.lower._dragged_splice
            if (self.owner._waveform_preview_is_draft and self.lower._alignment_uses_plan
                    and not self.lower._moving_splice and dragged is not None
                    and review._can_align_waveform(dragged.row)
                    and all(point.row != dragged.row for point in splices)):
                # A correção zero sai do plano de áudio, mas o gesto ainda usa a agulha.
                splices.append(WaveformSplice(
                    dragged.row, dragged.time, 0., checkpoint_label=dragged.checkpoint_label))
                splices.sort(key=lambda point: point.time)
                editable_rows.add(dragged.row)
        active_row = review._active_row if review is not None else None
        self.lower.set_splices(tuple(splices), editable_rows, active_row)
        if self.lower._dragged_splice is None and active_row in editable_rows and self._pause_magnet_enabled():
            self._prepare_pause_search(self._plan_splice(active_row), 0.0)

    @staticmethod
    def _checkpoint_label(review, row, plan):
        number = review.table.item(row, 5)
        displayed = plan.get("checkpoint_numbers", {}).get(
            row, number.text() if number is not None else str(row + 1))
        return f"{_t('checkpoint')} {displayed}"

    def queue(self, *, continuing=False, background=False):
        if not self.owner._closed and self.owner.show_waveform.isChecked():
            # Um bloco pronto libera o próximo sem a espera dos gestos do usuário.
            start, end = self.lower.visible_range()
            pending_fill = any(start < splice.end and splice.time < end
                               for splice in self.lower.pending_audio_fills())
            draft = getattr(self.owner, "_waveform_preview_is_draft", False)
            timer = self.owner._wave_timer
            lane = self.lanes[1]
            if lane.prioritize_local:
                if not timer.isActive() or timer.remainingTime() > lane.LOCAL_DELAY_MS:
                    timer.start(lane.LOCAL_DELAY_MS)
                return
            delay = self.owner.WAVE_DEBOUNCE_MS
            if not draft and (pending_fill or continuing and self.owner._embedded):
                delay = 12 if background and not pending_fill else 0
            if continuing and timer.isActive() and timer.remainingTime() <= delay:
                return
            timer.start(delay)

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
        center = (start + end) / 2
        if abs(center - self._view_center) > 1e-6:
            self.view_direction = 1 if center > self._view_center else -1
            self._view_center = center
        self._syncing = True
        try:
            for lane in self.lanes:
                if lane.waveform is not source:
                    lane.waveform.set_visible_range(start, end, preserve_zoom=True)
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
            review._activate_row(row, seek=False)

    def _plan_splice(self, row):
        plan = getattr(self.owner, "_waveform_preview_plan", None)
        if plan:
            return next((point for point in plan["transitions"] if point.get("row") == row),
                        plan.get("neutral_checkpoints", {}).get(row))
        return None

    def checkpoint_start(self, row, time):
        planned = self._plan_splice(row)
        # Só use a geometria renderizada quando ela corresponde ao corte atual.
        if planned is not None and math.isclose(planned["time"], time, rel_tol=0., abs_tol=1e-9):
            return next((point.time for point in self.lower._splices if point.row == row), time)
        return time

    def _pause_magnet_enabled(self):
        button = self.owner.btn_pause_magnet
        return button is not None and button.isChecked() and self.shows_preview()

    def _prepare_pause_search(self, point, delta):
        plan = self.owner._waveform_preview_plan
        source_start = plan.get("dubbed_start", 0.0)
        source_end = source_start + plan["duration"]
        source = (plan["path"], plan["audio_index"], source_start, source_end)
        if source != self._pause_source:
            self.cancel_pause_search()
            self._pause_source = source

        cut = point["cut"] + source_start
        jump = point["jump"]
        # Temporal cuts are at the end of a removal, segmented cuts at its start.
        if jump >= 0:
            left, right = cut - 0.04, cut + 0.04
        elif "dubbed_start" in plan:
            left, right = cut - 0.05, cut - jump + 0.05
        else:
            left, right = cut + jump - 0.05, cut + 0.05

        wanted_start = max(0.0, source_start, left + delta - self._PAUSE_RADIUS)
        wanted_end = min(source_end, right + delta + self._PAUSE_RADIUS)
        if self._pause_request is not None:
            start, end = self._pause_request
            if start <= wanted_start and wanted_end <= end:
                return left, right
        start = max(0.0, source_start, left + delta - self._PAUSE_READ_MARGIN)
        end = min(source_end, right + delta + self._PAUSE_READ_MARGIN)
        if 0 < end - start <= 60.0:
            if self._pause_worker is not None:
                self._pause_worker.cancel()
            self._pause_request = start, end
            worker = WaveformPreviewWorker(source[0], source[1], start, end - start, clip_to_audio=True)
            self._pause_worker = worker
            worker.ready.connect(self._pause_search_ready)
            worker.finished.connect(self._pause_search_finished)
            self.retain_worker(worker)
            worker.start()
        return left, right

    def _pause_search_ready(self, chunk):
        if self.sender() is not self._pause_worker or self.owner._closed:
            return
        amplitudes = np.max(np.abs(chunk["peaks"]), axis=1)
        if not amplitudes.size:
            return
        reference = np.percentile(amplitudes, 99.5)
        quiet = amplitudes < reference * 0.06
        edges = np.flatnonzero(np.diff(quiet, prepend=False, append=False))
        ranges = chunk["start"] + edges.reshape(-1, 2) * chunk["step"]
        ranges[:, 1] = np.minimum(ranges[:, 1], chunk["end"])
        self._pause_envelope = (chunk["start"], chunk["end"], ranges)

    def _pause_search_finished(self):
        if self.sender() is self._pause_worker:
            self._pause_worker = None

    def cancel_pause_search(self):
        if self._pause_worker is not None:
            self._pause_worker.cancel()
            self._pause_worker = None
        self._pause_request = None
        self._pause_source = None
        self._pause_envelope = None

    def snap_splice_move(self, row, delta, lower, upper, locked_pause=None):
        point = self._splice_move_origin or self._plan_splice(row)
        if point is None or not self._pause_magnet_enabled():
            return delta, None
        previous_source = self._pause_source
        left, right = self._prepare_pause_search(point, delta)
        # Keep the acquired pause through small pointer reversals and envelope refreshes.
        if locked_pause is not None and self._pause_source == previous_source:
            first, last = max(lower, locked_pause[0]), min(upper, locked_pause[1])
            if first <= last:
                candidate = min(max(delta, first), last)
                if abs(candidate - delta) <= self._PAUSE_RELEASE_RADIUS:
                    return candidate, locked_pause
        if not delta or self._pause_envelope is None:
            return delta, None
        start, end, quiet_ranges = self._pause_envelope
        if left + delta < start or right + delta > end:
            return delta, None

        # Convert source pauses to the same millisecond precision as the drag.
        closest = delta
        pause = None
        distance = self._PAUSE_RADIUS + 1e-9
        for quiet_start, quiet_end in quiet_ranges:
            first = max(lower, math.ceil((quiet_start - left) * 1000 - 1e-7) / 1000)
            last = min(upper, math.floor((quiet_end - right) * 1000 + 1e-7) / 1000)
            if first <= last:
                candidate = min(max(delta, first), last)
                if abs(candidate - delta) < distance:
                    closest, distance = candidate, abs(candidate - delta)
                    pause = (first, last)
        return closest, pause

    def _splice_move_prefix(self, splice, delta):
        plan = self.owner._waveform_preview_plan
        if plan is None:
            return 0.
        points = [{**point, "cut": point["cut"] + delta} if point.get("row") == splice.row else point
                  for point in plan["transitions"]]
        return unchanged_preview_prefix(plan, {**plan, "transitions": points}, self.lanes[1].splice_times)

    def limit_splice_move(self, row, lower, upper):
        review = self.review()
        point = self._plan_splice(row)
        self._splice_move_origin = point
        if review is None or point is None:
            self.lower.set_splice_move_limits(0.0, 0.0)
            return
        limits = review._waveform_splice_move_limits(row, point["cut"], point["time"], lower, upper)
        self.lower.set_splice_move_limits(*limits)

    def preview_splice_move(self, row, delta):
        review = self.review()
        point = self._splice_move_origin
        if point is None or review is None:
            return None
        return review._preview_waveform_splice_move(row, point["cut"] + delta, point["time"] + delta)

    def _clear_alignment_preview(self):
        self._splice_move_origin = None
        self.owner.clear_correction_waveform_draft()

    def apply_splice_move(self, row, delta):
        review = self.review()
        point = self._splice_move_origin or self._plan_splice(row)
        if review is not None and point is not None and delta:
            origin = point["cut"], point["time"]
            review._move_waveform_splice(row, point["cut"] + delta, point["time"] + delta, origin=origin)
        self.refresh()
        self.queue()

    def reset_splice_move(self, row):
        review = self.review()
        point = self._plan_splice(row)
        if review is None or point is None:
            return
        self.select_splice(row)
        if review._reset_waveform_splice_move(row, point["cut"], point["time"]):
            self.refresh()
            self.queue()

    def preview_alignment(self, row, delta):
        review = self.review()
        if review is not None and hasattr(review, "_preview_waveform_alignment"):
            return review._preview_waveform_alignment(row, delta)
        return None

    def apply_alignment(self, row, delta):
        review = self.review()
        if review is not None and delta:
            shift = review._waveform_alignment_value(row)
            if abs(shift + delta) <= 1e-9:
                review._reset_waveform_alignment(row)
            else:
                review._apply_waveform_alignment(delta, row)
        self.refresh()
        self.queue()

    def reset_splice_alignment(self, row):
        self.select_splice(row)
        review = self.review()
        if review is not None:
            review._reset_waveform_alignment()
            self.refresh()
            self.queue()

    def set_theme(self):
        self.lower.set_theme(self.owner.is_dark)
        self.splitter.set_divider_color(self.owner.waveform._palette()["grid"])
        self.shared_needle.update()
        for lane in self.lanes:
            if lane.source is not None:
                lane.source.set_popup_theme(*self.owner._popup_theme_colors)

    def cancel(self):
        self.cancel_pause_search()
        self.owner.waveform.stop_zoom_animation()
        self.shared_needle.clear_zoom_notice()
        for lane in self.lanes:
            lane.cancel()
            lane.cancel_pcm()
            if self.owner._closed:
                lane.release()

    def stop_background(self):
        for lane in self.lanes:
            lane.stop_background()
