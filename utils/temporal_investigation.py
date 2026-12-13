"""Local evidence for Temporal, in the source clock of each audio track."""

from collections import Counter, OrderedDict
from dataclasses import dataclass
from fractions import Fraction
from math import ceil, floor, inf
from pathlib import Path
from time import perf_counter

import numpy as np
from scipy.signal import resample_poly

from utils import segmented_localization as pcm, segmented_refinement as seam
from utils import sincronia_trechos as acoustic
from utils.process_control import run_cancellable
from utils.temporal_read_cache import TemporalReadProfile


@dataclass(frozen=True)
class Observation:
    time: float
    offset: float
    adaptive: bool = False
    method: str = "grid"


def _median(values):
    return float(np.median(list(values)))


def _runs(points, slope, tolerance):
    blocks = []
    for point in points:
        level = point.offset - slope * point.time
        if not blocks or abs(level - blocks[-1]["level"]) > tolerance:
            blocks.append({"level": level, "points": []})
        block = blocks[-1]
        block["points"].append(point)
        block["level"] = _median(p.offset - slope * p.time for p in block["points"])
    return blocks


def _independent(points):
    selected = []
    for point in points:
        if not selected or point.time - selected[-1].time >= 8.:
            selected.append(point)
    return selected


def diagnose(points, tolerance, eligible_span=0.):
    """Use observations across the span, without counting dense probes as extra votes."""
    result = _fit_drift(points, tolerance, eligible_span)
    if result["requires_speed_correction"]:
        return result
    # A long correlation can locate the right passage but assign its offset
    # to the start of the window. Short PCM windows give a tighter clock for
    # testing a trend when they independently cover enough of the media.
    local_pcm = [point for point in points if point.method == "pcm"]
    if 5 <= len(local_pcm) < len(points):
        local_result = _fit_drift(local_pcm, tolerance, eligible_span)
        if local_result["requires_speed_correction"]:
            return {**local_result, "speed_evidence": "local_pcm"}
    return result


def _fit_drift(points, tolerance, eligible_span):
    sparse = _independent(points)
    pairs = [(p.time, p.offset) for p in sparse]
    base = {"kind": "constant", "speed_factor": 1., "requires_speed_correction": False, "slope": 0.}
    if len(sparse) < 5:
        return base
    t, y = np.asarray(pairs).T
    span = float(t[-1] - t[0])
    if span < max(85., .45 * eligible_span):
        return base
    dt, dy = np.diff(t), np.diff(y)
    slope = float(np.median(dy / dt))
    agrees = np.abs(dy - slope * dt) <= np.maximum(tolerance, abs(slope) * dt * .35)
    covered = float(dt[agrees].sum())
    if abs(slope) * span < max(.10, tolerance * 4.) or covered < .60 * span or agrees.sum() < 4:
        return base
    # A single edit can dominate a global fit. Require both a persistent
    # local trend and a decrease in residuals once each block has its intercept.
    blocks = _runs(sparse, slope, max(.025, tolerance * 1.5))
    supported = [b for b in blocks if len(_independent(b["points"])) >= 2]
    if not supported:
        return base
    flat_errors, trend_errors = [], []
    for block in supported:
        level = _median(p.offset for p in block["points"])
        flat_errors.extend(abs(p.offset - level) for p in block["points"])
        trend_errors.extend(abs(p.offset - slope * p.time - block["level"]) for p in block["points"])
    if _median(trend_errors) >= _median(flat_errors) * .65 + .002:
        return base
    segments = [{"pts": [(p.time, p.offset) for p in b["points"]]} for b in supported]
    shared = pcm.temporal_diagnosis(pairs, segments)
    report = {"kind": "speed", "speed_factor": 1. - slope,
              "requires_speed_correction": True, "slope": slope, "supported_seconds": covered}
    if shared.get("requires_speed_correction"):
        candidate = shared["slope"]
        if abs(candidate - slope) <= max(2e-5, abs(slope) * .25):
            report.update(slope=candidate, speed_factor=1. - candidate)
    independent_factor = pcm.estimate_speed_factor(pairs)
    if independent_factor is not None:
        report["estimated_speed_factor"] = independent_factor
    return report


def confirmed_blocks(points, slope, tolerance):
    blocks = _runs(points, slope, max(tolerance, .025) * (1.5 if slope else 1.))
    accepted = []
    for index, block in enumerate(blocks):
        independent = _independent(block["points"])
        count = len(independent)
        if not (count >= 3 or (count >= 2 and (slope or any(p.adaptive for p in block["points"])))
                or (index == 0 and count == 1 and not slope)):
            continue
        if accepted and abs(block["level"] - accepted[-1]["level"]) <= tolerance:
            block["points"] = accepted.pop()["points"] + block["points"]
            block["level"] = _median(p.offset - slope * p.time for p in block["points"])
        accepted.append(block)
    return accepted


