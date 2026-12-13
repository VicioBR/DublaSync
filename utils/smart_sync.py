"""Refinamento acústico de um bloco e validação do seu mapeamento de saída."""

from dataclasses import dataclass
from statistics import median

import numpy as np
from scipy import signal

from utils.audio_move import audio_pieces, interval_move_value, moved_audio, replace_interval_move


RATE = 8000
HOP = RATE // 100
RADII = (.5, 2., 5., 15., 30., 60.)
MIN_WINDOW_STD = .0001
SEARCH_EDGE_MARGIN = .025
MAX_BLOCK_RESIDUAL = .025
STRONG_MATCH = .55
SPECTRAL_MATCH = .48
CONSENSUS_TOLERANCE = .018


@dataclass(frozen=True)
class Block:
    start: float
    end: float
    delay: float
    # (início na régua de saída, fim, atraso da fonte naquela região)
    audio: tuple


def _sample_pieces(plan):
    moves = plan.get("audio_moves")
    pieces = moved_audio(plan)[0] if moves else audio_pieces(plan)
    rate = plan["sample_rate"]
    position = 0.
    for piece in pieces:
        first = round(position * rate)
        position += piece.duration
        yield first, round(position * rate), piece


def _mapping(plan, left, right):
    """Intervalos em amostras, incluindo a identidade e fase de preenchimentos."""
    rate = plan["sample_rate"]
    result = []
    for first, last, piece in _sample_pieces(plan):
        if first >= right:
            break
        start, end = max(first, left), min(last, right)
        if end <= start:
            continue
        phase = round(piece.start * rate) - first
        if piece.kind == "audio":
            key = ("audio", phase)
        elif piece.kind == "fill":
            point = plan["transitions"][piece.fill_index]
            mode = point.get("fill_mode")
            key = (("fill", point.get("row", piece.fill_index), phase, mode,
                    round(point["cut"] * rate), round(point["jump"] * rate))
                   if mode in ("auto", "loop") else ("silence",))
        else:
            key = ("silence",)
        if result and result[-1][1] == start and result[-1][2] == key:
            result[-1] = (result[-1][0], end, key)
        else:
            result.append((start, end, key))
    return tuple(result)


def describe_block(plan, start, end):
    rate = plan["sample_rate"]
    audio = tuple((a / rate, b / rate, -kind[1] / rate)
                  for a, b, kind in _mapping(plan, round(start * rate), round(end * rate))
                  if kind[0] == "audio")
    if not audio:
        return Block(start, end, 0., ())
    delay = max(audio, key=lambda span: span[1] - span[0])[2]
    return Block(start, end, delay, audio)


def isolated_moves(plan, block, delta_ms, anchors):
    """Usa o plano de edição existente e só aceita uma montagem comprovadamente local."""
    if plan.get("dubbed_start") or not delta_ms:
        return None
    interval = (block.start, block.end)
    previous = plan.get("audio_moves", ())
    # A prévia/filtro temporal comum usa adelay inteiro. Entrar na edição
    # por amostras com uma origem fracionária poderia deslocar os vizinhos.
    offset = plan["first_offset"]
    rate = plan["sample_rate"]
    if (not previous and "dubbed_start" not in plan and offset > 0
            and round(offset * rate) != round(round(offset * 1000) * rate / 1000)):
        return None
    # Emendas automáticas podem ter duração efetiva diferente da nominal.
    # Só usamos seus limites se o plano de prévia já conhece essa duração.
    if any(point["jump"] > 0 and point.get("fill_mode") == "auto"
           and (index not in plan.get("fill_durations", {})
                or not previous and point.get("fill_section", {}).get("confirmada"))
           for index, point in enumerate(plan["transitions"])):
        return None
    requested = interval_move_value(previous, interval) + delta_ms
    allowed, moves = replace_interval_move(plan, previous, interval, requested)
    if allowed != requested or moves == tuple(previous):
        return None
    candidate = dict(plan, audio_moves=moves)
    return moves if block_validation_error(plan, candidate, block, delta_ms, anchors) is None else None


