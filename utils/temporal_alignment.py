"""Evidência acústica complementar; não escolhe nem modifica offsets."""

import math

# Cada âncora deve ter pelo menos uma janela de 8 s com semelhança absoluta
# (PCM normalizado ou dinâmica de energia) no deslocamento escolhido pelo FFT.
# Exige evidência em duas âncoras separadas, não duas tentativas do mesmo trecho.
BLOCK_SECONDS = 8.0
MIN_SEPARATION_SECONDS = 30.0
MIN_PCM_SIMILARITY = 0.08
MIN_ENVELOPE_SIMILARITY = 0.35


def temporal_cut_is_valid(cut, jump, previous_cut, duration):
    """Check both source edges against the preceding operation and end guard."""
    return previous_cut + .5 + max(0., -jump) < cut < duration - .5


def correlation_window_available(start, length, media_duration, minimum_seconds):
    """Verifica somente limites conhecidos, com a precisão do comando FFmpeg.

    Uma janela parcialmente disponível continua válida se puder conter o
    mínimo de PCM exigido. Não encurta, desloca ou preenche janelas. Duração
    desconhecida não é evidência de falta de PCM: o leitor decide nesse caso.
    Erros reais de extração não são capturados por esta verificação.
    """
    start = float(f"{start:.3f}")
    length = float(f"{length:.3f}")
    if not math.isfinite(start) or not math.isfinite(length) or start < 0 or length < minimum_seconds:
        return False
    if isinstance(media_duration, (int, float)) and math.isfinite(media_duration) and media_duration > 0:
        return start <= media_duration - minimum_seconds
    return True


def distributed_support(windows_by_anchor):
    """Dois conjuntos distintos de âncoras com janelas afastadas no tempo."""
    earlier = []
    for windows in windows_by_anchor:
        if any(abs(current - previous) >= MIN_SEPARATION_SECONDS
               for current in windows for previous in earlier):
            return True
        earlier.extend(windows)
    return False


def acoustic_support_windows(reference, target, lag, rate, start_ref, cancel_check=None):
    """Confirma apenas a região sobreposta no lag já selecionado pelo motor.

    Usa os mesmos PCM mono já lidos, sem FFmpeg adicional. A envoltória de
    energia complementa a semelhança de amostras quando as vozes diferem.
    Não busca outro lag nem altera a correlação original. Ignora silêncio e
    sobreposição curta; retorna os inícios das janelas com evidência.
    """
    import numpy as np

    def similarity(a, b):
        a = a - a.mean()
        b = b - b.mean()
        aa = float(np.sum(a * a, dtype=np.float64))
        bb = float(np.sum(b * b, dtype=np.float64))
        if aa <= 0 or bb <= 0:
            return 0.0
        return float(np.sum(a * b, dtype=np.float64)) / (aa * bb) ** 0.5

    ri, ti = max(0, int(lag)), max(0, -int(lag))
    overlap = min(len(reference) - ri, len(target) - ti)
    frame = max(1, round(rate * 0.05))
    block = frame * round(BLOCK_SECONDS * rate / frame)
    windows = []
    for index in range(0, overlap - block + 1, block):
        if cancel_check is not None and cancel_check():
            raise InterruptedError("Análise cancelada.")
        a = reference[ri + index:ri + index + block]
        b = target[ti + index:ti + index + block]
        if min(float(np.sqrt(np.mean(a * a))), float(np.sqrt(np.mean(b * b)))) < 0.004:
            continue
        pcm = abs(similarity(a, b))
        # Log RMS de quadros de 50 ms reduz a influência do ganho e da voz.
        ea = np.log(np.sqrt(np.mean(a.reshape(-1, frame) ** 2, axis=1)) + 1e-5)
        eb = np.log(np.sqrt(np.mean(b.reshape(-1, frame) ** 2, axis=1)) + 1e-5)
        envelope = (similarity(ea, eb) if min(float(ea.std()), float(eb.std())) >= 0.08 else 0.)
        if pcm >= MIN_PCM_SIMILARITY or envelope >= MIN_ENVELOPE_SIMILARITY:
            windows.append(float(start_ref) + (ri + index) / rate)
    return tuple(windows)
