"""Localização de mudanças de alinhamento pelo som compartilhado.

Todos os tempos são relativos ao início decodificado de cada faixa. O nível
segue a convenção do motor: referência menos dublagem. Nenhum limite do codec
é aplicado à medição; a montagem quantiza a operação posteriormente.
"""
from dataclasses import dataclass
import math
import subprocess

import numpy as np
from scipy import signal

from utils import ffmpeg_tools
from utils.process_control import run_cancellable

RATE = 4000


def _cancel(callback):
    if callback and callback():
        raise InterruptedError()


@dataclass
class Clip:
    start: float
    channels: dict
    rate: int = RATE

    @property
    def end(self):
        return self.start + len(next(iter(self.channels.values()))) / self.rate


class LocalAudio:
    """Lê somente a região solicitada, em estéreo e, se útil, canais frontais."""
    def __init__(self, reference, ref_idx, ref_start, dub, dub_idx, dub_start,
                 cancel_cb=None):
        self.sources = {"ref": (reference, ref_idx, ref_start),
                        "dub": (dub, dub_idx, dub_start)}
        self.cancel_cb = cancel_cb

    def __call__(self, name, lo, hi):
        _cancel(self.cancel_cb)
        path, idx, origin = self.sources[name]
        lo = max(0.0, float(math.floor(lo)))
        hi = float(math.ceil(hi))
        if not math.isfinite(hi) or hi <= lo or hi - lo > 300:
            raise ValueError("Invalid local audio interval")
        command = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss",
                   f"{lo + origin:.9f}", "-i", path, "-map", f"0:a:{idx}",
                   "-t", f"{hi - lo:.9f}", "-ac", "2", "-ar", str(RATE),
                   "-f", "f32le", "-"]
        result = run_cancellable(command, capture_output=True, check=True, timeout=90,
                                 cancel_check=self.cancel_cb,
                                 creationflags=ffmpeg_tools._creationflags())
        data = np.frombuffer(result.stdout, dtype="<f4")
        if len(data) % 2 or len(data) < RATE * 2:
            raise ValueError("Incomplete local audio decode")
        stereo = data.reshape(-1, 2)
        channels = {"mix": stereo.mean(axis=1), "left": stereo[:, 0],
                    "right": stereo[:, 1], "side": (stereo[:, 0] - stereo[:, 1]) / 2}
        # O downmix padrão inclui o centro. A alternativa frontal permite que
        # a fala traduzida no centro não esconda música e efeitos comuns.
        if name == "ref":
            front_command = command.copy()
            front_command[front_command.index("-ac"):front_command.index("-ac")] = [
                "-af", "pan=stereo|c0=c0|c1=c1"]
            try:
                front = run_cancellable(front_command, capture_output=True, check=True, timeout=90,
                                        cancel_check=self.cancel_cb,
                                        creationflags=ffmpeg_tools._creationflags())
                samples = np.frombuffer(front.stdout, dtype="<f4").reshape(-1, 2)
                if len(samples) == len(stereo):
                    channels["front"] = samples.mean(axis=1)
            except (subprocess.SubprocessError, ValueError):
                pass
        return Clip(lo, channels)


def _sample(clip, name, times):
    positions = (np.asarray(times) - clip.start) * clip.rate
    values = clip.channels[name]
    if positions.min() < 0 or positions.max() > len(values) - 1:
        return None
    return np.interp(positions, np.arange(len(values)), values)


def match(reference, dub, pair, start, length, center, radius=.25):
    """Ajuste local de nível, ganho e polaridade, com rejeição de picos ambíguos."""
    rate = dub.rate
    times = start + np.arange(round(length * rate)) / rate
    y = _sample(dub, pair[1], times)
    x = _sample(reference, pair[0], start + center - radius +
                np.arange(len(times) + round(2 * radius * rate)) / rate)
    if y is None or x is None or np.std(y) < 1e-7:
        return None
    y = y.astype(np.float64) - y.mean()
    n = len(y)
    s = np.r_[0., np.cumsum(x)]
    ss = np.r_[0., np.cumsum(x * x)]
    variance = np.maximum(ss[n:] - ss[:-n] - (s[n:] - s[:-n]) ** 2 / n, 1e-20)
    c = signal.correlate(x, y, mode="valid", method="fft") / np.sqrt(variance * np.dot(y, y))
    strength = np.abs(c)
    k = int(np.argmax(strength))
    if k == 0 or k == len(c) - 1:
        return None
    peaks, _ = signal.find_peaks(strength)
    competing = [strength[p] for p in peaks if abs(p - k) > .04 * rate]
    if competing and max(competing) >= max(.20, strength[k] * .96):
        return None
    den = strength[k-1] - 2 * strength[k] + strength[k+1]
    frac = .5 * (strength[k-1] - strength[k+1]) / den if den else 0.
    return {"level": float(center - radius + (k + np.clip(frac, -.5, .5)) / rate),
            "score": float(strength[k])}


