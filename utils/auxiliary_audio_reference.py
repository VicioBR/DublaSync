"""Evidência acústica auxiliar no relógio do contêiner de cada fonte."""

from collections import OrderedDict
from dataclasses import dataclass
from fractions import Fraction
import math
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from threading import Lock
from time import monotonic

import numpy as np
from scipy.signal import resample_poly
from scipy.io import wavfile

from utils.audio_track_language import audio_track_language
from utils.core_logic import _stream_duration, extract_audio_chunk
from utils.smart_sync import RATE, _measure


WINDOW = 2.0
ANCHOR_COUNT = 9
MIN_PAIRED = 3
MAX_PCM_BYTES = 24 * 1024 * 1024
SPEED_RATIOS = tuple(Fraction(n, d) for n, d in
                     ((24, 25), (25, 24), (1000, 1001), (1001, 1000),
                      (49, 50), (50, 49), (99, 100), (100, 99)))
NORMAL_SPEED = Fraction(1)


def _seconds(value, default=None):
    try:
        number = float(value)
    except (ValueError, TypeError):
        return default
    return number if math.isfinite(number) else default


@dataclass(frozen=True)
class Track:
    path: str
    index: int
    lead: float
    end: float
    language: str | None

    @classmethod
    def from_metadata(cls, path, index, metadata):
        duration, _, probe, streams = metadata
        stream = streams[index]
        origin = _seconds(probe.get("format", {}).get("start_time"))
        if origin is None:
            starts = [_seconds(item.get("start_time")) for item in probe.get("streams", streams)]
            origin = min((start for start in starts if start is not None), default=0.0)
        duration = _seconds(duration, 0.)
        lead = max(0., _seconds(stream.get("start_time"), origin) - origin)
        end = min(duration, lead + (_stream_duration(stream) or duration))
        return cls(str(path), index, lead, end, audio_track_language(stream))


def choose_track(streams, dubbing_index, selection):
    """-2 representa a única candidata automática; -1, seguir sem auxiliar."""
    if selection == -2:
        others = [index for index in range(len(streams)) if index != dubbing_index]
        return others[0] if len(others) == 1 else None
    if type(selection) is int and 0 <= selection < len(streams) and selection != dubbing_index:
        return selection
    return None


def _check(cancel):
    if cancel():
        raise InterruptedError()


