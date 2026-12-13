"""Envelope de qualquer região do plano completo, sem depender da escuta local."""

from copy import deepcopy
import math
from pathlib import Path
import tempfile
import threading
import wave

import numpy as np
from utils.audio_move import moved_audio, piece_duration
from utils.crash_journal import diagnostic_span, worker_context
from utils.translations import tr
from utils.waveform_pcm import pcm_peaks

from workers.media_preview_worker import (
    AlignedWaveformPreviewWorker, _PreviewWorker, _WaveformWorker, _SAMPLE_RATE, _SAMPLES_PER_BIN,
)


class AdjustedWaveformPreviewWorker(_WaveformWorker):
    """Reutiliza o motor escolhido para renderizar e ler somente um bloco visível."""

    def __init__(self, plan, renderer_class, start, duration, *, samples_per_bin=_SAMPLES_PER_BIN,
                 sample_exact=False, prepared_pcm=None):
        super().__init__(plan["path"])
        self.plan = deepcopy(plan)
        self.renderer_class = renderer_class
        self.region_start = float(start)
        self.duration = float(duration)
        self.samples_per_bin = samples_per_bin
        self._child = None
        self._child_lock = threading.Lock()
        self._renderer = None
        self._waveform_reader = None
        self._prepared_pcm = prepared_pcm if sample_exact else None
        total = self.plan["duration"] + self.plan["first_offset"] + sum(
            transition["jump"] for transition in self.plan["transitions"])
        if self.plan.get("audio_moves"):
            total = piece_duration(moved_audio(self.plan)[0])
        self._render_end = min(self.region_start + self.duration, total)
        if self._render_end > self.region_start:
            # Estes QThreads só fornecem métodos síncronos; nunca são iniciados.
            # Crie e retenha ambos na thread dona, antes de start(), para não
            # construir/destruir objetos Qt em _build_preview. O caminho do
            # temporário é definido apenas durante a leitura ou um cache miss.
            self._renderer = renderer_class(self.plan, self.region_start, self._render_end, "")
            if sample_exact:
                self._renderer.sample_exact = True
                self._renderer.prepared_pcm = prepared_pcm
            if isinstance(self._renderer, _PreviewWorker):
                self._renderer.setParent(self)
            self._waveform_reader = AlignedWaveformPreviewWorker(
                "", 0, self.region_start, self.duration, self.region_start, parent=self,
                samples_per_bin=self.samples_per_bin)

    def cancel(self):
        super().cancel()
        with self._child_lock:
            child = self._child
        if child is not None:
            child.cancel()

    def _read(self, worker):
        with self._child_lock:
            self._child = worker
        try:
            self._check_cancelled()
            with diagnostic_span("waveform.read", **worker_context(worker)):
                result = worker._build_preview()
            self._check_cancelled()
            return result
        finally:
            with self._child_lock:
                self._child = None

    def _build_preview(self):
        start, end = self.region_start, self.region_start + self.duration
        step = self.samples_per_bin / _SAMPLE_RATE
        if self._render_end <= start:
            self._check_cancelled()
            return {"start": start, "end": end, "step": step,
                    "peaks": np.zeros((math.ceil(self.duration / step), 2), dtype=np.float32)}
        if self._prepared_pcm is not None:
            self._check_cancelled()
            data = self._prepared_pcm.render_pcm(self.plan, start, self._render_end)
            if data is not None:
                return self._native_pcm_peaks(data, start, end, self._prepared_pcm.rate)
        # O arquivo de escuta pode cobrir só o checkpoint. Este temporário
        # pertence exclusivamente ao bloco da waveform e é sempre removido.
        with tempfile.TemporaryDirectory(prefix="dublasync_wave_preview_") as directory:
            path = Path(directory) / "region.wav"
            self._renderer.output_path = str(path)
            self._waveform_reader.file_path = str(path)
            rendered = self._read(self._renderer)
            chunk = self._read_rendered_wave(path, start, end, step,
                                             native_rate=rendered.get("native_pcm_rate"))
            if "splice_times" in rendered:
                chunk["splice_times"] = rendered["splice_times"]
            return chunk

    def _read_rendered_wave(self, path, start, end, step, *, native_rate=None):
        try:
            audio = wave.open(str(path), "rb")
        except (wave.Error, EOFError):
            return self._read(self._waveform_reader)
        with audio:
            channels = audio.getnchannels()
            rate = audio.getframerate()
            if native_rate == rate and audio.getsampwidth() == 2:
                frames = round(end * rate) - round(start * rate)
                data = np.frombuffer(audio.readframes(frames), dtype="<i2").reshape(-1, channels)
                return self._native_pcm_peaks(data, start, end, rate)
            if rate == _SAMPLE_RATE and audio.getsampwidth() == 2:
                peaks = self._pcm_extrema(audio, channels)
                return {"start": start, "end": end, "step": step, "peaks": peaks}
            # A origem do WAV temporário é zero. Mantenha o resampler e os
            # filtros do FFmpeg quando a taxa da faixa é diferente de 48 kHz.
            self._waveform_reader.rendered_wave_info = (channels, audio.getnframes() / rate)
        return self._read(self._waveform_reader)

    def _native_pcm_peaks(self, data, start, end, rate):
        frames = round(end * rate) - round(start * rate)
        if len(data) < frames:
            data = np.pad(data, ((0, frames - len(data)), (0, 0)))
        self._check_cancelled()
        result = pcm_peaks(data, start, end, rate, self.samples_per_bin)
        self._check_cancelled()
        return result

    def _pcm_extrema(self, audio, channels):
        size = self.samples_per_bin
        limit = min(audio.getnframes(), round(self.duration * _SAMPLE_RATE))
        peaks = np.zeros((math.ceil(self.duration / (size / _SAMPLE_RATE)), 2), dtype=np.float32)
        for first in range(0, limit, size * 2048):
            self._check_cancelled()
            count = min(limit - first, size * 2048)
            samples = np.frombuffer(audio.readframes(count), dtype="<i2")
            if len(samples) != count * channels:
                raise ValueError(tr("preview_audio_error"))
            indices = np.arange(0, count, size) * channels
            target = peaks[first // size:first // size + len(indices)]
            target[:, 0] = np.minimum.reduceat(samples, indices)
            target[:, 1] = np.maximum.reduceat(samples, indices)
        self._check_cancelled()
        peaks /= 32768
        return peaks
