"""Sincronia por trechos: quando a dublagem veio de uma edição diferente do vídeo
(ex.: DVD antigo x Blu-ray remasterizado), a defasagem muda em alguns pontos do
filme e um atraso único não serve. Mede de perto, acha cada salto e monta a faixa
dublada com um silêncio curto (ou um corte) em cada um, num momento quieto."""
import html
import json
import math
import os
import re
import subprocess
import tempfile

import numpy as np
from scipy import signal

from utils import ffmpeg_tools
from utils.number_format import format_milliseconds
from utils.core_logic import get_ffmpeg_audio_encoders
from utils.audio_encoding import reencode_output, output_params
from utils.audio_move import audio_move_filter
from utils.segmented_texts import tr
from utils.translations import get_idioma
from utils.process_control import monitor_process, run_cancellable, run_streaming, terminate_process
from utils.export_errors import export_disk_full

SR = 8000                 # leitura do áudio
SR_ENV = 400              # envoltória de volume (casa entre idiomas: música, efeitos, silêncios)
JANELA, PASSO, MARGEM = 60.0, 20.0, 5.0
LIMITE_ADIANTADO = 0.070 # s: dublagem adiantada em relação ao vídeo (salto positivo)
LIMITE_ATRASADO = 0.050  # s: dublagem atrasada em relação ao vídeo (salto negativo)
PENALIDADE = 0.6          # custo de abrir um trecho novo na divisão em degraus
MIN_PONTOS_TRECHO = 3
# passada fina (milissegundos): três réguas independentes, só vale o que pelo menos duas concordam
FS_FINO = 1000
HOP_ESP = 0.004           # s: quadro do espectrograma (régua 3)
JANELA_FINA, PASSO_FINO, BUSCA_FINA = 30.0, 10.0, 0.3
PENALIDADE_FINA, MIN_PONTOS_FINO = 0.25, 4       # pedaço fino de pelo menos ~40 s (créditos mudam em 40-60 s)
DEGRAU_FINO = 0.03        # s: degrau menor que isso não vale um corte
CONSENSO = 0.04           # s: diferença máxima entre duas réguas que concordam
CONCORDANCIA_MIN = 0.5    # fração mínima de medidas com 2 réguas concordando, por trecho (barra o acaso)
MELHORA_MIN = 0.015       # s: a fina troca a grossa num trecho se chegar mais perto disso...
PADRAO_PRO = 0.040        # s: ...ou se deixar o trecho em até 40 ms (padrão profissional, tabela do Lip-Sync)
MELHORA_PRO = 0.005       # s: ganho mínimo nesse 2º caso (menos que isso é ruído da própria medida)
CORTE_PERTO = 2.0         # s: corte grande só muda de lugar se a fina achar um ponto até aqui
AMBIGUO = 0.9             # 2º encaixe com 90% da força do 1º, a mais de 40 ms: medida ambígua
COERENCIA_MIN = 0.3       # fração das medidas que tem que ficar a até 40 ms do valor escolhido
CLIPE_DUR = 30.0          # s: vídeo curto pra conferir pelo olho um trecho incerto
# travas do plano: o que não se sustenta não vira corte (um salto errado apaga áudio bom)
MIN_TRECHO_PLANO = 30.0   # s: trecho final mais curto que isso é medida solta
SALTO_INCERTO = 1.0       # s: salto grande com medição incerta não é aplicado sozinho
# corte na troca de capítulo: em série de TV o tempo que falta na dublagem é a troca de
# bloco, e ali o áudio do filme está em silêncio -- emenda nenhuma se ouve
CAP_PERTO = 20.0          # s: quanto longe da região estimada uma marca ainda vale
CAP_JANELA = 5.0          # s: janela de cada medida que confirma a marca
CAP_SILENCIO = 1.5        # s: procura o ponto mais quieto a até tanto da marca
_SOS_AGUDO = signal.butter(4, [2000, 3900], btype="bandpass", fs=SR, output="sos").astype(np.float32)


# ---------------- formatação ----------------
def _num(v: float, casas: int = 2) -> str:
    s = f"{v:.{casas}f}"
    return s.replace(".", ",") if get_idioma() in ("pt", "es") else s


def _tempo(t: float) -> str:
    total_ms = max(0, int(round(t * 1000)))
    h, r = divmod(total_ms, 3_600_000)
    m, r = divmod(r, 60_000)
    s, ms = divmod(r, 1000)
    return f"{h}:{m:02d}:{s:02d}.{ms:03d}" if h else f"{m:02d}:{s:02d}.{ms:03d}"


def _celula_html(c) -> str:
    """Célula de texto, ou (texto, complemento em HTML) -- ex.: o link Conferir."""
    return html.escape(c) if isinstance(c, str) else html.escape(c[0]) + c[1]


def _celula_texto(c) -> str:
    return c if isinstance(c, str) else c[0]


def _tabela_html(cabecalho: list, linhas: list) -> str:
    th = "".join(f"<td style='padding:1px 14px 1px 0;'><b>{html.escape(c)}</b></td>" for c in cabecalho)
    corpo = "".join("<tr>" + "".join(f"<td style='padding:1px 14px 1px 0;'>{_celula_html(c)}</td>" for c in l)
                    + "</tr>" for l in linhas)
    return f"<table cellspacing='0'><tr>{th}</tr>{corpo}</table>"


def _tabela_texto(cabecalho: list, linhas: list) -> str:
    linhas = [[_celula_texto(c) for c in l] for l in linhas]
    larg = [max(len(r[i]) for r in [cabecalho] + linhas) for i in range(len(cabecalho))]
    return "\n".join("   " + "   ".join(c.ljust(larg[i]) for i, c in enumerate(r)).rstrip()
                     for r in [cabecalho] + linhas)


