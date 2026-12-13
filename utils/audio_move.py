"""Deslocamento da dublagem dentro dos limites fixos da revisão."""

from dataclasses import dataclass, replace
import math
import wave



@dataclass(frozen=True)
class AudioPiece:
    duration: float
    kind: str = "silence"
    start: float = 0.
    fill_index: int = -1


def audio_pieces(plan):
    """Converte as duas convenções de corte em uma sequência na régua da saída."""
    offset = plan["first_offset"]
    segmented = "dubbed_start" in plan
    cursor = max(0., -offset)
    fill_durations = plan.get("fill_durations", {})
    pieces = [AudioPiece(offset)] if offset > 0 else []
    for index, point in enumerate(plan["transitions"]):
        cut, jump = point["cut"], point["jump"]
        before = cut if segmented else cut + min(0., jump)
        if before > cursor:
            pieces.append(AudioPiece(before - cursor, "audio", cursor))
        if jump > 0:
            mode = point.get("fill_mode")
            if segmented:
                duration = fill_durations.get(index, round(jump * plan["sample_rate"]) / plan["sample_rate"])
            else:
                duration = jump if mode == "loop" else round(jump * 1000) / 1000
            pieces.append(AudioPiece(duration, "fill", fill_index=index))
        cursor = cut - min(0., jump) if segmented else cut
    if plan["duration"] > cursor:
        pieces.append(AudioPiece(plan["duration"] - cursor, "audio", cursor))
    return pieces


def piece_duration(pieces):
    return sum(piece.duration for piece in pieces)


def fill_file_duration(path):
    with wave.open(str(path), "rb") as audio:
        return audio.getnframes() / audio.getframerate()


def slice_pieces(pieces, start, end):
    """Recorta na régua da saída, preservando a fase de cada fonte."""
    selected = []
    position = 0.
    for piece in pieces:
        left, right = max(start, position), min(end, position + piece.duration)
        if right > left + 1e-9:
            selected.append(replace(piece, duration=right - left,
                                    start=piece.start + left - position))
        position += piece.duration
        if position >= end - 1e-9:
            break
    return selected


def _audio_extent(pieces):
    position = 0.
    first, last = None, None
    for piece in pieces:
        if piece.kind == "audio":
            first = position if first is None else first
            last = position + piece.duration
        position += piece.duration
    return first, last


def move_interval(pieces, left, right, requested_ms, initial_offset):
    """Desloca a dublagem e recorta o que ultrapassa o intervalo."""
    total = piece_duration(pieces)
    interval = slice_pieces(pieces, left, right)
    first, last = _audio_extent(interval)
    if first is None:
        return 0, pieces
    span = right - left
    lower = -math.floor((last + 1e-9) * 1000)
    upper = math.floor((span - first + 1e-9) * 1000)
    allowed = min(max(requested_ms, lower), upper)
    if not allowed:
        return 0, pieces
    delta = allowed / 1000
    audio = slice_pieces(interval, first, last)
    if delta < 0:
        start = first + delta
        clipped = max(0., -start)
        padding = [AudioPiece(clipped, "padding")] if clipped > 1e-9 else []
        moved = [*slice_pieces(interval, 0., start),
                 *slice_pieces(audio, clipped, last - first),
                 *padding, *slice_pieces(interval, max(0., start), first),
                 *slice_pieces(interval, last, span)]
    else:
        available_end = max(last, min(span, total - left))
        consumed = slice_pieces(interval, last, last + delta)
        if left == 0.:
            # A fatia original começa depois do corte inicial. Volta à fonte
            # para recuperar o que ficou antes dela e insere silêncio ao cruzar zero.
            recovered = min(delta, max(0., -initial_offset))
            added = []
            if delta > recovered + 1e-9:
                added.append(AudioPiece(delta - recovered))
            if recovered:
                added.append(AudioPiece(recovered, "audio", -initial_offset - recovered))
        else:
            added = consumed
            missing = delta - piece_duration(consumed)
            if missing > 1e-9:
                added.append(AudioPiece(missing, "padding"))
        moved = [*slice_pieces(interval, 0., first), *added,
                 *slice_pieces(audio, 0., span - first - delta),
                 *slice_pieces(interval, last + delta, available_end)]
    result = _join_adjacent([
        *slice_pieces(pieces, 0., left), *moved, *slice_pieces(pieces, right, total),
    ])
    while result and result[-1].kind == "padding":
        result.pop()
    return allowed, result


def _join_adjacent(pieces):
    joined = []
    for piece in pieces:
        previous = joined[-1] if joined else None
        if (previous is not None and previous.kind == piece.kind
                and previous.fill_index == piece.fill_index
                and (piece.kind in ("silence", "padding") or
                     abs(previous.start + previous.duration - piece.start) < 1e-9)):
            joined[-1] = replace(previous, duration=previous.duration + piece.duration)
        else:
            joined.append(piece)
    return joined


def moved_audio(plan):
    pieces, offset = audio_pieces(plan), plan["first_offset"]
    for left, right, delta_ms in plan.get("audio_moves", ()):
        allowed, pieces = move_interval(pieces, left, right, delta_ms, offset)
        if left == 0.:
            offset += allowed / 1000
    return pieces, offset


def limit_initial_move(duration, offset, requested_ms):
    # O plano temporal exige mais de 10 ms de dublagem restante.
    minimum_ms = math.floor((.01 - duration - offset) * 1000) + 1
    return max(requested_ms, min(0, minimum_ms))


