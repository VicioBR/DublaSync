"""Prévia local de quadros e waveform, sem alterar a mídia ou os motores de sync.

Os tempos públicos são relativos ao início do contêiner, como a régua do
QMediaPlayer. Internamente os PTS originais são preservados; nenhum passo usa
FPS médio para inferir a posição de um quadro.
"""

from __future__ import annotations

from collections import OrderedDict
from fractions import Fraction
import json
import math
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
from time import monotonic

import numpy as np
from PySide6.QtCore import QThread, Signal
from PySide6.QtGui import QImage

from utils.translations import tr
from utils import ffmpeg_tools as ft
from utils.frame_timecode import stream_frame_rate
from utils.process_control import terminate_process, terminate_process_async
from utils.crash_journal import diagnostic_worker, record_event, worker_context


_METADATA_CACHE: OrderedDict = OrderedDict()
_METADATA_LOCK = threading.Lock()
_SAMPLE_RATE = 48000
_SAMPLES_PER_BIN = 48
_MAX_WINDOW = 60.0


class _Cancelled(Exception):
    pass


class _FrameTimestampLog:
    """Extrai PTS em fluxo, sem depender da cauda limitada do stderr."""

    _PATTERN = re.compile(rb"\bn:\s*(\d+)\s+pts:\s*(-?\d+)\s+pts_time:")
    _MAX_LINE_PREFIX = 1024

    def __init__(self, expected_frames):
        # Um registro extra basta para detectar excesso sem acumular um log
        # inteiro. Linhas longas de SEI/metadados não entram neste buffer.
        self._limit = expected_frames + 1
        self._line = bytearray()
        self.frames = []

    def feed(self, data):
        for part in data.splitlines(keepends=True):
            available = self._MAX_LINE_PREFIX - len(self._line)
            self._line.extend(part[:available])
            if part.endswith((b"\n", b"\r")):
                self.finish()

    def finish(self):
        match = self._PATTERN.search(self._line)
        if match is not None and len(self.frames) < self._limit:
            self.frames.append((int(match[1]), int(match[2])))
        self._line.clear()


def _number(value, default=0.0) -> float:
    try:
        result = float(value)
        return result if math.isfinite(result) else default
    except (TypeError, ValueError):
        return default


def _stream_end(stream: dict, start: float) -> float | None:
    value = _number(stream.get("duration"))
    if value > 0:
        return start + value
    # Matroska normalmente guarda o timestamp final por faixa em uma tag.
    # Com output_ts_offset, DURATION inclui esse offset e não é start+duration.
    text = stream.get("tags", {}).get("DURATION", "")
    try:
        hours, minutes, seconds = text.split(":")
        return int(hours) * 3600 + int(minutes) * 60 + float(seconds)
    except (AttributeError, ValueError):
        return None


