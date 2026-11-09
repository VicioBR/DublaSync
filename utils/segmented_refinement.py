"""Revisão local de níveis e emendas já detectados pela análise segmentada."""
import json
import subprocess
from dataclasses import dataclass, field

import numpy as np

from utils import sincronia_trechos as st
from utils import ffmpeg_tools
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
    def __init__(self, video, v_idx, inicio_ref, dub, d_idx, inicio_dub, cancel_cb=None):
        self.sources = {"ref": (video, v_idx, inicio_ref), "dub": (dub, d_idx, inicio_dub)}
        self.channels = {}
        self.cancel_cb = cancel_cb

    def __call__(self, name, lo, hi):
        _cancel(self.cancel_cb)
        path, idx, offset = self.sources[name]
        if name not in self.channels:
            probe = run_cancellable(
                ["ffprobe", "-v", "error", "-select_streams", f"a:{idx}",
                 "-show_entries", "stream=channels", "-of", "json", path],
                capture_output=True, check=True, timeout=30,
                cancel_check=self.cancel_cb, creationflags=ffmpeg_tools._creationflags())
            self.channels[name] = int(json.loads(probe.stdout)["streams"][0]["channels"])
        channels = self.channels[name]
        if not 1 <= channels <= 64:
            raise ValueError("Invalid audio channel count")
        lo = max(0.0, lo, -offset)
        result = run_cancellable(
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


def refinar_emendas(fv, fd, trechos, ops, energy_loader, cancel_cb=None, progress_cb=None):
    """Avalia o ponto, as duas bordas e o intervalo inserido/removido juntos.

    Sem evidência local suficiente, conserva a operação e registra revisão.
    Capítulos não limitam esta busca. Nenhum valor de correção é alterado aqui.
    """
    revised = [dict(t) for t in trechos]
    planned = list(ops)
    duration = len(fv[0]) / st.FS_FINO
    dub_duration = len(fd[0]) / st.FS_FINO
    for i, (x, g) in enumerate(ops):
        _cancel(cancel_cb)
        a, b = revised[i]["nivel"], revised[i + 1]["nivel"]
        if "olho" in revised[i + 1]:
            continue
        anchor = revised[i + 1].get("quebra_detectada", x + a) - a
        radius = min(12.0, max(2.0, abs(g) + 2.0))
        lo = max(0.1, -a + 6.0, min(x, anchor) - radius, x - 20.0)
        hi = min(dub_duration - max(-g, 0.0) - 0.1,
                 duration - a - max(g, 0.0) - 6.0, max(x, anchor) + radius, x + 20.0)
        if i:
            lo = max(lo, planned[i - 1][0] + max(-planned[i - 1][1], 0.0) + 0.1)
        if i + 1 < len(ops):
            hi = min(hi, ops[i + 1][0] - max(-g, 0.0) - 0.1)
        result = {"confirmada": False, "corte": x, "salto": g, "nivel": a}
        revised[i + 1]["emenda"] = result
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
        grid = np.unique(np.r_[np.arange(lo, hi, 0.05), x])
        for n, cut in enumerate(grid):
            if n % 20 == 0:
                _cancel(cancel_cb)
            end = cut + max(-g, 0.0)
            video = cut + a
            edge = max(de.rms(cut - 0.05, cut + 0.05), de.rms(end - 0.05, end + 0.05))
            gap = ve if g > 0 else de
            start = video if g > 0 else cut
            gap_rms = gap.rms(start, start + abs(g))
            quiet = edge <= de.quiet_limit and gap.peak(start, start + abs(g)) <= gap.quiet_limit
            acoustic, alignment = _edge_evidence(fv, fd, video, g, a, b)
            cost = (np.log1p(edge / 16.0) + np.log1p(gap_rms / 8.0)
                    - 4.0 * alignment + 0.08 * abs(cut - x) / radius)
            if np.isfinite(cost):
                candidates.append((not (quiet and acoustic), cost, float(cut), acoustic, quiet, alignment))
        if not candidates:
            continue
        best = min(candidates)
        current = next((c for c in candidates if c[2] == x), None)
        # Não move um corte já bom por diferenças mínimas da grade/codec.
        if current and not current[0] and current[1] <= best[1] + 0.2:
            best = current
        confirmed = not best[0]
        cut = best[2] if confirmed else x
        selected = best if confirmed else current
        planned[i] = (cut, g)
        result.update(confirmada=confirmed, corte=cut,
                      alinhamento=float(selected[5]) if selected else None,
                      silencio=bool(selected[4]) if selected else False)
        if confirmed:
            result["preenchimento"] = "silencio" if g > 0 else None
        if progress_cb:
            progress_cb((i + 1) / len(ops))
    return revised, planned