def _prefix(y, x):
    return np.vstack([np.r_[0., np.cumsum(v, dtype=np.float64)]
                      for v in (y, x, y*y, x*x, y*x)])


def _level(reference, dub, pair, starts, center, radius=.25):
    readings = [match(reference, dub, pair, t, 1.5, center, radius) for t in starts]
    readings = [r for r in readings if r and r["score"] >= .15]
    if not readings:
        return None
    groups = [[r for r in readings if abs(r["level"] - candidate["level"]) <= .015]
              for candidate in readings]
    group = max(groups, key=lambda g:sum(r["score"] for r in g))
    if len(group) < 2 and group[0]["score"] < .5:
        return None
    return {"level":float(np.median([r["level"] for r in group])),
            "score":float(np.median([r["score"] for r in group]))}


def _loss(sums, n):
    sy, sx, yy, xx, xy = sums
    yy = np.maximum(yy - sy * sy / n, 1e-20)
    xx = np.maximum(xx - sx * sx / n, 1e-20)
    xy = xy - sx * sy / n
    return np.maximum(0., yy - xy * xy / xx), yy


def boundary(reference, dub, pair, lo, hi, a, b, context=1.):
    """Mínimo do erro por duas hipóteses, com ganho/DC independentes por lado.

    Quando sobra conteúdo, a região [tau, tau + a - b) é excluída do ajuste.
    Somatórios acumulados permitem avaliar todas as amostras sem FFT por corte.
    """
    rate = dub.rate
    removed = max(0., a - b)
    start = lo - context
    times = start + np.arange(round((hi + removed + context - start) * rate)) / rate
    y = _sample(dub, pair[1], times)
    xa = _sample(reference, pair[0], times + a)
    xb = _sample(reference, pair[0], times + b)
    if y is None or xa is None or xb is None or np.std(y) < 1e-7:
        return None
    pa, pb = _prefix(y, xa), _prefix(y, xb)
    cuts = np.arange(round(context * rate), round((hi - start) * rate) + 1)
    ends = cuts + round(removed * rate)
    la, va = _loss(pa[:, cuts], cuts)
    lb, vb = _loss(pb[:, -1, None] - pb[:, ends], len(y) - ends)
    cost = (la + lb) / (va + vb)
    k = int(np.argmin(cost))
    tau = float(start + cuts[k] / rate)
    # A largura é estabilidade numérica, não intervalo estatístico de confiança.
    plausible = cuts[cost <= cost[k] + max(.001, .002 * cost[k])]
    return {"time": tau, "cost": float(cost[k]),
            "interval": [float(start + plausible[0] / rate), float(start + plausible[-1] / rate)],
            "edge": k in (0, len(cuts) - 1)}


