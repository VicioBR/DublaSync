"""Emenda da dublagem SEM CONVERSÃO (o método do Vício, adaptado pra cortes no meio).

A faixa dublada é extraída pro stream elementar (.ac3, .dts, .aac…) por cópia e
remontada juntando pedaços dela byte a byte. O único áudio que passa por
codificador é o que não existia antes: o pedaço que preenche cada emenda.

Os cortes respeitam as unidades reais do fluxo. As durações dos trechos
removidos e dos preenchimentos codificados são medidas, inclusive quando os
quadros variam. A diferença acumulada entra no planejamento da emenda seguinte.
"""
import os
import re
import subprocess
import math
import hashlib
from fractions import Fraction

from utils.translations import tr
from utils import ffmpeg_tools
from utils.process_control import run_cancellable
from utils.core_logic import get_ffmpeg_audio_encoders
from utils.audio_encoding import copy_strategy, normalize_audio_props, output_params
from utils.media_commands import build_audio_copy_command

def _run(cmd: list, saida=subprocess.PIPE) -> subprocess.CompletedProcess:
    return run_cancellable(cmd, stdout=saida, stderr=subprocess.PIPE, text=True,
                          encoding="utf-8", errors="replace",
                          creationflags=ffmpeg_tools._creationflags())


def estrategia(stream: dict, path: str = "") -> dict | None:
    """Adapta a estratégia comum ao montador de emendas por quadros."""
    props = normalize_audio_props(stream, path)
    strategy = copy_strategy(props, get_ffmpeg_audio_encoders())
    if strategy is None:
        return None
    return {
        **strategy, "ext": strategy["elem_ext"],
        "opcoes": strategy["encoder_options"],
        "amostras": strategy["frame_samples"],
        "quadro": strategy["frame_samples"] / int(strategy["sample_rate"]),
        "canais": strategy["channels"], "params": output_params(props),
    }


def extrair(caminho: str, idx: int, destino: str, fmt: str) -> None:
    """Tira a faixa do container pro stream elementar, por cópia (nada é recodificado)."""
    r = _run(build_audio_copy_command(
        caminho, destino, idx, quiet=True, output_options=["-f", fmt]))
    if r.returncode != 0 or not os.path.exists(destino) or os.path.getsize(destino) < 1024:
        raise RuntimeError((r.stderr or "").strip()[-300:] or tr("seam_stream_extract_failed"))


def quadros(arquivo: str) -> tuple:
    """(início em bytes, início em segundos) de cada quadro do stream elementar."""
    r = _run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_packets",
              "-show_entries", "stream=time_base:packet=pos,size,duration,duration_time",
              "-of", "compact=p=1", arquivo])
    if r.returncode != 0:
        raise RuntimeError((r.stderr or "").strip()[-300:] or tr("seam_frames_read_failed"))
    rows = []
    time_base = None
    for linha in r.stdout.splitlines():
        campos = dict(c.split("=", 1) for c in linha.strip().split("|") if "=" in c)
        if linha.startswith("stream|"):
            time_base = Fraction(campos["time_base"])
        elif linha.startswith("packet|"):
            rows.append(campos)
    pos, tempos, t = [], [], Fraction(0)
    for campos in rows:
        try:
            p = int(campos["pos"])
            dur = (int(campos["duration"]) * time_base if time_base and campos.get("duration") not in (None,"N/A")
                   else Fraction(campos["duration_time"]))
            size = int(campos["size"])
        except (KeyError, ValueError, ZeroDivisionError) as error:
            raise RuntimeError(tr("seam_frames_read_failed")) from error
        if dur <= 0 or size <= 0 or p < 0 or (pos and p <= pos[-1]):
            raise RuntimeError(tr("seam_frames_read_failed"))
        pos.append(p)
        tempos.append(float(t))
        t += dur
    if len(pos) < 2:
        raise RuntimeError(tr("seam_stream_read_error"))
    pos.append(os.path.getsize(arquivo))
    tempos.append(float(t))
    return pos, tempos


def _quadro_em(tempos: list, t: float) -> int:
    """Índice do quadro que começa mais perto de `t`."""
    lo, hi = 0, len(tempos) - 1
    while lo < hi:
        meio = (lo + hi) // 2
        if tempos[meio] < t:
            lo = meio + 1
        else:
            hi = meio
    if lo > 0 and abs(tempos[lo - 1] - t) <= abs(tempos[lo] - t):
        lo -= 1
    return lo