def following_splice_end(plan, candidate, boundary, row):
    """Limita a compensação ao preenchimento da quebra seguinte na régua de saída."""
    frame = round(boundary * plan["sample_rate"])
    if row is None:
        return frame
    end = frame
    for version in (plan, candidate):
        for first, last, piece in _sample_pieces(version):
            if first > frame + 1:
                break
            if (last > frame and piece.kind == "fill"
                    and version["transitions"][piece.fill_index].get("row") == row):
                end = max(end, last)
    return end


def block_validation_error(plan, candidate, block, delta_ms, anchors, *, has_following=True, splice_end=None):
    """Compara a régua dos vizinhos e confere o atraso nas regiões validadas."""
    rate = plan["sample_rate"]
    first, last = (round(time * rate) for time in (block.start, block.end))
    if _mapping(plan, 0, first) != _mapping(candidate, 0, first):
        return "unsafe_previous"
    following = last if splice_end is None else splice_end
    if has_following and _mapping(plan, following, float("inf")) != _mapping(candidate, following, float("inf")):
        return "unsafe_following"
    old_audio = sum(right - left for left, right, _ in block.audio)
    new_block = describe_block(candidate, block.start, block.end)
    new_audio = sum(right - left for left, right, _ in new_block.audio)
    if old_audio - new_audio > min(abs(delta_ms) / 1000 + 2 / rate, .2 * old_audio):
        return "unsafe"
    # As regiões que fundamentaram a correção têm de continuar cobertas
    # pela fonte correta após o recorte e a quantização das emendas.
    for anchor in anchors:
        if not any(a + .04 <= anchor <= b - .04 and
                   abs(delay - block.delay - delta_ms / 1000) <= 2 / rate
                   for a, b, delay in new_block.audio):
            return "unsafe"
    return None


def validate_splices(plan, candidate, block, read, check_cancelled, *, splice_end=None):
    """Rejeita descontinuidades novas que excedem o transiente normal da fonte."""
    rate = plan["sample_rate"]
    first, last = round(block.start * rate), round(block.end * rate)
    if splice_end is not None:
        last = max(last, splice_end)
    context = round(.04 * rate)
    before = _mapping(plan, first - context, last + context)
    after = _mapping(candidate, first - context, last + context)
    known = {(left[1], left[2], right[2]) for left, right in zip(before, before[1:])}
    checked = 0
    for left, right in zip(after, after[1:]):
        position = left[1]
        if (not first <= position <= last or position != right[0]
                or (position, left[2], right[2]) in known
                or any(edge[2][0] == "fill" for edge in (left, right))):
            continue
        check_cancelled()
        clips = []
        for a, b, kind in (left, right):
            if kind[0] == "audio":
                shift = kind[1]
                _, clip = read("dubbing", (max(a, position - context) + shift) / rate,
                               (min(b, position + context) + shift) / rate)
                if len(clip) < 2:
                    return False, checked, position / rate
            else:
                clip = np.zeros((2, 2))
            clips.append(clip)
        previous, following = clips
        checked += 1
        local = np.concatenate((np.diff(previous, axis=0), np.diff(following, axis=0)))
        limit = np.maximum(.035, 3 * np.quantile(np.abs(local), .99, axis=0))
        if np.any(np.abs(following[0] - previous[-1]) > limit):
            return False, checked, position / rate
    return True, checked, None


def _audio_spans(block):
    return [(a + .06, b - .06) for a, b, delay in block.audio if abs(delay - block.delay) < .003]


def _windows(block, speech_centers=()):
    spans = _audio_spans(block)
    usable = sum(max(0., b - a) for a, b in spans)
    count = min(6, int(usable / .42))
    if count < 2:
        return []
    length = min(5., usable / count * .82)
    # Posições independentes ao longo do bloco, sem atravessar emendas.
    windows = []
    for index in range(count):
        target = block.start + (index + .5) * (block.end - block.start) / count
        if speech_centers:
            nearby = min(speech_centers, key=lambda time: abs(time - target))
            if abs(nearby - target) <= length * .75:
                target = nearby
        options = [(max(a, min(target - length / 2, b - length)), b)
                   for a, b in spans if b - a >= length]
        if options:
            left, _ = min(options, key=lambda pair: abs(pair[0] + length / 2 - target))
            if not windows or left >= windows[-1][1] - 1 / RATE:
                windows.append((left, left + length))
    return windows


