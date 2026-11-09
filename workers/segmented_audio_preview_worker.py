"""Renderiza apenas a janela confirmada, usando os preenchimentos do motor segmentado."""

from pathlib import Path
import tempfile
import wave

from utils.translations import tr
from utils import ffmpeg_tools as ft
from utils import sincronia_trechos as st
from utils.process_control import process_cancellation
from workers.media_preview_worker import _PreviewWorker


class SegmentedAudioPreviewWorker(_PreviewWorker):
    def __init__(self, plan, start, end, output_path):
        super().__init__(plan["path"])
        self.plan = plan
        self.start_time = start
        self.end_time = end
        self.output_path = str(output_path)
        self.splice_times = {}

    def _build_preview(self):
        ffmpeg = ft.find_ffmpeg_exe()
        if not ffmpeg:
            raise RuntimeError(tr("preview_ffmpeg_missing"))
        self._check_cancelled()
        streams = [stream for stream in self._metadata()["streams"] if stream.get("codec_type") == "audio"]
        stream = streams[self.plan["audio_index"]]
        self.plan = dict(self.plan, sample_rate=int(stream.get("sample_rate") or 48000),
                         channels=int(stream.get("channels") or 2))
        # Os helpers do motor já propagam este cancelamento aos subprocessos.
        with process_cancellation(lambda: self._cancelled.is_set() or self.isInterruptionRequested()):
            with tempfile.TemporaryDirectory(prefix="fills_", dir=Path(self.output_path).parent) as folder:
                command = self._command(ffmpeg, folder)
                self._execute(command, timeout=max(60., (self.end_time - self.start_time) * .5))
        self._check_cancelled()
        if not Path(self.output_path).is_file() or Path(self.output_path).stat().st_size <= 44:
            raise RuntimeError(tr("preview_audio_error"))
        return {"path": self.output_path, "start": self.start_time, "end": self.end_time,
                "splice_times": self.splice_times}

    def _command(self, ffmpeg, folder):
        plan = self.plan
        command = [str(ffmpeg), "-y", "-v", "error", "-nostdin"]
        filters, labels = [], []
        position = 0.0
        fill_index = 0
        rate = plan["sample_rate"]

        def piece(duration, path=None, source_start=0.0, audio_index=0):
            index = len(labels)
            if path is None:
                command.extend(["-f", "lavfi", "-t", f"{duration:.9f}", "-i",
                                f"anullsrc=r={rate}:cl=stereo"])
            else:
                command.extend(["-ss", f"{source_start:.9f}", "-t", f"{duration:.9f}", "-i", str(path)])
            label = f"[p{index}]"
            filters.append(f"[{index}:a:{audio_index}]asetpts=PTS-STARTPTS,"
                           f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo,"
                           f"atrim=duration={duration:.9f},asetpts=PTS-STARTPTS{label}")
            labels.append(label)

        def audio(start, end):
            nonlocal position
            duration = end - start
            if duration < -1e-9:
                raise ValueError(tr("preview_segment_interval_invalid"))
            left, right = max(position, self.start_time), min(position + duration, self.end_time)
            if right > left:
                piece(right - left, plan["path"], start + left - position + plan["dubbed_start"], plan["audio_index"])
            position += duration

        def fill(duration, transition=None):
            nonlocal position, fill_index
            left, right = max(position, self.start_time), min(position + duration, self.end_time)
            path = None
            # A prévia acompanha também a duração real do ambiente gerado pelo
            # motor automático, sem mudar sua montagem ou seu limite existente.
            can_shorten = (transition is not None and duration > st.LOOP_MAX
                           and (transition["fill_mode"] == "auto"
                                or transition["fill_mode"] == "loop" and not transition["manual_loop_right"]))
            if right > left or can_shorten:
                if transition is not None:
                    fill_folder = Path(folder) / str(fill_index)
                    fill_folder.mkdir()
                    fill_index += 1
                    sections = [{"nivel": transition["level_before"]},
                                {"nivel": transition["level_after"],
                                 "manual_loop_right": transition["manual_loop_right"]}]
                    paths = st.gerar_preenchimentos(
                        plan["reference_path"], plan["reference_index"], plan["reference_start"],
                        plan["path"], plan["audio_index"], plan["dubbed_start"], sections,
                        [(transition["cut"], transition["jump"])], plan["channels"], rate,
                        str(fill_folder), modos=[transition["fill_mode"]], dur_dub=plan["duration"])
                    path = paths[0]
                    if path is not None:
                        with wave.open(path, "rb") as audio_file:
                            duration = audio_file.getnframes() / audio_file.getframerate()
                        left, right = max(position, self.start_time), min(position + duration, self.end_time)
            if right > left:
                piece(right - left, path, left - position)
            position += duration

        offset = plan["first_offset"]
        cursor = max(0.0, -offset)
        if offset > 0:
            fill(offset)
        for transition in plan["transitions"]:
            if position >= self.end_time:
                break
            self._check_cancelled()
            audio(cursor, transition["cut"])
            start = position
            if transition["jump"] > 0:
                fill(transition["jump"], transition)
            if "row" in transition:
                self.splice_times[transition["row"]] = (start, position)
            cursor = transition["cut"] - min(0.0, transition["jump"])
        if position < self.end_time:
            audio(cursor, plan["duration"])
        if not labels:
            raise ValueError(tr("preview_audio_unavailable"))
        filters.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]")
        command.extend(["-filter_complex", ";".join(filters), "-map", "[out]", "-vn", "-sn", "-dn",
                        "-c:a", "pcm_s16le", self.output_path])
        return command
