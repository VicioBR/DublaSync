"""Revisão local de níveis e emendas já detectados pela análise segmentada."""
import json
import math
import subprocess
from dataclasses import dataclass, field

import numpy as np

from utils import sincronia_trechos as st
from utils import ffmpeg_tools
from utils import segmented_localization as pcm
from utils.process_control import run_cancellable


def _cancel(cancel_cb):
    if cancel_cb and cancel_cb():
        raise InterruptedError()


@dataclass
class EnergyTrack:
    """RMS do canal mais forte por bloco, em unidades de PCM de 16 bits."""
    values: np.ndarray
    start: float = 0.0
    rate: float = 100.0
    _sum: np.ndarray = field(init=False, repr=False)

    def __post_init__(self):
        self.values = np.asarray(self.values, dtype=np.float64)
        self._sum = np.r_[0.0, np.cumsum(self.values ** 2)]

    def bounds(self, lo, hi):
        i = int(np.floor((lo - self.start) * self.rate + 1e-6))
        j = int(np.ceil((hi - self.start) * self.rate - 1e-6))
        return (i, j) if 0 <= i < j <= len(self.values) else None

    def rms(self, lo, hi):
        bounds = self.bounds(lo, hi)
        if bounds is None:
            return float("inf")
        i, j = bounds
        return float(np.sqrt(max(0.0, self._sum[j] - self._sum[i]) / (j - i)))

    def peak(self, lo, hi):
        bounds = self.bounds(lo, hi)
        return float(np.max(self.values[slice(*bounds)])) if bounds else float("inf")

    @property
    def quiet_limit(self):
        # O piso admite ruído de codec; o teto não transforma fala baixa em silêncio.
        return float(np.clip(np.median(self.values) * 0.45, 0.0015 * 32768, 0.004 * 32768))


class LocalChannelEnergy:
    """Decodifica apenas a vizinhança das emendas, preservando todos os canais."""
    def __init__(self, video, v_idx, inicio_ref, dub, d_idx, inicio_dub, cancel_cb=None, *, run=None):
        self.sources = {"ref": (video, v_idx, inicio_ref), "dub": (dub, d_idx, inicio_dub)}
        self.channels = {}
        self.cancel_cb = cancel_cb
        self.run = run or run_cancellable

    def __call__(self, name, lo, hi):
        _cancel(self.cancel_cb)
        path, idx, offset = self.sources[name]
        if name not in self.channels:
            probe = self.run(
                ["ffprobe", "-v", "error", "-select_streams", f"a:{idx}",
                 "-show_entries", "stream=channels", "-of", "json", path],
                capture_output=True, check=True, timeout=30,
                cancel_check=self.cancel_cb, creationflags=ffmpeg_tools._creationflags())
            self.channels[name] = int(json.loads(probe.stdout)["streams"][0]["channels"])
        channels = self.channels[name]
        if not 1 <= channels <= 64:
            raise ValueError("Invalid audio channel count")
        lo = max(0.0, lo, -offset)
        result = self.run(
            ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", f"{lo + offset:.6f}",
             "-i", path, "-map", f"0:a:{idx}", "-t", f"{hi - lo:.6f}",
             "-ar", str(st.SR), "-c:a", "pcm_f32le", "-f", "f32le", "-"],
            capture_output=True, check=True, timeout=60,
            cancel_check=self.cancel_cb, creationflags=ffmpeg_tools._creationflags())
        audio = np.frombuffer(result.stdout, dtype="<f4").reshape(-1, channels)
        block = st.SR // 100
        n = len(audio) // block
        if n < int((hi - lo) * 100) - 2:
            raise ValueError("Incomplete local audio decode")
        frames = audio[:n * block].reshape(n, block, channels).astype(np.float64)
        rms = np.sqrt(np.mean(frames ** 2, axis=1)).max(axis=1) * 32768
        return EnergyTrack(rms, lo)