class _PreviewWorker(QThread):
    ready = Signal(object)
    failed = Signal(str)

    def __init__(self, file_path: str, parent=None):
        record_event("worker.create.begin", worker=type(self).__name__, worker_id=hex(id(self)),
                     file_path=str(file_path))
        super().__init__(parent)
        self.file_path = str(file_path)
        self.process: subprocess.Popen | None = None
        self._cancelled = threading.Event()
        self._process_lock = threading.Lock()
        record_event("worker.create.end", **worker_context(self))

    def cancel(self) -> None:
        """Pode ser chamado pela interface; nunca espera pelo subprocesso."""
        record_event("worker.cancel", **worker_context(self))
        self._cancelled.set()
        self.requestInterruption()
        with self._process_lock:
            process = self.process
        terminate_process_async(process)

    def _check_cancelled(self) -> None:
        if self._cancelled.is_set() or self.isInterruptionRequested():
            raise _Cancelled()

    @diagnostic_worker("preview.process")
    def _execute(self, command: list[str], *, consumer=None, stderr_consumer=None,
                 limit: int = 8 * 1024 * 1024, timeout: float = 45.0):
        """Drena ambas as pipes com fila limitada e prazo de execução."""
        self._check_cancelled()
        record_event("process.spawn.begin", command=command, timeout=timeout,
                     **worker_context(self))
        process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        with self._process_lock:
            self.process = process
        record_event("process.spawn.end", pid=process.pid, **worker_context(self))
        messages: queue.Queue = queue.Queue(maxsize=8)
        stop = threading.Event()

        def enqueue(item):
            while not stop.is_set():
                try:
                    messages.put(item, timeout=0.1)
                    return
                except queue.Full:
                    pass

        def drain(pipe, name):
            try:
                while not stop.is_set():
                    data = pipe.read(65536)
                    if not data:
                        break
                    enqueue((name, data))
            except (OSError, ValueError):
                pass
            finally:
                enqueue((name, None))

        readers = [threading.Thread(target=drain, args=(pipe, name), daemon=True)
                   for pipe, name in ((process.stdout, "out"), (process.stderr, "err"))]
        for reader in readers:
            reader.start()
        output = bytearray()
        errors = bytearray()
        finished = set()
        deadline = monotonic() + timeout
        try:
            while len(finished) < 2:
                self._check_cancelled()
                if monotonic() >= deadline:
                    raise RuntimeError(tr("preview_read_timeout"))
                try:
                    name, data = messages.get(timeout=0.1)
                except queue.Empty:
                    continue
                if data is None:
                    finished.add(name)
                elif name == "err":
                    if stderr_consumer is not None:
                        stderr_consumer(data)
                    errors.extend(data)
                    if len(errors) > 65536:
                        del errors[:-65536]
                elif consumer is not None:
                    consumer(data)
                else:
                    if len(output) + len(data) > limit:
                        raise RuntimeError(tr("preview_size_limit"))
                    output.extend(data)
            self._check_cancelled()
            code = process.wait(timeout=2.0)
            error_text = errors.decode("utf-8", "replace")
            if code:
                lines = [line for line in error_text.splitlines() if line.strip()]
                detail = "\n".join(lines[-5:])[:1200]
                raise RuntimeError(detail or tr("preview_read_error"))
            return bytes(output), error_text
        finally:
            stop.set()
            terminate_process(process, timeout=0.5)
            for reader in readers:
                reader.join(timeout=0.5)
            # Após encerrar o processo os leitores não permanecem bloqueados.
            if not any(reader.is_alive() for reader in readers):
                process.stdout.close()
                process.stderr.close()
            with self._process_lock:
                if self.process is process:
                    self.process = None
            record_event("process.exit", pid=process.pid, returncode=process.returncode,
                         stderr=errors[-2000:].decode("utf-8", "replace"),
                         cancelled=self._cancelled.is_set(), **worker_context(self))

    def _metadata(self) -> dict:
        self._check_cancelled()
        source = Path(self.file_path)
        stat = source.stat()
        key = (str(source.resolve()), stat.st_mtime_ns, stat.st_size)
        with _METADATA_LOCK:
            cached = _METADATA_CACHE.get(key)
            if cached is not None:
                _METADATA_CACHE.move_to_end(key)
                return cached
        ffmpeg = ft.find_ffmpeg_exe()
        if not ffmpeg:
            raise RuntimeError(tr("preview_ffmpeg_configure"))
        executable = Path(ffmpeg)
        probe = executable.with_name("ffprobe.exe" if executable.suffix.lower() == ".exe" else "ffprobe")
        ffprobe = str(probe) if probe.is_file() else shutil.which("ffprobe")
        if not ffprobe:
            raise RuntimeError(tr("preview_ffprobe_missing"))
        raw, _ = self._execute([
            ffprobe, "-v", "error", "-show_format", "-show_streams", "-show_chapters", "-of", "json",
            self.file_path,
        ], limit=2 * 1024 * 1024)
        metadata = json.loads(raw)
        streams = metadata.get("streams", [])
        format_info = metadata.get("format", {})
        origin = _number(format_info.get("start_time"), float("nan"))
        if not math.isfinite(origin):
            starts = [_number(stream.get("start_time"), float("nan")) for stream in streams]
            origin = min((value for value in starts if math.isfinite(value)), default=0.0)
        duration = _number(format_info.get("duration"))
        timed_streams = [
            stream for stream in streams
            if stream.get("codec_type") in {"audio", "video"}
            and not stream.get("disposition", {}).get("attached_pic")
        ]
        ends = [_stream_end(stream, _number(stream.get("start_time"), origin))
                for stream in timed_streams]
        # Certos MKVs apresentam format.duration como timestamp final absoluto
        # (por exemplo start=7, duration=12 para apenas 5 s de reprodução).
        # Só substituímos a estimativa do contêiner quando TODAS as faixas de
        # áudio/vídeo informam o fim, para uma faixa curta não truncar outra
        # cuja duração ainda é desconhecida.
        if ends and all(end is not None and math.isfinite(end) and end > origin for end in ends):
            duration = max(ends) - origin
        result = {"streams": streams, "chapters": metadata.get("chapters", []), "origin": origin,
                  "duration": duration,
                  "ffmpeg": str(ffmpeg), "ffprobe": ffprobe}
        with _METADATA_LOCK:
            _METADATA_CACHE[key] = result
            _METADATA_CACHE.move_to_end(key)
            while len(_METADATA_CACHE) > 12:
                _METADATA_CACHE.popitem(last=False)
        return result

    @diagnostic_worker("preview.run")
    def run(self) -> None:
        try:
            result = self._preview_result()
            self._check_cancelled()
            self.ready.emit(result)
        except _Cancelled:
            record_event("preview.cancelled", **worker_context(self))
        except Exception as error:
            record_event("preview.failed", error_type=type(error).__name__, error=str(error),
                         **worker_context(self))
            if not self._cancelled.is_set():
                self.failed.emit(str(error))

    def _preview_result(self):
        return self._build_preview()


