"""Picos de visão geral, separados dos dados de edição de 1 ms."""
import math

import numpy as np

from utils.waveform_memory import PEAK_BYTES_PER_BIN, PEAK_CHUNK_OVERHEAD


def overview_samples(duration, chunk_seconds, budget):
    """Resolução em múltiplos de 1 ms (mínimo 20 ms), dentro do orçamento."""
    count = math.ceil(duration / chunk_seconds)
    available = (budget - count * PEAK_CHUNK_OVERHEAD) // PEAK_BYTES_PER_BIN
    # Cada bloco pode arredondar uma amostra para cima.
    if available <= count:
        return None
    milliseconds = max(20, math.ceil(duration * 1000 / (available - count)))
    return milliseconds * 48


def coarsen(chunk, samples):
    """Agrupa extremos sem alterar a fonte ou interpolar amplitudes."""
    factor = samples // 48
    if abs(chunk['step'] - .001) > 1e-9 or factor <= 1:
        return None
    peaks = chunk['peaks']
    if not len(peaks) or abs(len(peaks) * .001 - (chunk['end'] - chunk['start'])) > .00101:
        return None
    starts = np.arange(0, len(peaks), factor)
    reduced = np.column_stack((np.minimum.reduceat(peaks[:, 0], starts),
                               np.maximum.reduceat(peaks[:, 1], starts)))
    return dict(start=chunk['start'], end=chunk['end'], step=samples / 48000, peaks=reduced)


def overview_gaps(overview, gaps, view=None):
    """Somente bins inteiros nas lacunas; nunca sobrepõe picos confirmados."""
    if not gaps:
        return
    for chunk in overview:
        origin, step = chunk['start'], chunk['step']
        for left, right in gaps:
            if right <= origin or left >= chunk['end']:
                continue
            # Nas bordas da viewport, o pintor já recorta o bin. Não
            # arredonde para fora em fronteiras com dados de maior resolução.
            first = max(0, (math.floor((left - origin) / step + 1e-7)
                            if view is not None and left == view[0] else
                            math.ceil((left - origin) / step - 1e-7)))
            limit = min(right, chunk['end'])
            last = min(len(chunk['peaks']), math.floor((limit - origin) / step + 1e-7))
            if limit == chunk['end']:
                last = len(chunk['peaks'])
            elif view is not None and limit == view[1]:
                last = min(len(chunk['peaks']), math.ceil((limit - origin) / step - 1e-7))
                limit = chunk['end']
            if first < last:
                yield dict(start=origin + first * step, end=min(limit, origin + last * step),
                           step=step, peaks=chunk['peaks'][first:last])