def quiet_cut_spans(dub, ref, first, last, offset, jump, cancel_cb=None):
    """Return runs of admissible cut positions on the 10 ms energy grid."""
    insert, remove = max(0., jump), max(0., -jump)
    guard = .05
    dub_limit = dub.quiet_limit
    ref_limit = ref.quiet_limit if ref is not None else 0.
    quiet = []
    for tick in range(math.ceil(first * 100), math.floor(last * 100) + 1):
        _cancel(cancel_cb)
        start = tick / 100.
        if (dub.peak(start - guard, start + remove + guard) <= dub_limit
                and (ref is None or ref.peak(start + offset - guard, start + offset + insert + guard) <= ref_limit)):
            quiet.append(tick)
    if not quiet:
        return []
    gaps = np.flatnonzero(np.diff(quiet) > 1) + 1
    return np.split(np.asarray(quiet), gaps)


def _fade_side_supported(ref, dub, edge, expected, offsets, tolerance, cancel_cb):
    """Verify two disjoint windows, with the first close to the quiet stretch."""
    a, b = offsets
    center, radius = (a + b) / 2., abs(b - a) / 2. + .08
    channels = ref.channels.keys() & dub.channels.keys()

    def votes_at(distance, length, min_score, check_other_levels):
        start = edge - length - distance if expected == 0 else edge + distance
        votes = set()
        for channel in channels:
            reading = pcm.match(ref, dub, (channel, channel), start, length, center, radius)
            if reading is None or reading["score"] < min_score:
                continue
            if abs(reading["level"] - a) <= tolerance:
                votes.add(0)
            elif abs(reading["level"] - b) <= tolerance:
                votes.add(1)
            elif check_other_levels and reading["score"] >= .4:
                return None
        return votes

    _cancel(cancel_cb)
    # A short, strong match at the edge can expose a nearby edit that
    # would otherwise dominate a longer window across the break.
    edge_length = .35
    edge_votes = votes_at(0., edge_length, .55, False)
    if edge_votes and edge_votes != {expected}:
        return False

    length = 1.5
    first_match_end = edge_length if edge_votes else None
    for distance in (0., .5, 1., 2., 3., 4., 5., 6.):
        _cancel(cancel_cb)
        votes = votes_at(distance, length, .25, True)
        if votes is None or (votes and votes != {expected}):
            return False
        if not votes:
            continue
        if first_match_end is None:
            if distance > 1.:
                return False
            first_match_end = distance + length
        elif distance >= first_match_end:
            return True
    return False


def confirmed_fade_span(loader, spans, offsets, tolerance, bounds, cancel_cb=None, *, remeasure=None):
    """Verify one quiet run in the dubbing clock, with an optional local offset retry."""
    if not spans:
        return None
    a, b = offsets
    remove = max(0., a - b)
    lo = max(bounds[0], spans[0][0] / 100. - 8.)
    hi = min(bounds[1], spans[-1][-1] / 100. + remove + 8.)
    if hi <= lo:
        return None
    ref, dub = pcm._read_pair(loader, lo, hi, a, b)
    for measure in (None, remeasure) if remeasure is not None else (None,):
        candidate = None
        for span in spans:
            first, last = span[0] / 100., span[-1] / 100.
            left, right = first - .05, last + remove + .05
            levels = offsets if measure is None else measure(ref, dub, left, right)
            if levels is None or not _fade_side_supported(ref, dub, left, 0, levels, tolerance, cancel_cb):
                continue
            if not _fade_side_supported(ref, dub, right, 1, levels, tolerance, cancel_cb):
                continue
            if candidate is not None:
                return None
            candidate = (float(first), float(last))
        if candidate is not None:
            return candidate
    return None


def _correlations(fv, fd, lo, hi, level):
    return np.array([st._casa_fino(fv[0], fd[0], lo, hi, level),
                     st._casa_fino(fv[1], fd[1], lo, hi, level),
                     st._casa_esp(fv[2], fd[2], lo, hi, level)])


