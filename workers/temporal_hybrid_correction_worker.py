"""Worker da correção temporal híbrida de áudio."""

import os
import subprocess
import tempfile
from pathlib import Path

from PySide6.QtCore import QThread, Signal

from utils.translations import tr
from utils.audio_encoding import encoder_options, output_params
from utils.process_control import process_creationflags, run_cancellable, terminate_process_async
from utils.export_errors import export_disk_full
from utils.media_commands import build_audio_concat_command, write_concat_list
from utils.output_files import commit_output_file, remove_output_file, validate_media_output, working_output_path
from workers.audio_sync_worker import AudioSyncCancelled
from utils.crash_journal import diagnostic_worker
class TemporalHybridCorrectionWorker(QThread):
    """Aplica quebras pontuais sem recodificar a dublagem inteira.

    As partes distantes de uma quebra são copiadas para o formato elementar do
    codec. Apenas uma pequena janela ao redor dela é decodificada/recodificada.
    Os trechos elementares são unidos antes do encapsulamento final.
    """

    progress = Signal(str, float)
    finished = Signal(str)
    error = Signal(str)
    diagnostic = Signal(str)
    export_audio_only = True

    WINDOW_RADIUS = 1.5
    MIN_CHUNK_DURATION = 0.015
    LOOP_SOURCE_MAX_DURATION = 1.5

    def __init__(self, input_path, audio_index, audio_duration, first_offset,
                 transitions, output_path, props, strategy):
        super().__init__()
        self.input_path = input_path
        self.audio_index = int(audio_index or 0)
        self.audio_duration = float(audio_duration)
        self.first_offset = float(first_offset)
        self.transitions = list(transitions)
        self.final_output_path = output_path
        self.output_path = str(working_output_path(output_path))
        self.props = dict(props)
        self.strategy = dict(strategy)
        self.elem_ext = self.strategy["elem_ext"]
        self._cancelled = False
        self.process = None

    def cancel(self):
        self._cancelled = True
        if self.process:
            terminate_process_async(self.process)

    @staticmethod
    def _creationflags():
        return process_creationflags()

    def _check_cancelled(self):
        if self._cancelled:
            raise AudioSyncCancelled()

    def _run_command(self, cmd, text, percent):
        self._check_cancelled()
        self.progress.emit(text, max(0.0, min(99.0, float(percent))))
        try:
            process = run_cancellable(
                cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=self._creationflags(),
                cancel_check=lambda: self._cancelled,
                on_started=lambda process: setattr(self, "process", process),
            )
            output = process.stdout
        except InterruptedError:
            raise AudioSyncCancelled() from None
        except FileNotFoundError as e:
            raise RuntimeError(str(e))
        finally:
            self.process = None
        self._check_cancelled()
        if process is None or process.returncode != 0:
            target = cmd[-1]
            disk_full = export_disk_full(
                path=target, temporary=os.fspath(target) != os.fspath(self.output_path), process=process, ffmpeg=True)
            if disk_full is not None:
                raise disk_full
            detail = (output or "").strip()[-2000:]
            raise RuntimeError(detail or tr("hybrid_process_error"))

    def _encoder_args(self):
        encoder = self.strategy["encoder"]
        return ["-c:a", encoder] + encoder_options(encoder, self.props) + output_params(self.props)

    def _copy_chunk(self, directory, number, start, end, percent):
        if end is not None and end - start < self.MIN_CHUNK_DURATION:
            return None
        path = os.path.join(directory, f"copy_{number:03d}{self.elem_ext}")
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{max(0.0, start):.6f}",
            "-i", self.input_path,
        ]
        if end is not None:
            cmd += ["-t", f"{max(0.0, end - start):.6f}"]
        cmd += [
            "-map", f"0:a:{self.audio_index}",
            "-vn", "-sn", "-dn", "-map_metadata", "-1",
            "-c:a", "copy", path
        ]
        self._run_command(cmd, tr("hybrid_progress_copy"), percent)
        return path

    def _silence_chunk(self, directory, number, duration, percent):
        if duration < self.MIN_CHUNK_DURATION:
            return None
        path = os.path.join(directory, f"silence_{number:03d}{self.elem_ext}")
        sample_rate = self.props.get("sample_rate", "48000")
        layout = self.props.get("layout", "stereo")
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-f", "lavfi", "-i", f"anullsrc=r={sample_rate}:cl={layout}",
            "-t", f"{duration:.6f}",
        ] + self._encoder_args() + [path]
        self._run_command(cmd, tr("hybrid_progress_silence"), percent)
        return path

    def _window_chunk(self, directory, number, start, end, operation, percent):
        """Recodifica a única janela que contém uma emenda de sincronia."""
        path = os.path.join(directory, f"window_{number:03d}{self.elem_ext}")
        duration = max(0.0, end - start)
        read_duration = duration
        low = operation["low"] - start
        high = operation["high"] - start
        jump = operation["jump"]
        fill_mode = operation.get("fill_mode", "silence")
        if low < 0 or high > duration or high < low:
            raise RuntimeError(tr("hybrid_window_invalid"))

        # Em saltos positivos, a pessoa escolhe entre silêncio (padrão) e
        # repetir o trecho imediatamente posterior ao corte. Em negativos, a
        # faixa entre low/high é removida e não há tempo a preencher.
        if jump > 0 and fill_mode == "loop":
            loop_duration = min(float(jump), self.LOOP_SOURCE_MAX_DURATION,
                                self.audio_duration - operation["high"])
            if loop_duration < self.MIN_CHUNK_DURATION:
                raise RuntimeError(tr("hybrid_loop_source_short"))
            sample_rate = self.props.get("sample_rate", 48000)
            try:
                loop_samples = max(1, int(round(loop_duration * float(sample_rate))))
            except (TypeError, ValueError):
                loop_samples = max(1, int(round(loop_duration * 48000)))
            loop_start = high
            loop_end = loop_start + loop_duration
            # Checkpoints próximos podem encurtar a janela preservada. Ler o
            # restante da fonte do loop mantém o mesmo trecho usado na prévia;
            # o áudio normal continua limitado à duração original da janela.
            read_duration = max(duration, loop_end)
            filter_complex = (
                "[0:a]asetpts=PTS-STARTPTS,asplit=3[p][l][q];"
                f"[p]atrim=start=0:end={low:.6f},asetpts=PTS-STARTPTS[a];"
                f"[l]atrim=start={loop_start:.6f}:end={loop_end:.6f},asetpts=PTS-STARTPTS,"
                f"aloop=loop=-1:size={loop_samples},atrim=start=0:end={jump:.6f},"
                "asetpts=PTS-STARTPTS[loop];"
                f"[q]atrim=start={high:.6f}:end={duration:.6f},asetpts=PTS-STARTPTS[b];"
                "[a][loop][b]concat=n=3:v=0:a=1[out]"
            )
            progress_text = tr("hybrid_progress_loop")
        else:
            post_filter = ""
            if jump > 0:
                post_filter = f",adelay=delays={int(round(jump * 1000))}:all=1"
            filter_complex = (
                "[0:a]asetpts=PTS-STARTPTS,asplit=2[p][q];"
                f"[p]atrim=start=0:end={low:.6f},asetpts=PTS-STARTPTS[a];"
                f"[q]atrim=start={high:.6f}:end={duration:.6f},asetpts=PTS-STARTPTS"
                f"{post_filter}[b];"
                "[a][b]concat=n=2:v=0:a=1[out]"
            )
            progress_text = tr("hybrid_progress_recode")
        cmd = [
            "ffmpeg", "-y", "-v", "error",
            "-ss", f"{start:.6f}", "-t", f"{read_duration:.6f}",
            "-i", self.input_path,
            "-filter_complex", filter_complex,
            "-map", "[out]", "-vn", "-sn", "-dn",
        ] + self._encoder_args() + [path]
        self._run_command(cmd, progress_text, percent)
        return path

    def _build_operations(self, source_start):
        operations = []
        previous_end = source_start
        for transition in self.transitions:
            jump = float(transition["jump"])
            cut = float(transition["cut"])
            if jump > 0:
                low = high = cut
            else:
                low, high = cut + jump, cut
            if low <= previous_end + self.MIN_CHUNK_DURATION or high >= self.audio_duration:
                raise RuntimeError(tr("hybrid_breaks_invalid"))
            fill_mode = "loop" if jump > 0 and transition.get("fill_mode") == "loop" else "silence"
            operations.append({
                "low": low,
                "high": high,
                "jump": jump,
                "fill_mode": fill_mode,
            })
            previous_end = high
        return operations

    def _build_windows(self, operations, source_start):
        starts = [max(source_start, op["low"] - self.WINDOW_RADIUS) for op in operations]
        ends = [min(self.audio_duration, op["high"] + self.WINDOW_RADIUS) for op in operations]
        for i in range(len(operations) - 1):
            # Janelas próximas são encurtadas até o meio do trecho preservado.
            # Se as operações se sobrepõem, o fallback integral preserva a
            # correção sem arriscar uma emenda incorreta.
            if operations[i]["high"] > operations[i + 1]["low"]:
                raise RuntimeError(tr("hybrid_breaks_too_close"))
            seam = (operations[i]["high"] + operations[i + 1]["low"]) / 2.0
            ends[i] = min(ends[i], seam)
            starts[i + 1] = max(starts[i + 1], seam)
        for op, start, end in zip(operations, starts, ends):
            if start > op["low"] or end < op["high"] or end - start < self.MIN_CHUNK_DURATION:
                raise RuntimeError(tr("hybrid_window_too_short"))
        return list(zip(starts, ends))

    def _concatenate(self, pieces, directory, percent):
        list_path = os.path.join(directory, "parts.txt")
        write_concat_list(list_path, pieces)
        needs_remux = Path(self.output_path).suffix.lower() != self.elem_ext
        joined_path = (
            os.path.join(directory, f"joined{self.elem_ext}")
            if needs_remux else self.output_path
        )
        cmd = build_audio_concat_command(list_path, joined_path, metadata_source="-1", quiet=True)
        self._run_command(cmd, tr("hybrid_progress_join"), percent)
        if needs_remux:
            self._run_command([
                "ffmpeg", "-y", "-v", "error",
                "-i", joined_path,
                "-map", "0:a:0", "-vn", "-sn", "-dn", "-map_metadata", "-1",
                "-c:a", "copy", self.output_path,
            ], tr("hybrid_progress_remux"), 99.0)

    @diagnostic_worker("correction.temporal")
    def run(self):
        preparing_temporary, directory = False, None
        try:
            source_start = abs(self.first_offset) if self.first_offset < 0 else 0.0
            if source_start >= self.audio_duration - self.MIN_CHUNK_DURATION:
                raise RuntimeError(tr("hybrid_initial_offset_too_large"))
            operations = self._build_operations(source_start)
            windows = self._build_windows(operations, source_start)
            total_steps = 2 * len(operations) + 3
            step = 0

            preparing_temporary = True
            with tempfile.TemporaryDirectory(prefix="dublasync_temporal_") as directory:
                pieces = []
                number = 0
                if self.first_offset > 0:
                    step += 1
                    silence = self._silence_chunk(
                        directory, number, self.first_offset, step * 95.0 / total_steps
                    )
                    number += 1
                    if silence:
                        pieces.append(silence)

                cursor = source_start
                for operation, (window_start, window_end) in zip(operations, windows):
                    step += 1
                    copied = self._copy_chunk(
                        directory, number, cursor, window_start, step * 95.0 / total_steps
                    )
                    number += 1
                    if copied:
                        pieces.append(copied)
                    step += 1
                    pieces.append(self._window_chunk(
                        directory, number, window_start, window_end, operation,
                        step * 95.0 / total_steps
                    ))
                    number += 1
                    cursor = window_end

                step += 1
                copied = self._copy_chunk(
                    directory, number, cursor, None, step * 95.0 / total_steps
                )
                if copied:
                    pieces.append(copied)
                if not pieces:
                    raise RuntimeError(tr("hybrid_no_audio_generated"))
                preparing_temporary = False
                self._concatenate(pieces, directory, 99.0)

            self.progress.emit(tr("hybrid_progress_done"), 100.0)
            validate_media_output(self.output_path, tr("hybrid_output_invalid"),
                                  required_streams={"audio": 1}, cancel_check=lambda: self._cancelled)
            self._check_cancelled()
            commit_output_file(self.output_path, self.final_output_path,
                               tr("hybrid_output_invalid"), protected_sources=[self.input_path])
            self.finished.emit(self.final_output_path)
        except AudioSyncCancelled:
            remove_output_file(self.output_path)
            self.error.emit(tr("op_cancelada_usuario"))
        except Exception as e:
            remove_output_file(self.output_path)
            if self._cancelled:
                self.error.emit(tr("op_cancelada_usuario"))
                return
            disk_full = export_disk_full(e, path=directory if preparing_temporary else self.final_output_path,
                                         temporary=preparing_temporary)
            if disk_full is not None:
                self.diagnostic.emit(f"[TEMPORAL] Falha de armazenamento - {disk_full}")
                self.error.emit(disk_full.notice(audio_only=self.export_audio_only))
            else:
                self.error.emit(str(e))


# ====================== DIÁLOGOS ======================
