"""Executor sequencial e independente da sincronização em lote."""

from __future__ import annotations

import os
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QObject, QTimer
from PySide6.QtWidgets import QMessageBox

from ui.components import TrackSelectionDialog
from ui.dialogs.sync_options import FilterSelectionDialog
from utils.core_logic import get_ffmpeg_audio_encoders, get_file_info, select_audio_output
from utils.audio_track_language import audio_track_language
from utils.output_directory import OutputDirectoryError, sync_output_directory_for
from utils.fps_catalog import format_fps, nearest_fps_conversion
from utils.subtitles import SubtitleManager, tempo_to_float
from utils.translations import tr
from utils.media_commands import build_audio_filter_command, build_ffmpeg_mux_command, build_speed_filter, temporary_audio_path
from utils.qt_worker_lifecycle import retire_worker
from utils import mkvtoolnix_handler as mth
from workers.audio_sync_worker import AudioSyncWorker
from workers.tasks import FFmpegWorker, SyncWorker
from controllers.features.batch_project import BatchProjectController
from utils.batch_project import file_signature


def _nearest_conversion(speed_factor: float):
    return nearest_fps_conversion(speed_factor)


def fps_conversion_label(speed_factor: float, guide_fps: float | None = None) -> str:
    nearest = _nearest_conversion(speed_factor)
    if abs(speed_factor - nearest.value) < 0.01:
        source, target = float(nearest.source_fps), float(nearest.target_fps)
    elif guide_fps and guide_fps > 0 and speed_factor > 0:
        source, target = guide_fps / speed_factor, guide_fps
    else:
        return f"{speed_factor:.6f}x"
    return f"{format_fps(source)} → {format_fps(target)}"


def _format_elapsed(seconds: float) -> str:
    total_seconds = max(0, int(float(seconds) + 0.5))
    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    return f"{hours:02d}:{minutes:02d}:{seconds:02d}"


def _should_show_success_dialog(
    mode: str,
    cancelled: bool,
    success_count: int,
    error_count: int,
    queue_size: int,
    output_paths: list[str],
) -> bool:
    """Confirma que todo o processamento terminou antes de anunciar sucesso."""
    return (
        mode == "processing"
        and not cancelled
        and error_count == 0
        and success_count == queue_size
        and bool(output_paths)
    )