class ChapterPreviewInfoWorker(_PreviewWorker):
    """Lê apenas os capítulos existentes, na mesma régua de tempo do player."""

    def _build_preview(self):
        metadata = self._metadata()
        origin = metadata["origin"]
        duration = metadata["duration"]
        chapters = {}
        for chapter in metadata.get("chapters", []):
            self._check_cancelled()
            start = _number(chapter.get("start_time"), float("nan")) - origin
            if not math.isfinite(start) or (duration > 0 and start >= duration):
                continue
            end = _number(chapter.get("end_time"), float("nan")) - origin
            if start < 0 and (not math.isfinite(end) or end <= 0):
                continue
            start = max(0.0, start)
            title = chapter.get("tags", {}).get("title", "")
            chapters.setdefault(start, {"time": start, "title": str(title or "").strip()})
        return sorted(chapters.values(), key=lambda chapter: chapter["time"])


class AudioPreviewInfoWorker(_PreviewWorker):
    """Duração navegável e validação da faixa, sem decodificar a mídia."""

    def __init__(self, file_path, audio_index, parent=None):
        super().__init__(file_path, parent)
        self.audio_index = int(audio_index)

    def _build_preview(self) -> dict:
        metadata = self._metadata()
        audio = [stream for stream in metadata["streams"] if stream.get("codec_type") == "audio"]
        if not 0 <= self.audio_index < len(audio):
            raise RuntimeError(tr("preview_dubbing_track_missing"))
        return {"duration": metadata["duration"]}


