"""Picos de uma edição a partir das amostras fonte, na régua da saída."""

from dataclasses import dataclass, replace
import math

import numpy as np

from utils.audio_move import audio_pieces, moved_audio
from utils.temporal_audio_preview import temporal_audio_ranges


RATE = 48000
NATIVE_RATES = (44100, 48000)
WINDOW_SECONDS = 45.
SOURCE_MARGIN_SECONDS = 300.
MAX_SOURCE_SECONDS = WINDOW_SECONDS + 2 * SOURCE_MARGIN_SECONDS
PCM_BLOCK_SECONDS = 30
EDIT_PCM_MAX_BYTES = 40 * 1024 * 1024
PCM_CACHE_MAX_BYTES = 128 * 1024 * 1024
PCM_RENDER_SOURCE_SECONDS = 150.


@dataclass(frozen=True)
class _Span:
    left: int
    right: int
    source: int | None
    period: int = 0
    phase: int = 0
    auto_fill: int | None = None

    def source_interval(self, left, right):
        if self.period:
            return self.source, self.source + self.period
        return self.source + left - self.left, self.source + right - self.left


def _spans(plan, end_frame):
    rate = plan["sample_rate"]
    if rate not in NATIVE_RATES:
        return None
    segmented = "dubbed_start" in plan
    moved = bool(plan.get("audio_moves") or plan.get("initial_move_ms"))
    if moved and plan.get("dubbed_start"):
        return None
    offset = plan.get("dubbed_start", 0.)
    if not moved:
        if segmented:
            cursor = max(0., -plan["first_offset"])
            for point in plan["transitions"]:
                if point["cut"] + 1e-9 < cursor:
                    return None
                cursor = point["cut"] - min(0., point["jump"])
        else:
            try:
                temporal_audio_ranges(plan["duration"], plan["first_offset"], plan["transitions"])
            except ValueError:
                return None
    pieces = moved_audio(plan)[0] if moved else audio_pieces(plan)
    if (pieces and not moved and not segmented and not plan.get("constant_offset_review")
            and pieces[0].kind == "silence"):
        pieces[0] = replace(pieces[0], duration=round(pieces[0].duration * 1000) / 1000)
    position = 0.
    spans = []
    for piece in pieces:
        duration, source, period, auto_fill = piece.duration, None, 0, None
        if piece.kind == "audio":
            source = round((piece.start + offset) * rate)
        elif piece.kind == "fill":
            point = plan["transitions"][piece.fill_index]
            mode = point["fill_mode"]
            if mode == "loop":
                length = min(point["jump"], 1.5, plan["duration"] - point["cut"])
                if length < .015:
                    return None
                source = round((point["cut"] + offset) * rate)
                period = round(length * rate)
            elif segmented and mode == "auto":
                auto_fill = piece.fill_index
            elif segmented and not moved:
                duration = point["jump"]
        left = round(position * rate)
        position += duration
        right = min(end_frame, round(position * rate))
        if right > left:
            phase = round(piece.start * rate)
            spans.append(_Span(left, right, source, period, phase, auto_fill))
        if right >= end_frame:
            break
    return spans


def preview_interval(start, end, focus, duration):
    """Mantém a prévia de edição limitada à área visível em torno da agulha."""
    width = min(end - start, WINDOW_SECONDS)
    left = max(start, min(focus - width / 2, end - width))
    return math.floor(left * 1000) / 1000, min(duration, math.ceil((left + width) * 1000) / 1000)