def reavaliar_niveis(fv, fd, trechos, ops, cancel_cb=None):
    """Testa hipóteses em regiões separadas; valida fora das janelas de ajuste.

    Não abre novos trechos nem relaxa os limiares da conferência existente.
    """
    revised = [dict(t) for t in trechos]
    borders = [x + t["nivel"] for (x, _), t in zip(ops, trechos)]
    limits = [0.0] + borders + [len(fv[0]) / st.FS_FINO]
    for k, tk in enumerate(revised):
        _cancel(cancel_cb)
        if tk.get("erro_ms") is not None or "olho" in tk:
            continue
        level = tk["nivel"]
        starts = np.arange(limits[k] + 8.0, limits[k + 1] - 28.0, 30.0)
        if len(starts) < 8:
            continue
        fitting = []
        for t in starts[::2]:
            _cancel(cancel_cb)
            attack = st._medir_fino(fv[1], fd[1], float(t), 20.0, level)
            spectrum = st._medir_esp(fv[2], fd[2], float(t), 20.0, level)
            if (attack is not None and spectrum is not None and attack[1] >= 3.0
                    and spectrum[1] >= 6.0 and abs(attack[0] - spectrum[0]) <= st.CONSENSO):
                # O espectro confirma a hipótese; ataques têm a grade temporal
                # mais fina. A média dos dois pode cair fora de um pico estreito.
                fitting.append((t, attack[0]))
        if len(fitting) < max(4, int(np.ceil(len(starts[::2]) * 0.6))):
            continue
        candidate = float(np.median([v for _, v in fitting]))
        consistent = [(t, v) for t, v in fitting if abs(v - candidate) <= st.CONSENSO]
        if (len(consistent) < 0.75 * len(fitting) or
                consistent[-1][0] - consistent[0][0] < 0.5 * (starts[-1] - starts[0]) or
                not 0.015 <= abs(candidate - level) < st.BUSCA_FINA * 0.9):
            continue
        validation = []
        for t in starts[1::2]:
            _cancel(cancel_cb)
            old = _correlations(fv, fd, t, t + 20.0, level)[1:]
            new = _correlations(fv, fd, t, t + 20.0, candidate)[1:]
            if np.all(new >= 0.04) and np.all(new - old >= 0.02):
                validation.append(float(t))
        if (len(validation) < max(4, int(np.ceil(len(starts[1::2]) * 0.65))) or
                validation[-1] - validation[0] < 0.5 * (starts[-1] - starts[0])):
            continue
        # Não inverte o sentido de uma edição por causa de uma hipótese local.
        if any((candidate - neighbor) * (level - neighbor) <= 0 for neighbor in
               ([revised[k - 1]["nivel"]] if k else []) +
               ([trechos[k + 1]["nivel"]] if k + 1 < len(trechos) else [])):
            continue
        tk.update(nivel=candidate, refinado=True,
                  revisao_nivel={"anterior_ms": level * 1000,
                                 "nivel": candidate,
                                 "ajuste": len(consistent), "validacao": len(validation),
                                 # Todas as janelas reservadas, inclusive as rejeitadas.
                                 # A conferência não pode escolher só os casos favoráveis.
                                 "janelas_validacao": starts[1::2].tolist()})
        tk.pop("conferir", None)
    return revised, st._remontar([t["nivel"] for t in revised], borders)


def conferir_nivel_revisado(fv, corrigida, ini, fim, off, nivel, revisao):
    """Mede o erro do plano aplicado nas janelas não usadas para ajustar o nível.

    A concordância de ataques/espectro é uma via adicional de conferência quando
    a mixagem impede o consenso global. Não reutiliza um erro antigo nem supõe
    erro zero porque o refinamento foi aceito.
    """
    if abs(revisao.get("nivel", float("inf")) - nivel) > 1e-6:
        return None
    starts = np.asarray(revisao.get("janelas_validacao", []), dtype=float)
    window = 20.0
    if (len(starts) < 4 or not np.all(np.isfinite(starts))
            or np.any(np.diff(starts) < window)):
        return None
    starts = starts[(starts >= ini) & (starts + window <= fim)]
    if len(starts) < 4:
        return None
    accepted, residuals = [], []
    for t in starts:
        attack = st._medir_fino(fv[1], corrigida[1], float(t), window, off)
        spectrum = st._medir_esp(fv[2], corrigida[2], float(t), window, off)
        if (attack is None or spectrum is None
                or abs(attack[0] - spectrum[0]) > st.CONSENSO):
            continue
        # As rotinas já rejeitaram picos ambíguos e na borda. Nesta conferência
        # de uma hipótese reservada, usa correlação absoluta nos dois sinais,
        # não um novo limiar de nitidez relativa dependente da mixagem.
        strength = (st._casa_fino(fv[1], corrigida[1], t, t + window, attack[0]),
                    st._casa_esp(fv[2], corrigida[2], t, t + window, spectrum[0]))
        if not all(np.isfinite(c) and c >= 0.04 for c in strength):
            continue
        accepted.append(float(t))
        residuals.append((float(attack[0] - off), float(spectrum[0] - off)))
    if (len(accepted) < max(4, int(np.ceil(len(starts) * 0.65)))
            or accepted[-1] + window - accepted[0] < 0.5 * (fim - ini)):
        return None
    errors = np.asarray(residuals)
    median = np.median(errors, axis=0)
    if np.mean(np.all(np.abs(errors - median) <= st.CONSENSO, axis=1)) < 0.75:
        return None
    # Não cancela diferenças de sinais opostos fazendo a média entre réguas.
    return {"erro_ms": float(np.median(np.max(np.abs(errors), axis=1))) * 1000,
            "aceitas": len(accepted), "avaliadas": len(starts),
            "metodo": "eventos_compartilhados"}