class FramePreviewWorker(_PreviewWorker):
    """Localiza PTS reais e devolve exatamente a imagem do quadro escolhido.

    direction=0 escolhe o último PTS <= position; -1 e +1 escolhem o PTS
    estritamente anterior/posterior. Guarde o ``time`` completo recebido para
    o próximo passo, sem arredondar para os milissegundos exibidos na tela.
    """

    def __init__(self, file_path: str, position: float, direction: int = 0, parent=None,
                 *, decode_image: bool = True):
        super().__init__(file_path, parent)
        self.position = max(0.0, _number(position))
        self.direction = -1 if direction < 0 else 1 if direction > 0 else 0
        self.decode_image = bool(decode_image)

    def _frames(self, metadata: dict, stream: dict, start: float, end: float) -> list[dict]:
        raw, _ = self._execute([
            metadata["ffprobe"], "-v", "error", "-select_streams", str(stream["index"]),
            "-read_intervals", f"{start:.9f}%{end:.9f}", "-show_frames",
            "-show_entries", "frame=best_effort_timestamp,best_effort_timestamp_time,duration_time,pkt_duration_time",
            "-of", "json", self.file_path,
        ], limit=12 * 1024 * 1024)
        frames = []
        try:
            timebase = Fraction(stream["time_base"])
        except (KeyError, ValueError, ZeroDivisionError):
            timebase = None
        for frame in json.loads(raw).get("frames", []):
            try:
                pts = int(frame["best_effort_timestamp"])
                # *_time do FFprobe é arredondado; PTS * time_base mantém
                # o instante real mesmo para taxas como 24000/1001.
                timestamp = float(pts * timebase) if timebase is not None else float(frame["best_effort_timestamp_time"])
            except (KeyError, ValueError, TypeError):
                continue
            frames.append({"pts": pts, "time": timestamp,
                           "duration": _number(frame.get("duration_time", frame.get("pkt_duration_time")))})
        return sorted({frame["pts"]: frame for frame in frames}.values(), key=lambda item: item["time"])

    @staticmethod
    def _image_size(stream: dict) -> tuple[int, int]:
        width, height = max(1, int(stream.get("width", 1))), max(1, int(stream.get("height", 1)))
        try:
            aspect = float(Fraction(str(stream.get("sample_aspect_ratio", "1:1")).replace(":", "/")))
            aspect = aspect if aspect > 0 else 1.0
        except (ValueError, ZeroDivisionError):
            aspect = 1.0
        displayed_width, displayed_height = width * aspect, float(height)
        rotation = _number(stream.get("tags", {}).get("rotate"))
        for item in stream.get("side_data_list", []):
            if "rotation" in item:
                rotation = _number(item["rotation"])
        if int(round(rotation)) % 180 == 90:
            displayed_width, displayed_height = displayed_height, displayed_width
        scale = min(1.0, 960.0 / displayed_width, 540.0 / displayed_height)
        return max(1, round(displayed_width * scale)), max(1, round(displayed_height * scale))

    @staticmethod
    def _frame_record(frames, index, origin, stream_start, epsilon, video_index,
                      reached_start, reached_end, image=None):
        chosen = frames[index]
        return {
            "time": max(0.0, chosen["time"] - origin), "image": image,
            "first": chosen["time"] <= stream_start + epsilon or reached_start and index == 0,
            "last": reached_end and index == len(frames) - 1,
            "video_index": video_index, "epsilon": epsilon,
            "previous_time": max(0.0, frames[index - 1]["time"] - origin) if index else None,
            "next_time": max(0.0, frames[index + 1]["time"] - origin) if index + 1 < len(frames) else None,
            "frame_index": frames, "index_first": reached_start, "index_last": reached_end,
        }

    def _build_preview(self) -> dict:
        metadata = self._metadata()
        all_videos = [stream for stream in metadata["streams"] if stream.get("codec_type") == "video"]
        videos = [stream for stream in all_videos if not stream.get("disposition", {}).get("attached_pic")]
        if not videos:
            raise RuntimeError(tr("preview_video_track_missing"))
        stream = next((item for item in videos if item.get("disposition", {}).get("default")), videos[0])
        origin = metadata["origin"]
        reference = origin + self.position
        stream_start = _number(stream.get("start_time"), origin)
        try:
            timebase = float(Fraction(stream.get("time_base", "1/1000000")))
        except (ValueError, ZeroDivisionError):
            timebase = 0.000001
        epsilon = max(0.0000001, timebase * 0.2)
        stream_end = _stream_end(stream, stream_start)
        end_of_video = stream_end if stream_end is not None else origin + metadata["duration"]
        has_known_end = end_of_video > stream_start + epsilon
        chosen = None
        found_first = found_last = False
        # Buscas ampliadas são necessárias quando um único quadro dura segundos
        # ou minutos. O índice permanece local e tem prazo/limite de memória.
        for window in (3.0, 15.0, 60.0, 300.0, 600.0):
            self._check_cancelled()
            start = max(min(origin, stream_start), reference - window)
            end = reference + window
            if has_known_end and end_of_video > start:
                end = min(end, end_of_video + max(1.0, epsilon))
            frames = self._frames(metadata, stream, start, max(end, start + 1.0))
            if not frames:
                continue
            if self.direction > 0:
                candidates = [item for item in frames if item["time"] > reference + epsilon]
                chosen = candidates[0] if candidates else None
            elif self.direction < 0:
                candidates = [item for item in frames if item["time"] < reference - epsilon]
                chosen = candidates[-1] if candidates else None
            else:
                candidates = [item for item in frames if item["time"] <= reference + epsilon]
                chosen = candidates[-1] if candidates else None
            reached_start = start <= min(origin, stream_start) + epsilon
            reached_end = has_known_end and end >= end_of_video
            if chosen is None and reached_start and reference <= frames[0]["time"] + epsilon:
                chosen, found_first = frames[0], True
            if chosen is None and reached_end and reference >= frames[-1]["time"] - epsilon:
                chosen, found_last = frames[-1], True
            if chosen is not None:
                found_first = found_first or chosen["time"] <= stream_start + epsilon or (reached_start and chosen["pts"] == frames[0]["pts"])
                found_last = found_last or (reached_end and chosen["pts"] == frames[-1]["pts"])
                break
        if chosen is None:
            raise RuntimeError(tr("preview_frame_not_found"))
        if not self.decode_image:
            result = self._frame_record(frames, frames.index(chosen), origin, stream_start, epsilon,
                                        all_videos.index(stream), reached_start, reached_end)
            result.update(first=found_first, last=found_last,
                          frame_rate=stream_frame_rate(stream),
                          absolute_time=chosen["time"], container_origin=origin,
                          pts=chosen["pts"], display_size=self._image_size(stream))
            return result
        width, height = self._image_size(stream)
        # eq(pts) associa a imagem ao PTS sondado, mesmo com FPS variável.
        seek = max(min(origin, stream_start), chosen["time"] - 1.0)
        # -ss é relativo ao start_time do contêiner, enquanto copyts mantém
        # os PTS absolutos no filtro. Usar seek_timestamp=1 junto à busca
        # precisa pode aplicar o start_time duas vezes em certos demuxers.
        relative_seek = max(0.0, seek - origin)
        timestamps = _FrameTimestampLog(1)
        raw, _ = self._execute([
            metadata["ffmpeg"], "-hide_banner", "-nostdin", "-loglevel", "info", "-copyts",
            "-ss", f"{relative_seek:.9f}", "-t", "4",
            "-threads", "2", "-i", self.file_path, "-map", f"0:{stream['index']}",
            "-an", "-sn", "-dn", "-filter_threads", "1", "-vf",
            f"select=eq(pts\\,{chosen['pts']}),scale={width}:{height}:flags=bilinear,setsar=1,showinfo",
            "-frames:v", "1", "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
            "-f", "rawvideo", "pipe:1",
        ], limit=960 * 540 * 3 + 65536, stderr_consumer=timestamps.feed)
        # showinfo verifica a associação imagem/PTS; nunca retornamos uma
        # imagem aproximada rotulada com o timestamp do quadro solicitado.
        timestamps.finish()
        decoded = next((pts for index, pts in timestamps.frames if index == 0), None)
        if len(raw) != width * height * 3 or decoded != chosen["pts"]:
            raise RuntimeError(tr("preview_frame_decode_error"))
        image = QImage(raw, width, height, width * 3, QImage.Format.Format_RGB888).copy()
        result = self._frame_record(frames, frames.index(chosen), origin, stream_start, epsilon,
                                    all_videos.index(stream), reached_start, reached_end, image)
        result.update(first=found_first, last=found_last,
                      frame_rate=stream_frame_rate(stream), pts=chosen["pts"])
        return result