def _confirmation_windows(block, windows, centers):
    length = (windows[0][1] - windows[0][0]) * .8
    selected = []
    for center in centers:
        gaps = _audio_spans(block)
        for left, right in (*windows, *selected):
            gaps = [(start, end) for a, b in gaps
                    for start, end in ((a, min(b, left)), (max(a, right), b))
                    if end - start >= length]
        if not gaps:
            return []
        left = min((max(a, min(center - length / 2, b - length)) for a, b in gaps),
                   key=lambda start: (abs(start + length / 2 - center), start))
        selected.append((left, left + length))
    return selected


def _features(pcm):
    # A derivada da energia em bandas realça ataques de música e efeitos.
    # O canal lateral ajuda quando a fala está no centro do estéreo.
    frames = np.lib.stride_tricks.sliding_window_view(pcm, 2 * HOP, axis=0)[::HOP]
    spectrum = np.abs(np.fft.rfft(frames * np.hanning(2 * HOP), axis=-1)) ** 2
    bands = [np.log1p(15 * np.sqrt(spectrum[:, :, lo:hi].mean(axis=-1)))
             for lo, hi in zip((1, 4, 9, 18, 34, 55), (4, 9, 18, 34, 55, 81))]
    return np.diff(np.concatenate(bands, axis=1), axis=0)


def _correlation(haystack, needle):
    needle = needle - needle.mean(axis=0)
    n = len(needle)
    energy = np.square(needle, dtype=np.float64).sum()
    minimum = n * needle.shape[1] * MIN_WINDOW_STD ** 2
    if energy < minimum:
        return np.zeros(len(haystack) - n + 1)
    moments = np.vstack([np.zeros(haystack.shape[1]), np.cumsum(haystack, axis=0, dtype=np.float64)])
    squares = np.vstack([np.zeros(haystack.shape[1]), np.cumsum(np.square(haystack, dtype=np.float64), axis=0)])
    variance = (squares[n:] - squares[:-n] - (moments[n:] - moments[:-n]) ** 2 / n).sum(axis=1)
    corr = signal.correlate(haystack, needle, mode="valid", method="fft")[:, 0]
    # A divisão pela energia residual do quase silêncio amplifica o erro numérico da FFT.
    scores = np.zeros_like(variance)
    np.divide(corr, np.sqrt(np.maximum(variance * energy, 0.)), out=scores, where=variance >= minimum)
    return np.clip(scores, -1., 1.)


def _peaks(scores, step, origin, threshold, method):
    peaks, _ = signal.find_peaks(scores, distance=max(1, round(.055 / step)), height=threshold)
    strongest = sorted(peaks, key=lambda i: scores[i], reverse=True)[:4]
    result = []
    for index in strongest:
        left, middle, right = scores[index - 1:index + 2]
        curvature = left - 2 * middle + right
        fraction = .5 * (left - right) / curvature if curvature else 0.
        result.append((origin - (index + fraction) * step, float(middle), method))
    return result


def _measure(reference, dubbing, origin):
    reference = np.column_stack((reference, (reference[:, 0] - reference[:, 1]) * .5))
    dubbing = np.column_stack((dubbing, (dubbing[:, 0] - dubbing[:, 1]) * .5))
    raw = np.maximum.reduce([np.abs(_correlation(dubbing[:, i:i + 1], reference[:, i:i + 1]))
                             for i in range(reference.shape[1])])
    spectral = _correlation(_features(dubbing), _features(reference))
    candidates = _peaks(raw, 1 / RATE, origin, .26, "pcm")
    candidates += _peaks(spectral, HOP / RATE, origin, SPECTRAL_MATCH, "spectral")
    current = round(origin * RATE)
    raw_score = float(raw[current]) if 0 <= current < len(raw) else 0.
    current = round(origin * RATE / HOP)
    feature_score = float(spectral[current]) if 0 <= current < len(spectral) else 0.
    return candidates, max(raw_score, feature_score)