def _edge_evidence(fv, fd, t, g, a, b):
    """Compara o atraso antigo antes e o novo depois de TODA a edição."""
    results = []
    for lo, hi, right, wrong in ((t - 6.0, t, a, b),
                                  (t + max(g, 0.0), t + max(g, 0.0) + 6.0, b, a)):
        good = _correlations(fv, fd, lo, hi, right)
        other = _correlations(fv, fd, lo, hi, wrong)
        votes = (good >= np.array([0.3, 0.04, 0.04])) & (good - other >= 0.025)
        results.append((int(votes.sum()) >= 2,
                        float(np.dot(np.maximum(good, 0), [0.2, 0.4, 0.4]))))
    return all(r[0] for r in results), sum(r[1] for r in results) / 2


# Mesmo piso de ruído de codec já utilizado no limite adaptativo de baixa
# energia. Aqui ele é fixo: não depende da intensidade do conteúdo ao redor.
_SILENCE_LIMIT = 0.0015 * 32768


def _priorizar_emenda(candidates, current, anchor, pcm_confirmed, fades, chapters,
                      confirm_chapter, cancel_cb=None, *, subtitle_support=None):
    """Escolhe somente candidatos de baixa energia e confirmados nas duas bordas.

    A diferença de 0,02 na nota acústica ponderada é uma faixa de equivalência,
    não uma tolerância temporal nem um relaxamento dos critérios de confirmação.
    Fades e capítulos nunca resgatam um candidato reprovado. O silêncio
    rigoroso (último campo do candidato) precede o capítulo e não é
    confundido com a baixa energia admitida pela trava original.
    """
    confirmed = [c for c in candidates if not c[0]]
    if not confirmed:
        return None, "revisao", None
    strongest = max(c[5] for c in confirmed)
    comparable = [c for c in confirmed if c[5] >= strongest - 0.02]
    if pcm_confirmed and current in comparable and abs(current[2] - anchor) <= 0.05:
        return current, "checkpoint", None

    # A evidência externa só pode deslocar a emenda dentro da vizinhança
    # do checkpoint acústico (inclusive quando há capítulo mais distante).
    nearby = [c for c in comparable if abs(c[2] - anchor) <= 1.5]
    if nearby:
        _cancel(cancel_cb)
        intervals = fades()
        visual = [c for c in nearby if c[6] and any(lo + 0.05 <= c[2] <= hi - 0.05
                                           for lo, hi in intervals)]
        if visual:
            return min(visual, key=lambda c: (abs(c[2] - anchor), c[1], c[2])), "fade", None
    # Silêncio é evidência acústica, não metadado: vale dentro da janela
    # segura já limitada pelas operações vizinhas, mesmo sem fade ou capítulo.
    silent = [c for c in comparable if c[6]]
    if silent:
        return min(silent, key=lambda c: (abs(c[2] - anchor), c[1], c[2])), "silencio", None

    if nearby:
        # As marcas já estão no relógio da dublagem. A confirmação testa
        # as defasagens em torno da marca, além das duas bordas da emenda.
        for mark in sorted(chapters, key=lambda t: abs(t - anchor)):
            _cancel(cancel_cb)
            if abs(mark - anchor) > 1.5:
                continue
            near_mark = [c for c in nearby if abs(c[2] - mark) <= st.CAP_SILENCIO]
            if near_mark and confirm_chapter(mark):
                best = min(near_mark, key=lambda c: (abs(c[2] - mark), c[1], c[2]))
                return best, "capitulo", mark
        if subtitle_support is not None:
            supported = [(subtitle_support(c[2]), c) for c in nearby]
            score, best = max(supported, key=lambda pair: (pair[0], -pair[1][1]))
            if score > 0. and (current not in comparable or score - subtitle_support(current[2]) >= .25):
                return best, "legenda", None

    best = min(comparable)
    if current in comparable and current[1] <= best[1] + 0.2:
        best = current
    return best, "baixa_energia", None