class ThumbnailPreviewWorker(_PreviewWorker):
    """Extrai uma pequena prévia em uma leitura, sem sondar o índice de quadros.

    A imagem serve para localizar a região do vídeo. A seleção do checkpoint
    continua usando FramePreviewWorker e seus PTS exatos.
    """

    WIDTH = 160
    HEIGHT = 90

    def __init__(self, file_path: str, position: float, parent=None):
        super().__init__(file_path, parent)
        self.position = max(0.0, _number(position))

    @staticmethod
    def _image_size(stream: dict) -> tuple[int, int]:
        width, height = FramePreviewWorker._image_size(stream)
        scale = min(1.0, ThumbnailPreviewWorker.WIDTH / width,
                    ThumbnailPreviewWorker.HEIGHT / height)
        return max(1, round(width * scale)), max(1, round(height * scale))

    def _build_preview(self) -> dict:
        metadata = self._metadata()
        videos = [stream for stream in metadata["streams"]
                  if stream.get("codec_type") == "video"
                  and not stream.get("disposition", {}).get("attached_pic")]
        if not videos:
            raise RuntimeError(tr("preview_video_track_missing"))
        stream = next((item for item in videos if item.get("disposition", {}).get("default")), videos[0])
        width, height = self._image_size(stream)
        end = _stream_end(stream, _number(stream.get("start_time"), metadata["origin"]))
        duration = max(0.0, end - metadata["origin"]) if end is not None else metadata["duration"]
        try:
            rate = float(Fraction(stream.get("avg_frame_rate", "0/1")))
        except (ValueError, ZeroDivisionError):
            rate = 0.0
        margin = max(0.05, 1.0 / rate) if rate > 0 else 0.1
        position = min(self.position, max(0.0, duration - margin)) if duration > 0 else self.position
        # -ss antes de -i usa o índice de busca do contêiner e descarta os
        # quadros até a região pedida, sem executar -show_frames no FFprobe.
        for accurate in (True, False):
            self._check_cancelled()
            command = [metadata["ffmpeg"], "-hide_banner", "-nostdin", "-loglevel", "error",
                       "-ss", f"{position:.9f}"]
            if not accurate:
                # Um quadro VFR longo pode cobrir o fim sem outro PTS depois
                # da busca. Nesse caso aproveita a imagem do ponto de busca.
                command.append("-noaccurate_seek")
            command.extend([
                "-threads", "2", "-i", self.file_path, "-map", f"0:{stream['index']}",
                "-an", "-sn", "-dn", "-filter_threads", "1", "-vf",
                f"scale={width}:{height}:flags=fast_bilinear,setsar=1",
                "-frames:v", "1", "-fps_mode", "passthrough", "-pix_fmt", "rgb24",
                "-f", "rawvideo", "pipe:1",
            ])
            raw, _ = self._execute(command, limit=self.WIDTH * self.HEIGHT * 3 + 65536, timeout=12.0)
            if len(raw) == width * height * 3:
                image = QImage(raw, width, height, width * 3, QImage.Format.Format_RGB888).copy()
                return {"position": self.position, "image": image}
        raise RuntimeError(tr("preview_thumbnail_error"))


