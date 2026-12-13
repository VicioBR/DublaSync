"""Evidência temporal das legendas, no relógio de apresentação de cada mídia."""
from __future__ import annotations

import json
import math
import os
import re
import subprocess
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from threading import Lock

import numpy as np

from utils.process_control import run_cancellable
from utils.subtitles import SubtitleSyncEngine, is_subtitle_path
from utils.vobsub import resolve_pair


_TEXT = {".srt", ".ass", ".ssa", ".vtt"}
_BITMAP = {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}
_PROBE_ERRORS = (OSError, ValueError, TypeError, subprocess.SubprocessError)
_CENTER_STEP = 16
_HALF_WINDOW = 24
_OFFSET_TOLERANCE = .22
_TIMELINES = OrderedDict()
_MATCHES = OrderedDict()
_CACHE_LOCK = Lock()


def _cached(cache, limit, key, load, check):
    check()
    with _CACHE_LOCK:
        if key in cache:
            cache.move_to_end(key)
            return cache[key]
    result = load()
    check()
    with _CACHE_LOCK:
        cache[key] = result
        cache.move_to_end(key)
        while len(cache) > limit:
            cache.popitem(last=False)
    return result


def _signature(path):
    stat = os.stat(path)
    return os.path.normcase(os.path.abspath(path)), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns


def _path_key(path):
    return os.path.normcase(os.path.abspath(path))


def subtitle_path_keys(paths):
    return frozenset(_path_key(path) for path in paths)


def _sidecars(path):
    reference = Path(path)
    stem = reference.stem.casefold()
    try:
        for candidate in sorted(reference.parent.iterdir()):
            name = candidate.stem.casefold()
            tokens = re.split(r"[._-]+", name[len(stem):].lstrip("._-"))
            if (is_subtitle_path(str(candidate)) and candidate.is_file()
                    and (name == stem or name.startswith((stem + ".", stem + "_", stem + "-")))
                    and not {"sync", "synced", "sincronizado", "sincronizada"}.intersection(tokens)):
                yield str(candidate)
    except OSError:
        return