def plano_quadros(tempos: list, ops: list, quadro: float) -> list:
    """Cada emenda em quadros inteiros: [(quadro_do_corte, n)] com n > 0 quadros a
    inserir e n < 0 quadros a tirar. Remoções usam as durações reais. A quantidade
    inserida é apenas previsão; montar mede o preenchimento após codificá-lo."""
    plano, ideal, real, previous = [], 0.0, 0.0, 0
    for x, g in ops:
        ideal += g
        cut = _quadro_em(tempos, x)
        if cut < previous:
            raise ValueError("Overlapping frame edits")
        remaining = ideal - real
        if remaining < 0:
            end = max(cut, _quadro_em(tempos, tempos[cut] - remaining))
            n = cut - end
            real -= tempos[end] - tempos[cut]
            previous = end
        else:
            n = int(round(remaining / quadro))
            real += n * quadro
            previous = cut
        plano.append((cut, n))
    return plano


def _cortar_em(arquivo: str, n: int) -> int:
    """Deixa o arquivo com exatamente `n` quadros. O ffmpeg entrega um quadro a mais que
    o pedido em -frames:a (o último é o despejo do codificador), então a conta certa é
    cortar no byte onde o quadro n começa. -> quantos quadros ficaram."""
    pos, _ = quadros(arquivo)
    if len(pos) - 1 <= n:
        return len(pos) - 1
    with open(arquivo, "r+b") as f:
        f.truncate(pos[n])
    return n


def _codificar(origem: str, destino: str, strat: dict, n: int) -> None:
    """Preenchimento da emenda no formato da dublagem, com exatamente `n` quadros."""
    r = _run(["ffmpeg", "-y", "-v", "error", "-i", origem, "-af", "apad",
              "-frames:a", str(n + 2), "-c:a", strat["encoder"]] + strat["opcoes"] +
             strat["params"] + ["-f", strat["fmt"], destino])
    if r.returncode != 0 or not os.path.exists(destino):
        raise RuntimeError((r.stderr or "").strip()[-300:] or tr("seam_encode_failed"))
    if _cortar_em(destino, n) != n:
        raise RuntimeError(tr("seam_frames_short"))


def _silencio(destino: str, strat: dict, n: int) -> None:
    layout = strat["layout"]
    r = _run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi",
              "-i", f"anullsrc=r={strat['sample_rate']}:cl={layout}",
              "-frames:a", str(n + 2), "-c:a", strat["encoder"]] + strat["opcoes"] +
             strat["params"] + ["-f", strat["fmt"], destino])
    if r.returncode != 0 or not os.path.exists(destino):
        raise RuntimeError((r.stderr or "").strip()[-300:] or tr("seam_silence_failed"))
    if _cortar_em(destino, n) != n:
        raise RuntimeError(tr("seam_silence_frames_short"))


def _juntar_pecas(origem: str, pecas: list, saida: str, cancel_cb=None) -> None:
    expected = hashlib.sha256()
    with open(saida, "wb") as destino, open(origem, "rb") as fonte:
        for tipo, a, b in pecas:
            if tipo == "copia":
                fonte.seek(a)
                falta = b - a
                while falta > 0:
                    if cancel_cb and cancel_cb():
                        raise InterruptedError()
                    bloco = fonte.read(min(1 << 22, falta))
                    if not bloco:
                        raise RuntimeError(tr("seam_pcm_read_incomplete"))
                    destino.write(bloco)
                    expected.update(bloco)
                    falta -= len(bloco)
            else:
                with open(a, "rb") as emenda:
                    while bloco := emenda.read(1 << 22):
                        if cancel_cb and cancel_cb():
                            raise InterruptedError()
                        destino.write(bloco)
                        expected.update(bloco)
            if cancel_cb and cancel_cb():
                raise InterruptedError()
    actual = hashlib.sha256()
    with open(saida,"rb") as result:
        for block in iter(lambda:result.read(1 << 22),b""):
            if cancel_cb and cancel_cb():
                raise InterruptedError()
            actual.update(block)
    if actual.digest() != expected.digest():
        raise RuntimeError("Copied audio verification failed")
    return actual.hexdigest()