class FramePrefetchWorker(FramePreviewWorker):
    """Decodifica uma vizinhança limitada em uma única leitura do vídeo.

    O índice usa os PTS reais. Os quadros que já estão no cache não são
    decodificados outra vez, e as imagens só são entregues após conferir os
    PTS emitidos pelo FFmpeg, inclusive para vídeos com quadros B ou FPS variável.
    """

    BEFORE = 12
    AFTER = 16

    def __init__(self, file_path: str, reference: dict, cached_times=(), parent=None):
        super().__init__(file_path, reference["time"], parent=parent)
        self.reference = reference
        self.cached_times = set(cached_times)
        self._deadline = monotonic() + 20.0

    def _execute(self, command, **kwargs):
        kwargs["timeout"] = min(kwargs.get("timeout", 20.0), max(0.1, self._deadline - monotonic()))
        return super()._execute(command, **kwargs)

    def _build_preview(self):
        metadata = self._metadata()
        all_videos = [stream for stream in metadata["streams"] if stream.get("codec_type") == "video"]
        stream = all_videos[self.reference["video_index"]]
        origin = metadata["origin"]
        position = origin + self.position
        stream_start = _number(stream.get("start_time"), origin)
        epsilon = self.reference.get("epsilon", 1e-7)
        stream_end = _stream_end(stream, stream_start)
        end_of_video = stream_end if stream_end is not None else origin + metadata["duration"]
        known_end = end_of_video > stream_start + epsilon
        frames = self.reference.get("frame_index", [])
        reached_start = self.reference.get("index_first", False)
        reached_end = self.reference.get("index_last", False)

        def center_index():
            return max((i for i, frame in enumerate(frames) if frame["time"] <= position + epsilon), default=0)

        def enough_neighbors():
            if not frames:
                return False
            center = center_index()
            return ((center >= self.BEFORE or reached_start)
                    and (len(frames) - center - 1 >= self.AFTER or reached_end))

        if not enough_neighbors():
            for window in (3.0, 15.0, 60.0, 300.0, 600.0):
                self._check_cancelled()
                start = max(min(origin, stream_start), position - window)
                end = position + window
                if known_end:
                    end = min(end, end_of_video + 1.0)
                candidate = self._frames(metadata, stream, start, max(start + 1.0, end))
                if candidate:
                    frames = candidate
                    reached_start = start <= min(origin, stream_start) + epsilon
                    reached_end = known_end and end >= end_of_video
                if enough_neighbors():
                    break
        if not frames:
            raise RuntimeError(tr("preview_nearby_frames_error"))
        center = center_index()
        indices = range(max(0, center - self.BEFORE), min(len(frames), center + self.AFTER + 1))
        records = [self._frame_record(frames, i, origin, stream_start, epsilon,
                                     all_videos.index(stream), reached_start, reached_end)
                   for i in indices]
        for record in records:
            record["frame_rate"] = stream_frame_rate(stream)
        wanted = [(i, record) for i, record in zip(indices, records) if record["time"] not in self.cached_times]
        if not wanted:
            return {"frames": records}

        width, height = self._image_size(stream)
        frame_bytes = width * height * 3
        pending = bytearray()
        images = []

        def consume(data):
            pending.extend(data)
            while len(pending) >= frame_bytes:
                self._check_cancelled()
                if len(images) >= len(wanted):
                    raise RuntimeError(tr("preview_too_many_frames"))
                pixels = bytes(pending[:frame_bytes])
                del pending[:frame_bytes]
                images.append(QImage(pixels, width, height, width * 3, QImage.Format.Format_RGB888).copy())

        selected_frames = [frames[index] for index, record in wanted]
        timestamps = _FrameTimestampLog(len(selected_frames))
        relative_seek = max(0.0, selected_frames[0]["time"] - origin - 1.0)
        span = selected_frames[-1]["time"] - selected_frames[0]["time"] + 2.0
        selection = "+".join(f"eq(pts\\,{frame['pts']})" for frame in selected_frames)
        self._execute([
            metadata["ffmpeg"], "-hide_banner", "-nostdin", "-loglevel", "info", "-copyts",
            "-ss", f"{relative_seek:.9f}", "-t", f"{span:.9f}", "-threads", "2",
            "-i", self.file_path, "-map", f"0:{stream['index']}", "-an", "-sn", "-dn",
            "-filter_threads", "1", "-vf",
            f"select={selection},scale={width}:{height}:flags=bilinear,setsar=1,showinfo",
            "-frames:v", str(len(selected_frames)), "-fps_mode", "passthrough",
            "-pix_fmt", "rgb24", "-f", "rawvideo", "pipe:1",
        ], consumer=consume, stderr_consumer=timestamps.feed)
        timestamps.finish()
        decoded_pts = [pts for index, pts in timestamps.frames]
        if pending or len(images) != len(wanted) or decoded_pts != [frame["pts"] for frame in selected_frames]:
            raise RuntimeError(tr("preview_frame_timestamps_error"))
        for (_, record), image in zip(wanted, images):
            record["image"] = image
        return {"frames": records}