# ---------------- 1) leitura do áudio ----------------
def _duracao_leitura_faixa(caminho, idx, cancel_cb):
    """Duração da faixa selecionada, sem usar o fim de outra faixa do contêiner."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", f"a:{idx}",
           "-show_entries", "stream=duration,start_time:stream_tags=DURATION:packet=pts_time",
           "-read_intervals", "%+#1", "-of", "json", caminho]
    try:
        result = run_cancellable(cmd, capture_output=True, text=True, check=True,
                                 cancel_check=cancel_cb, timeout=120,
                                 creationflags=ffmpeg_tools._creationflags())
        dados = json.loads(result.stdout)
        faixa = dados["streams"][0]
        duracao = float(faixa.get("duration") or 0)
        if math.isfinite(duracao) and duracao > 0:
            return duracao
        # Matroska guarda o timestamp final absoluto em DURATION. Subtrai
        # o primeiro pacote, inclusive quando o áudio começa depois do vídeo.
        horas, minutos, segundos = faixa.get("tags", {}).get("DURATION", "").split(":")
        fim = int(horas) * 3600 + int(minutos) * 60 + float(segundos)
        pacotes = dados.get("packets", [])
        inicio = float(pacotes[0]["pts_time"] if pacotes else faixa["start_time"])
        duracao = fim - inicio
        if math.isfinite(duracao) and duracao > 0:
            return duracao
    except InterruptedError:
        raise
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError, TypeError):
        pass
    # Sem duração por faixa, o total do vídeo serve apenas para o progresso.
    # O término normal do FFmpeg continua necessário para aceitar a leitura.
    return None


def ler_audio(caminho: str, idx: int, dur_esperada: float, progress_cb=None, cancel_cb=None) -> np.ndarray:
    """Áudio inteiro de uma faixa, mono 8 kHz (o vídeo inteiro é lido uma vez)."""
    dur_faixa = _duracao_leitura_faixa(caminho, idx, cancel_cb)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-i", caminho, "-map", f"0:a:{idx}",
           "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    esperado = max(1.0, (dur_faixa if dur_faixa is not None else dur_esperada) * SR * 2)
    pcm, lido = bytearray(), 0
    # Um arquivo evita bloquear stdout quando o FFmpeg produz muito stderr.
    # Somente a parte final do diagnóstico entra na mensagem de erro.
    with tempfile.TemporaryFile() as erros:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=erros,
                                creationflags=ffmpeg_tools._creationflags())
        try:
            with monitor_process(proc, cancel_cb):
                while True:
                    bloco = proc.stdout.read(1 << 20)
                    if not bloco:
                        break
                    pcm.extend(bloco)
                    lido += len(bloco)
                    if cancel_cb and cancel_cb():
                        raise InterruptedError()
                    if progress_cb:
                        progress_cb(min(1.0, lido / esperado))
                # EOF do pipe pode chegar antes de o processo terminar.
                # Aguarda a saída real, mantendo o monitor de cancelamento.
                codigo = proc.wait()
        finally:
            terminate_process(proc)
            proc.stdout.close()
        erros.seek(0, os.SEEK_END)
        erros.seek(max(0, erros.tell() - 16384))
        diagnostico = erros.read().decode("utf-8", "replace").strip()
    if codigo != 0 or not lido or lido % 2:
        raise RuntimeError(tr("trechos_erro_decodificacao").format(
            path=caminho, track=idx + 1, code=codigo,
            error=diagnostico or tr("trechos_erro_audio_vazio")))
    audio = np.frombuffer(pcm, dtype=np.int16).astype(np.float32)
    del pcm
    # Mantém a proteção contra leitura interrompida, comparando a mesma faixa.
    if dur_faixa is not None and len(audio) < 0.97 * dur_faixa * SR:
        mensagem = tr("trechos_erro_leitura").format(
            path=caminho, track=idx + 1, read=f"{len(audio) / SR:.3f}", expected=f"{dur_faixa:.3f}")
        raise RuntimeError(mensagem + ("\nFFmpeg: " + diagnostico if diagnostico else ""))
    if progress_cb:
        progress_cb(1.0)
    return audio


def inicio_faixa(caminho: str, idx: int) -> float:
    """Onde a faixa de áudio começa no arquivo (1º pacote, a partir do início do
    arquivo). O start_time por faixa do ffprobe não serve: em MKV ele sai 0 quando
    o atraso passa do tempo que o ffprobe sonda."""
    cmd = ["ffprobe", "-v", "error", "-select_streams", f"a:{idx}", "-show_entries",
           "packet=pts_time:format=start_time", "-read_intervals", "%+#1", "-of", "json", caminho]
    try:
        out = run_cancellable(cmd, capture_output=True, text=True, timeout=120,
                             creationflags=ffmpeg_tools._creationflags()).stdout
        dados = json.loads(out)
        return float(dados["packets"][0]["pts_time"]) - float(dados["format"].get("start_time") or 0.0)
    except (subprocess.SubprocessError, OSError, ValueError, KeyError, IndexError, TypeError):
        return 0.0


def envoltoria(audio: np.ndarray) -> np.ndarray:
    """Volume ao longo do tempo (média de 50 ms, 400 pontos/s), normalizado."""
    jan = int(0.05 * SR)
    acum = np.concatenate([[0.0], np.cumsum(np.abs(audio), dtype=np.float64)])
    media = (acum[jan:] - acum[:-jan]) / jan
    env = media[:: SR // SR_ENV].astype(np.float32)
    return (env - env.mean()) / (env.std() + 1e-9)


# ---------------- 2) medição densa ----------------
def _casar(ref: np.ndarray, alvo: np.ndarray):
    c = signal.correlate(alvo, ref, mode="valid", method="fft")
    j = int(np.argmax(c))
    piso = float(np.mean(np.abs(c))) + 1e-9
    return j, float(c[j]) / piso


def _medir_em(ev: np.ndarray, ed: np.ndarray, t: float, off_base: float, janela: float = JANELA,
              margem: float = MARGEM):
    """Defasagem (vídeo - dublagem, em s) da janela que começa em t; None se não couber."""
    w = int(janela * SR_ENV)
    s = int(t * SR_ENV)
    if s + w > len(ev):
        return None
    d0 = int(round((t - off_base - margem) * SR_ENV))
    a0, a1 = max(0, d0), min(len(ed), d0 + w + int(2 * margem * SR_ENV))
    if a1 - a0 < w + SR_ENV:
        return None
    j, ag = _casar(ev[s:s + w], ed[a0:a1])
    return t - (a0 + j) / SR_ENV, ag


def estimar_base(ev: np.ndarray, ed: np.ndarray, off_inicial: float = 0.0):
    """Defasagem de referência medida com janelas longas (2 min) em 5 pontos do filme,
    buscando até 60 s em volta de `off_inicial`. None se os pontos não concordarem
    (dublagem de outro filme, ou defasagem acima de 1 minuto)."""
    dur = len(ev) / SR_ENV
    achados = []
    for f in (0.15, 0.3, 0.5, 0.7, 0.85):
        m = _medir_em(ev, ed, dur * f, off_inicial, janela=120.0, margem=60.0)
        if m is not None:
            achados.append(m[0])
    if len(achados) < 3:
        return None
    med = float(np.median(achados))
    perto = [a for a in achados if abs(a - med) < 2.0]
    return float(np.median(perto)) if len(perto) >= 3 else None


def medir_denso(ev: np.ndarray, ed: np.ndarray, off_base: float, progress_cb=None, cancel_cb=None) -> list:
    """Defasagem a cada PASSO s, sempre buscando em volta da defasagem de referência. -> [(t, off)]"""
    dur = len(ev) / SR_ENV
    tempos = np.arange(0.0, max(0.0, dur - JANELA), PASSO)
    pontos = []
    for k, t in enumerate(tempos):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        m = _medir_em(ev, ed, float(t), off_base)
        if m is not None:
            pontos.append((float(t), m[0]))
        if progress_cb:
            progress_cb((k + 1) / len(tempos))
    return pontos


def _medir_regiao(ev: np.ndarray, ed: np.ndarray, t: float, centro: float,
                  janela: float = JANELA, margem: float = MARGEM):
    """Encaixe local normalizado; descarta silêncio, baixa correlação e ambiguidade."""
    s, n = int(round(t * SR_ENV)), int(round(janela * SR_ENV))
    if s < 0 or s + n > len(ev):
        return None
    d0 = int(round((t - centro - margem) * SR_ENV))
    a0, a1 = max(0, d0), min(len(ed), d0 + n + int(round(2 * margem * SR_ENV)))
    if a1 - a0 < n + SR_ENV:
        return None
    a = ev[s:s + n].astype(np.float64)
    desvio = float(a.std())
    if desvio < 1e-9:
        return None
    b = ed[a0:a1].astype(np.float64)
    c = signal.correlate(b, (a - a.mean()) / desvio, mode="valid", method="fft")
    c /= _desvio_movel(b, n) * n
    j = int(np.argmax(c))
    if (j == 0 or j == len(c) - 1 or c[j] < 0.3 or
            _ambiguo(c, j, int(round(0.5 * SR_ENV)))):
        return None
    return t - (a0 + j) / SR_ENV, float(c[j])


def estimar_bases_locais(ev: np.ndarray, ed: np.ndarray, cancel_cb=None) -> list:
    """Alternativa à base única: três regiões cobrindo ao menos metade do arquivo,
    cada uma confirmada em duas janelas de 60 s com atrasos a menos de 0,5 s."""
    dur = len(ev) / SR_ENV
    bases = []
    for f in (0.05, 0.15, 0.3, 0.5, 0.7, 0.85, 0.95):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        t = dur * f
        m = _medir_regiao(ev, ed, t, 0.0, janela=120.0, margem=60.0)
        if m is None:
            continue
        confirmados = []
        for inicio in (t - JANELA, t, t + JANELA):
            if cancel_cb and cancel_cb():
                raise InterruptedError()
            local = _medir_regiao(ev, ed, inicio, m[0])
            if local is not None and abs(local[0] - m[0]) < 0.5:
                confirmados.append(local[0])
        if len(confirmados) >= 2 and max(confirmados) - min(confirmados) < 0.5:
            bases.append((t, float(np.median(confirmados))))
    if len(bases) < 3 or bases[-1][0] - bases[0][0] < dur * 0.5:
        return []
    return bases


def medir_denso_local(ev: np.ndarray, ed: np.ndarray, bases: list,
                      progress_cb=None, cancel_cb=None) -> list:
    """Mede entre os atrasos das regiões vizinhas confirmadas, sem exigir base única."""
    if len(bases) < 3:
        return []
    bases = sorted(bases)
    instantes = [t for t, _ in bases]
    dur = len(ev) / SR_ENV
    tempos = np.arange(0.0, max(0.0, dur - JANELA), PASSO)
    pontos = []
    for k, t in enumerate(tempos):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        pos = int(np.searchsorted(instantes, t))
        esquerda = bases[max(0, pos - 1)][1]
        direita = bases[min(pos, len(bases) - 1)][1]
        centro = (esquerda + direita) / 2.0
        margem = MARGEM + abs(direita - esquerda) / 2.0
        m = _medir_regiao(ev, ed, float(t), centro, margem=margem)
        if m is not None:
            pontos.append((float(t), m[0]))
        if progress_cb:
            progress_cb((k + 1) / len(tempos))
    return pontos


# ---------------- 3) trechos, pontos de corte e momentos quietos ----------------
def _mediana_movel(x: np.ndarray, n: int = 5) -> np.ndarray:
    m = n // 2
    return np.array([np.median(x[max(0, i - m):i + m + 1]) for i in range(len(x))])


def _degraus(x: np.ndarray, penalidade: float, min_n: int) -> list:
    """Programação dinâmica: divisão em degraus com a menor soma de |desvio| +
    `penalidade` por degrau, cada um com pelo menos `min_n` pontos. -> [(i, j)]"""
    n = len(x)
    custo = np.full(n + 1, np.inf)
    custo[0] = -penalidade
    corte = np.zeros(n + 1, dtype=int)
    for j in range(min_n, n + 1):
        for i in range(0, j - min_n + 1):
            if not np.isfinite(custo[i]):
                continue
            seg = x[i:j]
            c = custo[i] + penalidade + float(np.abs(seg - np.median(seg)).sum())
            if c < custo[j]:
                custo[j], corte[j] = c, i
    limites, j = [], n
    while j > 0:
        # Os limites também contam as janelas na média ponderada do ajuste fino.
        i = int(corte[j])
        limites.append((i, j))
        j = i
    return limites[::-1]


def _salto_dentro_da_margem(salto: float, limite_positivo: float = LIMITE_ADIANTADO,
                           limite_negativo: float = LIMITE_ATRASADO) -> bool:
    """O offset interno é vídeo - dublagem: positivo significa áudio adiantado."""
    return -limite_negativo < salto < limite_positivo


def segmentar(pontos: list, *, limite_positivo: float = LIMITE_ADIANTADO,
              limite_negativo: float = LIMITE_ATRASADO) -> list:
    """Ajuste em degraus (trechos de defasagem constante), resistente a leituras soltas.
    -> [{"pts": [(t, off)], "nivel": s}]"""
    if len(pontos) < MIN_PONTOS_TRECHO:
        return []
    ts = np.array([p[0] for p in pontos])
    x = np.array([p[1] for p in pontos])
    suave = _mediana_movel(x)
    bons = np.abs(x - suave) < 0.5          # leitura solta muito fora é ignorada
    ts, x = ts[bons], suave[bons]
    n = len(x)
    if n < MIN_PONTOS_TRECHO:
        return []

    limites = _degraus(x, PENALIDADE, MIN_PONTOS_TRECHO)
    trechos = [{"pts": list(zip(ts[i:j], x[i:j])), "nivel": float(np.median(x[i:j]))} for i, j in limites]

    # degrau pequeno não vale um corte: junta com o vizinho
    k = 1
    while k < len(trechos):
        if _salto_dentro_da_margem(trechos[k]["nivel"] - trechos[k - 1]["nivel"],
                                  limite_positivo, limite_negativo):
            pts = trechos[k - 1]["pts"] + trechos[k]["pts"]
            trechos[k - 1:k + 1] = [{"pts": pts, "nivel": float(np.median([o for _, o in pts]))}]
            k = max(1, k - 1)
        else:
            k += 1
    return trechos


def _pearson(a: np.ndarray, b: np.ndarray) -> float:
    a = a - a.mean()
    b = b - b.mean()
    n = float(np.linalg.norm(a) * np.linalg.norm(b))
    return float(np.dot(a, b)) / n if n > 0 else 0.0


def _casa_em(ev: np.ndarray, ed: np.ndarray, t0: float, t1: float, off: float) -> float:
    """Quanto o vídeo em [t0, t1) casa com a dublagem deslocada de `off` (Pearson)."""
    s0, s1 = int(t0 * SR_ENV), int(t1 * SR_ENV)
    r0 = int((t0 - off) * SR_ENV)
    if s0 < 0 or s1 > len(ev) or r0 < 0 or r0 + (s1 - s0) > len(ed):
        return 0.0
    return _pearson(ev[s0:s1], ed[r0:r0 + (s1 - s0)])


def refinar_corte(ev: np.ndarray, ed: np.ndarray, t_a: float, t_b: float, a: float, b: float) -> float:
    """Momento (tempo do vídeo) em que a defasagem passa de `a` pra `b`. A janela de
    medição que começa em t_a ainda é toda `a`; a que começa em t_b + JANELA já é `b`."""
    # 1) região do salto usando tudo entre os dois trechos (robusto, erra poucos segundos)
    tempos = np.arange(t_a, t_b + JANELA, 0.5)
    difs = np.array([_casa_em(ev, ed, t - 3.0, t + 3.0, b) - _casa_em(ev, ed, t - 3.0, t + 3.0, a)
                     for t in tempos])
    k = int(np.argmin(np.concatenate([[0.0], np.cumsum(difs)])))
    regiao = float(tempos[min(k, len(tempos) - 1)])
    # 2) ponto exato perto dali: 10 s antes casando com `a` e 10 s depois com `b`
    melhor_t, melhor = regiao, -np.inf
    for t in np.arange(regiao - 6.0, regiao + 6.0, 0.25):
        nota = _casa_em(ev, ed, t - 10.0, t, a) + _casa_em(ev, ed, t, t + 10.0, b)
        if nota > melhor:
            melhor_t, melhor = float(t), nota
    return melhor_t


def ponto_quieto(d: np.ndarray, centro: float, raio: float = 1.0, duracao: float = 0.0) -> float:
    """Início (tempo da dublagem) do trecho mais quieto perto de `centro` com `duracao` s.
    `d` é o áudio da dublagem em 8 kHz."""
    q = int(0.05 * SR)
    ini = max(0, int((centro - raio) * SR))
    fim = min(len(d), int((centro + raio + duracao) * SR))
    if fim - ini < 2 * q:
        return centro
    blocos = d[ini:fim][: (fim - ini) // q * q].reshape(-1, q)
    energia = (blocos ** 2).mean(axis=1)
    n = max(1, int(round(duracao / 0.05)))
    janela = np.convolve(energia, np.ones(n), mode="valid") if n > 1 else energia
    return (ini + int(np.argmin(janela)) * q) / SR


def capitulos(caminho: str) -> list:
    """Marcas de capítulo do arquivo, em segundos. Num episódio elas caem na troca de
    bloco, que é justamente onde a dublagem costuma ganhar ou perder tempo."""
    cmd = ["ffprobe", "-v", "error", "-show_chapters", "-of", "compact=p=0", caminho]
    try:
        saida = run_cancellable(cmd, capture_output=True, text=True, timeout=120,
                               encoding="utf-8", errors="replace",
                               creationflags=ffmpeg_tools._creationflags()).stdout
    except Exception:
        return []
    marcas = []
    for linha in saida.splitlines():
        campos = dict(c.split("=", 1) for c in linha.strip().split("|") if "=" in c)
        try:
            marcas.append(float(campos["start_time"]))
        except (KeyError, ValueError):
            continue
    return sorted(marcas)


def _encaixa_em(fv: tuple, fd: tuple, t: float, a: float, b: float):
    """Qual das duas defasagens encaixa na janela [t, t+CAP_JANELA) do vídeo: 'a', 'b' ou
    None quando nenhuma medida sai limpa (silêncio, por exemplo)."""
    melhor = None
    for rotulo, nivel in (("a", a), ("b", b)):
        m = _medir_fino(fv[0], fd[0], t, CAP_JANELA, nivel, busca=0.25)
        if m is not None and (melhor is None or m[1] > melhor[0]):
            melhor = (m[1], rotulo)
    return melhor[1] if melhor else None


def confere_capitulo(fv: tuple, fd: tuple, t: float, a: float, b: float) -> bool:
    """A troca de defasagem acontece mesmo nessa marca? Mede janelas antes e depois: as de
    antes têm que encaixar na defasagem antiga e as de depois na nova."""
    antes = [_encaixa_em(fv, fd, t - d, a, b) for d in (6.0, 11.0, 16.0)]
    depois = [_encaixa_em(fv, fd, t + d, a, b) for d in (1.0, 6.0, 11.0)]
    return (antes.count("a") >= 2 and antes.count("a") > antes.count("b")
            and depois.count("b") >= 2 and depois.count("b") > depois.count("a"))


def corte_no_capitulo(fv: tuple, fd: tuple, d: np.ndarray, caps: list, regiao: float,
                      a: float, b: float, g: float):
    """Instante do corte (tempo da dublagem) numa marca de capítulo perto de `regiao`,
    ou None se não houver marca por perto ou a medição não confirmar. -> (x, marca)"""
    perto = sorted((c for c in caps if abs(c - regiao) <= CAP_PERTO), key=lambda c: abs(c - regiao))
    for c in perto:
        if confere_capitulo(fv, fd, c, a, b):
            # o silêncio da troca de bloco costuma começar um pouco antes da marca
            return ponto_quieto(d, c - a, raio=CAP_SILENCIO, duracao=max(0.0, -g)), c
    return None


def _relativo(a: np.ndarray) -> np.ndarray:
    """Valores em 0-1 dentro da própria janela de busca, pra somar notas de escalas diferentes."""
    lo, hi = float(np.min(a)), float(np.max(a))
    return (a - lo) / (hi - lo) if hi > lo else np.zeros_like(a)


def ponto_fade(d: np.ndarray, ev: np.ndarray, centro: float, nivel: float, g: float,
               duracao: float = 0.0, raio_max: float = 6.0, sr_ev: int = SR_ENV) -> float:
    """Início (tempo da dublagem) do corte: procura um fade de verdade, quieto na dublagem
    E no filme ao mesmo tempo (é o que indica troca de cena, e não pausa de fala).
    O raio encolhe quando o salto é grande: cada segundo fora do lugar toca com a
    defasagem antiga, e num salto de 1 s isso se ouve mais que a emenda."""
    raio = float(np.clip(0.8 / max(abs(g), 0.05), 1.0, raio_max))
    q = int(0.05 * SR)
    ini = max(0, int((centro - raio) * SR))
    fim = min(len(d), int((centro + raio + duracao) * SR))
    if fim - ini < 2 * q:
        return centro
    blocos = d[ini:fim][: (fim - ini) // q * q].reshape(-1, q)
    n = max(1, int(round(max(duracao, 0.2) / 0.05)))
    energia = np.convolve((blocos ** 2).mean(axis=1), np.ones(n) / n, mode="valid")
    if not len(energia):
        return centro
    tempos = ini / SR + np.arange(len(energia)) * 0.05
    iv = np.clip(((tempos + nivel) * sr_ev).astype(int), 0, len(ev) - 1)
    nota = (_relativo(np.log(energia + 1e-9)) + 0.5 * _relativo(ev[iv])
            + 0.25 * np.abs(tempos - centro) / raio)
    return float(tempos[int(np.argmin(nota))])


def planejar(ev: np.ndarray, ed: np.ndarray, d: np.ndarray, trechos: list,
             fv: tuple = None, fd: tuple = None, caps: list = None) -> list:
    """Edições na dublagem: [(tempo_dub, g)] -- g > 0 insere silêncio, g < 0 corta.
    A primeira estimativa usa apenas áudio; capítulos são avaliados na revisão
    final da emenda. Os argumentos opcionais legados não ancoram mais o plano."""
    ops = []
    for tk, tk1 in zip(trechos, trechos[1:]):
        a, b = tk["nivel"], tk1["nivel"]
        troca = refinar_corte(ev, ed, tk["pts"][-1][0], tk1["pts"][0][0], a, b)
        # Diagnóstico na régua do vídeo, antes de procurar a emenda quieta.
        tk1["quebra_detectada"] = troca
        g = b - a
        x = ponto_fade(d, ev, troca - a, a, g, duracao=max(0.0, -g))
        if ops:
            # um corte por salto, sempre depois do anterior
            x = max(x, ops[-1][0] + max(0.0, -ops[-1][1]) + 0.05)
        ops.append((x, g))
    return ops


def _remontar(niveis: list, fronteiras: list) -> list:
    """ops a partir dos níveis e dos instantes de corte (tempo do vídeo)."""
    ops = []
    for k, f in enumerate(fronteiras):
        x = f - niveis[k]
        if ops:
            x = max(x, ops[-1][0] + max(0.0, -ops[-1][1]) + 0.05)
        ops.append((x, niveis[k + 1] - niveis[k]))
    return ops


def plano_selecionado(trechos: list, ops: list, selecionados: set,
                     dur_dub: float = None, cortes_ajustados: dict = None, *, inicio_ref=0.) -> tuple:
    """Recalcula os saltos marcados e usa os cortes locais conferidos, se houver.

    Um ponto ignorado deixa sua diferença pendente; o próximo ponto marcado
    corrige a diferença entre o nível atual e o novo nível medido. Retorna
    (trechos_aplicados, ops_aplicadas, níveis_aplicados_por_trecho, saltos_por_ponto).
    """
    if len(trechos) != len(ops) + 1:
        raise ValueError(tr("segmented_break_plan_inconsistent"))
    nivel = trechos[0]["nivel"]
    aplicados = [dict(trechos[0])]
    correcoes = []
    niveis = [nivel]
    saltos = {}
    ultimo_corte = None
    fim_quebra_inicial = None
    cortes_ajustados = cortes_ajustados or {}
    for i, (x_original, _) in enumerate(ops):
        if i in selecionados:
            x = cortes_ajustados.get(i, x_original)
            novo_nivel = trechos[i + 1]["nivel"]
            salto = novo_nivel - nivel
            if abs(salto) >= 0.0005:
                tempo = x + nivel + inicio_ref
                if dur_dub is not None and fim_quebra_inicial is not None and tempo < fim_quebra_inicial - 1e-9:
                    raise ValueError(tr("trechos_plano_invalido"))
                if ultimo_corte is None and quebra_no_silencio_inicial(x, salto, trechos[i + 1]):
                    if dur_dub is not None and (tempo < -1e-9 or x - min(0., salto) > 1e-9):
                        raise ValueError(tr("trechos_plano_invalido"))
                    fim_quebra_inicial = tempo + max(0., salto)
                elif (dur_dub is not None and
                        (x < 0 or x > dur_dub or x + max(0.0, -salto) > dur_dub
                         or (ultimo_corte is not None and x <= ultimo_corte + 0.05))):
                    raise ValueError(tr("trechos_plano_invalido"))
                else:
                    ultimo_corte = x + max(0., -salto)
                correcoes.append((x, salto))
                aplicados.append(dict(trechos[i + 1]))
                saltos[i] = salto
                nivel = novo_nivel
        niveis.append(nivel)
    return aplicados, correcoes, niveis, saltos


def quebra_no_silencio_inicial(corte, salto, trecho):
    """Reconhece uma quebra manual antes da primeira amostra da dublagem."""
    return trecho.get("manual_break", False) and (corte < 0 or corte <= 1e-9 and salto > 0)


def separar_quebras_iniciais(trechos, ops):
    """Separa as quebras no silêncio, que o motor aplica pelo atraso inicial."""
    count = 0
    for (cut, jump), section in zip(ops, trechos[1:]):
        if not quebra_no_silencio_inicial(cut, jump, section):
            break
        count += 1
    return count


def _juntar(trechos: list, niveis: list, fronteiras: list, k: int) -> None:
    """Tira o trecho k do plano: o vizinho anterior passa a cobrir o espaço dele.
    O que era incerto continua incerto, pra não anunciar uma sincronia que não foi medida."""
    conferir = (trechos[k - 1].get("conferir") or []) + (trechos[k].get("conferir") or [])
    incerto = trechos[k].get("erro_ms") is None and "erro_ms" in trechos[k]
    del trechos[k], niveis[k], fronteiras[k - 1]
    if conferir:
        trechos[k - 1]["conferir"] = conferir[:3]
    if incerto:
        trechos[k - 1]["erro_ms"] = None


def limpar_plano(trechos: list, ops: list, dur: float, minimo: float = MIN_TRECHO_PLANO,
                 *, limite_positivo: float = LIMITE_ADIANTADO,
                 limite_negativo: float = LIMITE_ATRASADO) -> tuple:
    """Tira do plano o que não se sustenta: trecho curto demais (uma medida que se prendeu
    no encaixe errado abre um trecho de segundos e manda apagar áudio bom) e corte que
    deixou de existir depois disso. -> (trechos, ops, quantos saíram)"""
    trechos = [dict(t) for t in trechos]
    niveis = [t["nivel"] for t in trechos]
    fronteiras = [x + niveis[k] for k, (x, _) in enumerate(ops)]
    fora, mudou = 0, True
    while mudou and len(trechos) > 1:
        mudou = False
        limites = [0.0] + fronteiras + [dur]
        for k in range(len(trechos)):
            if limites[k + 1] - limites[k] >= minimo:
                continue
            if k == 0:                                 # o 1º trecho vira o começo do 2º
                del trechos[0], niveis[0], fronteiras[0]
            else:
                _juntar(trechos, niveis, fronteiras, k)
            fora, mudou = fora + 1, True
            break
        if not mudou:
            for k in range(1, len(trechos)):           # níveis vizinhos iguais: o corte sumiu
                if _salto_dentro_da_margem(niveis[k] - niveis[k - 1],
                                          limite_positivo, limite_negativo):
                    _juntar(trechos, niveis, fronteiras, k)
                    fora, mudou = fora + 1, True
                    break
    for tk, nv in zip(trechos, niveis):
        tk["nivel"] = nv
    return trechos, _remontar(niveis, fronteiras), fora


def aplicar(sinal: np.ndarray, ops: list, sr: int = SR_ENV) -> np.ndarray:
    partes, pos = [], 0
    for x, g in ops:
        i = int(round(x * sr))
        partes.append(sinal[pos:i])
        if g > 0:
            partes.append(np.full((int(round(g * sr)),) + sinal.shape[1:], np.min(sinal), dtype=sinal.dtype))
            pos = i
        else:
            pos = i + int(round(-g * sr))
    partes.append(sinal[pos:])
    return np.concatenate(partes)


# ---------------- 3b) passada fina: sincronia em milissegundos ----------------
def _env_fina(audio: np.ndarray) -> np.ndarray:
    jan = int(0.010 * SR)
    acum = np.concatenate([[0.0], np.cumsum(np.abs(audio), dtype=np.float64)])
    return np.log1p((acum[jan:] - acum[:-jan]) / jan)[:: SR // FS_FINO].astype(np.float32)


def reguas_finas(audio: np.ndarray) -> tuple:
    """(volume, ataques, espectrograma) -- três réguas independentes pra medir em ms:
    1) envoltória de volume de 10 ms (1 kHz);
    2) subidas de volume na faixa de 2-4 kHz: portas, passos, batidas (1 kHz). O filtro
       atrasa as duas trilhas igual, então o atraso dele se cancela na defasagem;
    3) espectrograma em ~30 faixas do grave ao agudo, quadros de 4 ms: quanto cada faixa
       sobe de um quadro pro outro (notas, batidas, pancadas do som ambiente)."""
    vol = _env_fina(audio)
    agudo = _env_fina(signal.sosfilt(_SOS_AGUDO, audio))
    return (vol, np.maximum(np.diff(agudo, prepend=agudo[0]), 0).astype(np.float32),
            _espectro_ataques(audio))


def _espectro_ataques(audio: np.ndarray, faixas: int = 32) -> np.ndarray:
    nfft, hop = int(0.032 * SR), int(HOP_ESP * SR)
    win = np.hanning(nfft).astype(np.float32)
    freqs = np.fft.rfftfreq(nfft, 1 / SR)
    b0, b1 = int(np.searchsorted(freqs, 60)), int(np.searchsorted(freqs, SR / 2 * 0.97))
    cortes = np.unique(np.round(np.geomspace(b0, b1, faixas + 1)).astype(int))
    grupos = [np.arange(a, b) for a, b in zip(cortes[:-1], cortes[1:]) if b > a]
    nq = max(0, (len(audio) - nfft) // hop + 1)
    out = np.zeros((nq, len(grupos)), np.float16)
    ant = None
    for q0 in range(0, nq, 20000):
        q1 = min(nq, q0 + 20000)
        idx = (np.arange(q0, q1) * hop)[:, None] + np.arange(nfft)[None, :]
        p = np.abs(np.fft.rfft(audio[idx] * win, axis=1)) ** 2
        faixa = np.stack([np.log(1e-2 + p[:, g].mean(1)) for g in grupos], 1).astype(np.float32)
        dif = np.empty_like(faixa)
        dif[1:] = faixa[1:] - faixa[:-1]
        dif[0] = faixa[0] - (ant if ant is not None else faixa[0])
        ant = faixa[-1]
        out[q0:q1] = np.maximum(dif, 0)
    return out


def _ambiguo(c: np.ndarray, j: int, perto: int) -> bool:
    """Outro encaixe quase tão bom quanto o melhor, a mais de 40 ms dele: a batida que se
    repete (percussão) faz a régua escolher uma ou a vizinha. Medida assim não vale."""
    base = float(np.median(c))
    if c[j] <= base:
        return True
    # só picos de verdade (outra batida), não a encosta do pico principal
    picos, _ = signal.find_peaks(c)
    outros = [p for p in picos if abs(p - j) > perto]
    if not outros:
        return False
    return float(max(c[p] for p in outros) - base) >= AMBIGUO * float(c[j] - base)


def _desvio_movel(b: np.ndarray, n: int) -> np.ndarray:
    """Desvio-padrão de cada trecho de n pontos de b (ao longo do eixo 0): com a janela do
    vídeo já normalizada, correlação / (desvio * n) = coeficiente de Pearson em cada deslocamento."""
    b = b.astype(np.float64)
    zeros = np.zeros((1,) + b.shape[1:])
    s1 = np.concatenate([zeros, np.cumsum(b, axis=0)])
    s2 = np.concatenate([zeros, np.cumsum(b * b, axis=0)])
    soma, soma2 = s1[n:] - s1[:-n], s2[n:] - s2[:-n]
    return np.sqrt(np.maximum(soma2 / n - (soma / n) ** 2, 1e-12))


def _medir_fino(ev: np.ndarray, ed: np.ndarray, t: float, janela: float, centro: float,
                busca: float = BUSCA_FINA):
    """(defasagem, nitidez) da janela [t, t+janela) do vídeo, com fração de ms; None se
    não couber ou se o pico ficar na borda da busca (a defasagem de verdade está fora)."""
    s0, n = int(round(t * FS_FINO)), int(janela * FS_FINO)
    d0 = int(round((t - centro - busca) * FS_FINO))
    m = n + int(2 * busca * FS_FINO)
    if s0 < 0 or s0 + n > len(ev) or d0 < 0 or d0 + m > len(ed):
        return None
    a = ev[s0:s0 + n]
    if a.std() == 0:
        return None
    b = ed[d0:d0 + m].astype(np.float64)
    c = signal.correlate(b, (a - a.mean()) / a.std(), mode="valid", method="fft")
    # correlação de verdade em cada deslocamento: sem isso, um deslocamento que cai numa
    # parte mais alta da dublagem ganha pontos só pelo volume, e o resultado passa a
    # depender de onde a busca foi centrada
    c = c / (_desvio_movel(b, n) * n)
    j = int(np.argmax(c))
    if j == 0 or j == len(c) - 1 or _ambiguo(c, j, int(round(0.04 * FS_FINO))):
        return None
    y0, y1, y2 = c[j - 1], c[j], c[j + 1]
    den = y0 - 2 * y1 + y2
    jf = j + (0.5 * (y0 - y2) / den if den != 0 else 0.0)
    return t - (d0 + jf) / FS_FINO, float(c[j] / (np.abs(c).mean() + 1e-9))


def _medir_esp(ev: np.ndarray, ed: np.ndarray, t: float, janela: float, centro: float,
               busca: float = BUSCA_FINA):
    """Como _medir_fino, pelo espectrograma: cada faixa diz qual atraso encaixa melhor; as
    faixas com pico claro (som ambiente igual nas duas trilhas) pesam mais, as dominadas
    pela fala quase não pesam."""
    s0, n = int(round(t / HOP_ESP)), int(round(janela / HOP_ESP))
    nb = int(round(busca / HOP_ESP))
    d0 = int(round((t - centro) / HOP_ESP)) - nb
    if s0 < 0 or s0 + n > len(ev) or d0 < 0 or d0 + n + 2 * nb > len(ed):
        return None
    a = ev[s0:s0 + n].astype(np.float32)
    b = ed[d0:d0 + n + 2 * nb].astype(np.float32)
    a = (a - a.mean(0)) / (a.std(0) + 1e-6)
    # correlação de verdade em cada deslocamento e faixa (ver _medir_fino)
    c = signal.fftconvolve(b, a[::-1], mode="valid", axes=0) / (_desvio_movel(b, n) * n)
    pico = c.max(0) - np.median(c, 0)
    peso = np.maximum(pico - np.median(pico), 0) ** 2
    if peso.sum() == 0:
        return None
    soma = (c * peso).sum(1) / peso.sum()
    j = int(np.argmax(soma))
    if j == 0 or j == len(soma) - 1 or _ambiguo(soma, j, int(round(0.04 / HOP_ESP))):
        return None
    y0, y1, y2 = soma[j - 1], soma[j], soma[j + 1]
    den = y0 - 2 * y1 + y2
    jf = j + (0.5 * (y0 - y2) / den if den != 0 else 0.0)
    mad = float(np.median(np.abs(soma - np.median(soma)))) + 1e-9
    return t - (d0 + jf) * HOP_ESP, float((soma[j] - np.median(soma)) / mad)


def _medidas(fv: tuple, fd: tuple, t: float, janela: float, centro: float) -> list:
    return [_medir_fino(fv[0], fd[0], t, janela, centro), _medir_fino(fv[1], fd[1], t, janela, centro),
            _medir_esp(fv[2], fd[2], t, janela, centro)]


def _consenso(medidas: list, limiares: tuple):
    """Defasagem quando pelo menos 2 das 3 réguas concordam (≤ CONSENSO); None se não.
    Mixagens diferentes enganam uma régua aqui e outra ali, raramente duas no mesmo valor."""
    vals = sorted(m[0] for m, lim in zip(medidas, limiares) if m is not None and m[1] >= lim)
    if len(vals) < 2:
        return None
    if len(vals) == 3 and vals[2] - vals[0] <= CONSENSO:
        return float(np.mean(vals))
    d_, i = min((vals[i + 1] - vals[i], i) for i in range(len(vals) - 1))
    return float((vals[i] + vals[i + 1]) / 2) if d_ <= CONSENSO else None


def limiares_de_nitidez(janelas):
    """Cada régua tem sua própria escala de nitidez."""
    values = [[window[r][1] for window in janelas if window[r] is not None] for r in range(3)]
    return tuple(0.6 * float(np.median(column)) if column else np.inf for column in values)


def _casa_fino(ev: np.ndarray, ed: np.ndarray, t0: float, t1: float, off: float) -> float:
    s0, s1 = int(round(t0 * FS_FINO)), int(round(t1 * FS_FINO))
    r0 = int(round((t0 - off) * FS_FINO))
    if s0 < 0 or s1 > len(ev) or r0 < 0 or r0 + (s1 - s0) > len(ed):
        return 0.0
    return _pearson(ev[s0:s1], ed[r0:r0 + (s1 - s0)])


def _casa_esp(ev: np.ndarray, ed: np.ndarray, t0: float, t1: float, off: float) -> float:
    s0, s1 = int(round(t0 / HOP_ESP)), int(round(t1 / HOP_ESP))
    r0 = int(round((t0 - off) / HOP_ESP))
    if s0 < 0 or s1 > len(ev) or r0 < 0 or r0 + (s1 - s0) > len(ed):
        return 0.0
    a = ev[s0:s1].astype(np.float32); b = ed[r0:r0 + s1 - s0].astype(np.float32)
    a = a - a.mean(0); b = b - b.mean(0)
    return float(np.mean((a * b).sum(0) / (np.sqrt((a * a).sum(0) * (b * b).sum(0)) + 1e-9)))


def _corte_fino(fv: tuple, fd: tuple, lo: float, hi: float, a: float, b: float) -> float:
    """Momento (tempo do vídeo) em que a defasagem passa de `a` pra `b`, perto de [lo, hi]:
    onde a soma acumulada de (casa com `b` - casa com `a`) em janelas de 1 s, somando as
    três réguas, é mínima."""
    tempos = np.arange(lo - 5.0, hi + 5.0, 0.05)
    difs = np.zeros(len(tempos))
    for casa, ev, ed in zip((_casa_fino, _casa_fino, _casa_esp), fv, fd):
        difs += np.array([casa(ev, ed, t - 0.5, t + 0.5, b) - casa(ev, ed, t - 0.5, t + 0.5, a) for t in tempos])
    k = int(np.argmin(np.concatenate([[0.0], np.cumsum(difs)])))
    return float(tempos[min(k, len(tempos) - 1)])


def _coerente(medidas: np.ndarray, valor: float) -> bool:
    """O valor representa as medidas? Pelo menos 60% delas a até 40 ms dele. Medidas em
    dois grupos (ex.: 5,48 e 5,78 s) têm mediana no meio, onde nenhuma está: não vale."""
    return float(np.mean(np.abs(np.asarray(medidas) - valor) <= CONSENSO)) >= COERENCIA_MIN


def _vale_refinar(erro_grosso: float, erro_fino: float) -> bool:
    """A fina troca a grossa num trecho se ganhar 15 ms ou mais, ou se deixar o trecho em
    até 40 ms (padrão profissional) com um ganho de verdade (5 ms; menos é ruído da medida)."""
    ganho = erro_grosso - erro_fino
    return ganho >= MELHORA_MIN or (erro_grosso > PADRAO_PRO >= erro_fino and ganho >= MELHORA_PRO)


def passada_fina(fv: tuple, fd: tuple, d: np.ndarray, trechos: list, ops: list,
                 progress_cb=None, cancel_cb=None) -> tuple:
    """Refina a análise grossa em milissegundos: mede a cada 10 s com as três réguas (vale
    quando 2 concordam), acha degraus pequenos dentro de cada trecho da grossa e tira o
    nível de cada um pela mediana. Na dúvida, fica a grossa: um trecho só é refinado se
    melhorar de verdade, e os cortes grandes só mudam de lugar se a fina achar um ponto
    melhor bem perto. -> (trechos, ops, limiares de nitidez de cada régua, usados também
    na conferência); cada trecho diz se foi "refinado" e de qual trecho "grosso" veio."""
    dur = len(fv[0]) / FS_FINO
    fronteiras = [x + tk["nivel"] for (x, _), tk in zip(ops, trechos)]       # tempo do vídeo
    limites = [0.0] + fronteiras + [dur]
    tempos = np.arange(0.0, max(0.0, dur - JANELA_FINA), PASSO_FINO)
    janelas, tentadas = [], [0] * len(trechos)
    for i, t in enumerate(tempos):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        if progress_cb:
            progress_cb(0.8 * (i + 1) / len(tempos))
        if any(t - 2.0 < b < t + JANELA_FINA + 2.0 for b in fronteiras):
            continue                                  # janela em cima de um salto
        k = sum(1 for b in fronteiras if t + JANELA_FINA / 2 >= b)
        tentadas[k] += 1
        janelas.append((float(t) + JANELA_FINA / 2, k, _medidas(fv, fd, float(t), JANELA_FINA, trechos[k]["nivel"])))
    # cada régua tem sua escala de nitidez: medida fraca demais pra ela não vota
    limiares = limiares_de_nitidez([ms for _, _, ms in janelas])
    pts = []
    for tc, k, ms in janelas:
        c = _consenso(ms, limiares)
        if c is not None:
            pts.append((tc, c, k))

    segs = []
    for k, tk in enumerate(trechos):
        grosso = {"nivel": tk["nivel"], "n": 0, "de": limites[k], "ate": limites[k + 1], "k": k, "refinado": False}
        ts = np.array([p[0] for p in pts if p[2] == k])
        xs = np.array([p[1] for p in pts if p[2] == k])
        if len(xs):
            viz = np.array([np.median(xs[max(0, i - 4):i + 5]) for i in range(len(xs))])
            ok = np.abs(xs - viz) < 0.12              # leitura solta, longe dos vizinhos
            ts, xs = ts[ok], xs[ok]
        if len(xs) < max(MIN_PONTOS_FINO, CONCORDANCIA_MIN * tentadas[k]):
            # réguas discordam demais ali (as poucas que concordam podem ser acaso)
            segs.append(grosso)
            continue
        subs = [{"nivel": float(np.median(xs[i:j])), "n": j - i, "de": float(ts[i]), "ate": float(ts[j - 1]),
                 "k": k, "refinado": True, "i": i, "j": j}
                for i, j in _degraus(xs, PENALIDADE_FINA, MIN_PONTOS_FINO)]
        m = 1
        while m < len(subs):                          # degrau pequeno demais: junta
            a, b = subs[m - 1], subs[m]
            if abs(a["nivel"] - b["nivel"]) < DEGRAU_FINO:
                n = a["n"] + b["n"]
                subs[m - 1:m + 1] = [dict(a, nivel=(a["nivel"] * a["n"] + b["nivel"] * b["n"]) / n, n=n,
                                          ate=b["ate"], j=b["j"])]
                m = max(1, m - 1)
            else:
                m += 1
        # na dúvida, fica a grossa (que já é aceitável), pedaço por pedaço: a fina só entra
        # onde deixa as medidas claramente mais perto, ou leva pro padrão profissional (≤ 40 ms)
        for sb in subs:
            parte = xs[sb["i"]:sb["j"]]
            if not (_coerente(parte, sb["nivel"]) and
                    _vale_refinar(float(np.median(np.abs(parte - tk["nivel"]))),
                                  float(np.median(np.abs(parte - sb["nivel"]))))):
                sb["nivel"], sb["refinado"] = tk["nivel"], False
        m = 1
        while m < len(subs):                          # vizinho quase igual à grossa: vira grossa
            a, b = subs[m - 1], subs[m]
            if abs(a["nivel"] - b["nivel"]) < DEGRAU_FINO:
                subs[m - 1:m + 1] = [dict(a, nivel=tk["nivel"], refinado=False, n=a["n"] + b["n"],
                                          ate=b["ate"], j=b["j"])]
                m = max(1, m - 1)
            else:
                m += 1
        segs.extend(subs if any(sb["refinado"] for sb in subs) else [grosso])

    novos = []
    quebras_detectadas = []
    for i, (sa, sb) in enumerate(zip(segs, segs[1:])):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        a, b = sa["nivel"], sb["nivel"]
        g = b - a
        if sa["k"] == sb["k"]:
            # degrau pequeno achado pela fina dentro de um trecho da grossa
            troca = _corte_fino(fv, fd, sa["ate"], sb["de"], a, b)
            detectada = troca
            x = ponto_fade(d, fv[0], troca - a, a, g, duracao=max(0.0, -g),
                           raio_max=1.0, sr_ev=FS_FINO)
        else:
            k = sa["k"]
            detectada = trechos[k + 1].get("quebra_detectada")
            # mesmo instante do vídeo que a grossa escolheu (idêntico, se o nível de antes não mudou)
            x = ops[k][0] if a == trechos[k]["nivel"] else ops[k][0] + trechos[k]["nivel"] - a
            if sa["refinado"] or sb["refinado"]:
                troca = _corte_fino(fv, fd, sa["ate"], sb["de"], a, b)
                if abs(troca - fronteiras[k]) <= CORTE_PERTO:     # fina concorda que é ali: afina o ponto
                    detectada = troca
                    x = ponto_fade(d, fv[0], troca - a, a, g, duracao=max(0.0, -g),
                                   raio_max=1.0, sr_ev=FS_FINO)
        if novos:
            x = max(x, novos[-1][0] + max(0.0, -novos[-1][1]) + 0.05)
        novos.append((x, g))
        quebras_detectadas.append(detectada)
        if progress_cb:
            progress_cb(0.8 + 0.2 * (i + 1) / max(1, len(segs) - 1))
    return ([{"nivel": sg["nivel"], "refinado": sg["refinado"], "grosso": sg["k"],
              **({"quebra_detectada": quebras_detectadas[i - 1]}
                 if i > 0 and quebras_detectadas[i - 1] is not None else {}),
              **({"capitulo": trechos[sg["k"]]["capitulo"]} if "capitulo" in trechos[sg["k"]] else {})}
             for i, sg in enumerate(segs)], novos, limiares)


def conferir_fino(fv: tuple, fd: tuple, trechos: list, ops: list, limiares: tuple) -> None:
    """Erro (ms) que sobra em cada trecho depois da correção, com as três réguas de
    testemunha (vale quando 2 concordam). Grava em trecho["erro_ms"]; None = medição
    incerta (réguas não concordam ali, ou as medidas do trecho se espalham demais)."""
    off = trechos[0]["nivel"]
    corrigida = (aplicar(fd[0], ops, sr=FS_FINO), aplicar(fd[1], ops, sr=FS_FINO),
                 aplicar(fd[2], ops, sr=int(round(1 / HOP_ESP))))
    dur = len(fv[0]) / FS_FINO
    limites = [0.0] + [x + tk["nivel"] for (x, _), tk in zip(ops, trechos)] + [dur]
    for k, tk in enumerate(trechos):
        ini, fim = limites[k] + 3.0, limites[k + 1] - 3.0     # longe do corte
        tk.pop("conferencia_revisao", None)
        tk["erro_ms"] = _erro_trecho(fv, corrigida, ini, fim, off, limiares)
        if tk["erro_ms"] is None and tk.get("revisao_nivel") and "olho" not in tk:
            from utils.segmented_refinement import conferir_nivel_revisado
            extra = conferir_nivel_revisado(
                fv, corrigida, ini, fim, off, tk["nivel"], tk["revisao_nivel"])
            if extra is not None:
                tk["erro_ms"] = extra["erro_ms"]
                tk["conferencia_revisao"] = extra
        if tk["erro_ms"] is None and fim - ini >= 8.0:
            tk["conferir"] = _pontos_conferir(fv, corrigida, ini, fim, off, limiares)
        elif tk["erro_ms"] is not None and "olho" not in tk:
            tk.pop("conferir", None)


def neutralizar_incertos(trechos: list, ops: list, dur: float, limite: float = SALTO_INCERTO,
                        *, recuperar=None) -> tuple:
    """Salto grande que a conferência não conseguiu confirmar não é aplicado sozinho: o
    trecho fica com o nível do anterior e o usuário decide no Conferir pelo olho. Um salto
    desses vem de medida presa no encaixe errado, e aplicá-lo apaga áudio bom.
    -> (trechos, ops, quantos foram neutralizados)"""
    trechos = [dict(t) for t in trechos]
    niveis = [t["nivel"] for t in trechos]
    fronteiras = [x + niveis[k] for k, (x, _) in enumerate(ops)]
    n, k = 0, 1
    while k < len(trechos):
        if (trechos[k].get("erro_ms") is None and "olho" not in trechos[k]
                and abs(niveis[k] - niveis[k - 1]) > limite):
            if recuperar is not None:
                corte = recuperar(k, trechos, fronteiras)
                if corte is not None:
                    fronteiras[k - 1] = corte + niveis[k - 1]
                    k += 1
                    continue
            _juntar(trechos, niveis, fronteiras, k)
            n += 1
            continue
        k += 1
    for tk, nv in zip(trechos, niveis):
        tk["nivel"] = nv
    return trechos, _remontar(niveis, fronteiras), n


def _fades_visuais_perto(video: str, centro: float, dur_video: float, cancel_cb=None) -> list:
    """Intervalos pretos em no máximo seis segundos de vídeo, no tempo do arquivo."""
    inicio = max(0.0, centro - 3.0)
    fim = min(dur_video, centro + 3.0)
    if fim - inicio < 0.2:
        return []
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-v", "info",
           "-ss", f"{inicio:.3f}", "-t", f"{fim - inicio:.3f}",
           "-i", video, "-map", "0:v:0",
           "-vf", "scale=320:-2,blackdetect=d=0.20:pic_th=0.95",
           "-an", "-f", "null", "-"]
    try:
        out = run_cancellable(cmd, capture_output=True, text=True, encoding="utf-8",
                             errors="replace", timeout=20, cancel_check=cancel_cb,
                             creationflags=ffmpeg_tools._creationflags())
    except InterruptedError:
        raise
    except (OSError, subprocess.TimeoutExpired):
        return []
    if out.returncode != 0:
        return []
    fades = []
    for m in re.finditer(r"black_start:([0-9.]+)\s+black_end:([0-9.]+)", out.stderr):
        a, b = inicio + float(m.group(1)), inicio + float(m.group(2))
        if 0.2 <= b - a <= 12.0:
            fades.append((a, b))
    return fades


def refinar_incertos_por_fade(video: str, dur_video: float, inicio_ref: float,
                             d: np.ndarray, trechos: list, ops: list, caps: list,
                             cancel_cb=None, progress_cb=None) -> tuple:
    """Move apenas cortes incertos para um fade preto com pausa real na dublagem.

    Mantém os saltos, os cortes de capítulo confirmados e as incertezas do plano.
    Sem fade e pausa próximos, devolve a operação original.
    """
    novos = list(ops)
    candidatos = [i for i in range(len(ops))
                  if trechos[i + 1].get("erro_ms") is None
                  and ("capitulo" not in trechos[i]
                       or abs(ops[i][0] + trechos[i]["nivel"] - trechos[i]["capitulo"])
                       > CAP_SILENCIO + 0.1)]
    movidos = 0
    janela = int(0.1 * SR)
    passo = int(0.05 * SR)
    for n, i in enumerate(candidatos):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        x, g = novos[i]
        nivel = trechos[i]["nivel"]
        centro_video = x + nivel + inicio_ref
        # Mesmo limiar adaptativo de silêncio da análise temporal, calculado
        # diretamente das amostras que Quebras já leu (sem nova decodificação).
        amostras = d[max(0, int((x - 1.5) * SR)):min(len(d), int((x + 1.5) * SR))]
        rms_local = [_rms(amostras[j:j + janela]) / 32768
                     for j in range(0, len(amostras) - janela + 1, passo)]
        if not rms_local:
            continue
        limite_rms = max(0.0015, min(0.004, float(np.median(rms_local)) * 0.45)) * 32768
        melhores = []
        for a, b in _fades_visuais_perto(video, centro_video, dur_video):
            # A faixa decodificada começa em inicio_ref; o corte está no relógio da dublagem.
            a_dub, b_dub = a - inicio_ref - nivel, b - inicio_ref - nivel
            lo = max(a_dub + 0.05, x - 1.5, 0.0)
            hi = min(b_dub - 0.05, x + 1.5, len(d) / SR - max(0.0, -g))
            if hi < lo:
                continue
            marcas = [c - nivel for c in caps if a_dub - 1.0 <= c - nivel <= b_dub + 1.0]
            for amostra in range(int(lo * SR), int(hi * SR) + 1, passo):
                t = amostra / SR
                if i and t < novos[i - 1][0] + max(0.0, -novos[i - 1][1]) + 0.05:
                    continue
                if i + 1 < len(novos) and t + max(0.0, -g) + 0.05 > novos[i + 1][0]:
                    continue
                antes = d[max(0, amostra - janela // 2):min(len(d), amostra + janela // 2)]
                if len(antes) < janela or _rms(antes) > limite_rms:
                    continue
                if g < 0:
                    fim_corte = int((t - g) * SR)
                    depois = d[max(0, fim_corte - janela // 2):min(len(d), fim_corte + janela // 2)]
                    if len(depois) < janela or _rms(depois) > limite_rms:
                        continue
                perto_capitulo = any(abs(t - marca) <= 1.0 for marca in marcas)
                melhores.append((not perto_capitulo, abs(t - x), t))
        if melhores:
            novo_x = min(melhores)[2]
            if abs(novo_x - x) >= 0.01:
                novos[i] = (novo_x, g)
                movidos += 1
        if progress_cb:
            progress_cb((n + 1) / len(candidatos))
    return novos, movidos


def _erro_trecho(fv: tuple, corrigida: tuple, ini: float, fim: float, off: float, limiares: tuple):
    janela = min(JANELA_FINA, fim - ini)
    if janela < 10.0:
        return None
    tempos = np.arange(ini, fim - janela + 1e-6, PASSO_FINO)
    erros = []
    for t in tempos:
        c = _consenso(_medidas(fv, corrigida, float(t), janela, off), limiares)
        if c is not None:
            erros.append(c - off)
    if len(erros) < 2 or len(erros) < max(0.4, CONCORDANCIA_MIN) * len(tempos):
        return None
    e = np.array(erros)
    # medidas em grupos distantes (ex.: percussão que se repete): não dá pra dizer o valor
    if not _coerente(e, float(np.median(e))):
        return None
    return float(np.median(np.abs(e))) * 1000


def _pontos_conferir(fv: tuple, corrigida: tuple, ini: float, fim: float, off: float, limiares: tuple) -> list:
    """Onde e quanto mostrar pra conferir pelo olho um trecho incerto: janelas de 20 s em que
    2 réguas concordam, da que mede o maior desvio pra menor (o desvio vira o tamanho do
    deslocamento dos vídeos; a direção quem decide é o usuário, assistindo). Se nada
    concordar, o meio do trecho com 0,15 s. -> [{"t", "dur", "x"}] (tempo do vídeo, s)"""
    achados = []
    for t in np.arange(ini, fim - 20.0 + 1e-6, 10.0):
        c = _consenso(_medidas(fv, corrigida, float(t), 20.0, off), limiares)
        if c is not None:
            achados.append((float(t), c - off))
    achados.sort(key=lambda a: -abs(a[1]))
    dur = min(CLIPE_DUR, fim - ini)
    pontos = []

    def _acrescenta(t0, x):
        t0 = min(max(ini, t0), fim - dur)
        if all(abs(t0 - p["t"]) >= dur for p in pontos):
            pontos.append({"t": t0, "dur": dur, "x": round(min(max(x, 0.08), 0.5), 2)})

    for t, r in achados:
        if len(pontos) == 3:
            break
        _acrescenta(t - 5.0, abs(r))
    _acrescenta((ini + fim - dur) / 2, 0.15)
    return pontos


def ajustar_trecho(trechos: list, ops: list, k: int, s: float) -> tuple:
    """Ajuste pelo olho: dublagem do trecho k `s` segundos mais cedo (s > 0) ou mais tarde
    (s < 0); s = 0 só marca que foi conferido. Os cortes vizinhos mudam de tamanho e o
    instante do vídeo em que cada um acontece fica igual. -> (trechos, ops) novos"""
    trechos = [dict(t) for t in trechos]
    ops = list(ops)
    trechos[k]["nivel"] -= s
    trechos[k]["olho"] = trechos[k].get("olho", 0.0) + s
    if k > 0:
        x, g = ops[k - 1]
        ops[k - 1] = (x, g - s)
    if k < len(ops):
        x, g = ops[k]
        ops[k] = (x + s, g + s)
    return trechos, ops


def gerar_clipes(video: str, dub: str, dub_idx: int, inicio_dub: float, inicio_ref: float, nivel: float,
                 t: float, dur: float, deslocamentos: list, pasta: str, progress_cb=None, cancel_cb=None) -> list:
    """Vídeos curtos (720p) do pedaço [t, t+dur) do vídeo, cada um com a dublagem numa
    posição: 0 = como vai ficar no MKV, s > 0 = s segundos mais cedo, s < 0 = mais tarde.
    A imagem é codificada uma vez só; a dublagem entra em cada vídeo. -> [caminhos]"""
    imagem = os.path.join(pasta, f"imagem_{int(round(t * 1000))}.mp4")
    if not os.path.exists(imagem):
        _ffmpeg(["-ss", f"{t:.3f}", "-t", f"{dur:.3f}", "-i", video, "-map", "0:v:0", "-an",
                 "-map_metadata", "-1", "-map_chapters", "-1",
                 "-vf", "scale=-2:720", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                 "-pix_fmt", "yuv420p", imagem])
    if progress_cb:
        progress_cb(0.6)
    saidas = []
    for i, desl in enumerate(deslocamentos):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        # tempo da dublagem que toca no começo do pedaço (mesma conta do MKV final)
        ss = t - inicio_ref - nivel + inicio_dub + desl
        extra = ["-af", f"adelay={int(round(-ss * 1000))}:all=1"] if ss < 0 else []
        out = os.path.join(pasta, f"clipe_{int(round(t * 1000))}_{int(round(desl * 1000))}.mp4")
        _ffmpeg(["-i", imagem, "-ss", f"{max(0.0, ss):.3f}", "-t", f"{dur:.3f}", "-i", dub,
                 "-map", "0:v:0", "-map", f"1:a:{dub_idx}", *extra, "-c:v", "copy",
                 "-c:a", "aac", "-b:a", "160k", "-ac", "2", "-shortest", out])
        saidas.append(out)
        if progress_cb:
            progress_cb(0.6 + 0.4 * (i + 1) / len(deslocamentos))
    return saidas


def _ffmpeg(args: list) -> None:
    r = run_cancellable(["ffmpeg", "-v", "error", "-y", *args], capture_output=True, text=True,
                       encoding="utf-8", errors="replace", creationflags=ffmpeg_tools._creationflags())
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip()[-400:] or f"ffmpeg saiu com código {r.returncode}")


# ---------------- 3c) preenchimento das emendas ----------------
# Buracos audíveis são preenchidos com o ambiente da própria dublagem; quando o
# fundo está quieto, a emenda permanece em silêncio.
FADE_EMENDA = 0.025      # s: mistura nas pontas do pedaço que entra, pra não estalar
VIZINHO = 3.0            # s: quanto se ouve ANTES do corte pra decidir se o fundo está quieto (depois
                         # do corte a dublagem ainda está na defasagem antiga até a troca de fato)
QUIETO_DB = -50.0        # dBFS: emenda nesse fundo não precisa de preenchimento
MUDO_DB = -80.0          # dBFS: o filme é silêncio ali (intervalo de bloco); nada a preencher
LOOP_JANELA = 4.0        # s: onde procurar o ambiente que o loop repete
LOOP_FUNDO = 30          # percentil do volume em volta: ambiente de fundo, e não silêncio
LOOP_MIN, LOOP_MAX = 0.4, 1.5
_SOS_VOZ = signal.butter(4, [300, 3400], btype="bandpass", fs=SR, output="sos").astype(np.float32)


def _ler_pedaco(arq: str, idx: int, t0: float, dur: float) -> np.ndarray:
    """Pedaço de uma faixa em mono 8 kHz, no tempo do arquivo."""
    if dur <= 0:
        return np.zeros(0, np.float32)
    cmd = ["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-ss", f"{max(0.0, t0):.6f}", "-i", arq, "-map", f"0:a:{idx}",
           "-t", f"{dur:.6f}", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"]
    result = run_cancellable(cmd, capture_output=True, creationflags=ffmpeg_tools._creationflags())
    if result.returncode:
        detail = (result.stderr or b"").decode("utf-8", errors="replace").strip()[-400:]
        raise RuntimeError(tr("segment_audio_read_failed").format(path=arq, detail=detail or result.returncode))
    if not result.stdout or len(result.stdout) % 2:
        raise RuntimeError(tr("segment_audio_no_samples").format(path=arq))
    return np.frombuffer(result.stdout, np.int16).astype(np.float32)


def _rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if len(x) else 0.0


def replanejar_selecao_local(video: str, v_idx: int, inicio_ref: float,
                             dub: str, d_idx: int, inicio_dub: float,
                             trechos: list, ops: list, selecionados: set,
                             dur_dub: float, cancel_cb=None) -> dict:
    """Confere só as emendas cujo relógio mudou após desmarcar outra quebra.

    Preserva a posição original no vídeo e procura uma nova emenda quieta na
    dublagem. Sem um lugar seguro próximo, rejeita a seleção antes da geração.
    Retorna os novos tempos na régua do áudio original, por índice de operação.
    """
    cortes = {}
    nivel = trechos[0]["nivel"]
    for i, (original, _) in enumerate(ops):
        if cancel_cb and cancel_cb():
            raise InterruptedError()
        if i not in selecionados:
            continue
        novo_nivel = trechos[i + 1]["nivel"]
        salto = novo_nivel - nivel
        esperado = original + trechos[i]["nivel"] - nivel
        if quebra_no_silencio_inicial(esperado, salto, trechos[i + 1]):
            cortes[i] = esperado
        elif abs(esperado - original) >= 0.05 and abs(salto) >= 0.0005:
            raio = 1.5
            corte_dur = max(0.0, -salto)
            minimo = max(0.0, esperado - raio)
            maximo = min(dur_dub - corte_dur - 0.1, esperado + raio)
            if maximo <= minimo:
                raise ValueError(tr("trechos_replano_sem_corte"))
            margem = 0.12
            dub_inicio = max(0.0, minimo - margem)
            dub_fim = maximo + corte_dur + margem
            vid_inicio = max(0.0, minimo + nivel + inicio_ref - margem)
            vid_fim = maximo + nivel + inicio_ref + margem
            audio = _ler_pedaco(dub, d_idx, dub_inicio + inicio_dub, dub_fim - dub_inicio)
            filme = _ler_pedaco(video, v_idx, vid_inicio, vid_fim - vid_inicio)
            if (len(audio) < int((dub_fim - dub_inicio - 0.1) * SR) or
                    len(filme) < int((vid_fim - vid_inicio - 0.1) * SR)):
                raise ValueError(tr("trechos_replano_sem_corte"))
            janela = int(0.1 * SR)
            notas = []
            for t in np.arange(minimo, maximo + 0.001, 0.05):
                p = int(round((t - dub_inicio) * SR))
                q = int(round((t + nivel + inicio_ref - vid_inicio) * SR))
                r = int(round((t + corte_dur - dub_inicio) * SR))
                if p - janela // 2 < 0 or q - janela // 2 < 0 or r + janela // 2 > len(audio):
                    continue
                if q + janela // 2 > len(filme):
                    continue
                antes = _rms(audio[p - janela // 2:p + janela // 2])
                depois = _rms(audio[r - janela // 2:r + janela // 2]) if corte_dur else antes
                imagem = _rms(filme[q - janela // 2:q + janela // 2])
                notas.append((t, max(antes, depois), imagem))
            if not notas:
                raise ValueError(tr("trechos_replano_sem_corte"))
            dub_limite = min(0.016 * 32768, max(0.004 * 32768,
                              float(np.percentile([n[1] for n in notas], 25)) * 1.4))
            video_limite = min(0.04 * 32768, max(0.01 * 32768,
                                float(np.percentile([n[2] for n in notas], 25)) * 1.4))
            seguros = [(d / dub_limite + v / video_limite + 0.25 * abs(t - esperado) / raio, t)
                       for t, d, v in notas if d <= dub_limite and v <= video_limite]
            if not seguros:
                raise ValueError(tr("trechos_replano_sem_corte"))
            cortes[i] = float(min(seguros)[1])
        nivel = novo_nivel
    plano_selecionado(trechos, ops, selecionados, dur_dub, cortes, inicio_ref=inicio_ref)
    return cortes


def _env_voz(x: np.ndarray) -> np.ndarray:
    """Envoltória de 20 ms da faixa da voz (300-3400 Hz)."""
    v = np.abs(signal.sosfilt(_SOS_VOZ, x).astype(np.float32))
    q = int(0.02 * SR)
    n = len(v) // q
    return v[:n * q].reshape(-1, q).mean(axis=1) if n else np.zeros(0, np.float32)


def escolher_preenchimento(video: str, v_idx: int, inicio_ref: float, dub: str, d_idx: int,
                           inicio_dub: float, x: float, g: float, nivel: float) -> str:
    """O que entra no buraco de `g` s que começa em `x` (tempo da dublagem):
    "loop" para repetir o ambiente da dublagem ou "silencio" quando a emenda
    cai num fundo tão baixo que não se ouve."""
    t = x + nivel                                     # instante do filme onde o buraco abre
    # O fade anterior não deve impor um loop sobre um intervalo realmente mudo.
    # A inspeção por canal evita que sinais opostos virem um falso silêncio em mono.
    from utils.segmented_refinement import LocalChannelEnergy
    try:
        energy = LocalChannelEnergy(video, v_idx, inicio_ref, dub, d_idx, inicio_dub)
        gap = energy("ref", t, t + g)
        if (gap.rms(t, t + g) <= 10 ** (-65 / 20) * 32768
                and gap.peak(t, t + g) <= 10 ** (-48 / 20) * 32768):
            return "silencio"
    except InterruptedError:
        raise
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        pass
    dub_antes = _ler_pedaco(dub, d_idx, x - VIZINHO + inicio_dub, VIZINHO)
    if _rms(dub_antes) <= 10 ** (QUIETO_DB / 20) * 32768:
        return "silencio"                             # fundo tão baixo que o buraco não se ouve
    buraco = _ler_pedaco(video, v_idx, t + inicio_ref, g)
    if _rms(buraco) <= 10 ** (MUDO_DB / 20) * 32768:
        return "silencio"                             # o filme é mudo ali (intervalo de bloco)
    return "loop"


def _fades(g: float) -> str:
    f = min(FADE_EMENDA, g / 4)
    return f"afade=t=in:st=0:d={f:.4f},afade=t=out:st={max(0.0, g - f):.4f}:d={f:.4f}"


def _ambiente(perto: np.ndarray, dur: float) -> float:
    """Onde começa, dentro de `perto`, o pedaço de `dur` s que soa como o fundo da cena:
    o trecho mais mudo daria outro buraco, e o mais alto traria fala."""
    q = int(0.05 * SR)
    n = max(1, int(round(dur / 0.05)))
    if len(perto) < (n + 1) * q:
        return 0.0
    blocos = perto[: len(perto) // q * q].reshape(-1, q)
    energia = np.convolve((blocos ** 2).mean(axis=1), np.ones(n) / n, mode="valid")
    alvo = float(np.percentile(energia, LOOP_FUNDO))
    return float(np.argmin(np.abs(energia - alvo)) * q / SR)


def gerar_preenchimentos(video: str, v_idx: int, inicio_ref: float, dub: str, d_idx: int,
                         inicio_dub: float, trechos: list, ops: list, canais: int, sr,
                         pasta: str, log_cb=None, modos: list = None, *, dur_dub: float = None) -> list:
    """Um arquivo por emenda que insere tempo (g > 0), no formato da dublagem.
    -> caminhos do tamanho de `ops`; caminho None = silêncio."""
    if modos is not None and (len(modos) != len(ops) or
                             any(m not in {"auto", "silencio", "loop"} for m in modos)):
        raise ValueError("Invalid seam filling options.")
    saida = [None] * len(ops)
    for i, (x, g) in enumerate(ops):
        if g <= 0:
            continue
        nivel = trechos[i]["nivel"]
        escolha = modos[i] if modos is not None else "auto"
        emenda = trechos[i + 1].get("emenda", {})
        conferida = emenda_valida(emenda, x, g, nivel)
        if escolha == "auto" and conferida and emenda.get("preenchimento") == "silencio":
            modo = "silencio"
        else:
            modo = (escolher_preenchimento(video, v_idx, inicio_ref, dub, d_idx,
                                         inicio_dub, x, g, nivel) if escolha == "auto" else escolha)
        if log_cb:
            log_cb(modo, x + nivel, g)
        if modo == "silencio":
            continue
        arq = os.path.join(pasta, f"emenda{i}.wav")
        taxa = int(sr or 48000)
        total_amostras = round(g * taxa)
        comum = ["-ac", str(canais or 2), "-ar", str(taxa), "-c:a", "pcm_s16le", arq]
        if escolha == "loop":
            # O Loop explícito repete o áudio da dublagem a partir do corte.
            dur = min(g, LOOP_MAX, max(0.0, dur_dub - x) if dur_dub is not None else 0.0)
            if dur < 0.015:
                raise ValueError(tr("hybrid_loop_source_short"))
            inicio = x + inicio_dub
            fades = ""
        else:
            dur = float(np.clip(g, LOOP_MIN, LOOP_MAX))
            perto = _ler_pedaco(dub, d_idx, x - LOOP_JANELA + inicio_dub, 2 * LOOP_JANELA)
            inicio = max(0.0, x - LOOP_JANELA + _ambiente(perto, dur) + inicio_dub)
            fades = f",{_fades(g)}"
        amostras = round(dur * taxa)
        # O limite do trecho fonte vem antes do loop. A saída ocupa toda a emenda.
        _ffmpeg(["-ss", f"{inicio:.9f}", "-i", dub, "-map", f"0:a:{d_idx}",
                 "-af", f"aresample={taxa},atrim=end_sample={amostras},asetpts=N/SR/TB,"
                        f"aloop=loop=-1:size={amostras},apad=whole_len={total_amostras},"
                        f"atrim=end_sample={total_amostras},asetpts=N/SR/TB{fades}"] + comum)
        saida[i] = arq
    return saida


# ---------------- 4) montagem da faixa corrigida ----------------
def entradas_preench(ops: list, preench: list = None) -> list:
    """Arquivos de preenchimento na ordem em que entram no ffmpeg (entradas 1, 2, 3...)."""
    vistos = []
    for (_, g), arq in zip(ops, preench or [None] * len(ops)):
        if g > 0 and arq and arq not in vistos:
            vistos.append(arq)
    return vistos


def filtro_ffmpeg(ops: list, idx: int, preench: list = None) -> str:
    pecas, pos = [], 0.0
    preench = preench or [None] * len(ops)
    for (x, g), arq in zip(ops, preench):
        pecas.append(("audio", pos, x))
        if g > 0:
            pecas.append(("preenche", g, arq))
            pos = x
        else:
            pos = x - g
    pecas.append(("audio", pos, None))
    # pedaço de áudio vazio (corte logo no começo) não entra no concat
    pecas = [p for p in pecas if p[0] != "audio" or p[2] is None or p[2] - p[1] > 1e-6]
    # o áudio da dublagem entra em [0:a:idx]; cada preenchimento é uma entrada a mais
    entradas = {arq: i + 1 for i, arq in enumerate(entradas_preench(ops, preench))}
    # zera o relógio antes: dublagem dentro de MKV/MKA que não começa no zero
    # cortaria no lugar errado, porque o atrim usa o tempo do arquivo
    da_dub = [i for i, p in enumerate(pecas) if p[0] == "audio" or not p[2]]
    grafo = [f"[0:a:{idx}]asetpts=PTS-STARTPTS,asplit={len(da_dub)}" + "".join(f"[s{i}]" for i in da_dub)]
    for i, p in enumerate(pecas):
        if p[0] == "audio":
            fim = f":end={p[2]:.6f}" if p[2] is not None else ""
            grafo.append(f"[s{i}]atrim=start={p[1]:.6f}{fim},asetpts=PTS-STARTPTS[p{i}]")
        elif p[2]:
            # pedaço do filme (ou ambiente da dublagem) já pronto, do tamanho exato da emenda
            grafo.append(f"[{entradas[p[2]]}:a]asetpts=PTS-STARTPTS[p{i}]")
        else:
            # silêncio com o mesmo formato de canais da dublagem
            grafo.append(f"[s{i}]volume=0,apad=whole_dur={p[1]:.6f},"
                         f"atrim=duration={p[1]:.6f},asetpts=PTS-STARTPTS[p{i}]")
    grafo.append("".join(f"[p{i}]" for i in range(len(pecas))) + f"concat=n={len(pecas)}:v=0:a=1[saida]")
    return ";".join(grafo)


def parametros_saida(stream: dict) -> tuple:
    """Encoder, extensão e opções comuns de recodificação e de canais/amostragem."""
    encoder, extension, options = reencode_output(stream, get_ffmpeg_audio_encoders())
    return encoder, extension, options, output_params(stream)


def montar(origem: str, idx: int, ops: list, saida: str, enc: str, encoder_opts: list, audio_params: list,
           dur_esperada: float, progress_cb=None, cancel_cb=None, preench: list = None, *,
           move_plan=None) -> None:
    cmd = ["ffmpeg", "-y", "-v", "error", "-progress", "pipe:1", "-nostats", "-i", origem]
    inputs = entradas_preench(ops, preench)
    for arq in inputs:
        cmd += ["-i", arq]
    if move_plan is None:
        graph, label = filtro_ffmpeg(ops, idx, preench), "[saida]"
    else:
        pieces, rate = move_plan
        fill_indexes = {path: index for index, path in enumerate(inputs, 1)}
        fills = {index: fill_indexes[path] for index, path in enumerate(preench or ()) if path}
        graph, label = audio_move_filter(pieces, idx, fills, rate), "[out]"
    cmd += ["-filter_complex", graph, "-map", label, "-c:a", enc]
    cmd += encoder_opts + audio_params
    cmd.append(saida)
    erro = []

    def on_line(linha):
        m = re.match(r"out_time_us=(\d+)", linha.strip())
        if m and progress_cb and dur_esperada > 0:
            progress_cb(min(1.0, int(m.group(1)) / 1e6 / dur_esperada))
        if not m:
            erro.append(linha.strip())
            del erro[:-20]

    proc = run_streaming(cmd, on_line, cancel_check=cancel_cb)
    if proc.returncode != 0:
        disk_full = export_disk_full(path=saida, temporary=True, process=proc, ffmpeg=True)
        if disk_full is not None:
            raise disk_full
        raise RuntimeError("\n".join(erro).strip()[-400:] or f"ffmpeg saiu com código {proc.returncode}")


# ---------------- relatório final ----------------
LIP_ADJUSTMENT_THRESHOLD_MS = 100
_CLASSES_LIP = ((20, "trechos_lip_perfeita"), (40, "trechos_lip_excelente"), (60, "trechos_lip_boa"),
                (LIP_ADJUSTMENT_THRESHOLD_MS, "trechos_lip_evidente"))


def _classe_lip(ms) -> str:
    """Classificação da tabela profissional da aba Lip-Sync."""
    if ms is None:
        return tr("trechos_lip_incerta")
    for limite, chave in _CLASSES_LIP:
        if ms <= limite:
            return tr(chave).format(v=format_milliseconds(ms))
    return tr("trechos_lip_ajuste").format(v=format_milliseconds(ms))


def _olho(s: float) -> str:
    if abs(s) < 0.0005:
        return tr("trechos_olho_igual")
    return tr("trechos_olho_cedo" if s > 0 else "trechos_olho_tarde").format(
        v=format_milliseconds(abs(s) * 1000))


def emenda_valida(emenda: dict, corte: float, salto: float, nivel: float) -> bool:
    """Uma conferência local não vale para um ponto/atraso alterado depois."""
    return bool(emenda.get("confirmada") and all(
        abs(emenda.get(key, float("inf")) - value) < 1e-6
        for key, value in (("corte", corte), ("salto", salto), ("nivel", nivel))))


def resultado(trechos: list, ops: list, dur: float, selecionados: set = None,
              incluir_dados: bool = False, cortes_ajustados: dict = None,
              modos: dict = None) -> tuple:
    """(html, texto): o que vai ser feito em cada trecho e a conferência em ms. Trecho
    incerto ganha o link Conferir (href 'conferir:<índice>'); conferido pelo olho mostra
    a escolha."""
    cab = [tr("trechos_col_trecho"), tr("trechos_col_defasagem"), tr("trechos_col_correcao"),
           tr("trechos_col_ajuste"), tr("trechos_col_conferencia"),
           tr("trechos_col_quebra_detectada"), tr("trechos_col_deslocamento")]
    selecionados = set(range(len(ops))) if selecionados is None else set(selecionados)
    _, _, niveis_aplicados, saltos = plano_selecionado(
        trechos, ops, selecionados, cortes_ajustados=cortes_ajustados)
    cortes_ajustados = cortes_ajustados or {}
    modos = modos or {}
    linhas = []
    limites = [0.0] + [
        (cortes_ajustados.get(i, x) + niveis_aplicados[i]
         if i in selecionados else x + trechos[i]["nivel"])
        for i, (x, _) in enumerate(ops)
    ] + [dur]
    peso = {"perfeita": 0.0, "excelente": 0.0, "boa": 0.0, "acima": 0.0, "incerta": 0.0, "olho": 0.0}
    incertas = []
    emendas_revisar = []
    for i, tk in enumerate(trechos):
        ini, fim = limites[i], limites[i + 1]
        quando = tr("trechos_faixa").format(a=_tempo(ini), b=_tempo(fim)) if i + 1 < len(trechos) \
            else tr("trechos_ate_fim").format(a=_tempo(ini))
        if i == 0:
            acao = tr("trechos_acao_inicio")
        elif i - 1 not in selecionados:
            acao = tr("trechos_acao_ignorada")
        else:
            x = cortes_ajustados.get(i - 1, ops[i - 1][0])
            g = saltos.get(i - 1, 0.0)
            if abs(g) < 0.0005:
                acao = tr("trechos_acao_sem_ajuste")
            else:
                chave = (("trechos_acao_loop" if modos.get(i - 1) == "loop" else
                          "trechos_acao_silencio" if modos.get(i - 1) == "silencio" else
                          "trechos_acao_auto") if g > 0 else "trechos_acao_corte")
                acao = tr(chave).format(v=format_milliseconds(abs(g) * 1000),
                                        t=_tempo(x + niveis_aplicados[i - 1]))
        ms = tk.get("erro_ms")
        # trecho já escolhido pelo olho: o link diz "Conferido", mas segue clicável
        rotulo = tr("trechos_conferido_link" if "olho" in tk else "trechos_conferir_link")
        link = (f" · <a href='conferir:{i}'>"
                f"{html.escape(rotulo)}</a>") if tk.get("conferir") else ""
        desvio_selecao = abs(tk["nivel"] - niveis_aplicados[i]) * 1000
        if desvio_selecao >= 0.5:
            ajuste = tr("trechos_ajuste_ignorado")
            faixa = ("incerta" if ms is None else "perfeita" if desvio_selecao <= 20
                     else "excelente" if desvio_selecao <= 40 else "boa"
                     if desvio_selecao <= 60 else "acima")
            chave = ("trechos_conferencia_selecao_incerta" if ms is None
                     else "trechos_conferencia_selecao")
            conf_cel = tr(chave).format(
                v=format_milliseconds(desvio_selecao))
            if link:
                conf_cel = (conf_cel, link)
        elif "olho" in tk:
            ajuste, faixa = tr("trechos_ajuste_olho"), "olho"
            conf_cel = (_olho(tk["olho"]), link) if link else _olho(tk["olho"])
        else:
            ajuste = (tr("trechos_ajuste_ignorado") if i > 0 and i - 1 not in selecionados
                      else tr("trechos_ajuste_fino" if tk.get("refinado")
                              else "trechos_ajuste_grosso"))
            conf_cel = _classe_lip(ms)
            if ms is None and link:
                conf_cel = (conf_cel, link)
            faixa = ("incerta" if ms is None else "perfeita" if ms <= 20 else "excelente" if ms <= 40
                     else "boa" if ms <= 60 else "acima")
        if i > 0 and i - 1 in selecionados and "emenda" in tk and "olho" not in tk:
            x = cortes_ajustados.get(i - 1, ops[i - 1][0])
            if not emenda_valida(tk["emenda"], x, saltos.get(i - 1, 0.0), niveis_aplicados[i - 1]):
                if isinstance(conf_cel, tuple):
                    conf_cel = (tr("trechos_emenda_delay_revisar"), conf_cel[1])
                else:
                    conf_cel = tr("trechos_emenda_revisar")
                emendas_revisar.append(_tempo(limites[i]))
        if i > 0 and i - 1 not in selecionados and "nivel_sugerido" in tk:
            conf_cel = tr("trechos_emenda_revisar")
        detectada = tk.get("quebra_detectada") if i > 0 else None
        quebra = f"~{_tempo(detectada + tk.get('inicio_ref', 0.0))}" if detectada is not None else "-"
        deslocamento = "-"
        if (detectada is not None and i - 1 in selecionados
                and abs(saltos.get(i - 1, 0.0)) >= 0.0005):
            delta = limites[i] - detectada
            if abs(delta) < 0.0005:
                deslocamento = tr("trechos_deslocamento_mesmo")
            else:
                chave = "trechos_deslocamento_depois" if delta > 0 else "trechos_deslocamento_antes"
                deslocamento = tr(chave).format(v=format_milliseconds(abs(delta) * 1000))
        linhas.append([quando, f"{format_milliseconds(tk['nivel'] * 1000)} ms", acao, ajuste,
                       conf_cel, quebra, deslocamento])
        peso[faixa] += max(0.0, fim - ini)
        if faixa == "incerta" and (i == 0 or i - 1 in selecionados):
            incertas.append(tr("trechos_faixa").format(a=_tempo(ini), b=_tempo(fim)))
    total = sum(peso.values()) or 1.0
    pct = {k: int(round(v / total * 100)) for k, v in peso.items()}
    partes = [tr(f"trechos_pct_{k}").format(p=pct[k]) for k in ("perfeita", "excelente", "boa", "acima") if pct[k]]
    # resumo curto, em tabela: só a conferência do filme e o que pede ação
    faixas = [("perfeita", tr("trechos_faixa_perfeita")), ("excelente", tr("trechos_faixa_excelente")),
              ("boa", tr("trechos_faixa_boa")), ("acima", tr("trechos_faixa_acima")),
              ("olho", tr("trechos_faixa_olho")), ("incerta", tr("trechos_faixa_incerta"))]
    resumo = [[nome, f"{pct[chave]}%"] for chave, nome in faixas if pct[chave]]
    olhos = sum(1 for tk in trechos if "olho" in tk)
    grossos = {tk.get("grosso", i) for i, tk in enumerate(trechos)}
    refinados = {tk.get("grosso", i) for i, tk in enumerate(trechos) if tk.get("refinado")}
    marcas = {tk.get("grosso", i) for i, tk in enumerate(trechos[:-1])
              if tk.get("capitulo") and i in selecionados}
    aviso = []
    if emendas_revisar:
        aviso.append(tr("trechos_emendas_revisar").format(lista=", ".join(emendas_revisar)))
    ignorados = len(ops) - len(selecionados)
    if ignorados:
        aviso.append(tr("trechos_resumo_ignorados").format(n=ignorados))
        aviso.append(tr("trechos_resumo_selecao_estimada"))
    if olhos:
        aviso.append(tr("trechos_resumo_olho").format(n=olhos))
    if marcas:
        aviso.append(tr("trechos_resumo_capitulo").format(n=len(marcas)))
    if incertas:
        lista = ", ".join(incertas[:3]) + (", …" if len(incertas) > 3 else "")
        aviso.append(tr("trechos_aviso_conferir").format(lista=lista))
    # o resto do detalhe continua só no Log
    detalhe = [tr("trechos_resumo_lip").format(partes=", ".join(partes))] if partes else []
    if incertas:
        detalhe.append(tr("trechos_resumo_incerta").format(
            pct=pct["incerta"], lista=", ".join(incertas[:6]) + (", …" if len(incertas) > 6 else "")))
    detalhe.append(tr("trechos_resumo_refino").format(n=len(refinados), total=len(grossos)))
    from utils.segmented_verification import describe_localization
    localization_details = [describe_localization(tk) for tk in trechos]
    detalhe.extend(localization_details[i] for i,tk in enumerate(trechos) if tk.get("localizacao"))
    titulo = tr("trechos_resultado")
    cab_resumo = [tr("trechos_col_conferencia"), tr("trechos_col_filme")]
    resumo_html = (_tabela_html(cab_resumo, resumo)
                   + ("<br>" + "<br>".join(html.escape(a) for a in aviso) if aviso else ""))
    html_report = f"<b>{html.escape(titulo)}</b><br>{_tabela_html(cab, linhas)}<br><br>" + resumo_html
    log_text = f"{titulo}\n{_tabela_texto(cab, linhas)}\n\n" + "\n".join(detalhe + aviso)
    if incluir_dados:
        return html_report, log_text, {"titulo": titulo, "colunas": cab,
                                       "linhas": linhas, "localization_details":localization_details}
    return html_report, log_text


def sem_saltos(nivel: float) -> str:
    """Análise sem salto nenhum: o Sincronizador (atraso único) já resolve."""
    return tr("trechos_sem_saltos").format(v=format_milliseconds(nivel * 1000))