def locate(reference, dub, anchor, a, b, radius=12., cancel_cb=None):
    """Descobre a transição a partir da região e níveis do detector geral."""
    if not all(math.isfinite(v) for v in (anchor, a, b, radius)) or abs(b-a) < .002:
        return {"accepted": False, "reason": "no_transition"}
    removed = max(0., a-b)
    lo = max(anchor-radius, dub.start+6., reference.start-min(a,b)+6.)
    hi = min(anchor+radius, dub.end-removed-6., reference.end-max(a,b)-removed-6.)
    if hi-lo < 1.:
        return {"accepted": False, "reason": "insufficient_context"}
    pairs = [(r,d) for r in reference.channels for d in dub.channels
             if r not in {"left", "right"} or r == d]
    candidates = []
    for pair in pairs:
        _cancel(cancel_cb)
        # Janelas sobrepostas evitam depender de três instantes que podem
        # coincidir com falas traduzidas. Só leituras concordantes participam.
        left = _level(reference,dub,pair,list(lo-np.arange(1.6,6.1,.75)),a)
        right = _level(reference,dub,pair,list(hi+removed+np.arange(.1,4.7,.75)),b)
        if left is None or right is None or min(left["score"],right["score"]) < .12:
            continue
        aa,bb = left["level"],right["level"]
        if (bb-aa)*(b-a) <= 0:
            continue
        fit = boundary(reference,dub,pair,lo,hi,aa,bb)
        if fit and not fit["edge"]:
            candidates.append((min(left["score"],right["score"]),pair,fit,aa,bb))
    if not candidates:
        return {"accepted": False, "reason": "no_shared_signal"}
    accepted = []
    for _,pair,fit,aa,bb in sorted(candidates, key=lambda x:x[0], reverse=True)[:4]:
        _cancel(cancel_cb)
        tau = fit["time"]
        # Reajuste junto à transição, sem deixar a janela atravessar a quebra.
        for _ in range(2):
            cut = max(0., aa-bb)
            left = match(reference,dub,pair,tau-2.3,1.5,aa,radius=.08)
            right = match(reference,dub,pair,tau+cut+.35,1.5,bb,radius=.08)
            if left and right and min(left["score"],right["score"]) >= .15:
                aa,bb = left["level"],right["level"]
            fit = boundary(reference,dub,pair,max(lo,tau-1.),min(hi,tau+1.),aa,bb,context=1.)
            if fit is None or fit["edge"]:
                break
            tau = fit["time"]
        if fit is None or fit["edge"] or (bb-aa)*(b-a) <= 0:
            continue
        fits = [boundary(reference,dub,pair,tau-.15,tau+.15,aa,bb,context=c)
                for c in (.7,1.,1.5)]
        if any(f is None or f["edge"] for f in fits):
            continue
        locations = [f["time"] for f in fits]
        if max(locations)-min(locations) > .08:
            continue
        tau = float(np.median(locations))
        cut = max(0.,aa-bb)
        # Janelas reservadas: não são as usadas para ajustar os níveis locais.
        validation = []
        for level, windows in ((aa,[(tau-4.5,1.5),(tau-.65,.5)]),
                               (bb,[(tau+cut+2.5,1.5),(tau+cut+.05,.25)])):
            readings = [match(reference,dub,pair,t,length,level,radius=.08)
                        for t,length in windows]
            strong = [v for v in readings if v and v["score"] >= .20]
            if not strong or any(v["score"] >= .4 and abs(v["level"]-level)>.025
                                 for v in strong):
                break
            valid = [v for v in strong if abs(v["level"]-level)<=.025]
            if not valid:
                break
            validation.append(max(valid,key=lambda v:v["score"]))
        if len(validation) != 2:
            continue
        stability = [min(f["interval"][0] for f in fits),max(f["interval"][1] for f in fits)]
        if stability[1]-stability[0] > .15:
            continue
        accepted.append({"accepted":True,"method":"waveform_two_alignments","dub_time":tau,
                         "dub_end":tau+cut,"video_before":tau+aa,
                         "video_after":tau+cut+bb,"levels":[aa,bb],"channels":list(pair),
                         "interval":stability,"validation":[v["score"] for v in validation],
                         "resolution_ms":1000/dub.rate})
    if not accepted:
        return {"accepted":False,"reason":"unstable_or_unconfirmed"}
    accepted.sort(key=lambda r:min(r["validation"]),reverse=True)
    best = accepted[0]
    competitors = [r for r in accepted[1:] if min(r["validation"]) >= .9*min(best["validation"])]
    if any(abs(r["dub_time"]-best["dub_time"]) > .1 for r in competitors):
        return {"accepted":False,"reason":"channel_disagreement"}
    return best