class _WaveformWorker(_PreviewWorker):
    peak_cache_key = None
    peak_stage = Signal(str)

    def _preview_result(self):
        if self.peak_cache_key is None:
            self.peak_stage.emit("wave_generating")
            return super()._preview_result()
        from workers.waveform_peak_cache import cached_peaks

        interval = (self.region_start, self.region_start + self.duration,
                    self.samples_per_bin / _SAMPLE_RATE)
        return cached_peaks(self.peak_cache_key, self._build_preview, self._check_cancelled,
                            interval=interval, on_stage=self.peak_stage.emit)


class _PeakAccumulator:
    """Reduz PCM em fluxo, sem guardar o áudio decodificado completo."""

    def __init__(self, channels: int, duration: float, samples_per_bin: int):
        self.channels = channels
        self.samples_per_bin = samples_per_bin
        self.sample_limit = max(1, round(duration * _SAMPLE_RATE))
        self.count = 0
        self.remainder = b""
        bins = math.ceil(self.sample_limit / samples_per_bin)
        self.peaks = np.empty((bins, 2), dtype=np.float32)
        self.peaks[:, 0] = np.inf
        self.peaks[:, 1] = -np.inf

    def feed(self, data: bytes):
        data = self.remainder + data
        frame_bytes = 4 * self.channels
        usable = len(data) // frame_bytes * frame_bytes
        self.remainder = data[usable:]
        remaining = self.sample_limit - self.count
        if not usable or remaining <= 0:
            return
        samples = np.frombuffer(data, dtype="<f4", count=usable // 4).reshape(-1, self.channels)
        samples = samples[:remaining]
        samples = np.nan_to_num(samples, copy=True, nan=0.0, posinf=1.0, neginf=-1.0)
        size = self.samples_per_bin
        first_bin, offset = divmod(self.count, size)
        starts = np.r_[0, np.arange(size - offset, len(samples), size)]
        target = self.peaks[first_bin:first_bin + len(starts)]
        # Mantém os extremos de TODOS os canais; uma mixagem mono poderia
        # cancelar completamente canais de polaridades opostas.
        minima = np.minimum.reduceat(samples.min(axis=1), starts)
        maxima = np.maximum.reduceat(samples.max(axis=1), starts)
        np.minimum(target[:, 0], minima, out=target[:, 0])
        np.maximum(target[:, 1], maxima, out=target[:, 1])
        self.count += len(samples)

    def result(self) -> np.ndarray:
        self.peaks[~np.isfinite(self.peaks)] = 0.0
        np.clip(self.peaks, -1.0, 1.0, out=self.peaks)
        return self.peaks


class WaveformPreviewWorker(_WaveformWorker):
    """Waveform de uma região de até 60 s; audio_index é o ordinal 0:a:N."""

    keep_window = False

    def __init__(self, file_path: str, audio_index: int, start: float, duration: float, parent=None,
                 *, clip_to_audio=False, samples_per_bin=_SAMPLES_PER_BIN):
        super().__init__(file_path, parent)
        self.audio_index = int(audio_index)
        self.region_start = max(0.0, _number(start))
        self.duration = min(_MAX_WINDOW, max(0.001, _number(duration, 0.001)))
        self.clip_to_audio = clip_to_audio
        self.samples_per_bin = samples_per_bin

    def _build_preview(self) -> dict:
        metadata = self._metadata()
        audio = [stream for stream in metadata["streams"] if stream.get("codec_type") == "audio"]
        if not 0 <= self.audio_index < len(audio):
            raise RuntimeError(tr("preview_reference_track_missing"))
        stream = audio[self.audio_index]
        channels = max(1, int(stream.get("channels", 1)))
        if channels > 64:
            raise RuntimeError(tr("preview_channel_limit"))
        start = self.region_start
        duration = self.duration
        if self.clip_to_audio:
            origin = metadata["origin"]
            stream_start = _number(stream.get("start_time"), origin)
            stream_end = _stream_end(stream, stream_start)
            end = start + duration if stream_end is None else min(start + duration, stream_end - origin)
            start = max(start, stream_start - origin)
            duration = end - start
        window_duration = duration
        if metadata["duration"] > 0:
            duration = min(duration, max(0.0, metadata["duration"] - start))
        step = self.samples_per_bin / _SAMPLE_RATE
        if duration <= 0:
            if self.keep_window:
                return {"start": start, "end": start + window_duration, "step": step,
                        "peaks": np.zeros((math.ceil(window_duration / step), 2), dtype=np.float32)}
            return {"start": start, "end": start, "peaks": np.zeros((0, 2), dtype=np.float32), "step": step}
        accumulator = _PeakAccumulator(channels, duration, self.samples_per_bin)
        absolute_start = metadata["origin"] + start
        absolute_end = absolute_start + duration
        seek = max(metadata["origin"], absolute_start - 1.0)
        # Preserve o deslocamento temporal da faixa, inclusive silêncio inicial
        # e lacunas. asetpts subtrai a região escolhida, e não STARTPTS, que
        # apagaria o atraso do áudio em relação ao vídeo.
        filters = (
            f"atrim=start={absolute_start:.9f}:end={absolute_end:.9f},"
            f"asetpts=PTS-({absolute_start:.9f})/TB,"
            f"aresample={_SAMPLE_RATE}:async=1:first_pts=0,"
            f"{'apad,' if not self.clip_to_audio else ''}atrim=duration={duration:.9f}"
        )
        self._execute([
            metadata["ffmpeg"], "-hide_banner", "-nostdin", "-loglevel", "error", "-copyts",
            "-ss", f"{max(0.0, seek - metadata['origin']):.9f}",
            "-t", f"{absolute_end - seek + 1.0:.9f}", "-threads", "2", "-i", self.file_path,
            "-map", f"0:a:{self.audio_index}", "-vn", "-sn", "-dn", "-filter_threads", "1",
            "-af", filters, "-ac", str(channels), "-ar", str(_SAMPLE_RATE),
            "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1",
        ], consumer=accumulator.feed, timeout=90.0)
        peaks = accumulator.result()
        if self.clip_to_audio:
            duration = min(duration, accumulator.count / _SAMPLE_RATE)
            peaks = peaks[:math.ceil(duration / step)]
        elif self.keep_window and window_duration > duration:
            peaks = np.pad(peaks, ((0, max(0, math.ceil(window_duration / step) - len(peaks))), (0, 0)))
            duration = window_duration
        return {"start": start, "end": start + duration, "peaks": peaks, "step": step}


class AlignedWaveformPreviewWorker(WaveformPreviewWorker):
    """Áudio da dublagem na régua do vídeo, incluindo silêncio fora do arquivo."""

    def __init__(self, file_path, audio_index, start, duration, offset, parent=None,
                 *, samples_per_bin=_SAMPLES_PER_BIN):
        super().__init__(file_path, audio_index, start, duration, parent, samples_per_bin=samples_per_bin)
        self.offset = float(offset)
        self.rendered_wave_info = None

    def _metadata(self):
        if self.rendered_wave_info is None:
            return super()._metadata()
        channels, duration = self.rendered_wave_info
        ffmpeg = ft.find_ffmpeg_exe()
        if not ffmpeg:
            raise RuntimeError(tr("preview_ffmpeg_configure"))
        return {"streams": [{"codec_type": "audio", "channels": channels}],
                "origin": 0., "duration": duration, "ffmpeg": str(ffmpeg)}

    def _build_preview(self) -> dict:
        start, duration = self.region_start, self.duration
        metadata = self._metadata()
        step = self.samples_per_bin / _SAMPLE_RATE
        peaks = np.zeros((math.ceil(duration / step), 2), dtype=np.float32)
        source_start = max(0.0, start - self.offset)
        source_end = start - self.offset + duration
        if metadata["duration"] > 0:
            source_end = min(source_end, metadata["duration"])
        if source_end > source_start:
            self.region_start, self.duration = source_start, source_end - source_start
            try:
                chunk = super()._build_preview()
            finally:
                self.region_start, self.duration = start, duration
            first = max(0, round((source_start + self.offset - start) / step))
            count = min(len(chunk["peaks"]), max(0, len(peaks) - first))
            peaks[first:first + count] = chunk["peaks"][:count]
        return {"start": start, "end": start + duration, "peaks": peaks, "step": step}