class _AudioWindows:
    def __init__(self, directory, cancel):
        self.output = str(Path(directory) / "auxiliary.wav")
        self.cancel = cancel
        self.clips = OrderedDict()
        self.size = 0

    def read(self, track, start, end):
        _check(self.cancel)
        left = max(math.ceil(track.lead * 1000), round(start * 1000))
        right = min(math.floor(track.end * 1000), round(end * 1000))
        if right <= left:
            return left / 1000, np.empty((0, 2), dtype=np.float32)
        for key in reversed(self.clips):
            source, first, last = key
            if source == track and first <= left and right <= last:
                pcm = self.clips[key]
                self.clips.move_to_end(key)
                return left / 1000, pcm[(left - first) * (RATE // 1000):(right - first) * (RATE // 1000)]
        extract_audio_chunk(track.path, self.output, left / 1000, (right - left) / 1000,
                            track.index, self.cancel, channels=2)
        _, samples = wavfile.read(self.output)
        pcm = samples.astype(np.float32) / 32768.
        key = track, left, right
        self.clips[key] = pcm
        self.size += pcm.nbytes
        while self.size > MAX_PCM_BYTES:
            _, discarded = self.clips.popitem(last=False)
            self.size -= discarded.nbytes
        return left / 1000, pcm


def _match(read, source, target, expected, radius, cancel, *, original, ratios=(NORMAL_SPEED,)):
    start, pcm = source
    if len(pcm) < RATE * .75:
        return None
    target_start, candidate = read(target, expected - radius, expected + len(pcm) / RATE + radius)
    if len(candidate) < len(pcm) + .125 * RATE:
        return None
    for ratio in ratios:
        _check(cancel)
        needle = pcm if ratio == NORMAL_SPEED else resample_poly(pcm, ratio.numerator, ratio.denominator, axis=0)
        if len(candidate) < len(needle) + .125 * RATE:
            continue
        peaks, _ = _measure(needle, candidate, start - target_start)
        _check(cancel)
        if not peaks:
            continue
        offset, score, method = max(peaks, key=lambda peak: peak[1])
        minimum = (.56 if method == "pcm" else .60) if original else (.40 if method == "pcm" else .49)
        position = start - offset - target_start
        tail = (len(candidate) - len(needle)) / RATE - position
        if score < minimum or min(position, tail) < .045:
            continue
        if any(abs(other - offset) > .060 and quality >= max(minimum, score * .88)
               for other, quality, _ in peaks):
            continue
        return offset + (len(pcm) - len(needle)) / (2 * RATE), score, ratio
    return None


@dataclass(frozen=True)
class Anchor:
    time: float
    original_offset: float
    internal_offset: float
    confidence: float

    @property
    def offset(self):
        return self.original_offset + self.internal_offset


@dataclass(frozen=True)
class Evidence:
    anchors: tuple
    reference_lead: float
    dubbing_lead: float
    breaks: tuple
    internal_spread: float

    def offset_at(self, time, *, reference_native=False, dubbing_native=False):
        """Interpola somente entre âncoras válidas do mesmo trecho."""
        container_time = time + self.reference_lead * reference_native
        if len(self.anchors) < MIN_PAIRED:
            return None
        closest = sorted(self.anchors, key=lambda anchor: abs(anchor.time - container_time))[:2]
        a, b = sorted(closest, key=lambda anchor: anchor.time)
        if abs(a.internal_offset - b.internal_offset) > .08 + .002 * (b.time - a.time):
            return None
        if any(min(a.time, container_time) < cut < max(b.time, container_time) for cut in self.breaks):
            if min(abs(a.time - container_time), abs(b.time - container_time)) > WINDOW:
                return None
            offset = closest[0].offset
        else:
            spacing = b.time - a.time
            if min(abs(a.time - container_time), abs(b.time - container_time)) > spacing:
                return None
            ratio = (container_time - a.time) / spacing
            offset = a.offset + ratio * (b.offset - a.offset)
        return offset - self.reference_lead * reference_native + self.dubbing_lead * dubbing_native

    def break_bracket(self, left, right, old, new, *, native=False):
        reference_lead = self.reference_lead if native else 0.
        shift = (self.dubbing_lead - self.reference_lead) if native else 0.
        candidates = []
        for a, b in zip(self.anchors, self.anchors[1:]):
            if not any(a.time < cut < b.time for cut in self.breaks):
                continue
            if (abs(a.offset + shift - old) > .15 or abs(b.offset + shift - new) > .15
                    or abs(a.internal_offset - b.internal_offset) > .08):
                continue
            lo, hi = max(left, a.time - reference_lead - WINDOW), min(right, b.time - reference_lead + WINDOW)
            if lo < hi:
                candidates.append((lo, hi))
        return candidates[0] if len(candidates) == 1 else None

    def time_scale_at(self, time, offset):
        following = self.offset_at(time + 5.)
        if following is None:
            return 1.
        scale = 1. - (following - offset) / 5.
        return scale if .94 <= scale <= 1.06 and abs(scale - 1.) >= .0004 else 1.


def _collect(reference, auxiliary, dubbing, read, cancel, bounds):
    start, end = bounds
    start = max(start, reference.lead) + WINDOW / 2 + .15
    end = min(end, reference.end) - WINDOW / 2 - .15
    if end - start < (MIN_PAIRED - 1) * WINDOW:
        return (), ()
    count = min(ANCHOR_COUNT, 1 + int((end - start) / WINDOW))
    times = np.linspace(start, end, count)
    matched, anchors = [], []
    wide_attempts = 0
    preferred_speed = NORMAL_SPEED
    for time in times:
        _check(cancel)
        a = read(reference, time - WINDOW / 2, time + WINDOW / 2)
        previous = matched[-1][1] if matched else reference.lead - auxiliary.lead
        if len(matched) >= 2:
            t0, p0 = matched[-2][:2]
            t1, p1 = matched[-1][:2]
            slope = (p1 - p0) / (t1 - t0)
            if abs(slope) < .06:
                previous += slope * (time - t1)
        expected = a[0] - previous
        ratios = tuple(dict.fromkeys((preferred_speed, NORMAL_SPEED, *SPEED_RATIOS)))
        ab = _match(read, a, auxiliary, expected, 12., cancel, original=True, ratios=ratios)
        if ab is None and wide_attempts < 3:
            wide_attempts += 1
            ab = _match(read, a, auxiliary, expected, 60., cancel, original=True,
                        ratios=tuple(dict.fromkeys((preferred_speed, NORMAL_SPEED))))
        if ab is None:
            continue
        ab_offset, ab_score, preferred_speed = ab
        matched.append((float(time), ab_offset, ab_score))
        matched_length = WINDOW * float(preferred_speed)
        start_b = a[0] + WINDOW / 2 - ab_offset - matched_length / 2
        b = read(auxiliary, start_b, start_b + matched_length)
        previous = anchors[-1].internal_offset if anchors else auxiliary.lead - dubbing.lead
        bc = _match(read, b, dubbing, b[0] - previous, 3., cancel, original=False)
        if bc is None:
            bc = _match(read, b, dubbing, b[0] - previous, 12., cancel, original=False)
        if bc is not None:
            bc_offset, bc_score, _ = bc
            anchors.append(Anchor(float(time), ab_offset, bc_offset, min(ab_score, bc_score)))
    return tuple(matched), tuple(anchors)


def _trend(matched, window):
    if len(matched) < 2:
        return 0., 1., ()
    slopes = [(b[1] - a[1]) / (b[0] - a[0]) for a, b in zip(matched, matched[1:])]
    slope = median(slopes)
    if abs(slope) > .07:
        slope = 0.
    breaks = tuple((a[0] + b[0]) / 2 for (a, b), local in zip(zip(matched, matched[1:]), slopes)
                   if abs(local - slope) * (b[0] - a[0]) > max(.20, window * .01))
    return median(offset - slope * time for time, offset, _ in matched), 1. - slope, breaks


def _signature(track):
    stat = Path(track.path).stat()
    return track, stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


class AuxiliaryReference:
    """Seleção imutável de faixas e cache curto de evidências por fontes e intervalo."""

    def __init__(self, reference, auxiliary, dubbing):
        if auxiliary.path != dubbing.path or auxiliary.index == dubbing.index:
            raise ValueError("A faixa auxiliar deve ser distinta da dublagem e pertencer à mesma mídia.")
        self.reference, self.auxiliary, self.dubbing = reference, auxiliary, dubbing
        self._cached = OrderedDict()
        self._lock = Lock()

    @classmethod
    def from_selection(cls, reference_path, reference_index, reference_metadata,
                       dubbing_path, dubbing_index, dubbing_metadata, selection):
        if not reference_metadata or not dubbing_metadata:
            return None
        index = choose_track(dubbing_metadata[3], dubbing_index, selection)
        if index is None:
            return None
        return cls(Track.from_metadata(reference_path, reference_index, reference_metadata),
                   Track.from_metadata(dubbing_path, index, dubbing_metadata),
                   Track.from_metadata(dubbing_path, dubbing_index, dubbing_metadata))

    def analyze(self, cancel, report, *, bounds=None):
        started = monotonic()
        bounds = bounds or (0., self.reference.end)
        tracks = self.reference, self.auxiliary, self.dubbing
        track = self.auxiliary
        try:
            _check(cancel)
            key = tuple(map(_signature, tracks)), bounds
            with self._lock:
                cached = self._cached.get(key)
            if cached is not None:
                evidence, status, detail = cached
                reused = True
            else:
                with TemporaryDirectory(prefix="dublasync-aux-") as directory:
                    matched, anchors = _collect(*tracks, _AudioWindows(directory, cancel).read, cancel, bounds)
                _check(cancel)
                if tuple(map(_signature, tracks)) != key[0]:
                    report("aux_unavailable", "[AUX] discarded=source_changed")
                    return None
                initial, speed, cuts = _trend(matched, WINDOW)
                spread = max((a.internal_offset for a in anchors), default=0.) - min(
                    (a.internal_offset for a in anchors), default=0.)
                span = anchors[-1].time - anchors[0].time if len(anchors) >= MIN_PAIRED else 0.
                status = "aux_available"
                evidence = None
                if len(matched) < MIN_PAIRED:
                    status = "aux_incompatible"
                elif span < max((MIN_PAIRED - 1) * WINDOW, (bounds[1] - bounds[0]) * .35):
                    status = "aux_unconfirmed"
                else:
                    evidence = Evidence(anchors, self.reference.lead, self.dubbing.lead, cuts, spread)
                detail = (f"matches={len(matched)} paired={len(anchors)} "
                          f"confidence={median([a.confidence for a in anchors]) if anchors else 0.:.3f} "
                          f"original_offset={initial:+.3f}s speed={speed:.8f} breaks={cuts} "
                          f"internal_offset={median([a.internal_offset for a in anchors]) if anchors else 0.:+.3f}s "
                          f"internal_spread={spread:.3f}s decision={status}")
                with self._lock:
                    self._cached[key] = evidence, status, detail
                    while len(self._cached) > 8:
                        self._cached.popitem(last=False)
                reused = False
            _check(cancel)
            report(status, f"[AUX] track={track.index + 1} language={track.language or 'und'} "
                   f"reference_language={self.reference.language or 'und'} "
                   f"leads={[round(source.lead, 4) for source in tracks]} {detail} "
                   f"cached={reused} elapsed={monotonic() - started:.2f}s")
            return evidence
        except InterruptedError:
            raise
        except (OSError, ValueError, RuntimeError) as error:
            _check(cancel)
            report("aux_unavailable", f"[AUX] track={track.index + 1} discarded={error} "
                   f"elapsed={monotonic() - started:.2f}s")
            return None