def _preenchimento_real(origem, destino, strat, seconds):
    """Codifica só o preenchimento e escolhe seu limite real mais próximo."""
    command = ["ffmpeg","-y","-nostdin","-v","error"]
    if origem:
        command += ["-i",origem,"-af","apad"]
    else:
        command += ["-f","lavfi","-i",f"anullsrc=r={strat['sample_rate']}:cl={strat['layout']}"]
    command += ["-t",f"{seconds + max(.1, 3*strat['quadro']):.9f}","-c:a",strat["encoder"]]
    command += strat["opcoes"] + strat["params"] + ["-f",strat["fmt"],destino]
    result = _run(command)
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or tr("seam_encode_failed"))
    positions, times = quadros(destino)
    if times[-1] < seconds:
        raise RuntimeError(tr("seam_frames_short"))
    k = _quadro_em(times,seconds)
    with open(destino,"r+b") as handle:
        handle.truncate(positions[k] if k else 0)
    step = max(npair for npair in (times[j+1]-times[j] for j in range(len(times)-1)))
    return times[k], k, step


def _montar_pcm(dub, idx, stream, ops, preench, saida, pasta, strat, progress_cb, cancel_cb):
    """Copia amostras PCM e escreve um WAV, sem arredondar cortes por pacotes."""
    props = normalize_audio_props(stream, dub)
    match = re.match(r"pcm_[suf](\d+)", strat["codec"])
    bits = int(match.group(1)) if match else int(props.get("bits_per_sample") or 0)
    if strat["codec"] in {"pcm_alaw", "pcm_mulaw"}:
        bits = 8
    if not bits or bits % 8:
        raise ValueError(tr("seam_pcm_sample_size_unknown"))
    sample_bytes = bits // 8 * strat["channels"]
    sr = int(strat["sample_rate"])
    raw_format = strat["codec"].removeprefix("pcm_")
    source = os.path.join(pasta, "dublagem.pcm")
    extrair(dub, idx, source, "data")
    size = os.path.getsize(source)
    if size % sample_bytes:
        raise ValueError(tr("seam_pcm_samples_incomplete"))
    total = size // sample_bytes
    if progress_cb:
        progress_cb(0.3)
    pecas, pos, copied, ideal, real = [], 0, 0, 0.0, 0
    manifest = []
    for i, (x, g) in enumerate(ops):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        cut = min(total, int(round(x * sr)))
        if cut < pos or not math.isfinite(g) or x < 0:
            raise ValueError("Overlapping or invalid audio edits")
        pecas.append(("copia", pos * sample_bytes, cut * sample_bytes))
        copied += (cut - pos) * sample_bytes
        pos = cut
        ideal += g
        count = int(round(ideal * sr)) - real
        previous_real = real
        if count > 0:
            chunk = os.path.join(pasta, f"emenda{i}.pcm")
            command = ["ffmpeg", "-y", "-v", "error"]
            if preench and i < len(preench) and preench[i]:
                command += ["-i", preench[i], "-af", "apad"]
            else:
                command += ["-f", "lavfi", "-i",
                            f"anullsrc=r={sr}:cl={strat['layout']}"]
            command += ["-t", f"{count / sr:.12f}", "-c:a", strat["encoder"]]
            command += strat["opcoes"] + strat["params"] + ["-f", raw_format, chunk]
            result = _run(command)
            required = count * sample_bytes
            if (result.returncode != 0 or not os.path.exists(chunk)
                    or os.path.getsize(chunk) < required):
                raise RuntimeError(result.stderr.strip() or tr("seam_pcm_prepare_failed"))
            with open(chunk, "r+b") as handle:
                handle.truncate(required)
            pecas.append(("emenda", chunk, None))
        elif count < 0:
            if cut - count > total:
                raise ValueError("Audio removal exceeds source duration")
            pos = cut - count
        real += count
        manifest.append({"source_start":cut/sr,"source_end":pos/sr,
                         "output_start":(cut+previous_real)/sr,
                         "output_end":(cut+previous_real+max(0,count))/sr,
                         "requested_start":x,"requested_delta":g,"applied_delta":count/sr,
                         "error_ms":(count/sr-g)*1000,"cumulative_error_ms":(real/sr-ideal)*1000,
                         "unit_ms":1000/sr,"fill_source":preench[i] if preench and i<len(preench) else None})
        if progress_cb:
            progress_cb(0.3 + 0.5 * (i + 1) / max(1, len(ops)))
    pecas.append(("copia", pos * sample_bytes, size))
    copied += size - pos * sample_bytes
    joined = os.path.join(pasta, "sincronizado.pcm")
    _juntar_pecas(source, pecas, joined, cancel_cb)
    result = _run(build_audio_copy_command(
        joined, saida, quiet=True, input_options=["-f", raw_format] + strat["params"],
        output_options=["-rf64", "auto"],
    ))
    if result.returncode != 0 or not os.path.exists(saida):
        raise RuntimeError(result.stderr.strip() or tr("seam_wav_save_failed"))
    if progress_cb:
        progress_cb(1.0)
    return {"arquivo": saida, "quadro_ms": 1000 / sr,
            "erro_ms": (real / sr - ideal) * 1000, "copiado": copied,
            "edits":manifest,"duration":(total+real)/sr,"copied_verified":True}


