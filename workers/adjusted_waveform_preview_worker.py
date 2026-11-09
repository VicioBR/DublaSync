"""Envelope de qualquer região do plano completo, sem depender da escuta local."""

from copy import deepcopy
import math
from pathlib import Path
import tempfile
import threading

import numpy as np

from workers.media_preview_worker import (
    AlignedWaveformPreviewWorker, _PreviewWorker, _SAMPLE_RATE, _SAMPLES_PER_BIN,
)


class AdjustedWaveformPreviewWorker(_PreviewWorker):
    """Reutiliza o motor escolhido para renderizar e ler somente um bloco visível."""

    def __init__(self, plan, renderer_class, start, duration):
        super().__init__(plan["path"])
        self.plan = deepcopy(plan)
        self.renderer_class = renderer_class
        self.region_start = float(start)
        self.duration = float(duration)
        self._child = None
        self._child_lock = threading.Lock()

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
            result = worker._build_preview()
            self._check_cancelled()
            return result
        finally:
            with self._child_lock:
                self._child = None

    def _build_preview(self):
        start, end = self.region_start, self.region_start + self.duration
        total = self.plan["duration"] + self.plan["first_offset"] + sum(
            transition["jump"] for transition in self.plan["transitions"])
        step = _SAMPLES_PER_BIN / _SAMPLE_RATE
        if min(end, total) <= start:
            self._check_cancelled()
            return {"start": start, "end": end, "step": step,
                    "peaks": np.zeros((math.ceil(self.duration / step), 2), dtype=np.float32)}
        # O arquivo de escuta pode cobrir só o checkpoint. Este temporário
        # pertence exclusivamente ao bloco da waveform e é sempre removido.
        with tempfile.TemporaryDirectory(prefix="dublasync_wave_preview_") as directory:
            path = Path(directory) / "region.wav"
            rendered = self._read(self.renderer_class(self.plan, start, min(end, total), path))
            chunk = self._read(AlignedWaveformPreviewWorker(
                str(path), 0, start, self.duration, start))
            if "splice_times" in rendered:
                chunk["splice_times"] = rendered["splice_times"]
            return chunk