def source_interval(plan, start, end, *, margin=SOURCE_MARGIN_SECONDS, limit=MAX_SOURCE_SECONDS):
    """Limites na régua da mídia, com margem para alterar cortes e correções."""
    rate = plan["sample_rate"]
    first, last = round(start * rate), round(end * rate)
    spans = _spans(plan, last)
    if spans is None:
        return None
    required = [span.source_interval(max(first, span.left), min(last, span.right))
                for span in spans if span.source is not None and span.left < last and first < span.right]
    if not required:
        return None
    first_source = min(a for a, _ in required)
    last_source = max(b for _, b in required)
    capacity = round(limit * rate)
    if last_source - first_source > capacity:
        return None
    margin = round(margin * rate)
    left = max(0, first_source - margin)
    right = min(round((plan["duration"] + max(0., plan.get("dubbed_start", 0.))) * rate),
                last_source + margin)
    if right - left > capacity:
        left = max(left, min(right - capacity, (first_source + last_source - capacity) // 2))
        right = left + capacity
    return (left, right) if right > left else None


def pcm_bounds(first, last, block):
    """Todas as leituras começam nas mesmas fronteiras da mídia."""
    return first // block * block, math.ceil(last / block) * block


def pcm_prefetch_blocks(plan, editing, visible, block_limit):
    """Ordena a edição, o restante da área visível e as margens em amostras."""
    required = source_interval(plan, *editing, margin=0.)
    bounds = source_interval(plan, *editing)
    if required is None or bounds is None:
        return (), frozenset()
    visible_bounds = source_interval(plan, *visible, margin=0.) or required
    size = PCM_BLOCK_SECONDS * plan["sample_rate"]
    first, last = pcm_bounds(*bounds, size)
    edit_left, edit_right = pcm_bounds(*required, size)
    visible_left, visible_right = pcm_bounds(*visible_bounds, size)
    center = sum(required) / 2
    editing_blocks = frozenset(range(edit_left, edit_right, size))
    starts = sorted(range(first, last, size), key=lambda start: (
        start not in editing_blocks, not visible_left <= start < visible_right,
        abs(start + size / 2 - center), start))
    return tuple(starts[:block_limit]), editing_blocks


def automatic_fills(plan, start, end):
    rate = plan["sample_rate"]
    first, last = round(start * rate), round(end * rate)
    return sorted({span.auto_fill for span in _spans(plan, last) or ()
                   if span.auto_fill is not None and first < span.right and span.left < last})


def _available_interval(plan, start, end, focus):
    """A parte ao redor da agulha cujo áudio independe do Automático."""
    rate = plan["sample_rate"]
    first, last = round(start * rate), round(end * rate)
    current = first
    usable = []
    for span in _spans(plan, last) or ():
        if span.auto_fill is None or span.right <= first:
            continue
        if span.left > current:
            usable.append((current, min(span.left, last)))
        current = span.right
    if current < last:
        usable.append((current, last))
    if not usable:
        return None
    needle = round(focus * rate)
    left, right = min(usable, key=lambda interval: (
        max(interval[0] - needle, 0, needle - interval[1]), interval[0] - interval[1]))
    # Conserva os bins globais de 1 ms na cobertura sobreposta à waveform.
    if left == first and right == last:
        return start, end
    return math.ceil(left * 1000 / rate) / 1000, math.floor(right * 1000 / rate) / 1000


def pcm_peaks(data, start, end, rate, samples_per_bin):
    """Extremos de todos os canais pelas fronteiras temporais de cada bin."""
    step = 1 / rate if samples_per_bin == 1 else samples_per_bin / RATE
    if rate == RATE or samples_per_bin == 1:
        bins = np.arange(0, len(data), samples_per_bin)
    else:
        bins = np.rint((start + np.arange(math.ceil((end - start) / step - 1e-7)) * step) * rate)
        bins = bins.astype(np.intp) - round(start * rate)
        bins = bins[bins < len(data)]
    pcm = data.reshape(-1)
    offsets = bins * data.shape[1]
    peaks = np.column_stack((np.minimum.reduceat(pcm, offsets), np.maximum.reduceat(pcm, offsets)))
    return {"start": start, "end": end, "step": step, "peaks": peaks.astype(np.float32) / 32768}


class _PCMRendering:
    def render_pcm(self, plan, start, end, *, fills=None):
        """Só publica um intervalo que possa montar com PCM válido para o plano atual."""
        if plan["sample_rate"] != self.rate:
            return None
        first, last = round(start * self.rate), round(end * self.rate)
        if last <= first:
            return None
        spans = _spans(plan, last)
        if spans is None:
            return None
        needed = []
        filled = []
        for span in spans:
            left, right = max(first, span.left), min(last, span.right)
            if right <= left:
                continue
            if span.auto_fill is not None:
                if fills is None or span.auto_fill not in fills:
                    return None
                samples = fills[span.auto_fill]
                if samples is not None:
                    origin = span.phase + left - span.left
                    portion = samples[origin:origin + right - left]
                    filled.append((left - first, portion))
            elif span.source is not None:
                a, b = span.source_interval(left, right)
                parts = self._sample_parts(a, b)
                if parts is None:
                    return None
                needed.append((span, left, right, parts))
        data = np.zeros((last - first, 2), dtype=np.int16)
        for origin, portion in filled:
            data[origin:origin + len(portion)] = portion
        for span, left, right, parts in needed:
            target = data[left - first:right - first]
            if span.period:
                source = parts[0] if len(parts) == 1 else np.concatenate(parts)
                indices = (np.arange(left - span.left, right - span.left) + span.phase) % span.period
                target[:] = source[indices]
            else:
                for part in parts:
                    target[:len(part)] = part
                    target = target[len(part):]
        return data

    def render(self, plan, start, end, samples_per_bin, *, focus=None):
        if focus is not None:
            interval = _available_interval(plan, start, end, focus)
            if interval is None:
                return None
            start, end = interval
        if samples_per_bin == 1:
            start = math.floor(start * self.rate) / self.rate
            end = math.ceil(end * self.rate) / self.rate
        data = self.render_pcm(plan, start, end)
        if data is None:
            return None
        return pcm_peaks(data, start, end, self.rate, samples_per_bin)


@dataclass(frozen=True)
class WaveformPCM(_PCMRendering):
    start: int
    samples: np.ndarray
    rate: int = RATE
    # Só a leitura que verificou os timestamps pode reutilizar as duas réguas.
    track_origin_matches_media: bool = False

    @property
    def end(self):
        return self.start + len(self.samples)

    def covers(self, first, last):
        return self.start <= first <= last <= self.end

    def _sample_parts(self, first, last):
        if self.covers(first, last):
            return (self.samples[first - self.start:last - self.start],)
        return None


@dataclass(frozen=True)
class WaveformPCMBlocks(_PCMRendering):
    """Vista dos blocos em ordem temporal, compartilhada sem copiar amostras."""

    blocks: tuple[WaveformPCM, ...]
    rate: int
    track_origin_matches_media: bool

    def _sample_parts(self, first, last):
        if first > last:
            return None
        parts = []
        for block in self.blocks:
            if block.end <= first:
                continue
            if first < block.start:
                break
            end = min(last, block.end)
            parts.append(block.samples[first - block.start:end - block.start])
            if end == last:
                return parts
            first = end
        return None

    def covers(self, first, last):
        return self._sample_parts(first, last) is not None

    def window(self, first, last):
        """Retém somente os blocos usados pela renderização em andamento."""
        blocks = tuple(block for block in self.blocks if first < block.end and block.start < last)
        window = replace(self, blocks=blocks)
        return window if window.covers(first, last) else None