def _consensus(evidence):
    offsets = {round(candidate[0], 3) for _, peaks, _ in evidence for candidate in peaks}
    groups = []
    for offset in offsets:
        hits = []
        for center, peaks, current in evidence:
            near = [p for p in peaks if abs(p[0] - offset) <= CONSENSUS_TOLERANCE]
            if near:
                hits.append((center, max(near, key=lambda p: p[1]), current))
        groups.append((len(hits), sum(best[1] for _, best, _ in hits), offset, hits))
    return sorted(groups, key=lambda group: group[:3], reverse=True)


def _measure_window(reference_data, delay, read, check_cancelled, radius, offset=0.):
    check_cancelled()
    start, reference = reference_data
    if len(reference) < RATE * .25 or np.std(reference) < MIN_WINDOW_STD:
        return None
    expected = start - delay
    dub_start, dubbing = read("dubbing", expected - offset - radius,
                              expected - offset + len(reference) / RATE + radius)
    if len(dubbing) < len(reference) + 2 * HOP:
        return None
    return _measure(reference, dubbing, expected - dub_start)


def _confirm_close_offsets(block, windows, hits, read, check_cancelled, radius, stage, center=0.):
    lowest = min(hits, key=lambda hit: hit[1][0])
    highest = max(hits, key=lambda hit: hit[1][0])
    correction = round((lowest[1][0] + highest[1][0]) * 500) / 1000
    residual = max(abs(peak[0] - correction) for _, peak, _ in hits)
    if residual > MAX_BLOCK_RESIDUAL or abs(correction - center) >= radius - SEARCH_EDGE_MARGIN:
        return None
    # Verifica os extremos da diferença em novas regiões do áudio, sem reutilizar
    # o PCM de onde vieram as estimativas usadas para escolher a correção.
    confirmation = _confirmation_windows(block, windows, (lowest[0], highest[0]))
    stage["confirmation_windows"] = len(confirmation)
    if len(confirmation) < 2:
        return None
    anchors = []
    for left, right in confirmation:
        check_cancelled()
        measured = _measure_window(read("reference", left, right), block.delay, read,
                                   check_cancelled, RADII[0], correction)
        if not measured or not measured[0]:
            return None
        peaks, _ = measured
        offset, score, method = max(peaks, key=lambda item: item[1])
        error = abs(offset - correction)
        if error > MAX_BLOCK_RESIDUAL:
            return None
        # Um pico moderado precisa de concordância entre PCM e bandas espectrais.
        if score < STRONG_MATCH and not any(
                other_method != method and other_score >= SPECTRAL_MATCH
                and abs(other_offset - offset) <= CONSENSUS_TOLERANCE
                and abs(other_offset - correction) <= MAX_BLOCK_RESIDUAL
                for other_offset, other_score, other_method in peaks):
            return None
        if any(other_score >= max(STRONG_MATCH, .91 * score)
               and abs(other_offset - correction) > MAX_BLOCK_RESIDUAL
               for other_offset, other_score, _ in peaks):
            return None
        residual = max(residual, error)
        anchors.append((left + right) / 2)
    return correction, residual, anchors