def _find_quiet_edit(anchor, radius, offsets, jump, limits, durations, energy_loader, pcm_loader, cancel_cb):
    a, b = offsets
    insert, remove = max(0., jump), max(0., -jump)
    lower, upper = limits
    ref_duration, dub_duration = durations
    lo = max(lower + .05, -a + .05, anchor - radius)
    hi = min(upper - remove - .05, ref_duration - a - insert - .05, anchor + radius)
    if hi <= lo:
        return None
    try:
        dub = energy_loader("dub", max(0., lo - 1.), min(dub_duration, hi + remove + 1.))
        ref = energy_loader("ref", max(0., lo + a - 1.), min(ref_duration, hi + a + insert + 1.))
        spans = quiet_cut_spans(dub, ref, lo, hi, a, jump, cancel_cb)
        pcm_bounds = (max(lower, -min(a, b)), min(upper, ref_duration - max(a, b) - .4))
        candidate = confirmed_fade_span(pcm_loader, spans, offsets, min(.050, abs(jump) / 3.),
                                        pcm_bounds, cancel_cb)
    except InterruptedError:
        raise
    except (*pcm.AUDIO_ERRORS, KeyError, IndexError):
        return None
    if candidate is None:
        return None
    cut = sum(candidate) / 2.
    strict_silence = max(dub.peak(cut - .05, cut + remove + .05),
                         ref.peak(cut + a - .05, cut + a + insert + .05)) <= _SILENCE_LIMIT
    return {"confirmada": True, "corte": cut, "salto": jump, "nivel": a,
            "criterio": "fade_acustico", "alinhamento": None, "silencio": True,
            "silencio_rigoroso": strict_silence, "preenchimento": "silencio" if jump > 0 else None}


def recover_uncertain_edits(segments, ops, ref_duration, dub_duration, points, energy_loader,
                            pcm_loader, cancel_cb=None):
    """Preserve large, inconclusive jumps only with independent local audio evidence."""
    pending = []

    def recover(index, current, borders):
        _cancel(cancel_cb)
        before, after = current[index - 1:index + 1]
        a, b = before["nivel"], after["nivel"]
        border = borders[index - 1]
        left = borders[index - 2] if index > 1 else 0.
        right = borders[index] if index < len(borders) else ref_duration
        for start, end, level in ((max(left, border - 180.), border, a),
                                  (border, min(right, border + 180.), b)):
            times = [time for time, offset in points if start <= time < end
                     and abs(offset - level) <= st.BUSCA_FINA]
            if not times or max(times) - min(times) < st.JANELA:
                return None

        lower = 0.
        if index > 1:
            earlier = current[index - 2]["nivel"]
            lower = max(0., left - min(earlier, a) + .1)
        upper = min(dub_duration, right - b - .1) if index < len(borders) else dub_duration
        detected = after.get("quebra_detectada", border)
        anchor = detected - a
        if not lower < anchor < upper:
            return None
        edit = _find_quiet_edit(anchor, 32., (a, b), b - a, (lower, upper), (ref_duration, dub_duration),
                                energy_loader, pcm_loader, cancel_cb)
        if edit is not None:
            after.update(emenda=edit, emenda_recuperada=True)
            return edit["corte"]
        try:
            if pcm.supports_transition(pcm_loader, anchor, a, b, lower, upper, .050, cancel_cb):
                pending.append((border, detected, a, b))
        except InterruptedError:
            raise
        except pcm.AUDIO_ERRORS:
            pass
        return None

    revised, planned, removed = st.neutralizar_incertos(segments, ops, ref_duration, recuperar=recover)
    return revised, planned, removed - len(pending), pending


