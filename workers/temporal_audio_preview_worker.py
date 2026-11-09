"""Prepara em segundo plano uma emenda temporal para ouvir no player."""

from pathlib import Path

from utils.translations import tr
from utils import ffmpeg_tools as ft
from utils.temporal_audio_preview import build_temporal_preview_command, temporal_audio_ranges
from workers.media_preview_worker import _PreviewWorker
from workers.temporal_hybrid_correction_worker import TemporalHybridCorrectionWorker


class TemporalAudioPreviewWorker(_PreviewWorker):
    def __init__(self, plan, start, end, output_path):
        super().__init__(plan["path"])
        self.plan = plan
        self.start_time = start
        self.end_time = end
        self.output_path = str(output_path)

    def _build_preview(self):
        ffmpeg = ft.find_ffmpeg_exe()
        if not ffmpeg:
            raise RuntimeError(tr("preview_ffmpeg_missing"))
        ranges = temporal_audio_ranges(self.plan["duration"], self.plan["first_offset"],
                                       self.plan["transitions"])
        command = build_temporal_preview_command(
            ffmpeg, self.file_path, self.plan["audio_index"], ranges,
            self.start_time, self.end_time, self.output_path,
            loop_limit=TemporalHybridCorrectionWorker.LOOP_SOURCE_MAX_DURATION,
            min_loop_duration=TemporalHybridCorrectionWorker.MIN_CHUNK_DURATION,
            sample_rate=self.plan.get("sample_rate", 48000),
        )
        self._execute(command, timeout=max(60., (self.end_time - self.start_time) * .5))
        self._check_cancelled()
        if not Path(self.output_path).is_file() or Path(self.output_path).stat().st_size <= 44:
            raise RuntimeError(tr("preview_audio_error"))
        return {"path": self.output_path, "start": self.start_time, "end": self.end_time}