def _probe(path, args, cancel):
    result = run_cancellable(["ffprobe", "-v", "error", *args, "-of", "json", "-i", path],
                             cancel_check=cancel, timeout=35, check=True,
                             capture_output=True, encoding="utf-8", errors="replace",
                             creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    return json.loads(result.stdout)


def _packet_intervals(packets, streams, origin, check):
    for packet in packets:
        check()
        try:
            index = int(packet["stream_index"])
            start, duration = float(packet["pts_time"]) - origin, float(packet["duration_time"])
        except (KeyError, TypeError, ValueError):
            continue
        if index in streams:
            yield index, (start, start + duration)


def _probed_tracks(path, embedded, cancel, check):
    # O FFprobe mantém o suporte dos fluxos já aceitos de PGS e VobSub.
    metadata = _probe(path, ["-show_streams", "-show_format"], cancel)
    streams = {int(s["index"]): s.get("codec_name") for s in metadata.get("streams", ())
               if s.get("codec_type") == "subtitle" and not s.get("disposition", {}).get("forced")}
    if not streams:
        return ()
    try:
        origin = float(metadata.get("format", {}).get("start_time", 0.)) if embedded else 0.
    except (TypeError, ValueError):
        origin = 0.
    intervals = {index: [] for index in streams}
    try:
        packets = _probe(path, ["-select_streams", "s", "-show_packets",
                                "-show_entries", "packet=stream_index,pts_time,duration_time"], cancel)
        for index, interval in _packet_intervals(packets.get("packets", ()), streams, origin, check):
            intervals[index].append(interval)
    except InterruptedError:
        raise
    except _PROBE_ERRORS:
        pass
    for index, codec in streams.items():
        if codec not in _BITMAP or len(intervals[index]) >= 8:
            continue
        try:
            frames = _probe(path, ["-select_streams", str(index), "-show_frames",
                                   "-show_entries", "frame=pts_time,num_rects"], cancel)
        except InterruptedError:
            raise
        except _PROBE_ERRORS:
            continue
        active = None
        for frame in frames.get("frames", ()):
            check()
            try:
                time = float(frame["pts_time"]) - origin
                visible = int(frame["num_rects"]) > 0
            except (KeyError, TypeError, ValueError):
                continue
            if active is not None:
                intervals[index].append((active, time))
            active = time if visible else None
    return tuple(intervals.values())


def _merge(intervals, separation):
    merged = []
    for start, end in sorted(intervals):
        if merged and start <= merged[-1][1] + separation:
            merged[-1] = (merged[-1][0], max(end, merged[-1][1]))
        else:
            merged.append((start, end))
    return tuple(merged)


@dataclass(frozen=True)
class Timeline:
    intervals: tuple
    gaps: tuple
    gap_ends: tuple
    landmarks: tuple

    @classmethod
    def from_intervals(cls, intervals):
        valid = [(max(0., start), end) for start, end in intervals
                 if math.isfinite(start) and math.isfinite(end) and 0.08 <= end - start <= 60. and end > 0.]
        cues = _merge(valid, .05)
        if len(valid) < 8 or len(cues) < 5:
            return None
        gaps = tuple((end, start) for (_, end), (start, _) in zip(cues, cues[1:])
                     if 2. <= start - end <= 60.)
        # Pequenas divisões/junções de falas não mudam os limites de cada grupo.
        groups = _merge(cues, .55)
        landmarks = tuple(((end + start) / 2, start - end) for (_, end), (start, _) in zip(groups, groups[1:])
                          if .7 <= start - end <= 25.)
        return cls(cues, gaps, tuple(end for _, end in gaps), landmarks)

    def local_gaps(self, left, right):
        first = bisect_left(self.gap_ends, left)
        last = bisect_right(self.gaps, (right, math.inf))
        return self.gaps[first:last]

    def pause_score(self, start, end):
        return max((min(3., start - left, right - end)
                    for left, right in self.local_gaps(start, end)
                    if left + .25 <= start <= end <= right - .25), default=0.)

    def speech_centers(self, left, right):
        first = max(0, bisect_left(self.intervals, (left,)) - 1)
        last = bisect_right(self.intervals, (right, math.inf))
        return tuple((start + end) / 2 for start, end in self.intervals[first:last]
                     if left <= (start + end) / 2 <= right)


@dataclass(frozen=True)
class SubtitleSource:
    path: str
    tracks: tuple = ()
    embedded: bool | None = None
    discover: bool = False

    @classmethod
    def from_media(cls, path, tracks=(), metadata=None, *, discover=False):
        streams = None if metadata is None else metadata[2].get("streams", ())
        embedded = None if streams is None else any(s.get("codec_type") == "subtitle" for s in streams)
        return cls(str(path), tuple(getattr(track, "path", track) for track in tracks), embedded, discover)

    def load(self, excluded, cancel, check, *, on_read=None):
        sources = self.tracks
        if self.discover and not sources:
            sources = tuple(path for path in _sidecars(self.path) if _path_key(path) not in excluded)
        # As legendas externas escolhidas no card prevalecem sobre a seleção automática.
        for embedded, paths in ((False, sources), (True, (self.path,) if self.embedded is not False else ())):
            choices = []
            for path in paths:
                try:
                    companions = (path,)
                    if not embedded and Path(path).suffix.lower() in (".idx", ".sub"):
                        companions = resolve_pair(path)
                        path = str(companions[0])
                    signature = (embedded, _signature(self.path), tuple(_signature(p) for p in companions))

                    def load():
                        if on_read is not None:
                            on_read()
                        if not embedded and Path(path).suffix.lower() in _TEXT:
                            timeline = Timeline.from_intervals(SubtitleSyncEngine.timing_intervals(path, check))
                            if timeline is not None:
                                return (timeline,)
                        tracks = _probed_tracks(path, embedded, cancel, check)
                        return tuple(timeline for track in tracks
                                     if (timeline := Timeline.from_intervals(track)) is not None)

                    choices.extend((timeline, (signature, index))
                                   for index, timeline in enumerate(_cached(_TIMELINES, 64, signature, load, check)))
                except InterruptedError:
                    raise
                except _PROBE_ERRORS:
                    continue
            if choices:
                return max(choices, key=lambda item: len(item[0].intervals))
        return None, None


@dataclass(frozen=True)
class SubtitleAnchor:
    time: float
    offset: float
    slope: float
    first: float
    last: float

    def at(self, time):
        return self.offset + (time - self.time) * self.slope


def _correspondences(reference, dubbing, center, offset, scale):
    times, widths = dubbing.T
    used = -1
    matches = []
    for time, width in reference:
        predicted = center - offset + (time - center) * scale
        first = max(used + 1, int(times.searchsorted(predicted - .37)))
        last = int(times.searchsorted(predicted + .37, side="right"))
        choices = [i for i in range(first, last)
                   if abs(width * scale - widths[i]) <= max(.4, width * .28)]
        if choices:
            used = min(choices, key=lambda i: abs(times[i] - predicted))
            matches.append((time, times[used]))
    return matches


def _local_match(reference, dubbing, center, check):
    if len(reference) < 5 or len(dubbing) < 5:
        return None
    rt, rg = reference.T
    dt, dg = dubbing.T
    compatible = abs(rg[:, None] - dg) <= np.maximum(.42, rg[:, None] * .33)
    row, col = np.nonzero(compatible)
    if len(row) < 5:
        return None
    ranked = []
    for scale in (.94, .96, .98, 1., 1.02, 1.04, 1.06):
        check()
        offsets = center + (rt[row] - center) * scale - dt[col]
        bins = np.round(offsets / .28).astype(int)
        values, counts = np.unique(bins, return_counts=True)
        for index in np.argsort(counts, kind="stable")[-10:]:
            target = values[index]
            group = abs(bins - target) <= 1
            if len(np.unique(row[group])) >= 5:
                ranked.append((int(counts[index]), float(np.median(offsets[group])), scale))
    proposals = {}
    for _, offset, scale in sorted(ranked, reverse=True)[:42]:
        check()
        matches = _correspondences(reference, dubbing, center, offset, scale)
        if len(matches) < max(5, math.ceil(len(reference) * .55)):
            continue
        first, last = matches[0][0], matches[-1][0]
        if last - first < 12.:
            continue
        slopes = [(d2 - d1) / (r2 - r1) for i, (r1, d1) in enumerate(matches)
                  for r2, d2 in matches[i + 1:] if r2 - r1 >= 5.]
        fitted = float(median(slopes))
        if not .937 <= fitted <= 1.063:
            continue
        fitted_offset = float(median(center + (r - center) * fitted - d for r, d in matches))
        matches = _correspondences(reference, dubbing, center, fitted_offset, fitted)
        residual = [abs(center + (r - center) * fitted - d - fitted_offset) for r, d in matches]
        inside = [(r, d) for (r, d), error in zip(matches, residual) if error <= _OFFSET_TOLERANCE]
        if len(inside) < max(5, math.ceil(len(reference) * .55)) or inside[-1][0] - inside[0][0] < 12.:
            continue
        left, right = inside[0][1], inside[-1][1]
        other_count = int(dt.searchsorted(right, side="right") - dt.searchsorted(left))
        if len(inside) < .55 * other_count:
            continue
        anchor = SubtitleAnchor(center, fitted_offset, 1 - fitted, inside[0][0], inside[-1][0])
        score = (len(inside), -float(median(residual)))
        key = round(fitted_offset / .35)
        if key not in proposals or score > proposals[key][0]:
            proposals[key] = score, anchor
    if not proposals:
        return None
    (count, _), best = max(proposals.values(), key=lambda item: item[0])
    if any(other >= count - 1 and abs(candidate.offset - best.offset) > .65
           for (other, _), candidate in proposals.values()):
        return None
    return best


@dataclass(frozen=True)
class SubtitleEvidence:
    reference: Timeline | None
    dubbing: Timeline | None
    anchors: tuple = ()

    def offset_at(self, time):
        nearby = [anchor for anchor in self.anchors if anchor.first - 4. <= time <= anchor.last + 4.]
        values = [anchor.at(time) for anchor in nearby]
        if not values or max(values) - min(values) > .35:
            return None
        # A escala desloca a janela de busca do PCM. O resultado vem do PCM.
        best = min(nearby, key=lambda anchor: abs(time - anchor.time))
        return best.at(time), 1 - best.slope

    def break_candidates(self):
        for previous, following in zip(self.anchors, self.anchors[1:]):
            left, right = previous.last, following.first
            old, new = previous.at(left), following.at(right)
            if (0. < right - left <= 80. and abs(new - old) >= .24
                    and max(abs(previous.slope), abs(following.slope)) * (right - left) < .2):
                yield left, right, old, new

    def break_bracket(self, left, right, old, new, *, reference_lead=0., dubbing_lead=0.):
        # Os offsets absolutos da legenda podem ter um atraso editorial
        # próprio. Para uma quebra importa a variação entre os dois lados.
        shift = reference_lead - dubbing_lead
        brackets = []
        for first, last, before, after in self.break_candidates():
            lo, hi = first - reference_lead, last - reference_lead
            jump = after - before
            allowance = max(.09, min(.4, abs(new - old) * .26))
            if (left <= lo < hi <= right and hi - lo <= 80.
                    and abs(jump - (new - old)) <= allowance
                    and abs(before - shift - old) <= 2. and abs(after - shift - new) <= 2.):
                brackets.append((lo, hi))
        return brackets[0] if len(brackets) == 1 else None

    def pause_score(self, ref_start, ref_end, dub_start, dub_end):
        ref = self.reference.pause_score(ref_start, ref_end) if self.reference else 0.
        dub = self.dubbing.pause_score(dub_start, dub_end) if self.dubbing else 0.
        return max(ref, dub) + min(ref, dub) * .5

    def speech_centers(self, left, right, offset=0.):
        """Tempos candidatos para escolher onde medir o áudio novamente."""
        ref = self.reference.speech_centers(left, right) if self.reference else ()
        dub = (tuple(t + offset for t in self.dubbing.speech_centers(left - offset, right - offset))
               if self.dubbing else ())
        return tuple(sorted((*ref, *dub)))


@dataclass(frozen=True)
class SubtitleSources:
    reference: SubtitleSource
    dubbing: SubtitleSource
    reference_excludes: frozenset = frozenset()

    def analyze(self, cancel, report, *, bounds=None, compare=True, on_read=None):
        def check():
            if cancel():
                raise InterruptedError()

        def notify_read():
            nonlocal on_read
            if on_read is not None:
                on_read()
                on_read = None

        excluded = self.reference_excludes | subtitle_path_keys(self.dubbing.tracks)
        ref, ref_key = self.reference.load(excluded, cancel, check, on_read=notify_read)
        dub, dub_key = self.dubbing.load(set(), cancel, check, on_read=notify_read)
        if ref is not None:
            report("[LEGENDAS] Legenda da Referência disponível.")
        if dub is not None:
            report("[LEGENDAS] Legenda da Dublagem disponível.")
        anchors = []
        if compare and ref and dub and ref.landmarks and dub.landmarks:
            report("[LEGENDAS] Comparação temporal das legendas iniciada.")
            reference = np.asarray(ref.landmarks)
            dubbing = np.asarray(dub.landmarks)
            start, end = bounds or (reference[0, 0], reference[-1, 0])
            start, end = max(start, reference[0, 0]), min(end, reference[-1, 0])
            for center in range(math.ceil(start / _CENTER_STEP) * _CENTER_STEP,
                                math.floor(end / _CENTER_STEP) * _CENTER_STEP + 1, _CENTER_STEP):
                check()
                left = max(center - _HALF_WINDOW, bounds[0]) if bounds else center - _HALF_WINDOW
                right = min(center + _HALF_WINDOW, bounds[1]) if bounds else center + _HALF_WINDOW
                if right - left < 12.:
                    continue
                ref_local = reference[reference[:, 0].searchsorted(left):reference[:, 0].searchsorted(right)]
                radius = 180. + center * .065
                dub_local = dubbing[dubbing[:, 0].searchsorted(left - radius):
                                    dubbing[:, 0].searchsorted(right + radius)]
                anchor = _cached(_MATCHES, 1024, (ref_key, dub_key, center, left, right),
                                 lambda: _local_match(ref_local, dub_local, center, check), check)
                if anchor is not None:
                    anchors.append(anchor)
            report("[LEGENDAS] " + (f"Correspondência temporal em {len(anchors)} regiões, sujeita ao áudio."
                                    if anchors else "Correspondência descartada por baixa confiança."))
        return SubtitleEvidence(ref, dub, tuple(anchors))