def refine(trechos, ops, loader, cancel_cb=None, progress_cb=None):
    revised = [dict(t) for t in trechos]
    for i,(cut,jump) in enumerate(ops):
        _cancel(cancel_cb)
        before,after = revised[i],revised[i+1]
        if "olho" in after or abs(jump) < .002:
            continue
        a,b = before["nivel"],after["nivel"]
        anchor = after.get("quebra_detectada",cut+a)-a
        result = {"accepted":False,"reason":"unavailable"}
        for radius in (12.,24.):
            try:
                lo,hi = anchor-radius-8.,anchor+radius+abs(jump)+8.
                ref = loader("ref",max(0.,lo+min(a,b)-.4),hi+max(a,b)+.4)
                dub = loader("dub",max(0.,lo),hi)
                result = locate(ref,dub,anchor,a,b,radius,cancel_cb)
            except InterruptedError:
                raise
            except (OSError,ValueError,RuntimeError,subprocess.SubprocessError) as error:
                result = {"accepted":False,"reason":type(error).__name__}
                break
            if result["accepted"]:
                break
        result["coarse_video"] = after.get("quebra_detectada",cut+a)
        after["localizacao"] = result
        if result["accepted"]:
            after["quebra_detectada"] = result["video_before"]
        if progress_cb:
            progress_cb((i+1)/max(1,len(ops)))
    return revised


def reanchor(segments, operations):
    """Usa a transição confirmada como ponto inicial da avaliação da emenda.

    Os níveis globais continuam vindo das medições ao longo de cada trecho.
    Um ajuste local não deve substituir evidência do restante do segmento.
    """
    planned = list(operations)
    for i, (old_cut, jump) in enumerate(operations):
        result = segments[i + 1].get("localizacao", {})
        if not result.get("accepted") or "olho" in segments[i + 1]:
            continue
        cut = result["dub_time"]
        lower = planned[i-1][0] + max(0., -planned[i-1][1]) if i else 0.
        upper = operations[i+1][0] if i+1 < len(operations) else float("inf")
        if lower <= cut and cut + max(0., -jump) <= upper:
            planned[i] = (cut, jump)
    return planned


def temporal_diagnosis(points, segments):
    """Distingue degraus de inclinação persistente sem criar cortes periódicos."""
    base = {"kind":"breaks" if len(segments)>1 else "constant", "speed_factor":1.,
            "requires_speed_correction":False}
    if len(points)>=8:
        raw=np.asarray(points,dtype=float)
        dt=np.diff(raw[:,0])
        if np.all(np.isfinite(raw)) and np.all(dt>0):
            adjacent=np.diff(raw[:,1])/dt
            slope=float(np.median(adjacent))
            agrees=np.abs(adjacent-slope)<=max(abs(slope)*.25,2e-5)
            span=float(raw[-1,0]-raw[0,0])
            if abs(slope)*span>=.1 and np.mean(agrees)>=.8:
                intercepts=[float(np.median([o-slope*t for t,o in seg["pts"]]))
                            for seg in segments if seg.get("pts")]
                mixed=bool(intercepts and max(intercepts)-min(intercepts)>.08)
                return {"kind":"mixed" if mixed else "speed","speed_factor":1.-slope,
                        "requires_speed_correction":True,"slope":slope,
                        "supported_seconds":float(dt[agrees].sum())}
    slopes, spans = [],[]
    for seg in segments:
        pts = np.asarray(seg.get("pts",[]),dtype=float)
        if len(pts)<5 or pts[-1,0]-pts[0,0]<80:
            continue
        pairs = [(pts[j,1]-pts[i,1])/(pts[j,0]-pts[i,0])
                 for i in range(len(pts)) for j in range(i+1,len(pts))
                 if pts[j,0]-pts[i,0]>=60]
        slope=float(np.median(pairs))
        intercept=float(np.median(pts[:,1]-slope*pts[:,0]))
        scatter=float(np.median(np.abs(pts[:,1]-(slope*pts[:,0]+intercept))))
        span=float(pts[-1,0]-pts[0,0])
        if abs(slope)*span>=max(.06,8*scatter):
            slopes.append(slope); spans.append(span)
    if not slopes or len(points)<5:
        return base
    duration=points[-1][0]-points[0][0]
    slope=float(np.median(slopes))
    consistent=[s for s in slopes if abs(s-slope)<=max(abs(slope)*.2,1e-5)]
    if len(consistent)<.8*len(slopes) or sum(spans)<.45*duration or abs(slope)*duration<.1:
        return base
    intercepts=[float(np.median([off-slope*t for t,off in seg["pts"]]))
                for seg in segments if seg.get("pts")]
    mixed=bool(intercepts and max(intercepts)-min(intercepts)>.08)
    return {"kind":"mixed" if mixed else "speed", "speed_factor":1.-slope,
            "requires_speed_correction":True,"slope":slope,"supported_seconds":sum(spans)}