class _BudgetExhausted(Exception):
    pass


class TemporalInvestigation:
    MAX_PROBES = 24
    MAX_GRID_READS = 53
    MAX_GRID_SECONDS = 20.
    MAX_TRANSITION_READS = 11
    MAX_TRANSITION_SECONDS = 20.
    MAX_FADE_READS = 6
    MAX_FADE_SECONDS = 10.
    MAX_WIDE_READS = 36
    MAX_WIDE_SECONDS = 20.
    LOCAL_BRACKET_SECONDS = 78.
    CACHE_BYTES = 12 * 1024 * 1024
    FEATURE_BYTES = 6 * 1024 * 1024

    def __init__(self, worker, begin, end):
        self.worker = worker
        self.begin, self.end = begin, end
        self.cancel = lambda: worker._cancelled
        self.paths = {"ref": worker.video_path, "dub": worker.audio_path}
        self.identities = {name: TemporalReadProfile.source_identity(path) for name, path in self.paths.items()}
        self.available = all(identity is not None for identity in self.identities.values())
        self.deadline = inf
        self.read_limit = inf
        self.stats = Counter()
        self.times = Counter()
        self.cache = OrderedDict()
        self.cache_size = 0
        self.features = OrderedDict()
        self.feature_size = 0
        self.offsets = (0.,)
        self.drift = (0., 0.)
        sources = (worker.video_path, worker.video_audio_idx, 0.,
                   worker.audio_path, worker.target_audio_idx, 0.)
        self.load = pcm.LocalAudio(*sources, self.cancel, rate=acoustic.SR, front=False,
                                   collapse_mono=True, run=self._run)
        self.energy = seam.LocalChannelEnergy(*sources, self.cancel, run=self._run)

    def snapshot(self):
        return {**self.stats, "stage_seconds": dict(self.times),
                "local_cache_hit_rate": self.stats["local_cache_hits"] / max(1, self.stats["local_cache_requests"])}

    def _check(self):
        if self.cancel():
            raise InterruptedError()
        if perf_counter() >= self.deadline:
            raise _BudgetExhausted()

    def _run(self, command, **kwargs):
        self._check()
        if self.stats["local_reads"] >= self.read_limit:
            raise _BudgetExhausted()
        kwargs["timeout"] = min(kwargs["timeout"], max(.001, self.deadline - perf_counter()))
        self.stats["local_reads"] += 1
        self.stats[f"{Path(command[0]).stem}_calls"] += 1
        started = perf_counter()
        try:
            return run_cancellable(command, **kwargs)
        finally:
            self.times["local_decode"] += perf_counter() - started

    def _bounds(self, name):
        if name == "ref":
            return self.begin, self.end
        slope, origin = self.drift
        return (max(0., self.begin - min(self.offsets) - slope * (self.begin - origin)),
                min(self.worker.audio_dur, self.end - max(self.offsets) - slope * (self.end - origin)))

    def _read(self, name, start, end, *, padding=0.):
        self._check()
        self.stats["local_cache_requests"] += 1
        if TemporalReadProfile.source_identity(self.paths[name]) != self.identities[name]:
            raise OSError("A fonte de áudio mudou durante a análise")
        lower, upper = self._bounds(name)
        start, end = max(ceil(lower), floor(start)), min(floor(upper), ceil(end))
        if end - start < 2.:
            raise ValueError("Janela PCM fora da região da análise")
        for key, (clip, _) in self.cache.items():
            if key[0] == name and clip.start <= start and end <= clip.end:
                self.cache.move_to_end(key)
                self.stats["local_cache_hits"] += 1
                if clip.start < lower or clip.end > upper:
                    first = max(0, ceil((lower - clip.start) * clip.rate))
                    last = min(len(clip.channels["mix"]), floor((upper - clip.start) * clip.rate))
                    return pcm.Clip(clip.start + first / clip.rate,
                                    {name: values[first:last] for name, values in clip.channels.items()}, clip.rate)
                return clip
        # Seek once for a cluster of overlapping probes. Only the requested
        # windows cast votes, and the buffered context stays in eligible audio.
        start, end = max(ceil(lower), floor(start - padding)), min(floor(upper), ceil(end + padding))
        clip = self.load(name, start, end)
        if TemporalReadProfile.source_identity(self.paths[name]) != self.identities[name]:
            raise OSError("A fonte de áudio mudou durante a leitura")
        key = (name, start, end)
        channels_in_memory = 2 if len(clip.channels) == 1 else 4
        size = len(clip.channels["mix"]) * np.dtype(np.float32).itemsize * channels_in_memory
        if size <= self.CACHE_BYTES:
            if key in self.cache:
                self.cache_size -= self.cache.pop(key)[1]
            while self.cache and self.cache_size + size > self.CACHE_BYTES:
                self.cache_size -= self.cache.popitem(last=False)[1][1]
            self.cache[key] = clip, size
            self.cache_size += size
            self.stats["peak_local_cache_bytes"] = max(self.stats["peak_local_cache_bytes"], self.cache_size)
        return clip

    def _spectral_features(self, clip):
        # The cache keeps a reference to the decoded slice to avoid recycling ids.
        key = id(clip)
        if key not in self.features:
            self._check()
            features = acoustic.reguas_finas(clip.channels["mix"] * 32768.)
            size = sum(feature.nbytes for feature in features) + len(clip.channels["mix"]) * 20
            if size > self.FEATURE_BYTES:
                return features
            while self.features and self.feature_size + size > self.FEATURE_BYTES:
                self.feature_size -= self.features.popitem(last=False)[1][2]
            self.features[key] = (clip, features, size)
            self.feature_size += size
            self.stats["peak_feature_cache_bytes"] = max(self.stats["peak_feature_cache_bytes"], self.feature_size)
        self.features.move_to_end(key)
        return self.features[key][1]

    def _spectral_readings(self, ref, dub, times, center, radius):
        fv, fd = self._spectral_features(ref), self._spectral_features(dub)
        local_center = center + dub.start - ref.start
        measurements = []
        starts = [time - ref.start - 1.5 for time in times]
        for start in starts:
            readings = [acoustic._medir_fino(fv[i], fd[i], start, 3., local_center, radius) for i in (0, 1)]
            readings.append(acoustic._medir_esp(fv[2], fd[2], start, 3., local_center, radius))
            measurements.append(readings)
        thresholds = acoustic.limiares_de_nitidez(measurements)
        offsets = []
        for start, readings in zip(starts, measurements):
            level = acoustic._consenso(readings, thresholds)
            if level is not None:
                normalized = seam._correlations(fv, fd, start, start + 3., level)
                if np.count_nonzero(normalized >= (.30, .04, .04)) >= 2:
                    offsets.append(level - dub.start + ref.start)
                    continue
            offsets.append(None)
        return offsets

    def _pcm_reading(self, ref, dub, time, center, radius):
        for length, minimum in ((1.5, .30), (.45, .30)):
            levels = []
            for channel in ("mix", "left", "right", "side"):
                if channel not in ref.channels or channel not in dub.channels:
                    continue
                reading = pcm.match(ref, dub, (channel, channel), time - center - length / 2.,
                                    length, center, radius)
                if reading and reading["score"] >= minimum:
                    levels.append(reading["level"])
            if levels and max(levels) - min(levels) <= acoustic.CONSENSO:
                return _median(levels), False
            if levels:
                return None, True
        return None, False

    def _probe(self, time, center, radius):
        self.offsets = (center - radius, center + radius)
        self.drift = (0., 0.)
        lo, hi = time - 6., time + 6.
        ref = self._read("ref", lo, hi, padding=12.)
        dub = self._read("dub", lo - center - radius, hi - center + radius, padding=12.)
        times = (time - 2., time + 2.)
        readings = [self._pcm_reading(ref, dub, t, center, radius) for t in times]
        if any(disagrees for _, disagrees in readings):
            self.stats["channel_disagreements"] += 1
            self.stats["adaptive_unconfirmed"] += 1
            return None
        values = [value for value, _ in readings]
        method = "pcm"
        if any(v is None for v in values):
            self.stats["spectral_probes"] += 1
            method = "consensus"
            values = self._spectral_readings(ref, dub, times, center, radius)
        if any(v is None for v in values) or abs(values[1] - values[0]) > acoustic.CONSENSO:
            self.stats["adaptive_unconfirmed"] += 1
            return None
        self.stats["adaptive_anchors"] += 1
        self.stats[f"adaptive_{method}"] += 1
        return Observation(time, _median(values), True, method)

    def adaptive_grid(self, grid, initial, recovered, optional):
        if not self.available:
            return []
        started = perf_counter()
        self.stats["initial_anchors"] = len(grid)
        known = [point for point in initial if point is not None]
        states = []
        for i, (time, point) in enumerate(zip(grid, initial)):
            neighbors = [p.offset for p in initial[max(0, i - 1):i + 2] if p is not None]
            changed = len(neighbors) >= 2 and max(neighbors) - min(neighbors) > self.worker.level_tolerance
            hints = optional[i]
            disagrees = any(point is None or abs(point.offset - value) > self.worker.level_tolerance
                            for value, _ in hints)
            if point is not None and not (changed or recovered[i] or disagrees):
                continue
            center = _median(neighbors) if neighbors else (_median(p.offset for p in known) if len(known) >= 3 else 0.)
            if hints and not neighbors:
                center = _median(value for value, _ in hints)
            neighbors.extend(value for value, _ in hints if abs(center - value) <= 3.)
            magnitude = max((abs(v - center) for v in neighbors), default=0.)
            radius = min(3., max(.45 if len(known) >= 3 else 1.25, magnitude + .18))
            uncertainty = (point is None, recovered[i], disagrees, magnitude)
            states.append((time, center, radius, hints, uncertainty))
        if not states:
            return []
        self.stats["suspect_regions"] = len(states)
        probes, attempted = [], []
        wide_coverage = states
        priority = states
        if len(states) > self.MAX_PROBES // 2:
            indices = np.linspace(0, len(states) - 1, max(1, self.MAX_PROBES // 2), dtype=int)
            wide_coverage = [states[i] for i in indices]
            priority = sorted(states, key=lambda state: state[-1], reverse=True)
        self.read_limit = self.stats["local_reads"] + self.MAX_GRID_READS
        self.deadline = started + self.MAX_GRID_SECONDS
        # Spread the first probes across the timeline before deepening a region.
        try:
            for sweep, delta in enumerate((8., 19., -5., 28.)):
                candidates = wide_coverage if sweep == 0 else priority
                for time, center, radius, hints, _ in candidates:
                    t = min(max(time + delta, self.begin + 4.), self.end - 4.)
                    if any(abs(t - old) < 5. for old in attempted):
                        continue
                    if len(attempted) >= self.MAX_PROBES:
                        raise _BudgetExhausted()
                    if self.stats["local_reads"] >= self.read_limit:
                        raise _BudgetExhausted()
                    attempted.append(t)
                    self.stats["adaptive_probes"] += 1
                    try:
                        point = self._probe(t, center, radius)
                    except InterruptedError:
                        raise
                    except pcm.AUDIO_ERRORS:
                        self.stats["adaptive_unconfirmed"] += 1
                        continue
                    if point is not None:
                        probes.append(point)
                        for hint, source in hints:
                            if abs(hint - point.offset) <= acoustic.CONSENSO:
                                self.stats[f"{source}_probe_support"] += 1
                if sweep >= 1 or len(probes) >= len(states):
                    points = sorted(known + probes, key=lambda item: item.time)
                    fit = diagnose(points, self.worker.level_tolerance, self.end - self.begin)
                    blocks = confirmed_blocks(points, fit["slope"], self.worker.level_tolerance)
                    supported_count = sum(len(block["points"]) for block in blocks)
                    # Uma única janela confiável nos créditos ainda precisa de
                    # confirmação local, mesmo quando quase todo o resto já está coberto.
                    terminal = initial[-1]
                    terminal_supported = terminal is None or any(terminal in block["points"] for block in blocks)
                    if blocks and supported_count >= .85 * len(points) and len(probes) >= 2 and terminal_supported:
                        self.stats["grid_early_stop"] += 1
                        break
        except _BudgetExhausted:
            self.stats["grid_budget_reached"] += 1
        finally:
            self.read_limit = inf
            self.deadline = inf
            self.times["adaptive_grid"] += perf_counter() - started
        return probes

    def _position(self, raw, bounds, hints):
        a, b = raw["old_level"], raw["new_level"]
        self.offsets = (a, b)
        lower, upper = bounds
        base = min(a, b)
        removed = max(0., a - b)
        low = max(self.begin - base, lower - base, raw["left_t"] - base - 7.)
        high = min(self.end - base, upper - base, raw["right_t"] - base + 7.)
        tolerance = min(self.worker.level_tolerance, abs(b - a) / 3.)
        if high - low < 1. or tolerance <= 0.:
            return None
        anchor = min(max(raw["time"] - base, low), high)
        speed = 1. - raw.get("slope", 0.)
        origin = raw["time"]
        self.drift = (1. - speed, origin)
        if not .94 <= speed <= 1.06:
            return None
        ratio = Fraction(speed).limit_denominator(4000)
        load = self._read
        if ratio != 1:
            transformed = {}

            def load(name, lo, hi):
                if name == "dub":
                    return self._read(name, lo, hi)
                clip = self._read(name, origin + (lo - origin) / speed, origin + (hi - origin) / speed)
                key = (clip.start, clip.end)
                if key not in transformed:
                    channels = {channel: resample_poly(values, ratio.numerator, ratio.denominator)
                                for channel, values in clip.channels.items()}
                    transformed.clear()
                    transformed[key] = pcm.Clip(origin + (clip.start - origin) * speed, channels, clip.rate)
                return transformed[key]

        def restore(result):
            if ratio != 1:
                for key in ("video_before", "video_after"):
                    result[key] = origin + (result[key] - origin) / speed
            return result

        # Reserve the broadest pass for a contradicted or unresolved candidate.
        attempts = [(anchor, 10., None), *((t - base, 12., key) for t, key in hints), (anchor, 32., None)]
        if high - low <= self.LOCAL_BRACKET_SECONDS:
            attempts.append(((low + high) / 2., (high - low) / 2., None))
        tried = set()

        def locate_at(center, radius, source):
            lo, hi = max(low, center - radius), min(high - removed, center + radius)
            if hi - lo < 1. or (lo, hi) in tried:
                return None
            tried.add((lo, hi))
            self._check()
            try:
                ref, dub = pcm._read_pair(load, max(lower - base, lo - 7.),
                                          min(upper - base, hi + removed + 7.), a, b)
                result = pcm.locate(ref, dub, (lo + hi) / 2., a, b, (hi - lo) / 2., self._check_cancel)
            except InterruptedError:
                raise
            except pcm.AUDIO_ERRORS:
                return None
            if result["accepted"] and self._consistent(result, a, b, tolerance):
                return restore(result), source
            if result.get("reason") == "channel_disagreement":
                self.stats["channel_disagreements"] += 1
                return None
            estimate = pcm.boundary(ref, dub, ("mix", "mix"), lo, hi, a, b)
            if estimate and not estimate["edge"] and estimate["cost"] <= .65:
                first, last = estimate["interval"]
                if 0. < last - first <= 6. and not raw.get("slope"):
                    before = pcm._alignment_vote(ref, dub, first - pcm.ALIGNMENT_WINDOW - .5, a, b, tolerance)
                    after = pcm._alignment_vote(ref, dub, last + removed + .5, a, b, tolerance)
                    if (before, after) == (0, 1):
                        splice = self._fade_splice(first, last, raw, bounds)
                        if splice is not None:
                            return {"accepted": False, "video_before": first + a,
                                    "video_after": last + a, "fade_splice": splice}, source
                if last - first <= .5:
                    windows = ((first - 2.5, a), (last + removed + .5, b))
                    matches = [pcm.match(ref, dub, ("mix", "mix"), t, 1.5, level, .08)
                               for t, level in windows]
                    if all(match and match["score"] >= .35 and abs(match["level"] - level) <= tolerance
                           for match, (_, level) in zip(matches, windows)):
                        # Repeated material can support both offsets while
                        # leaving several candidate cuts consistent with them.
                        return restore({"accepted": False, "video_before": first + a,
                                        "video_after": last + a}), source
            return None

        for attempt in attempts:
            located = locate_at(*attempt)
            if located is not None:
                return located
        if high - low > 10. and self.stats["local_reads"] + 3 < self.read_limit:
            gaps = self.worker._subtitle_gaps(raw)
            marks = [(sum(gap) / 2. - base, "subtitle_pause") for gap in gaps if .2 <= gap[1] - gap[0] <= 30.]
            if self.worker.reference_has_video:
                fades = self.worker._dark_intervals(raw["time"] - 8., raw["time"] + 8.,
                                                    bounds=(lower, upper), run=self._run)
                marks.extend((sum(fade) / 2. - base, "fade") for fade in fades)
                marks.extend((chapter - base, "chapter") for chapter in self.worker._chapter_boundaries(run=self._run))
            eligible = [(t, source) for t, source in marks if low <= t <= high]
            if eligible:
                t, source = min(eligible, key=lambda mark: abs(mark[0] - anchor))
                located = locate_at(t, 8., source)
                if located is not None:
                    return located
        relocation_lower = max(lower - base, low - 24.)
        relocation_upper = min(upper - base, high + 24.)
        try:
            direction, known = pcm._search_direction(load, anchor, a, b, relocation_lower,
                                                     relocation_upper, tolerance, self._check_cancel)
            if direction:
                result = pcm._relocate(load, anchor, a, b, relocation_lower, relocation_upper,
                                       tolerance, direction, known, self._check_cancel, distance=48., step_size=12.)
                if result is not None and self._consistent(result, a, b, tolerance):
                    return restore(result), None
        except InterruptedError:
            raise
        except pcm.AUDIO_ERRORS:
            pass
        return None

    def _check_cancel(self):
        self._check()
        return False

    @staticmethod
    def _consistent(result, a, b, tolerance):
        return max(abs(result["levels"][0] - a), abs(result["levels"][1] - b)) <= tolerance

    def _wide_alignment_bracket(self, lower, upper, a, b, tolerance, padding):
        """Sample the full interval, then narrow a single ordered change of level."""
        window = pcm.ALIGNMENT_WINDOW
        span = 3 * window + .001
        votes = {}

        def probe(start):
            ref, dub = pcm._read_pair(self._read, start, start + span, a, b, padding)
            for shift in (0., window, 2. * window):
                self._check()
                time = start + shift
                vote = pcm._alignment_vote(ref, dub, time, a, b, tolerance)
                if vote is not None:
                    votes[time] = vote

        def bracket():
            before = [time for time, vote in votes.items() if vote == 0]
            after = [time for time, vote in votes.items() if vote == 1]
            if not before or not after or max(before) >= min(after):
                return None
            if any(max(times) - min(times) + 1e-6 < window for times in (before, after)):
                return None
            return max(before), min(after)

        for start in np.linspace(lower, upper - span, 9):
            probe(start)
        current = bracket()
        max_span = 3 * pcm.RELOCATION_STEP
        for _ in range(3):
            if current is None:
                return None
            left, right = current
            if right - left <= max_span:
                return current
            for fraction in (1. / 3., 2. / 3.):
                probe(left + (right - left) * fraction - window)
            updated = bracket()
            if updated == current:
                return None
            current = updated
        return current if current is not None and current[1] - current[0] <= max_span else None

    def _retry_wide_position(self, raw, bounds, result):
        """Recover an unresolved position between widely separated anchors."""
        a, b = raw["old_level"], raw["new_level"]
        base = min(a, b)
        tolerance = min(self.worker.level_tolerance, abs(b - a) / 3.)
        padding = abs(a - b) / 2. + .4
        self.offsets = (a, b)
        self.drift = (0., 0.)
        dub_lower, dub_upper = self._bounds("dub")
        lower = max(dub_lower, bounds[0] - base, raw["left_t"] - base - 7.) + padding
        upper = min(dub_upper, bounds[1] - max(a, b), raw["right_t"] - base + 7.) - padding
        if upper - lower <= self.LOCAL_BRACKET_SECONDS or tolerance <= 0.:
            return

        started = perf_counter()
        self.read_limit = self.stats["local_reads"] + self.MAX_WIDE_READS
        self.deadline = started + self.MAX_WIDE_SECONDS
        self.stats["wide_search_attempts"] += 1
        try:
            bracket = self._wide_alignment_bracket(lower, upper, a, b, tolerance, padding)
            if bracket is not None:
                location = pcm._locate_alignment_bracket(self._read, bracket, a, b, lower, upper,
                                                         tolerance, self._check_cancel)
                if location is not None:
                    self._apply_position(raw, bounds, result, location, None)
        except _BudgetExhausted:
            self.stats["wide_search_budget_reached"] += 1
        except InterruptedError:
            raise
        except pcm.AUDIO_ERRORS:
            self.stats["local_audio_unavailable"] += 1
        finally:
            self.read_limit = inf
            self.deadline = inf
            self.times["wide_search"] += perf_counter() - started

    def _fade_splice(self, first, last, raw, bounds):
        """Choose the center of a quiet stretch inside an acoustically equivalent interval."""
        spans = self._quiet_cut_spans(first, last, raw, bounds)
        if not spans:
            return None
        widest = max(spans, key=len)
        return float((widest[0] + widest[-1]) / 200. + raw["old_level"])

    def _quiet_cut_spans(self, first, last, raw, bounds, *, reference_edge=False):
        a, jump = raw["old_level"], raw["jump"]
        insert, remove = max(0., jump), max(0., -jump)
        check_ref = insert > 0. or reference_edge
        guard = .05
        dub_lo, dub_hi = self._bounds("dub")
        ref_lo, ref_hi = bounds
        first = max(first, dub_lo + guard, ref_lo - a + guard)
        last = min(last, dub_hi - remove - guard, ref_hi - a - insert - guard)
        if last <= first:
            return []

        # Reuse the multichannel reader and preserve enough reads for the two sources.
        reads = 1 + ("dub" not in self.energy.channels)
        if check_ref:
            reads += 1 + ("ref" not in self.energy.channels)
        if self.stats["local_reads"] + reads > self.read_limit:
            return []
        try:
            dub = self.energy("dub", max(dub_lo, first - 1.), min(dub_hi, last + remove + 1.))
            ref = (self.energy("ref", max(self.begin, first + a - 1.), min(self.end, last + a + insert + 1.))
                   if check_ref else None)
        except InterruptedError:
            raise
        except pcm.AUDIO_ERRORS:
            return []

        return seam.quiet_cut_spans(dub, ref, first, last, a, jump, self._check_cancel)

    def _remeasure_fade_offsets(self, ref, dub, left, right, offsets, tolerance):
        """Recover a nearby local offset using independent windows on each side."""
        a, b = offsets
        center, radius = (a + b) / 2., abs(b - a) / 2. + .08
        max_adjustment = min(2. * tolerance, abs(b - a) / 3.)
        agreement = min(.012, tolerance)
        channels = sorted(ref.channels.keys() & dub.channels.keys())
        levels = []
        length = 1.5
        for edge, direction in ((left, -1), (right, 1)):
            windows = []
            for distance in (0., length):
                self._check()
                start = edge + direction * distance + min(0, direction) * length
                readings = [pcm.match(ref, dub, (channel, channel), start, length, center, radius)
                            for channel in channels]
                readings = [reading for reading in readings if reading and reading["score"] >= .25]
                if not readings:
                    return None
                level = max(readings, key=lambda reading: reading["score"])["level"]
                if any(reading["score"] >= .4 and abs(reading["level"] - level) > agreement
                       for reading in readings):
                    return None
                windows.append(level)
            if abs(windows[0] - windows[1]) > agreement:
                return None
            levels.append(sum(windows) / 2.)

        before, after = levels
        # The existing correction plan still has to land on the measured new level.
        if not tolerance < abs(before - a) <= max_adjustment or abs(after - b) > tolerance:
            return None
        jump = after - before
        minimum = self.worker.min_variation if b > a else self.worker.min_negative_variation
        if jump * (b - a) <= 0. or abs(jump) < minimum:
            return None
        return before, after

    def _retry_fade(self, raw, bounds, result):
        a, b = raw["old_level"], raw["new_level"]
        self.offsets = (a, b)
        self.drift = (0., 0.)
        base, remove = min(a, b), max(0., a - b)
        tolerance = min(self.worker.level_tolerance, abs(b - a) / 3.)
        lower, upper = bounds
        anchor = result["time"] - base
        radius = 8. if "acoustic_time" in result else 32.
        lo = max(lower - base, raw["left_t"] - base - 7., anchor - radius)
        hi = min(upper - base - remove, raw["right_t"] - base + 7., anchor + radius)
        if hi <= lo or tolerance <= 0.:
            return
        self.stats["fade_retry_attempts"] += 1
        spans = self._quiet_cut_spans(lo, hi, raw, bounds, reference_edge=True)
        span = seam.confirmed_fade_span(self._read, spans, (a, b), tolerance,
                                        (lower - base, upper - base), self._check_cancel,
                                        remeasure=lambda ref, dub, left, right: self._remeasure_fade_offsets(
                                            ref, dub, left, right, (a, b), tolerance))
        if span is not None:
            candidate = (span[0] + a, span[1] + a)
            result.update(time=sum(candidate) / 2., estimated=False, location_confidence="bracketed",
                          location_interval=list(candidate), splice_confidence="confirmed", splice_method="fade_acustico")
            self.stats["fade_retry_confirmed"] += 1
            self.stats["confirmed_splices"] += 1

    def _safe_splice(self, result, raw):
        # Use all original channels for energy. The positive jump consumes
        # reference time; the negative jump removes content from the dub.
        dub_start, dub_end = result["dub_time"], result["dub_end"]
        ref_start, ref_end = result["video_before"], result["video_after"]
        # Test the exact operation that the controller will build, as well as
        # the PCM boundaries if the local estimate differs by a few samples.
        time = min(ref_start, ref_end)
        base = min(raw["old_level"], raw["new_level"])
        cut = time - base
        jump = raw["jump"]
        operation_start = min(dub_start, cut + min(0., jump))
        operation_end = max(dub_end, cut)
        db_lo, db_hi = self._bounds("dub")
        dub = self.energy("dub", max(db_lo, operation_start - 1.), min(db_hi, operation_end + 1.))
        ref = None
        candidates = []
        # Search only inside the concordant PCM interval. A positional hint
        # can choose among admissible splices, never move the acoustic break.
        shifts = [0.]
        lo, hi = result["interval"]
        shifts.extend(d for d in (-.06, -.03, .03, .06) if lo <= dub_start + d <= hi)
        for shift in shifts:
            left, right = operation_start + shift, operation_end + shift
            edge = dub.peak(left - .05, right + .05)
            if edge > dub.quiet_limit:
                continue
            gap = edge
            if jump > 0.:
                if ref is None:
                    ref = self.energy("ref", max(self.begin, ref_start - 1.),
                                      min(self.end, max(ref_end, ref_start + jump) + 1.))
                r0, r1 = ref_start + shift, max(ref_end, ref_start + jump) + shift
                gap = ref.peak(r0 - .05, r1 + .05)
                if gap > ref.quiet_limit:
                    continue
            silent = max(edge, gap) <= seam._SILENCE_LIMIT
            candidates.append((False, edge + gap, time + shift, True, True, min(result["validation"]), silent))
            if shift == 0.:
                return time, "checkpoint"
        if not candidates:
            return None, "revisao"
        def fades():
            return self.worker._dark_intervals(time - 2., time + 2., bounds=(self.begin, self.end), run=self._run)

        chapters = self.worker._chapter_boundaries(run=self._run) if self.worker.reference_has_video else ()
        chosen, reason, _ = seam._priorizar_emenda(
            candidates, None, time, True, fades, chapters, lambda mark: abs(mark - time) <= .10,
            self._check_cancel, subtitle_support=lambda point: self.worker._subtitle_support_at(point, base))
        return (chosen[2] if chosen else None), reason

    def _refine_position(self, raw, bounds, hints, result):
        located = self._position(raw, bounds, hints)
        if located is None:
            self.stats["unconfirmed_locations"] += 1
            return
        self._apply_position(raw, bounds, result, *located)

    def _apply_position(self, raw, bounds, result, location, source):
        if not location["accepted"]:
            first, last = location["video_before"], location["video_after"]
            fade_splice = location.get("fade_splice")
            if fade_splice is not None and bounds[0] <= fade_splice < bounds[1]:
                interval = [max(bounds[0], first), min(bounds[1], last)]
                result.update(time=fade_splice, location_confidence="bracketed", location_interval=interval,
                              estimated=False, splice_confidence="confirmed", splice_method="fade_acustico")
                self.stats["bracketed_locations"] += 1
                self.stats["confirmed_splices"] += 1
            elif bounds[0] <= first <= last < bounds[1]:
                result.update(time=(first + last) / 2., location_confidence="bracketed", location_interval=[first, last])
                self.stats["bracketed_locations"] += 1
            return
        confirmed = min(location["video_before"], location["video_after"])
        if not bounds[0] <= confirmed < bounds[1]:
            return
        result.update(time=confirmed, acoustic_time=confirmed, location_confidence="confirmed")
        self.stats["confirmed_locations"] += 1
        if abs(confirmed - raw["time"]) > 10.:
            result["initial_time"] = raw["time"]
            self.stats["relocated"] += 1
        if source == "subtitle":
            result["subtitle_support"] = "cross_match"
        elif source == "subtitle_pause":
            result["subtitle_support"] = "pause"
        elif source == "auxiliary":
            result["auxiliary_support"] = True
        if source is not None:
            result["location_hint"] = source
        if raw.get("slope"):
            result["splice_confidence"] = "speed_review"
            return
        splice_time, reason = self._safe_splice(location, raw)
        if splice_time is not None and bounds[0] <= splice_time < bounds[1]:
            result.update(time=splice_time, estimated=False, splice_confidence="confirmed", splice_method=reason)
            self.stats["confirmed_splices"] += 1
            if reason == "legenda":
                result["subtitle_support"] = "pause"

    def refine(self, raw, bounds, hints=()):
        self.stats["refinements_requested"] += 1
        result = {"time": raw["time"], "jump": raw["jump"], "estimated": True,
                  "offset_confidence": raw.get("offset_confidence", "supported"),
                  "location_confidence": "estimated", "splice_confidence": "review"}
        if not self.available:
            return result
        started = perf_counter()
        self.read_limit = self.stats["local_reads"] + self.MAX_TRANSITION_READS
        self.deadline = started + self.MAX_TRANSITION_SECONDS
        try:
            self._refine_position(raw, bounds, hints, result)
        except _BudgetExhausted:
            self.stats["refinement_budget_reached"] += 1
        except InterruptedError:
            raise
        except pcm.AUDIO_ERRORS:
            self.stats["local_audio_unavailable"] += 1
        finally:
            self.read_limit = inf
            self.deadline = inf
            self.times["refinement"] += perf_counter() - started

        if result["splice_confidence"] == "review" and not raw.get("slope"):
            started = perf_counter()
            self.read_limit = self.stats["local_reads"] + self.MAX_FADE_READS
            self.deadline = started + self.MAX_FADE_SECONDS
            try:
                self._retry_fade(raw, bounds, result)
            except _BudgetExhausted:
                self.stats["fade_retry_budget_reached"] += 1
            except InterruptedError:
                raise
            except pcm.AUDIO_ERRORS:
                self.stats["local_audio_unavailable"] += 1
            finally:
                self.read_limit = inf
                self.deadline = inf
                self.times["fade_retry"] += perf_counter() - started
        if result["location_confidence"] == "estimated" and not raw.get("slope"):
            self._retry_wide_position(raw, bounds, result)
        return result
