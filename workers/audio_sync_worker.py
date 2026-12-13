"""Worker responsável por aplicar offsets de sincronização em faixas de áudio."""

import json
import os
import subprocess
import tempfile
import threading
from pathlib import Path
from statistics import median

from PySide6.QtCore import QThread, Signal

from utils.audio_sync_texts import _as_tr
from utils.number_format import format_milliseconds
from utils.core_logic import get_ffmpeg_audio_encoders
from utils.audio_encoding import (
    AUDIO_COPY_RULES, copy_strategy, encoder_options, frame_normative,
    normalize_audio_props, output_extension, output_params, pcm_encoder, reencode_output,
)
from utils.translations import tr
from utils.process_control import process_creationflags, run_cancellable, run_streaming, terminate_process_async
from utils.ffmpeg_tools import run_ffmpeg_subprocess
from utils.media_commands import build_audio_concat_command, build_audio_copy_command, write_concat_list
from utils.output_files import commit_output_file, remove_output_file, validate_media_output, working_output_path
class AudioSyncCancelled(Exception):
    pass


class AudioSyncWorker(QThread):
    progress = Signal(str, float)
    log = Signal(str)
    finished = Signal(str)
    error = Signal(str)
    request_recode = Signal(object)
    request_output_path = Signal(str)

    COPY_RULES = AUDIO_COPY_RULES

    def __init__(self, input_path: str, audio_index: int, offset_ms: float, output_path: str):
        super().__init__()
        self.input_path = input_path
        self.audio_index = int(audio_index or 0)
        self.offset_ms = float(offset_ms)
        self.final_output_path = output_path
        self._requested_output_path = os.path.normcase(os.path.abspath(output_path))
        self.protected_sources = ()
        self.output_path = str(working_output_path(output_path, label="audiosync"))
        self._committed = False
        self._cancelled = False
        self._recode_event = threading.Event()
        self._recode_allowed = False
        self._output_path_event = threading.Event()
        self._selected_output_path = None
        self.process = None
        self.reencode_status = _as_tr("status_sem_recode", "SEM recodificação (stream copy)")
        self.last_props = {}

    # ============================ INFRA ============================
    def cancel(self):
        self._cancelled = True
        self._recode_event.set()
        self._output_path_event.set()
        if self.process:
            terminate_process_async(self.process)

    def allow_recode(self, allowed: bool):
        self._recode_allowed = bool(allowed)
        self._recode_event.set()

    def select_output_path(self, path: str | None):
        self._selected_output_path = path
        self._output_path_event.set()

    def _check_cancelled(self):
        if self._cancelled:
            raise AudioSyncCancelled()

    @staticmethod
    def _creationflags():
        return process_creationflags()

    @staticmethod
    def _run_static(cmd, timeout=30):
        return run_ffmpeg_subprocess(cmd, timeout=timeout, check=False)

    @staticmethod
    def _obter_encoders():
        try:
            return get_ffmpeg_audio_encoders()
        except Exception:
            return set()

    def _add_hide(self, cmd):
        if not cmd:
            return cmd
        nome = os.path.basename(str(cmd[0])).lower()
        if nome in ("ffmpeg", "ffmpeg.exe"):
            return [cmd[0], "-hide_banner", "-loglevel", "error"] + cmd[1:]
        return cmd

    def _add_progress(self, cmd):
        if not cmd:
            return cmd
        nome = os.path.basename(str(cmd[0])).lower()
        if nome in ("ffmpeg", "ffmpeg.exe"):
            return [cmd[0], "-hide_banner", "-loglevel", "error", "-progress", "pipe:1", "-nostats"] + cmd[1:]
        return cmd

    def _run_short(self, cmd, timeout=120):
        self._check_cancelled()
        cmd = self._add_hide(cmd)
        try:
            result = run_cancellable(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout, creationflags=self._creationflags(),
                cancel_check=lambda: self._cancelled,
                on_started=lambda process: setattr(self, "process", process),
            )
        except InterruptedError:
            raise AudioSyncCancelled() from None
        except subprocess.TimeoutExpired:
            raise RuntimeError(tr("audio_ffmpeg_timeout")) from None
        except FileNotFoundError as e:
            raise RuntimeError(str(e))
        finally:
            self.process = None
        self._check_cancelled()
        if result.returncode != 0:
            err = (result.stderr or result.stdout or "").strip()
            return result.returncode, err[-2000:]
        return 0, ""

    def _run_progress(self, cmd, total_ms, stage):
        self._check_cancelled()
        cmd = self._add_progress(cmd)
        atual_ms = 0.0

        def on_line(line):
            nonlocal atual_ms
            line = line.strip()
            if line.startswith(("out_time_us=", "out_time_ms=")):
                try:
                    atual_ms = float(line.split("=", 1)[1]) / 1000.0
                except Exception:
                    pass
            elif line.startswith("progress="):
                if total_ms and total_ms > 0:
                    pct = min(100.0, atual_ms / total_ms * 100.0)
                    self.progress.emit(f"{stage}    {pct:5.1f}%", pct)
                else:
                    self.progress.emit(stage, 0.0)

        try:
            result = run_streaming(
                cmd, on_line, cancel_check=lambda: self._cancelled,
                on_started=lambda process: setattr(self, "process", process),
                creationflags=self._creationflags(),
            )
        except InterruptedError:
            raise AudioSyncCancelled() from None
        except FileNotFoundError as e:
            raise RuntimeError(str(e))
        finally:
            self.process = None
        self._check_cancelled()
        if result.returncode != 0:
            return result.returncode, result.stdout[-2000:]
        return 0, ""

    def _ask_recode(self, info: dict) -> bool:
        self._check_cancelled()
        self._recode_event.clear()
        self._recode_allowed = False
        self._check_cancelled()
        self.request_recode.emit(info)
        self._recode_event.wait()
        self._check_cancelled()
        return bool(self._recode_allowed)

    def _adjust_output_path(self, ext: str) -> str:
        base, _ = os.path.splitext(self.output_path)
        new_path = f"{base}{ext}"
        final_base, _ = os.path.splitext(self.final_output_path)
        self.final_output_path = f"{final_base}{ext}"
        if new_path != self.output_path:
            self.log.emit(tr("audio_output_extension").format(value0=ext))
            self.output_path = new_path
        return self.output_path

    def _commit_output(self) -> str:
        self._check_cancelled()
        output = validate_media_output(self.output_path, tr("audio_output_invalid"),
                                       required_streams={"audio": 1}, cancel_check=lambda: self._cancelled)
        changed = os.path.normcase(os.path.abspath(self.final_output_path)) != self._requested_output_path
        if changed and os.path.exists(self.final_output_path):
            self._output_path_event.clear()
            self._selected_output_path = None
            self._check_cancelled()
            self.request_output_path.emit(self.final_output_path)
            self._output_path_event.wait()
            self._check_cancelled()
            if not self._selected_output_path:
                raise AudioSyncCancelled()
            self.final_output_path = self._selected_output_path
        self._check_cancelled()
        commit_output_file(output, self.final_output_path, tr("audio_output_invalid"),
                           protected_sources=(self.input_path, *self.protected_sources))
        self._committed = True
        return self.final_output_path

    # ============================ PROPS ============================
    @staticmethod
    def _frame_normativo(props):
        return frame_normative(props)

    @staticmethod
    def _frame_pacotes(arquivo, audio_index):
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", f"a:{audio_index}",
            "-show_packets",
            "-show_entries", "packet=duration_time",
            "-read_intervals", "%+#30",
            "-of", "json",
            arquivo
        ]
        try:
            r = AudioSyncWorker._run_static(cmd, timeout=20)
            if r.returncode != 0:
                return None
            data = json.loads(r.stdout)
            valores = []
            for p in data.get("packets", []):
                try:
                    dt = float(p.get("duration_time"))
                except Exception:
                    continue
                if 0.0005 <= dt <= 1.0:
                    valores.append(dt * 1000.0)
            if not valores:
                return None
            return median(valores) if len(valores) >= 3 else valores[0]
        except Exception:
            return None

    @staticmethod
    def _info_frame(arquivo, audio_index, props):
        codec = props.get("codec_name", "")
        samples_norm, ms_norm = AudioSyncWorker._frame_normativo(props)
        ms_pacotes = AudioSyncWorker._frame_pacotes(arquivo, audio_index)
        try:
            sr = int(props.get("sample_rate", 0))
        except Exception:
            sr = 0
        if codec.startswith("pcm_") and ms_norm:
            return ms_norm, "normativa (1 amostra)", samples_norm
        if ms_pacotes:
            usar_medido = codec in ("eac3", "aac", "opus", "vorbis", "flac", "dts")
            if not usar_medido and ms_norm and abs(ms_pacotes - ms_norm) > max(0.15 * ms_norm, 0.5):
                usar_medido = True
            if usar_medido:
                samples = int(round(ms_pacotes * sr / 1000.0)) if sr > 0 else None
                return ms_pacotes, "medida nos pacotes", samples
        if ms_norm:
            return ms_norm, "normativa do codec", samples_norm
        if ms_pacotes:
            samples = int(round(ms_pacotes * sr / 1000.0)) if sr > 0 else None
            return ms_pacotes, "medida nos pacotes", samples
        return None, None, None

    @staticmethod
    def _probe_props(arquivo, audio_index):
        cmd = [
            "ffprobe",
            "-v", "error",
            "-select_streams", f"a:{audio_index}",
            "-show_entries",
            "stream=codec_name,profile,sample_rate,channels,channel_layout,bit_rate,sample_fmt,bits_per_raw_sample:stream_tags:format=format_name,duration",
            "-of", "json",
            arquivo
        ]
        try:
            r = AudioSyncWorker._run_static(cmd, timeout=30)
        except Exception:
            return None
        if r.returncode != 0:
            return None
        try:
            dados = json.loads(r.stdout)
        except Exception:
            return None
        streams = dados.get("streams") or []
        if not streams:
            return None
        s = streams[0]
        fmt = dados.get("format") or {}
        props = normalize_audio_props({**s, "format_name": fmt.get("format_name", "")}, arquivo)
        props["arquivo"] = arquivo
        frame_ms, frame_fonte, frame_samples = AudioSyncWorker._info_frame(arquivo, audio_index, props)
        props.update(
            frame_ms=frame_ms,
            frame_fonte=frame_fonte,
            frame_samples=frame_samples
        )
        return props

    @staticmethod
    def _duracao_ms(arquivo):
        cmd = [
            "ffprobe",
            "-v", "error",
            "-show_entries", "format=duration",
            "-of", "default=noprint_wrappers=1:nokey=1",
            arquivo
        ]
        try:
            r = AudioSyncWorker._run_static(cmd, timeout=20)
            return float(r.stdout.strip()) * 1000.0
        except Exception:
            return None

    @staticmethod
    def get_output_extension(input_path: str, audio_index: int) -> str:
        props = AudioSyncWorker._probe_props(input_path, audio_index)
        if not props:
            return ".wav"
        # Escolher o nome da saída não exige codificação: offset zero ou corte
        # por cópia continuam possíveis mesmo sem encoder/bitrate disponíveis.
        return output_extension(props)

    # ============================ REGRAS ============================
    @staticmethod
    def _opcoes_encoder(encoder, props):
        return encoder_options(encoder, props)

    @staticmethod
    def _params_saida(props):
        return output_params(props)

    @staticmethod
    def _encoder_pcm_para(props):
        return pcm_encoder(props)

    @staticmethod
    def _calcular_frames(offset_ms, frame_ms):
        if frame_ms is None or frame_ms <= 0:
            return 0, abs(offset_ms), 0.0
        frames = int(abs(offset_ms) / frame_ms)
        duracao = frames * frame_ms
        resto = abs(offset_ms) - duracao
        return frames, duracao, resto

    @staticmethod
    def _extensao_saida_para_codec(props):
        return output_extension(props)

    @staticmethod
    def _estrategia_copy(props, encoders):
        return copy_strategy(props, encoders)

    @staticmethod
    def _saida_reencode(props, encoders):
        return reencode_output(props, encoders)

    # ============================ OPERAÇÕES ============================
    def _copy_stream(self, entrada, saida, audio_index):
        self._check_cancelled()
        cmd = build_audio_copy_command(entrada, saida, audio_index)
        code, err = self._run_short(cmd)
        if code == 0:
            return True
        self.log.emit(tr("audio_copy_error").format(value0=err))
        return False

    def _concatenate(self, arquivos, saida):
        self._check_cancelled()
        fd, lista = tempfile.mkstemp(suffix=".txt")
        os.close(fd)
        try:
            write_concat_list(lista, arquivos)
            cmd = build_audio_concat_command(lista, saida)
            code, err = self._run_short(cmd)
            if code == 0:
                return True
            self.log.emit(tr("audio_concat_copy_error").format(value0=err))
            return False
        finally:
            try:
                os.unlink(lista)
            except Exception:
                pass

    def _processar_positivo_copy(self, props, strat, encoders, offset_ms):
        self._check_cancelled()
        elem_ext = strat["elem_ext"]
        out_ext = strat["out_ext"]
        frame_ms = props.get("frame_ms")
        expected_ms = offset_ms
        if strat["frame_method"] == "frames" and frame_ms is not None:
            frames, dur_ef, resto = self._calcular_frames(offset_ms, frame_ms)
            self.log.emit(tr("audio_requested_offset").format(value0=format_milliseconds(offset_ms, 3, True)))
            self.log.emit(tr("audio_frame_duration").format(value0=format_milliseconds(frame_ms, 3)))
            self.log.emit(tr("audio_frames_used").format(value0=frames))
            self.log.emit(tr("audio_sync_applied").format(value0=format_milliseconds(dur_ef, 3, True)))
            self.log.emit(tr("audio_remaining_precision").format(value0=format_milliseconds(resto, 3)))
            if frames <= 0:
                self.log.emit(tr("audio_small_offset_copy"))
                return self._copy_stream(self.input_path, self.output_path, self.audio_index)
            silence_args = ["-frames:a", str(frames)]
            expected_ms = dur_ef
        else:
            if frame_ms is not None:
                frames, dur_ef, resto = self._calcular_frames(offset_ms, frame_ms)
                self.log.emit(tr("audio_requested_offset").format(value0=format_milliseconds(offset_ms, 3, True)))
                self.log.emit(tr("audio_frame_duration").format(value0=format_milliseconds(frame_ms, 3)))
                self.log.emit(tr("audio_sync_applied").format(value0=format_milliseconds(dur_ef, 3, True)))
                self.log.emit(tr("audio_remaining_precision").format(value0=format_milliseconds(resto, 3)))
                if frames <= 0:
                    self.log.emit(tr("audio_small_unit_copy"))
                    return self._copy_stream(self.input_path, self.output_path, self.audio_index)
                expected_ms = dur_ef
            else:
                self.log.emit(tr("audio_requested_offset").format(value0=format_milliseconds(offset_ms, 3, True)))
                expected_ms = offset_ms
            if expected_ms <= 0:
                self.log.emit(tr("audio_small_effective_copy"))
                return self._copy_stream(self.input_path, self.output_path, self.audio_index)
            silence_args = ["-t", f"{expected_ms / 1000.0:.6f}"]
        temp_dir = tempfile.mkdtemp()
        try:
            if strat["raw_input"]:
                base_elem = self.input_path
            else:
                base_elem = os.path.join(temp_dir, f"base{elem_ext}")
                self.log.emit(tr("audio_extract_stream_copy").format(value0=elem_ext))
                if not self._copy_stream(self.input_path, base_elem, self.audio_index):
                    return False
            silencio = os.path.join(temp_dir, f"silencio{elem_ext}")
            src = f"anullsrc=r={props['sample_rate']}:cl={props['layout']}"
            opts = self._opcoes_encoder(strat["encoder"], props)
            cmd = [
                "ffmpeg", "-y",
                "-f", "lavfi",
                "-i", src
            ] + silence_args + ["-c:a", strat["encoder"]] + opts + self._params_saida(props) + [silencio]
            code, err = self._run_short(cmd)
            if code != 0:
                self.log.emit(tr("audio_silence_error").format(value0=err))
                return False
            need_remux = Path(self.output_path).suffix.lower() != elem_ext
            alvo = os.path.join(temp_dir, f"sync{elem_ext}") if need_remux else self.output_path
            self.log.emit(tr("audio_log_elementary_sync"))
            if not self._concatenate([silencio, base_elem], alvo):
                return False
            if need_remux:
                self.log.emit(tr("audio_log_mux").format(value0=out_ext))
                if not self._copy_stream(alvo, self.output_path, 0):
                    return False
            return True
        finally:
            try:
                for f in os.listdir(temp_dir):
                    os.unlink(os.path.join(temp_dir, f))
                os.rmdir(temp_dir)
            except Exception:
                pass

    def _executar_positivo_reencode(self, props, offset_ms, codec, ext_saida, opts):
        self._check_cancelled()
        saida = self._adjust_output_path(ext_saida)
        input_ms = self._duracao_ms(self.input_path)
        delay_ms = int(round(offset_ms))
        silence_s = offset_ms / 1000.0
        total_adelay = input_ms + delay_ms if input_ms is not None else None
        total_concat = input_ms + offset_ms if input_ms is not None else None
        if total_adelay is not None and total_adelay <= 0:
            total_adelay = None
        if total_concat is not None and total_concat <= 0:
            total_concat = None
        sr = props.get("sample_rate", "48000")
        layout = props.get("layout", "stereo")
        channels = max(1, int(props.get("channels", 2)))
        af = "adelay=" + "|".join([str(delay_ms)] * channels)
        filter_complex = (
            f"[0:a]aformat=sample_rates={sr}:channel_layouts={layout}[s];"
            f"[1:a:{self.audio_index}]aformat=sample_rates={sr}:channel_layouts={layout}[a];"
            f"[s][a]concat=n=2:v=0:a=1[out]"
        )

        def montar(codec_alvo, opts_alvo, saida_alvo, usar_concat):
            if usar_concat:
                return [
                    "ffmpeg", "-y",
                    "-f", "lavfi",
                    "-t", f"{silence_s:.6f}",
                    "-i", f"anullsrc=r={sr}:cl={layout}",
                    "-i", self.input_path,
                    "-filter_complex", filter_complex,
                    "-map", "[out]",
                    "-vn", "-sn", "-dn",
                    "-c:a", codec_alvo
                ] + opts_alvo + self._params_saida(props) + [saida_alvo]
            return [
                "ffmpeg", "-y",
                "-i", self.input_path,
                "-map", f"0:a:{self.audio_index}",
                "-vn", "-sn", "-dn",
                "-af", af,
                "-c:a", codec_alvo
            ] + opts_alvo + self._params_saida(props) + [saida_alvo]

        if delay_ms > 0:
            self.log.emit(tr("audio_recode_adelay_log"))
            cmd = montar(codec, opts, saida, False)
            code, err = self._run_progress(cmd, total_adelay, "Recodificando com adelay")
            if code == 0:
                self.reencode_status = _as_tr("status_com_recode", "COM recodificação (codec: {codec})").format(codec=codec)
                self.log.emit(_as_tr("concluido_com_recode", "[ÁUDIO] Processo concluído COM recodificação (codec: {codec}).").format(codec=codec))
                return True
            self.log.emit(tr("audio_adelay_fallback").format(value0=err))
        else:
            self.log.emit(tr("audio_small_adelay_concat"))
        cmd2 = montar(codec, opts, saida, True)
        code2, err2 = self._run_progress(cmd2, total_concat, "Recodificando com concat filter")
        if code2 == 0:
            self.reencode_status = _as_tr("status_com_recode", "COM recodificação (codec: {codec})").format(codec=codec)
            self.log.emit(_as_tr("concluido_com_recode", "[ÁUDIO] Processo concluído COM recodificação (codec: {codec}).").format(codec=codec))
            return True
        self.log.emit(tr("audio_recode_main_error").format(value0=err2))
        if not codec.startswith("pcm_"):
            if "flac" in self._obter_encoders():
                encoder_fallback = "flac"
                ext_fallback = ".flac"
                opts_fallback = self._opcoes_encoder("flac", props)
            else:
                encoder_fallback = self._encoder_pcm_para(props)
                if encoder_fallback not in self._obter_encoders():
                    encoder_fallback = "pcm_s16le"
                ext_fallback = ".wav"
                opts_fallback = []
            info = {
                "arquivo": os.path.basename(self.input_path),
                "entrada": props.get("codec_name", ""),
                "saida": encoder_fallback,
                "ext": ext_fallback,
            }
            if not self._ask_recode(info):
                return None
            saida_fallback = self._adjust_output_path(ext_fallback)
            usar_concat_fallback = delay_ms <= 0
            total_fallback = total_concat if usar_concat_fallback else total_adelay
            cmd3 = montar(encoder_fallback, opts_fallback, saida_fallback, usar_concat_fallback)
            code3, err3 = self._run_progress(
                cmd3,
                total_fallback,
                tr("audio_recode_fallback_progress").format(value0=encoder_fallback)
            )
            if code3 == 0:
                self.reencode_status = _as_tr("status_com_recode", "COM recodificação (codec: {codec})").format(codec=encoder_fallback)
                self.log.emit(_as_tr("concluido_com_recode", "[ÁUDIO] Processo concluído COM recodificação (codec: {codec}).").format(codec=encoder_fallback))
                return True
            self.log.emit(tr("audio_recode_fallback_error").format(value0=encoder_fallback, value1=err3))
        return False

    def _processar_negativo(self, props, encoders, offset_ms):
        self._check_cancelled()
        frame_ms = props.get("frame_ms")
        if frame_ms is not None:
            frames, dur_ef, resto = self._calcular_frames(offset_ms, frame_ms)
            self.log.emit(tr("audio_requested_offset").format(value0=format_milliseconds(-abs(offset_ms), 3)))
            self.log.emit(tr("audio_frame_duration").format(value0=format_milliseconds(frame_ms, 3)))
            self.log.emit(tr("audio_frames_used").format(value0=frames))
            self.log.emit(tr("audio_cut_applied").format(value0=format_milliseconds(-dur_ef, 3)))
            self.log.emit(tr("audio_remaining_precision").format(value0=format_milliseconds(resto, 3)))
            if frames <= 0:
                self.log.emit(tr("audio_small_offset_unchanged"))
                self.reencode_status = _as_tr("status_sem_recode", "SEM recodificação (stream copy)")
                ok = self._copy_stream(self.input_path, self.output_path, self.audio_index)
                if ok:
                    self.log.emit(_as_tr("concluido_sem_recode", "[ÁUDIO] Processo concluído SEM recodificação (stream copy)."))
                return ok
            tempo_corte = dur_ef
        else:
            tempo_corte = abs(offset_ms)
            self.log.emit(tr("audio_cut_requested").format(value0=format_milliseconds(tempo_corte, 3)))
            self.log.emit(tr("audio_frame_unknown"))
        self.log.emit(tr("audio_try_cut_copy"))
        cmd = [
            "ffmpeg", "-y",
            "-ss", f"{tempo_corte / 1000.0:.6f}",
            "-i", self.input_path,
            "-map", f"0:a:{self.audio_index}",
            "-vn", "-sn", "-dn",
            "-map_metadata", "0",
            "-c:a", "copy",
            self.output_path
        ]
        code, err = self._run_short(cmd)
        if code == 0:
            self.reencode_status = _as_tr("status_sem_recode", "SEM recodificação (stream copy)")
            self.log.emit(_as_tr("concluido_sem_recode", "[ÁUDIO] Processo concluído SEM recodificação (stream copy)."))
            return True
        self.log.emit(tr("audio_cut_copy_error").format(value0=err))
        codec, ext_saida, opts = self._saida_reencode(props, encoders)
        info = {
            "arquivo": os.path.basename(self.input_path),
            "entrada": props.get("codec_name", ""),
            "saida": codec,
            "ext": ext_saida,
        }
        if not self._ask_recode(info):
            return None
        return self._executar_negativo_reencode(props, tempo_corte, codec, ext_saida, opts)

    def _executar_negativo_reencode(self, props, tempo_ms, codec, ext_saida, opts):
        self._check_cancelled()
        saida = self._adjust_output_path(ext_saida)
        input_ms = self._duracao_ms(self.input_path)
        total_ms = max(0.0, input_ms - tempo_ms) if input_ms is not None else None
        if total_ms is not None and total_ms <= 0:
            total_ms = None
        af = f"atrim=start={tempo_ms / 1000.0:.6f},asetpts=PTS-STARTPTS"
        cmd = [
            "ffmpeg", "-y",
            "-i", self.input_path,
            "-map", f"0:a:{self.audio_index}",
            "-vn", "-sn", "-dn",
            "-af", af,
            "-c:a", codec
        ] + opts + self._params_saida(props) + [saida]
        code, err = self._run_progress(cmd, total_ms, "Recodificando com corte")
        if code == 0:
            self.reencode_status = _as_tr("status_com_recode", "COM recodificação (codec: {codec})").format(codec=codec)
            self.log.emit(_as_tr("concluido_com_recode", "[ÁUDIO] Processo concluído COM recodificação (codec: {codec}).").format(codec=codec))
            return True
        self.log.emit(tr("audio_recode_main_error").format(value0=err))
        if not codec.startswith("pcm_"):
            if "flac" in self._obter_encoders():
                encoder_fallback = "flac"
                ext_fallback = ".flac"
                opts_fallback = self._opcoes_encoder("flac", props)
            else:
                encoder_fallback = self._encoder_pcm_para(props)
                if encoder_fallback not in self._obter_encoders():
                    encoder_fallback = "pcm_s16le"
                ext_fallback = ".wav"
                opts_fallback = []
            info = {
                "arquivo": os.path.basename(self.input_path),
                "entrada": props.get("codec_name", ""),
                "saida": encoder_fallback,
                "ext": ext_fallback,
            }
            if not self._ask_recode(info):
                return None
            saida_fallback = self._adjust_output_path(ext_fallback)
            cmd_fallback = [
                "ffmpeg", "-y",
                "-i", self.input_path,
                "-map", f"0:a:{self.audio_index}",
                "-vn", "-sn", "-dn",
                "-af", af,
                "-c:a", encoder_fallback
            ] + opts_fallback + self._params_saida(props) + [saida_fallback]
            code2, err2 = self._run_progress(
                cmd_fallback,
                total_ms,
                tr("audio_recode_fallback_progress").format(value0=encoder_fallback)
            )
            if code2 == 0:
                self.reencode_status = _as_tr("status_com_recode", "COM recodificação (codec: {codec})").format(codec=encoder_fallback)
                self.log.emit(_as_tr("concluido_com_recode", "[ÁUDIO] Processo concluído COM recodificação (codec: {codec}).").format(codec=encoder_fallback))
                return True
            self.log.emit(tr("audio_recode_fallback_error").format(value0=encoder_fallback, value1=err2))
        return False

    # ============================ RUN ============================
    def run(self):
        try:
            self._check_cancelled()
            encoders = self._obter_encoders()
            props = self._probe_props(self.input_path, self.audio_index)
            if not props:
                self.error.emit(_as_tr("falha_props", "Não foi possível ler as propriedades de áudio do arquivo dublado."))
                return
            self.last_props = props
            self.log.emit(tr("audio_log_processing").format(value0=os.path.basename(self.input_path)))
            for key, value in (
                ("audio_log_codec", props.get("codec_name", "")),
                ("audio_log_rate", props.get("sample_rate", "")),
                ("audio_log_channels", props.get("layout", "")),
                ("audio_log_bitrate", props.get("bitrate") or tr("audio_log_unknown")),
                ("audio_log_sample_fmt", props.get("sample_fmt") or tr("audio_log_unknown")),
                ("audio_log_format", props.get("format_name", "")),
            ):
                self.log.emit(tr(key).format(value0=value))
            if props.get("frame_ms") is not None:
                # frame_fonte é um valor interno consultado também por audio_encoding.
                source = props.get("frame_fonte")
                source_key = {
                    "normativa (1 amostra)": "audio_log_frame_sample",
                    "medida nos pacotes": "audio_log_frame_packets",
                    "normativa do codec": "audio_log_frame_codec",
                }.get(source, "audio_log_frame_unknown")
                self.log.emit(tr("audio_log_frame").format(
                    value0=format_milliseconds(props["frame_ms"], 3), value1=tr(source_key)))
            else:
                self.log.emit(tr("audio_frame_undetermined"))
            offset_ms = float(self.offset_ms)
            if offset_ms == 0:
                self.log.emit(tr("audio_zero_offset"))
                self.reencode_status = _as_tr("status_sem_recode", "SEM recodificação (stream copy)")
                if self._copy_stream(self.input_path, self.output_path, self.audio_index):
                    self.log.emit(_as_tr("concluido_sem_recode", "[ÁUDIO] Processo concluído SEM recodificação (stream copy)."))
                    self.finished.emit(self._commit_output())
                else:
                    self.error.emit(tr("audio_copy_failed"))
                return
            if offset_ms > 0:
                strat = self._estrategia_copy(props, encoders)
                if strat:
                    self.log.emit(tr("audio_try_silence_copy"))
                    resultado = self._processar_positivo_copy(props, strat, encoders, offset_ms)
                    if resultado is True:
                        self.reencode_status = _as_tr("status_sem_recode", "SEM recodificação (stream copy)")
                        self.log.emit(_as_tr("concluido_sem_recode", "[ÁUDIO] Processo concluído SEM recodificação (stream copy)."))
                        self.finished.emit(self._commit_output())
                        return
                    if resultado is None:
                        self.error.emit(tr("op_cancelada_usuario"))
                        return
                    self.log.emit(tr("audio_copy_recode_fallback"))
                codec, ext_saida, opts = self._saida_reencode(props, encoders)
                info = {
                    "arquivo": os.path.basename(self.input_path),
                    "entrada": props.get("codec_name", ""),
                    "saida": codec,
                    "ext": ext_saida,
                }
                if not self._ask_recode(info):
                    self.error.emit(tr("op_cancelada_usuario"))
                    return
                resultado = self._executar_positivo_reencode(props, offset_ms, codec, ext_saida, opts)
                if resultado is True:
                    self.finished.emit(self._commit_output())
                elif resultado is None:
                    self.error.emit(tr("op_cancelada_usuario"))
                else:
                    self.error.emit(tr("audio_sync_failed"))
                return
            resultado = self._processar_negativo(props, encoders, offset_ms)
            if resultado is True:
                self.finished.emit(self._commit_output())
            elif resultado is None:
                self.error.emit(tr("op_cancelada_usuario"))
            else:
                self.error.emit(tr("audio_sync_failed"))
        except AudioSyncCancelled:
            self.error.emit(tr("op_cancelada_usuario"))
        except Exception as e:
            if self._cancelled:
                self.error.emit(tr("op_cancelada_usuario"))
            else:
                self.error.emit(str(e))
        finally:
            if not self._committed:
                remove_output_file(self.output_path)


