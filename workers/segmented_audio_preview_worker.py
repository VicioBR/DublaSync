"""Renderiza apenas a janela confirmada, usando os preenchimentos do motor segmentado."""

from pathlib import Path
import tempfile

from utils.translations import tr
from utils import ffmpeg_tools as ft
from utils import sincronia_trechos as st
from utils.audio_move import audio_move_filter, fill_file_duration, moved_audio, slice_pieces
from utils.process_control import process_cancellation
import numpy as np
from workers.media_preview_worker import _PreviewWorker
from workers.waveform_pcm_worker import render_sample_preview


class SegmentedAudioPreviewWorker(_PreviewWorker):
    def __init__(self, plan, start, end, output_path):
        super().__init__(plan["path"])
        self.plan = plan
        self.start_time = start
        self.end_time = end
        self.output_path = str(output_path)
        self.splice_times = {}
        self.sample_exact = False
        self.prepared_pcm = None

    def _build_preview(self):
        if self.sample_exact:
            preview = render_sample_preview(self)
            if preview is not None:
                return preview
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

    def _generate_fill(self, point, folder, *, moved=False, channels=None):
        plan = self.plan
        after = {"nivel": point["level_after"]}
        if moved:
            after["emenda"] = point.get("fill_section", {})
        path, = st.gerar_preenchimentos(
            plan["reference_path"], plan["reference_index"], plan["reference_start"],
            plan["path"], plan["audio_index"], plan["dubbed_start"],
            [{"nivel": point["level_before"]}, after], [(point["cut"], point["jump"])],
            channels if channels is not None else plan["channels"], plan["sample_rate"],
            str(folder), modos=[point["fill_mode"]], dur_dub=plan["duration"])
        return path

    def _read_sample_fills(self, indices):
        """Materializa o Automático com a escolha e as amostras do motor segmentado."""
        metadata = self._metadata()
        tracks = [stream for stream in metadata["streams"] if stream.get("codec_type") == "audio"]
        channels = int(tracks[self.plan["audio_index"]].get("channels") or 2)
        moved = bool(self.plan.get("audio_moves") or self.plan.get("initial_move_ms"))
        results = {}
        with process_cancellation(lambda: self._cancelled.is_set() or self.isInterruptionRequested()):
            with tempfile.TemporaryDirectory(prefix="fills_", dir=Path(self.output_path).parent) as directory:
                for index in indices:
                    folder = Path(directory) / str(index)
                    folder.mkdir()
                    point = self.plan["transitions"][index]
                    path = self._generate_fill(point, folder, moved=moved, channels=channels)
                    data = None
                    if path is not None:
                        pcm = bytearray()
                        self._execute([
                            metadata["ffmpeg"], "-nostdin", "-v", "error", "-i", path,
                            "-af", "aformat=sample_fmts=fltp:channel_layouts=stereo",
                            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
                        ], consumer=pcm.extend)
                        data = np.frombuffer(pcm, dtype="<i2").reshape(-1, 2)
                    results[index] = data
        return results

    def _command(self, ffmpeg, folder):
        plan = self.plan
        if plan.get("audio_moves") or plan.get("initial_move_ms"):
            return self._moved_command(ffmpeg, folder)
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
                           and transition["fill_mode"] == "auto")
            if right > left or can_shorten:
                if transition is not None:
                    fill_folder = Path(folder) / str(fill_index)
                    fill_folder.mkdir()
                    fill_index += 1
                    path = self._generate_fill(transition, fill_folder)
                    if path is not None:
                        duration = fill_file_duration(path)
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

    def _moved_command(self, ffmpeg, folder):
        durations = dict(self.plan.get("fill_durations", {}))
        plan = dict(self.plan, fill_durations=durations)
        command = [str(ffmpeg), "-y", "-v", "error", "-nostdin", "-i", plan["path"]]
        fills = {}
        prepared = set()

        def prepare_fill(index):
            self._check_cancelled()
            point = plan["transitions"][index]
            fill_folder = Path(folder) / str(index)
            fill_folder.mkdir()
            path = self._generate_fill(point, fill_folder, moved=True)
            if path is not None:
                fills[index] = 1 + len(fills)
                durations[index] = fill_file_duration(path)
                command.extend(["-i", path])
            else:
                durations.pop(index, None)
            prepared.add(index)

        # O comprimento de um Automático longo também afeta o mapa de áudio
        # quando a emenda fica antes da janela de escuta.
        for index, point in enumerate(plan["transitions"]):
            if point["jump"] > st.LOOP_MAX and point["fill_mode"] == "auto":
                prepare_fill(index)
        while True:
            pieces = slice_pieces(moved_audio(plan)[0], self.start_time, self.end_time)
            missing = {piece.fill_index for piece in pieces if piece.kind == "fill"} - prepared
            if not missing:
                break
            for index in sorted(missing):
                prepare_fill(index)
        offset = plan["first_offset"]
        position, cursor = max(0., offset), max(0., -offset)
        for index, point in enumerate(plan["transitions"]):
            start = position + point["cut"] - cursor
            expected = round(max(0., point["jump"]) * plan["sample_rate"]) / plan["sample_rate"]
            position = start + durations.get(index, expected)
            cursor = point["cut"] - min(0., point["jump"])
            if "row" in point:
                self.splice_times[point["row"]] = (start, position)
        graph = audio_move_filter(pieces, plan["audio_index"], fills, plan["sample_rate"],
                                  channels="stereo", timeline_start=self.start_time)
        return command + ["-filter_complex", graph, "-map", "[out]", "-c:a", "pcm_s16le", self.output_path]
