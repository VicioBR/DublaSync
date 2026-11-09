"""Índice local de PTS para a prévia MPV, sem abrir um decodificador por quadro.

As regiões guardadas contêm somente timestamps reais devolvidos pelo FFprobe.
Uma região nunca é fundida com outra: isso preserva lacunas ainda não sondadas.
O cache é compartilhado entre buscas e limitado por quantidade de quadros.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
from fractions import Fraction
import os
from pathlib import Path
import threading

from workers.media_preview_worker import FramePreviewWorker, _number, _stream_end


_INDEX_CACHE: OrderedDict = OrderedDict()
_INDEX_LOCK = threading.Lock()
_MAX_SOURCES = 12
_MAX_REGIONS = 12
_MAX_CACHED_FRAMES = 60000
_PROBE_MARGIN = 3.0


@dataclass(frozen=True)
class _FrameRegion:
    # Tuplas imutáveis impedem que o consumidor de frame_index altere o cache.
    frames: tuple[tuple[int, float, float], ...]
    at_start: bool
    at_end: bool

    def covers(self, start: float, end: float, epsilon: float) -> bool:
        return ((self.at_start or start >= self.frames[0][1] - epsilon)
                and (self.at_end or end <= self.frames[-1][1] + epsilon))

    def records(self) -> list[dict]:
        return [{"pts": pts, "time": timestamp, "duration": duration}
                for pts, timestamp, duration in self.frames]


def _stream_bounds(metadata: dict, stream: dict) -> tuple[float, float, float, float]:
    origin = metadata["origin"]
    stream_start = _number(stream.get("start_time"), origin)
    try:
        timebase = float(Fraction(stream.get("time_base", "1/1000000")))
    except (ValueError, ZeroDivisionError):
        timebase = 0.000001
    epsilon = max(0.0000001, timebase * 0.2)
    stream_end = _stream_end(stream, stream_start)
    end = stream_end if stream_end is not None else origin + metadata["duration"]
    return min(origin, stream_start), stream_start, end, epsilon


class MpvFrameInfoWorker(FramePreviewWorker):
    """Escolhe o PTS exato; a biblioteca MPV permanece responsável pela imagem.

    Interface e sinais iguais a FramePreviewWorker. O resultado acrescenta
    absolute_time, container_origin e pts; image é sempre None.
    """

    def __init__(self, file_path: str, position: float, direction: int = 0, parent=None):
        super().__init__(file_path, position, direction, parent, decode_image=False)

    def _cache_key(self, metadata: dict, stream: dict) -> tuple:
        source = Path(self.file_path)
        stat = source.stat()
        # Inclui ctime para substituições que preservam tamanho e mtime.
        return (os.path.normcase(str(source.resolve())), stat.st_mtime_ns,
                stat.st_ctime_ns, stat.st_size, stream["index"],
                stream.get("time_base"), metadata["origin"], metadata["duration"],
                stream.get("start_time"), stream.get("duration"),
                stream.get("tags", {}).get("DURATION"), metadata["ffprobe"])

    def _frames(self, metadata: dict, stream: dict, start: float, end: float) -> list[dict]:
        self._check_cancelled()
        key = self._cache_key(metadata, stream)
        floor, stream_start, stream_end, epsilon = _stream_bounds(metadata, stream)
        with _INDEX_LOCK:
            regions = _INDEX_CACHE.get(key, [])
            for region in reversed(regions):
                if region.covers(start, end, epsilon):
                    _INDEX_CACHE.move_to_end(key)
                    return region.records()

        # A margem cria vizinhança reutilizável durante o arraste, sem inferir
        # timestamps por FPS. A busca do quadro mantém as janelas originais.
        probe_start = max(floor, start - _PROBE_MARGIN)
        probe_end = end + _PROBE_MARGIN
        known_end = stream_end > stream_start + epsilon
        if known_end:
            probe_end = min(probe_end, stream_end + max(1.0, epsilon))
        probe_end = max(probe_end, probe_start + 1.0)
        frames = super()._frames(metadata, stream, probe_start, probe_end)
        self._check_cancelled()
        if not frames or len(frames) > _MAX_CACHED_FRAMES:
            return frames

        first, last = frames[0], frames[-1]
        # Nas bordas, o intervalo pedido não basta para afirmar cobertura.
        # O início precisa coincidir com o primeiro PTS conhecido da faixa;
        # o último quadro precisa alcançar o fim por sua duração real.
        at_start = probe_start <= floor + epsilon and first["time"] <= stream_start + epsilon
        at_end = (known_end and probe_end >= stream_end
                  and last["duration"] > 0
                  and last["time"] + last["duration"] >= stream_end - epsilon)
        region = _FrameRegion(
            tuple((frame["pts"], frame["time"], frame["duration"]) for frame in frames),
            at_start, at_end,
        )
        # Uma substituição durante a sondagem não deve povoar a versão antiga.
        if self._cache_key(metadata, stream) != key:
            return frames
        with _INDEX_LOCK:
            # Descarta revisões antigas do mesmo arquivo, preservando outros
            # streams da revisão atual e mídias ainda presentes no cache.
            for previous_key in list(_INDEX_CACHE):
                if previous_key[0] == key[0] and previous_key[1:4] != key[1:4]:
                    del _INDEX_CACHE[previous_key]
            regions = _INDEX_CACHE.setdefault(key, [])
            regions.append(region)
            del regions[:-_MAX_REGIONS]
            _INDEX_CACHE.move_to_end(key)
            while (len(_INDEX_CACHE) > _MAX_SOURCES
                   or sum(len(item.frames) for items in _INDEX_CACHE.values() for item in items)
                   > _MAX_CACHED_FRAMES):
                _INDEX_CACHE.popitem(last=False)
        return frames