class BatchSyncController(QObject):
    """Analisa e processa a fila, mantendo apenas um worker ativo por vez."""

    SPEED_THRESHOLD_PERCENT = 0.05

    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.tab = view.tab_batch
        self.tab.analysis_requested.connect(self.analyze)
        self.tab.sync_video_requested.connect(lambda queue: self.start(queue, "video"))
        self.tab.sync_audio_requested.connect(lambda queue: self.start(queue, "audio"))
        self.tab.cancel_requested.connect(self.cancel)
        self.project_controller = BatchProjectController(view)
        self._queue: list[dict] = []
        self._index = 0
        self._mode = ""
        self._action = ""
        self._current: dict | None = None
        self._worker = None
        self._retiring_workers: list[object] = []
        self._selected_filter: str | None = None
        self._reference_audio_language: str | None = None
        self._dubbed_audio_language: str | None = None
        self._temporary_audio: str | None = None
        self._generated_subtitles: list[str] = []
        self._batch_mux_request = None
        self._cancelled = False
        self._running = False
        self._success_count = 0
        self._error_count = 0
        self._output_paths: list[str] = []
        self._overwrite_all = False
        self._started_at: float | None = None

    def analyze(self, queue: list[dict]) -> None:
        self._begin(queue, mode="analysis")

    def start(self, queue: list[dict], action: str) -> None:
        self._begin(queue, mode="processing", action=action)

    def reset_session(self) -> None:
        """Descarta qualquer estado transitório antes de exibir uma nova sessão."""
        if self._running:
            return
        self._queue = []
        self._index = 0
        self._mode = ""
        self._action = ""
        self._current = None
        self._selected_filter = None
        self._reference_audio_language = None
        self._dubbed_audio_language = None
        self._batch_mux_request = None
        self._cancelled = False
        self._success_count = 0
        self._error_count = 0
        self._output_paths = []
        self._overwrite_all = False
        self._started_at = None

    def _log_batch(self, category: str, message: str) -> None:
        """Registra eventos do lote com as mesmas categorias do Sincronizador."""
        translation_key = {
            "step": "batch_log_step",
            "success": "batch_log_success",
            "warning": "batch_log_warning",
            "error": "batch_log_failure",
        }.get(category, "batch_log_step")
        self.view.log_message(tr(translation_key).format(message=message))

    def _log_technical(self, message: str) -> None:
        """Mantém comandos e detalhes reproduzíveis na seção técnica do grupo."""
        if hasattr(self.view, "log_technical_message"):
            self.view.log_technical_message(message)
        else:
            self.view.log_message(message)

    def _start_current_log_group(self) -> None:
        if not self._current:
            return
        reference = self._current["reference"]
        dubbing = self._current.get("dubbing", "")
        if hasattr(self.view, "start_log_group"):
            self.view.start_log_group(reference)
        mode = (
            tr("batch_log_mode_analysis")
            if self._mode == "analysis"
            else tr("batch_log_mode_processing")
        )
        self._log_batch(
            "step",
            tr("batch_log_item_started").format(
                mode=mode,
                reference=Path(reference).name,
                dubbing=Path(dubbing).name if dubbing else "-",
            ),
        )

    def _set_active_log_output(self, output: str | Path) -> None:
        resolved = str(Path(output).resolve())
        if hasattr(self.view, "set_active_log_output"):
            self.view.set_active_log_output(resolved)
        self._log_batch(
            "step",
            tr("batch_log_output_started").format(file=Path(resolved).name),
        )

    def _begin(self, queue: list[dict], mode: str, action: str = "") -> None:
        if self._running or not queue:
            return
        if mode == "processing":
            try:
                source = queue[0]["reference" if action == "video" else "dubbing"]
                sync_output_directory_for(source)
            except OutputDirectoryError as exc:
                QMessageBox.critical(
                    self.view,
                    tr("output_folder_error_title"),
                    str(exc),
                )
                return
        self.tab.clear_output_folder()
        self._queue = [dict(item) for item in queue]
        self._index = 0
        self._mode = mode
        self._action = action
        self._current = None
        self._selected_filter = None
        self._reference_audio_language = None
        self._dubbed_audio_language = None
        self._batch_mux_request = None
        self._cleanup_generated_subtitles()
        self._cancelled = False
        self._running = True
        self._success_count = 0
        self._error_count = 0
        self._output_paths = []
        self._overwrite_all = False
        self._started_at = monotonic()
        if mode == "analysis":
            self.tab.reset_processing_results([
                item["reference"] for item in self._queue
            ])
        self.tab.set_processing(True)
        self.tab.set_batch_progress(
            tr("batch_analysis_start")
            if mode == "analysis"
            else tr("batch_processing_start"),
            0,
        )
        QTimer.singleShot(0, self._start_next)

    def cancel(self) -> None:
        if not self._running:
            return
        self._cancelled = True
        worker = self._worker
        if worker is not None and hasattr(worker, "cancel"):
            worker.cancel()
        if self._current:
            self.tab.set_job_status(self._current["reference"], tr("batch_status_cancelled"))
            self._log_batch("warning", tr("batch_log_item_cancelled"))
        if worker is not None and worker.isRunning():
            self.tab.set_batch_progress(tr("batch_cancelled"), self.tab.progress_bar.value())
            QTimer.singleShot(100, self._wait_for_cancelled_worker)
        else:
            self._finish_queue(tr("batch_cancelled"))

    def _wait_for_cancelled_worker(self) -> None:
        worker = self._worker
        if worker is not None and worker.isRunning():
            QTimer.singleShot(100, self._wait_for_cancelled_worker)
            return
        self._retire_current_worker()
        self._finish_queue(tr("batch_cancelled"))

    def _retire_current_worker(self) -> None:
        worker = self._worker
        self._worker = None
        if worker is None:
            return
        retire_worker(worker, retained_workers=self._retiring_workers, poll_interval_ms=100)

    def _start_next(self) -> None:
        if self._cancelled or not self._running:
            return
        self._cleanup_temporary_audio()
        if self._index >= len(self._queue):
            summary_key = (
                "batch_analysis_finished_summary"
                if self._mode == "analysis"
                else "batch_finished_summary"
            )
            self._finish_queue(tr(summary_key).format(
                success=self._success_count, errors=self._error_count
            ))
            return
        self._current = self._queue[self._index]
        self._start_current_log_group()
        reference = self._current["reference"]
        if self._mode == "processing":
            self._process_analyzed_current()
            return
        self.tab.set_job_status(reference, tr("batch_status_analyzing"))
        self._set_progress(tr("batch_status_analyzing_file").format(file=Path(reference).name), 0)
        try:
            source_signatures = {
                path: file_signature(path) for path in (reference, self._current["dubbing"])
            }
            reference_dur, reference_fps, reference_data, reference_streams = get_file_info(reference)
            dubbed_dur, _, dubbed_data, dubbed_streams = get_file_info(self._current["dubbing"])
            if not reference_streams:
                raise RuntimeError(tr("batch_error_reference_without_audio"))
            if not dubbed_streams:
                raise RuntimeError(tr("batch_error_dubbing_without_audio"))
            reference_has_video = any(
                stream.get("codec_type") == "video" for stream in reference_data.get("streams", [])
            )
            reference_index = self._select_track(reference_streams, reference, "batch_reference_track_title")
            if reference_index is None:
                self.cancel()
                return
            dubbed_index = self._select_track(
                dubbed_streams, self._current["dubbing"], "batch_dubbing_track_title"
            )
            if dubbed_index is None:
                self.cancel()
                return
            self._current.update({
                "source_signatures": source_signatures,
                "reference_duration": reference_dur,
                "reference_fps": reference_fps,
                "reference_index": reference_index,
                "reference_has_video": reference_has_video,
                "dubbed_duration": dubbed_dur,
                "dubbed_index": dubbed_index,
                "dubbed_stream": dubbed_streams[dubbed_index],
            })
        except Exception as exc:
            self._fail_current(str(exc))
            return

        worker = SyncWorker(
            reference,
            self._current["dubbing"],
            self._current["reference_duration"],
            self._current["dubbed_duration"],
            self._current["reference_index"],
            self._current["dubbed_index"],
        )
        self._worker = worker
        worker.progress.connect(self._analysis_progress)
        worker.finished.connect(self._analysis_finished)
        worker.error.connect(self._fail_current)
        worker.start()

    def _select_track(self, streams: list[dict], path: str, title_key: str) -> int | None:
        preference = {
            "batch_reference_track_title": ("_reference_audio_language", "batch_reference_language"),
            "batch_dubbing_track_title": ("_dubbed_audio_language", "batch_dubbing_language"),
        }.get(title_key)
        preference_attribute, text_prefix = preference or (None, None)
        preferred_language = getattr(self, preference_attribute) if preference else None
        if preferred_language:
            matches = [
                index for index, stream in enumerate(streams)
                if audio_track_language(stream) == preferred_language
            ]
            if len(matches) == 1:
                index = matches[0]
                self._log_batch("step", tr(f"{text_prefix}_auto").format(
                    language=preferred_language.upper(), track=index + 1
                ))
                return index
            self._log_batch("warning", tr(f"{text_prefix}_manual").format(
                language=preferred_language.upper()
            ))
        elif len(streams) == 1:
            return 0
        dialog = (
            TrackSelectionDialog(streams, self.view, allow_remember_language=True)
            if preference else TrackSelectionDialog(streams, self.view)
        )
        dialog.setWindowTitle(tr(title_key).format(file=Path(path).name))
        if not dialog.exec():
            return None
        index = dialog.get_selected_index()
        if preference and dialog.get_remember_language():
            language = audio_track_language(streams[index])
            if language:
                setattr(self, preference_attribute, language)
                self._log_batch("step", tr(f"{text_prefix}_saved").format(
                    language=language.upper()
                ))
        return index

    def _analysis_finished(self, result: dict) -> None:
        if self._cancelled or not self._current:
            return
        self._retire_current_worker()
        self._current["analysis"] = result
        needs_speed = abs(float(result.get("diff_percent", 0.0))) > self.SPEED_THRESHOLD_PERCENT
        self._current["needs_speed"] = needs_speed
        if needs_speed:
            nearest = _nearest_conversion(float(result["speed_factor"]))
            factor_text = (
                nearest.expression
                if abs(float(result["speed_factor"]) - nearest.value) < 0.005
                else f"{float(result['speed_factor']):.9f}"
            )
            factor = tempo_to_float(factor_text)
            self._current["factor_text"] = factor_text
            self._current["time_scale"] = 1.0 / factor
            fps_text = fps_conversion_label(
                factor, self._current.get("reference_fps")
            )
        else:
            self._current["factor_text"] = "1.0"
            self._current["time_scale"] = 1.0
            fps_text = ""

        self._current["analysis_ok"] = True
        self.tab.set_job_fps(
            self._current["reference"],
            fps_text,
            needs_speed,
        )
        self.tab.set_job_delay(
            self._current["reference"], float(result.get("offset", 0.0))
        )
        self.tab.set_job_status(
            self._current["reference"],
            tr("batch_status_analysis_completed"),
        )
        self._log_batch(
            "success",
            tr("batch_log_analysis_result").format(
                delay=f"{float(result.get('offset', 0.0)):+.3f}",
                fps=(f" | FPS: {fps_text}" if fps_text else ""),
            ),
        )
        self._success_count += 1
        self._set_progress(tr("batch_status_analysis_completed"), 100)
        self._index += 1
        QTimer.singleShot(0, self._start_next)

    def _process_analyzed_current(self) -> None:
        if not self._current or not self._current.get("analysis_ok"):
            self._fail_current(tr("batch_error_analysis_required"))
            return
        if self._action == "video" and not self._current.get("reference_has_video"):
            self._fail_current(tr("mkv_erro_sem_video"))
            return
        result = self._current["analysis"]
        if not self._current.get("needs_speed"):
            self._start_final_output(
                self._current["dubbing"],
                self._current["dubbed_index"],
                float(result.get("offset", 0.0)),
            )
            return
        if self._selected_filter is None:
            dialog = FilterSelectionDialog(self.view)
            if not dialog.exec():
                self.cancel()
                return
            self._selected_filter = dialog.get_selected_filter()
        self._start_speed_correction(self._current["factor_text"])

    def _start_speed_correction(self, factor_text: str) -> None:
        try:
            stream = self._current["dubbed_stream"]
            encoders = get_ffmpeg_audio_encoders()
            encoder, extension, supports_bitrate = select_audio_output(
                stream.get("codec_name", "ac3"), stream.get("bit_rate"), encoders
            )
            temporary_path = temporary_audio_path("DublaSync_lote_", extension)
            self._temporary_audio = temporary_path
            audio_filter = build_speed_filter(self._selected_filter, factor_text)
            options = []
            if encoder == "dca":
                options.extend(["-strict", "-2"])
            bitrate = stream.get("bit_rate")
            if supports_bitrate and bitrate:
                options.extend(["-b:a", f"{int(int(bitrate) / 1000)}k"])
            if stream.get("sample_rate"):
                options.extend(["-ar", str(stream["sample_rate"])])
            command = build_audio_filter_command(
                self._current["dubbing"], temporary_path, self._current["dubbed_index"],
                encoder, options, audio_filter,
            )
        except Exception as exc:
            self._fail_current(str(exc))
            return
        self.tab.set_job_status(self._current["reference"], tr("batch_status_correcting_speed"))
        self._log_batch("step", tr("batch_status_correcting_speed"))
        self._log_technical(" ".join(command))
        worker = FFmpegWorker(
            command, self._current["dubbed_duration"], temporary_path, tr("mkv_corrigindo")
        )
        self._worker = worker
        worker.progress.connect(self._speed_progress)
        worker.finished.connect(self._speed_correction_finished)
        worker.error.connect(self._fail_current)
        worker.start()

    def _speed_correction_finished(self, path: str) -> None:
        if self._cancelled or not self._current:
            return
        self._retire_current_worker()
        try:
            duration, _, _, streams = get_file_info(path)
            if not streams:
                raise RuntimeError(tr("batch_error_dubbing_without_audio"))
        except Exception as exc:
            self._fail_current(str(exc))
            return
        self.tab.set_job_status(self._current["reference"], tr("batch_status_reanalyzing"))
        self._log_batch("step", tr("batch_status_reanalyzing"))
        worker = SyncWorker(
            self._current["reference"], path,
            self._current["reference_duration"], duration,
            self._current["reference_index"], 0,
        )
        self._worker = worker
        worker.progress.connect(self._reanalysis_progress)
        worker.finished.connect(self._speed_reanalysis_finished)
        worker.error.connect(self._fail_current)
        worker.start()

    def _start_final_output(self, audio_source: str, audio_index: int, offset: float) -> None:
        if self._cancelled or not self._current:
            return
        self._retire_current_worker()
        self._current["final_offset"] = offset
        self.tab.set_job_delay(self._current["reference"], offset)
        try:
            if self._action == "video":
                self._start_video_output(audio_source, audio_index, offset)
            else:
                self._start_audio_output(audio_source, audio_index, offset)
        except Exception as exc:
            self._fail_current(str(exc))

    def _prepared_subtitles(self, offset: float, for_video: bool):
        tracks = self._current.get("subtitle_tracks", [])
        if not tracks:
            return []
        reference = Path(self._current["reference"])
        output_directory = sync_output_directory_for(reference)
        return SubtitleManager.prepare_tracks(
            tracks,
            time_scale=float(self._current.get("time_scale", 1.0)),
            offset_seconds=offset,
            output_directory=str(output_directory),
            base_name=f"{reference.stem}_sync",
            rewrite=(not for_video or abs(float(self._current.get("time_scale", 1.0)) - 1.0) > 1e-9),
        )

    def _start_video_output(self, audio_source: str, audio_index: int, offset: float) -> None:
        reference = Path(self._current["reference"])
        output = self._resolve_output_path(
            sync_output_directory_for(reference) / f"{reference.stem}_sync.mkv"
        )
        if output is None:
            return
        self._set_active_log_output(output)
        subtitles = self._prepared_subtitles(offset, True)
        self._generated_subtitles = [
            path for subtitle in subtitles if subtitle.generated
            for path in SubtitleManager.related_paths(subtitle.path)
        ]
        if mth.uso_mkvtoolnix_habilitado():
            validation = mth.validar_mkvmerge_configurado()
            if validation.valid:
                self._start_video_output_mkvtoolnix(
                    validation.path, reference, audio_source, audio_index,
                    offset, output, subtitles,
                )
                return
            self._log_batch(
                "warning",
                tr("log_mkvtoolnix_indisponivel").format(erro=validation.error),
            )
        self._start_video_output_ffmpeg(
            reference, audio_source, audio_index, offset, output, subtitles
        )

    def _start_video_output_ffmpeg(
        self, reference: Path, audio_source: str, audio_index: int,
        offset: float, output: Path, subtitles,
    ) -> None:
        command = build_ffmpeg_mux_command(
            reference, audio_source, output, offset, audio_index, subtitles,
        )
        self._log_technical(" ".join(command))
        self._start_final_worker(command, str(output), tr("mkv_muxando"))

    def _start_video_output_mkvtoolnix(
        self, executable: str, reference: Path, audio_source: str,
        audio_index: int, offset: float, output: Path, subtitles,
    ) -> None:
        self._batch_mux_request = (
            reference, audio_source, audio_index, offset, output, subtitles
        )
        worker = mth.MkvmergeWorker(
            executable,
            str(reference),
            audio_source,
            str(output),
            offset,
            tr("mkv_muxando"),
            audio_index,
            subtitles,
        )
        self._worker = worker
        self.tab.set_job_status(self._current["reference"], tr("batch_status_syncing_video"))
        self._log_batch("step", tr("log_mkvtoolnix_iniciando"))
        worker.progress.connect(self._final_progress)
        worker.log.connect(self.view.log_message)
        worker.completed.connect(self._batch_mkvtoolnix_completed)
        worker.start()

    def _batch_mkvtoolnix_completed(self, result: mth.MkvmergeResult) -> None:
        if self._cancelled:
            return
        if result.success:
            self._batch_mux_request = None
            self._complete_current(result.output_path)
            return
        self._log_batch(
            "warning",
            f"[MKVTOOLNIX] {result.message or tr('falha_operacao')}",
        )
        request = self._batch_mux_request
        self._batch_mux_request = None
        if not request:
            self._fail_current(result.message or tr("falha_operacao"))
            return
        self._retire_current_worker()
        self._log_batch("warning", tr("log_mkvtoolnix_fallback"))
        QTimer.singleShot(0, lambda: self._start_video_output_ffmpeg(*request))

    def _start_audio_output(self, audio_source: str, audio_index: int, offset: float) -> None:
        extension = AudioSyncWorker.get_output_extension(audio_source, audio_index)
        dubbed = Path(self._current["dubbing"])
        output = self._resolve_output_path(
            sync_output_directory_for(dubbed) / f"{dubbed.stem}_sync{extension}"
        )
        if output is None:
            return
        self._set_active_log_output(output)
        worker = AudioSyncWorker(audio_source, audio_index, offset * 1000.0, str(output))
        self._worker = worker
        self.tab.set_job_status(self._current["reference"], tr("batch_status_syncing_audio"))
        worker.progress.connect(self._final_progress)
        worker.log.connect(self.view.log_message)
        worker.request_recode.connect(self._request_audio_recode)
        worker.request_output_path.connect(self._request_audio_output_path)
        worker.finished.connect(self._audio_output_finished)
        worker.error.connect(self._fail_current)
        worker.start()

    def _request_audio_recode(self, info: object) -> None:
        worker = self._worker
        if not isinstance(worker, AudioSyncWorker):
            return
        message = QMessageBox(self.view)
        message.setIcon(QMessageBox.Icon.Question)
        message.setWindowTitle(tr("batch_recode_title"))
        message.setText(tr("batch_recode_message").format(file=(info or {}).get("arquivo", "")))
        yes = message.addButton(tr("batch_recode_continue"), QMessageBox.ButtonRole.AcceptRole)
        message.addButton(tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
        message.exec()
        worker.allow_recode(message.clickedButton() == yes)

    def _request_audio_output_path(self, desired_path: str) -> None:
        worker = self._worker
        if isinstance(worker, AudioSyncWorker):
            selected = self._resolve_output_path(Path(desired_path))
            worker.select_output_path(str(selected) if selected is not None else None)

    def _audio_output_finished(self, output: str) -> None:
        if self._cancelled or not self._current:
            return
        self._retire_current_worker()
        self._set_active_log_output(Path(output))
        try:
            tracks = self._current.get("subtitle_tracks", [])
            if tracks:
                SubtitleManager.prepare_tracks(
                    tracks,
                    time_scale=float(self._current.get("time_scale", 1.0)),
                    offset_seconds=float(self._current.get("final_offset", 0.0)),
                    output_directory=str(Path(output).parent),
                    base_name=Path(output).stem,
                    rewrite=True,
                )
        except Exception as exc:
            self._fail_current(
                tr("batch_error_subtitles").format(error=str(exc))
            )
            return
        self._complete_current(output)

    def _start_final_worker(self, command: list[str], output: str, stage: str) -> None:
        self.tab.set_job_status(self._current["reference"], tr("batch_status_syncing_video"))
        worker = FFmpegWorker(command, self._current["reference_duration"], output, stage)
        self._worker = worker
        worker.progress.connect(self._final_progress)
        worker.finished.connect(self._complete_current)
        worker.error.connect(self._fail_current)
        worker.start()

    def _complete_current(self, output: str) -> None:
        if self._cancelled or not self._current:
            return
        self._retire_current_worker()
        self._batch_mux_request = None
        self._cleanup_generated_subtitles()
        self._success_count += 1
        resolved_output = str(Path(output).resolve())
        if resolved_output not in self._output_paths:
            self._output_paths.append(resolved_output)
        if len(self._output_paths) == 1:
            self.tab.set_output_folder_path(resolved_output)
        reference = self._current["reference"]
        self.tab.set_job_status(reference, tr("batch_status_completed"), "success")
        self._log_batch(
            "success",
            tr("batch_log_output_completed").format(file=Path(output).name),
        )
        self._set_progress(tr("batch_status_completed"), 100)
        self._index += 1
        QTimer.singleShot(0, self._start_next)

    def _fail_current(self, error: str) -> None:
        if self._cancelled or not self._running or not self._current:
            return
        self._retire_current_worker()
        self._batch_mux_request = None
        self._error_count += 1
        reference = self._current["reference"]
        short_error = str(error).replace("\n", " ").strip()
        self.tab.set_job_status(
            reference,
            tr("batch_status_error").format(error=short_error),
            "error",
        )
        self._log_batch(
            "error",
            tr("batch_log_item_error").format(
                file=Path(reference).name,
                error=short_error,
            ),
        )
        self._cleanup_generated_subtitles()
        self._cleanup_temporary_audio()
        self._index += 1
        QTimer.singleShot(0, self._start_next)

    def _set_progress(self, text: str, item_percent: float) -> None:
        total = max(1, len(self._queue))
        global_percent = ((self._index + max(0.0, min(100.0, item_percent)) / 100.0) / total) * 100.0
        self.tab.set_batch_progress(
            tr("batch_progress_item").format(current=self._index + 1, total=total, text=text),
            global_percent,
        )

    def _analysis_progress(self, text: str, percent: float) -> None:
        self._set_progress(text, percent * 0.40)

    def _speed_progress(self, text: str, percent: float) -> None:
        self._set_progress(text, 40 + percent * 0.30)

    def _reanalysis_progress(self, text: str, percent: float) -> None:
        self._set_progress(text, 70 + percent * 0.10)

    def _final_progress(self, text: str, percent: float) -> None:
        self._set_progress(text, 80 + percent * 0.20)

    def _speed_reanalysis_finished(self, analysis: dict) -> None:
        if self._cancelled or not self._current or not self._temporary_audio:
            return
        self._start_final_output(
            self._temporary_audio, 0, float(analysis.get("offset", 0.0))
        )

    def _finish_queue(self, message: str) -> None:
        show_success = _should_show_success_dialog(
            self._mode,
            self._cancelled,
            self._success_count,
            self._error_count,
            len(self._queue),
            self._output_paths,
        )
        if not self._cancelled and self._started_at is not None:
            elapsed = _format_elapsed(monotonic() - self._started_at)
            message += tr("batch_elapsed_suffix").format(elapsed=elapsed)
        self._started_at = None
        self._running = False
        self._reference_audio_language = None
        self._dubbed_audio_language = None
        self._retire_current_worker()
        if self._mode == "analysis":
            if self._cancelled:
                self.tab.set_analysis_cancelled()
            else:
                analyzed_items = [
                    item for item in self._queue if item.get("analysis_ok")
                ]
                self.tab.set_analysis_results(analyzed_items)
        self.tab.set_processing(False)
        self.tab.set_batch_progress(message, 100 if not self._cancelled else 0)
        if self._mode == "analysis":
            self.tab.progress_bar.hide()
        if self._cancelled:
            self._log_batch("warning", message)
        elif self._error_count:
            self._log_batch("warning", message)
        else:
            self._log_batch("success", message)
        self._cleanup_generated_subtitles()
        self._cleanup_temporary_audio()
        if show_success:
            self.tab.set_output_folder_path(self._output_paths[0])
            self._show_success_dialog()

    def _show_success_dialog(self) -> None:
        paths = list(self._output_paths)
        if len(paths) == 1:
            message = tr("batch_success_one").format(path=paths[0])
        else:
            message = tr("batch_success_many").format(
                count=len(paths),
                paths="\n".join(f"• {path}" for path in paths),
            )

        controller = getattr(self.view, "controller", None)
        if controller and hasattr(controller, "_mostrar_sucesso_com_pasta"):
            controller._mostrar_sucesso_com_pasta(
                tr("popup_sucesso"), message, paths[0]
            )
            return

        QMessageBox.information(self.view, tr("popup_sucesso"), message)

    def _cleanup_generated_subtitles(self) -> None:
        paths = self._generated_subtitles
        self._generated_subtitles = []
        for path in paths:
            try:
                os.remove(path)
            except FileNotFoundError:
                pass
            except OSError as exc:
                self._log_batch(
                    "warning",
                    tr("subtitle_log_temp_remove").format(value0=Path(path).name, value1=exc),
                )

    def _cleanup_temporary_audio(self) -> None:
        path = self._temporary_audio
        self._temporary_audio = None
        if path and os.path.isfile(path):
            try:
                os.remove(path)
            except OSError:
                pass

    def _resolve_output_path(self, desired: Path) -> Path | None:
        """Usa a confirmação de colisão da aba Sincronizador para cada item."""
        if self._overwrite_all or not desired.exists():
            return desired
        controller = getattr(self.view, "controller", None)
        if controller and hasattr(controller, "_check_and_get_output_path"):
            selected = controller._check_and_get_output_path(
                str(desired),
                on_overwrite_all=lambda: setattr(self, "_overwrite_all", True),
            )
            if selected:
                return Path(selected)
            self.cancel()
            return None
        return desired