def add_review_candidates(segments, ops, pending, ref_duration, dub_duration):
    """Add inert boundaries while keeping the automatically applied cuts and levels."""
    added = 0
    for time, detected, before, proposed in pending:
        index = sum(cut + section["nivel"] < time for (cut, _), section in zip(ops, segments))
        level = segments[index]["nivel"]
        left = ops[index - 1][0] + max(0., -ops[index - 1][1]) if index else 0.
        right = ops[index][0] if index < len(ops) else dub_duration
        cut = time - level
        if (abs(level - before) > .050 or not 0. < time < ref_duration
                or not left + .1 < cut < right - max(0., level - proposed) - .1):
            continue
        segments.insert(index + 1, {"nivel": level, "nivel_sugerido": proposed, "erro_ms": None,
                                    "quebra_detectada": detected, "emenda": {"confirmada": False}})
        ops.insert(index, (cut, 0.))
        added += 1
    return added


def _retry_fade_edits(segments, planned, ref_duration, dub_duration, energy_loader, pcm_loader, cancel_cb):
    for i, (cut, jump) in enumerate(planned):
        _cancel(cancel_cb)
        after = segments[i + 1]
        result = after.get("emenda")
        location = after.get("localizacao", {})
        if ("olho" in after or result is None or result["confirmada"]
                or location.get("reason") == "contradicted_alignment"):
            continue
        a, b = segments[i]["nivel"], after["nivel"]
        if abs(jump) < .002 or not math.isclose(b - a, jump, abs_tol=.001):
            continue
        lower, upper = 0., dub_duration
        if i:
            previous, previous_jump = planned[i - 1]
            lower = previous + max(0., -previous_jump) + .1
        if i + 1 < len(planned):
            upper = planned[i + 1][0] - .1
        if location.get("accepted"):
            anchor, radius = location["dub_time"], 8.
        else:
            anchor, radius = after.get("quebra_detectada", cut + a) - a, 32.
        edit = _find_quiet_edit(anchor, radius, (a, b), jump, (lower, upper), (ref_duration, dub_duration),
                                energy_loader, pcm_loader, cancel_cb)
        if edit is not None:
            planned[i] = (edit["corte"], jump)
            result.update(edit)