def analyze_block(block, read, check_cancelled, *, search_hint=None, speech_centers=()):
    """Busca progressiva. read retorna PCM estéreo e a posição da primeira amostra."""
    windows = _windows(block, speech_centers)
    if len(windows) < 2:
        return {"status": "inconclusive", "reason": "insufficient"}
    references = [read("reference", a, b) for a, b in windows]
    span = ((windows[-1][0] + windows[-1][1]) - (windows[0][0] + windows[0][1])) / 2
    reason = "insufficient"
    trace = []
    center = search_hint if search_hint is not None else 0.
    radii = (2.,) if search_hint is not None else RADII
    baseline = []
    if search_hint is not None:
        for reference in references:
            initial = _measure_window(reference, block.delay, read, check_cancelled, RADII[0])
            baseline.append(initial[1] if initial is not None else None)
    for radius in radii:
        evidence = []
        for index, ((left, right), reference) in enumerate(zip(windows, references, strict=True)):
            measured = _measure_window(reference, block.delay, read, check_cancelled, radius, center)
            if measured is not None:
                peaks, current = measured
                if search_hint is not None:
                    current = baseline[index]
                    if current is None:
                        continue
                evidence.append(((left + right) / 2, peaks, current))
        groups = _consensus(evidence)
        stage = {"radius": radius, "windows": len(evidence),
                 "candidates": [(round(offset * 1000), count, round(score, 3))
                                for count, score, offset, _ in groups[:5]]}
        trace.append(stage)
        if not groups:
            continue
        count, strength, offset, hits = groups[0]
        competitors = [g for g in groups if abs(g[2] - offset) > .045 and g[0] >= 2]
        supporting = {center for center, _, _ in hits}
        for other_count, other_score, _, other_hits in competitors:
            other = {center for center, _, _ in other_hits}
            first, second = sorted((supporting - other, other - supporting), key=lambda side: min(side, default=0.))
            if (min(len(first), len(second)) >= 2 and max(first) < min(second)
                    and all(max(first) < center < min(second) for center in supporting & other)
                    and min(strength / count, other_score / other_count) >= .45):
                return {"status": "inconclusive", "reason": "internal_break",
                        "break_time": (max(first) + min(second)) / 2, "trace": trace}
        if any(n >= count and score >= .91 * strength for n, score, _, _ in competitors):
            reason = "ambiguous"
            continue
        strong = {center: (center, max(peaks, key=lambda peak: peak[1]), current)
                  for center, peaks, current in evidence if any(peak[1] >= STRONG_MATCH for peak in peaks)}
        disputed = strong.keys() - supporting
        coverage = supporting | disputed
        # Um candidato encontrado em uma região deve aparecer em outras
        # regiões independentes. A cobertura inclui as regiões que ainda
        # precisam confirmar se admitem a mesma correção.
        if (count < max(2, (len(windows) + 1) // 2) or
                max(coverage) - min(coverage) < .58 * span):
            continue
        discovery = {center for center, _, _ in evidence[::2]}
        fitted = [peak for center, peak, _ in hits if center in discovery]
        held_out = [peak for center, peak, _ in hits if center not in discovery]
        if not fitted or not held_out:
            continue
        fine = [peak[0] for peak in fitted if peak[2] == "pcm"]
        correction = median(fine or [peak[0] for peak in fitted])
        # Um candidato junto à borda pode ser um pico parcial. Busque além dele.
        if abs(correction - center) >= radius - SEARCH_EDGE_MARGIN:
            continue
        residual = max(abs(peak[0] - correction) for _, peak, _ in hits)
        anchors = list(supporting)
        if disputed or any(abs(peak[0] - correction) > MAX_BLOCK_RESIDUAL for peak in held_out):
            hits = [strong.get(hit[0], hit) for hit in hits] + [strong[center] for center in sorted(disputed)]
            confirmed = _confirm_close_offsets(block, windows, hits, read, check_cancelled, radius, stage, center)
            if confirmed is None:
                reason = "ambiguous"
                continue
            correction, residual, extra_anchors = confirmed
            anchors = [center for center, _, _ in hits] + extra_anchors
        info = {"candidate_ms": round(correction * 1000), "residual_ms": round(residual * 1000, 1),
                "anchors": sorted(anchors), "trace": trace}
        if abs(correction) <= .003:
            return dict(info, status="confirmed", reason="confirmed")
        if sum(peak[1] - current >= .08 for _, peak, current in hits) < max(2, len(hits) - 1):
            reason = "no_improvement"
            continue
        return dict(info, status="corrected", reason="corrected")
    return {"status": "inconclusive", "reason": reason, "trace": trace}