def audio_move_filter(pieces, audio_index, fills, sample_rate, *,
                      loop_limit=1.5, min_loop_duration=.015, channels=None, timeline_start=0.):
    """Monta as mesmas fatias PCM para a prévia e para a saída."""
    filters, labels = [], []
    source = f"[0:a:{audio_index}]aresample={sample_rate},"
    position = timeline_start
    for index, piece in enumerate(pieces):
        begin = round(position * sample_rate)
        position += piece.duration
        frames = round(position * sample_rate) - begin
        if frames <= 0:
            continue
        label = f"[move{index}]"
        start = round(piece.start * sample_rate)
        fill = fills.get(piece.fill_index)
        if piece.kind == "audio":
            chain = f"{source}atrim=start_sample={start}:end_sample={start + frames}"
        elif piece.kind == "fill" and isinstance(fill, int):
            chain = (f"[{fill}:a:0]aresample={sample_rate},"
                     f"atrim=start_sample={start}:end_sample={start + frames}")
        elif piece.kind == "fill" and fill:
            loop_start, available, length = fill
            loop_duration = min(length, available, loop_limit)
            if loop_duration < min_loop_duration:
                from utils.translations import tr
                raise ValueError(tr("hybrid_loop_source_short"))
            samples = round(loop_duration * sample_rate)
            phase = start % samples
            loop_sample = round(loop_start * sample_rate)
            chain = (f"{source}atrim=start_sample={loop_sample}:end_sample={loop_sample + samples},"
                     f"asetpts=N/SR/TB,aloop=loop=-1:size={samples},"
                     f"atrim=start_sample={phase}:end_sample={phase + frames}")
        else:
            chain = f"{source}volume=0,apad=whole_len={frames},atrim=end_sample={frames}"
        audio_format = f"aformat=sample_rates={sample_rate}"
        if channels:
            audio_format += f":channel_layouts={channels}"
        filters.append(f"{chain},{audio_format},asetpts=N/SR/TB{label}")
        labels.append(label)
    if not labels:
        from utils.translations import tr
        raise ValueError(tr("preview_audio_unavailable"))
    filters.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]")
    return ";".join(filters)


def temporal_move_fills(plan):
    return {index: (point["cut"], plan["duration"] - point["cut"], point["jump"])
            for index, point in enumerate(plan["transitions"])
            if point.get("fill_mode") == "loop" and point["jump"] > 0}


def active_audio_moves(moves, boundaries):
    # Inserir uma quebra dentro de um trecho editado mantém a edição já
    # confirmada. Os dois limites do arraste ainda precisam estar ativos.
    active = set(boundaries)
    return tuple(move for move in moves if move[0] in active and move[1] in active)


def interval_move_value(moves, interval):
    return sum(delta for left, right, delta in moves if (left, right) == interval)


def replace_interval_move(plan, moves, interval, requested_ms):
    """Define um valor absoluto, reconstruindo da fonte, não do áudio cortado.

    Mantém a ordem das demais intervenções e o formato de projeto existente.
    """
    moves = tuple(moves)
    index = next((i for i, move in enumerate(moves) if move[:2] == interval), len(moves))
    before = tuple(move for move in moves[:index] if move[:2] != interval)
    after = tuple(move for move in moves[index:] if move[:2] != interval)
    base = dict(plan, audio_moves=before)
    pieces, offset = moved_audio(base)
    allowed, _ = move_interval(pieces, *interval, requested_ms, offset)
    return allowed, (*before, *(((*interval, allowed),) if allowed else ()), *after)


def _piece_ranges(pieces, kinds):
    position = 0.
    for piece in pieces:
        if piece.kind in kinds:
            yield position, position + piece.duration, piece
        position += piece.duration


def _subtract_ranges(ranges, covered):
    for left, right in ranges:
        for a, b in sorted(covered):
            if b <= left or a >= right:
                continue
            if a > left:
                yield left, a
            left = max(left, b)
            if left >= right:
                break
        if right > left + 1e-7:
            yield left, right


def audio_move_marks(plan, end):
    """Marcas da edição manual, em coordenadas de saída (não das emendas)."""
    if plan is None:
        return (), (), ()
    initial = plan.get('initial_move_ms', 0)
    if not initial and not plan.get('audio_moves'):
        return (), (), ()
    base = dict(plan, first_offset=plan['first_offset'] - initial / 1000)
    pieces = audio_pieces(base)
    offset = base['first_offset']
    edited, cuts = [], []
    if initial:
        edited.append((0., end))
        removed = max(0., -plan['first_offset']) - max(0., -offset)
        if removed > 1e-7:
            cuts.append((0., removed))
        pieces = audio_pieces(plan)
        offset = plan['first_offset']
    original = pieces if not initial else audio_pieces(base)
    for left, right, delta in plan.get('audio_moves', ()):
        allowed, result = move_interval(pieces, left, right, delta, offset)
        if not allowed:
            continue
        edited.append((left, right))
        # Só o áudio da fonte removido do trecho conta como corte.
        before = [(p.start, p.start + p.duration) for p in slice_pieces(pieces, left, right) if p.kind == 'audio']
        after = [(p.start, p.start + p.duration) for p in slice_pieces(result, left, right) if p.kind == 'audio']
        removed = sum(b - a for a, b in _subtract_ranges(before, after))
        if removed > 1e-7:
            cuts.append((right if allowed > 0 else left, removed))
        pieces = result
        if left == 0.:
            offset += allowed / 1000
    audio, silence = [], []
    previous_silence = [(a,b) for a,b,_ in _piece_ranges(original, {'silence','padding'})]
    for left,right in edited:
        for a,b,p in _piece_ranges(pieces, {'audio','silence','padding'}):
            a,b = max(a,left), min(b,right)
            if b <= a + 1e-7:
                continue
            if p.kind == 'audio':
                audio.append((a,b))
            else:
                silence.extend(_subtract_ranges([(a,b)], previous_silence))
    return tuple(audio), tuple(silence), tuple(cuts)