def refinar_emendas(fv, fd, trechos, ops, energy_loader, cancel_cb=None, progress_cb=None,
                    *, video=None, dur_video=0.0, inicio_ref=0.0, caps=(),
                    subtitle_evidence=None, inicio_dub=0., pcm_loader=None):
    """Avalia o ponto, as duas bordas e o intervalo inserido/removido juntos.

    Sem evidência local suficiente, conserva a operação e registra revisão.
    Checkpoint PCM seguro primeiro; depois fade com silêncio rigoroso,
    silêncio, capítulo confirmado e baixa energia, entre alternativas
    acusticamente equivalentes. Nenhum valor de correção é alterado aqui.
    """
    revised = [dict(t) for t in trechos]
    planned = list(ops)
    duration = len(fv[0]) / st.FS_FINO
    dub_duration = len(fd[0]) / st.FS_FINO
    for i, (x, g) in enumerate(ops):
        _cancel(cancel_cb)
        a, b = revised[i]["nivel"], revised[i + 1]["nivel"]
        if "olho" in revised[i + 1] or revised[i + 1].get("emenda_recuperada"):
            continue
        local = revised[i + 1].get("localizacao", {})
        result = {"confirmada": False, "corte": x, "salto": g, "nivel": a}
        revised[i + 1]["emenda"] = result
        if local.get("reason") == "contradicted_alignment":
            result["diagnostico"] = local["reason"]
            if progress_cb:
                progress_cb((i + 1) / len(ops))
            continue
        anchor = (local["dub_time"] if local.get("accepted") else
                  revised[i + 1].get("quebra_detectada", x + a) - a)
        radius = min(12.0, max(2.0, abs(g) + 2.0))
        lo = max(0.1, -a + 6.0, min(x, anchor) - radius, x - 20.0)
        hi = min(dub_duration - max(-g, 0.0) - 0.1,
                 duration - a - max(g, 0.0) - 6.0, max(x, anchor) + radius, x + 20.0)
        if i:
            lo = max(lo, planned[i - 1][0] + max(-planned[i - 1][1], 0.0) + 0.1)
        if i + 1 < len(ops):
            hi = min(hi, ops[i + 1][0] - max(-g, 0.0) - 0.1)
        if hi <= lo:
            continue
        try:
            de = energy_loader("dub", max(0.0, lo - 0.1), hi + max(-g, 0.0) + 0.1)
            ve = energy_loader("ref", max(0.0, lo + a - 0.1), hi + a + max(g, 0.0) + 0.1)
        except InterruptedError:
            raise
        except (OSError, ValueError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError) as error:
            result["diagnostico"] = type(error).__name__
            continue
        candidates = []
        grid = np.unique(np.r_[np.arange(lo, hi, 0.05), [x] if lo <= x <= hi else []])
        for n, cut in enumerate(grid):
            if n % 20 == 0:
                _cancel(cancel_cb)
            end = cut + max(-g, 0.0)
            video_time = cut + a
            edge = max(de.rms(cut - 0.05, cut + 0.05), de.rms(end - 0.05, end + 0.05))
            gap = ve if g > 0 else de
            start = video_time if g > 0 else cut
            gap_rms = gap.rms(start, start + abs(g))
            gap_peak = gap.peak(start, start + abs(g))
            quiet = edge <= de.quiet_limit and gap_peak <= gap.quiet_limit
            # RMS médio baixo não garante silêncio em cada bloco de 10 ms.
            # Usa o maior RMS por canal nas duas bordas e em toda a edição.
            silence = quiet and max(de.peak(cut - 0.05, cut + 0.05),
                                    de.peak(end - 0.05, end + 0.05),
                                    gap_peak) <= _SILENCE_LIMIT
            acoustic, alignment = _edge_evidence(fv, fd, video_time, g, a, b)
            cost = (np.log1p(edge / 16.0) + np.log1p(gap_rms / 8.0)
                    - 4.0 * alignment + 0.08 * abs(cut - x) / radius)
            if np.isfinite(cost):
                candidates.append((not (quiet and acoustic), cost, float(cut), acoustic, quiet, alignment, silence))
        if not candidates:
            continue
        current = next((c for c in candidates if c[2] == x), None)
        def fades():
            if not video:
                return []
            return [(start - inicio_ref - a, end - inicio_ref - a)
                    for start, end in st._fades_visuais_perto(
                        video, anchor + a + inicio_ref, dur_video, cancel_cb)]

        def subtitle_support(cut):
            ref_time = cut + a + inicio_ref
            dub_time = cut + inicio_dub
            return subtitle_evidence.pause_score(
                ref_time, ref_time + max(g, 0.), dub_time, dub_time + max(-g, 0.))

        best, criterion, chapter = _priorizar_emenda(
            candidates, current, anchor, local.get("accepted", False), fades,
            [mark - a for mark in caps],
            lambda mark: st.confere_capitulo(fv, fd, mark + a, a, b), cancel_cb,
            subtitle_support=subtitle_support if subtitle_evidence is not None else None)
        confirmed = best is not None
        cut = best[2] if confirmed else x
        selected = best if confirmed else current
        planned[i] = (cut, g)
        result.update(confirmada=confirmed, corte=cut, criterio=criterion,
                      alinhamento=float(selected[5]) if selected else None,
                      silencio=bool(selected[4]) if selected else False,
                      silencio_rigoroso=bool(selected[6]) if selected else False)
        if confirmed:
            result["preenchimento"] = "silencio" if g > 0 else None
            if chapter is not None:
                revised[i]["capitulo"] = chapter + a
        if progress_cb:
            progress_cb((i + 1) / len(ops))
    if pcm_loader is not None:
        _retry_fade_edits(revised, planned, duration, dub_duration, energy_loader, pcm_loader, cancel_cb)
    return revised, planned