def montar(dub: str, idx: int, stream: dict, ops: list, preench: list, saida: str,
           pasta: str, strat: dict = None, progress_cb=None, cancel_cb=None) -> dict:
    """Faixa corrigida sem converter o áudio: os pedaços da dublagem são copiados byte a
    byte e só as emendas são codificadas. -> {"arquivo", "quadro_ms", "erro_ms", "copiado"}"""
    strat = strat or estrategia(stream)
    if not strat:
        raise RuntimeError(tr("seam_copy_unsupported"))
    if strat["frame_method"] == "duration":
        return _montar_pcm(dub, idx, stream, ops, preench, saida, pasta, strat, progress_cb, cancel_cb)
    if os.path.splitext(dub)[1].lower() == strat["ext"] and idx == 0:
        elem = dub                        # a dublagem já é o stream elementar: nem copia
    else:
        elem = os.path.join(pasta, "dublagem" + strat["ext"])
        extrair(dub, idx, elem, strat["fmt"])
    pos, tempos = quadros(elem)
    if progress_cb:
        progress_cb(0.3)
    pecas, q, copiado, ideal, real, manifest = [], 0, 0, 0., 0., []
    for i, (x, g) in enumerate(ops):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        if not all(math.isfinite(v) for v in (x,g)) or x<0 or x>tempos[-1]:
            raise ValueError("Invalid audio edit")
        corte = _quadro_em(tempos,x)
        if corte < q:
            raise ValueError("Overlapping frame edits")
        pecas.append(("copia", pos[q], pos[corte]))
        copiado += pos[corte] - pos[q]
        q = corte
        ideal += g
        remaining = ideal-real
        previous_real = real
        fill_count = 0
        local_step = tempos[min(corte+1,len(tempos)-1)]-tempos[max(0,corte-1)]
        if 0<corte<len(tempos)-1:
            local_step = max(tempos[corte]-tempos[corte-1],tempos[corte+1]-tempos[corte])
        if remaining > 0:
            arq = os.path.join(pasta, f"emenda{i}" + strat["ext"])
            fill = preench[i] if preench and i<len(preench) else None
            applied,fill_count,fill_step = _preenchimento_real(fill,arq,strat,remaining)
            local_step = max(local_step,fill_step)
            if fill_count:
                pecas.append(("emenda", arq, None))
        elif remaining < 0:
            target = tempos[corte]-remaining
            if target > tempos[-1]+local_step/2:
                raise ValueError("Audio removal exceeds source duration")
            q = max(corte,_quadro_em(tempos,target))
            applied = -(tempos[q]-tempos[corte])
        else:
            applied = 0.
        real += applied
        manifest.append({"source_start":tempos[corte],"source_end":tempos[q],
                         "output_start":tempos[corte]+previous_real,
                         "output_end":tempos[corte]+previous_real+max(0.,applied),
                         "source_frame":corte,"source_end_frame":q,"fill_frames":fill_count,
                         "requested_start":x,"requested_delta":g,"applied_delta":applied,
                         "error_ms":(applied-g)*1000,"cumulative_error_ms":(real-ideal)*1000,
                         "unit_ms":local_step*1000,
                         "fill_source":preench[i] if preench and i<len(preench) else None})
        if progress_cb:
            progress_cb(0.3 + 0.5 * (i + 1) / max(1, len(ops)))
    pecas.append(("copia", pos[q], pos[-1]))
    copiado += pos[-1] - pos[q]
    checksum = _juntar_pecas(elem, pecas, saida, cancel_cb)
    _, output_times = quadros(saida)
    expected_duration = tempos[-1]+real
    if abs(output_times[-1]-expected_duration)>1e-6:
        raise RuntimeError("Assembled packet duration does not match the edit plan")
    if progress_cb:
        progress_cb(1.0)
    return {"arquivo": saida, "quadro_ms": strat["quadro"] * 1000,
            "erro_ms": (real - ideal) * 1000, "copiado": copiado,
            "edits":manifest,"duration":expected_duration,"sha256":checksum,"copied_verified":True}
