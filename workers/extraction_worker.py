"""Worker sequencial de cópia direta para a aba Extrair."""
from __future__ import annotations

import os
import re
import subprocess
from time import monotonic
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

from PySide6.QtCore import QThread, Signal

from utils.translations import tr
from utils import ffmpeg_tools as ft
from utils import mkvtoolnix_handler as mth
from utils.extraction import (
    ExtractionItem, InspectionEngines, inspect_media, non_colliding_path,
    is_aac_codec, output_filename, resolve_inspection_engines,
)
from utils.output_directory import sync_output_directory_for
from utils.process_control import process_cancellation, process_creationflags, run_streaming, terminate_process_async
from utils.output_files import commit_output_file, remove_output_file, working_output_path, validate_output_file, source_collision


class ExtractionWorker(QThread):
    progress = Signal(str, float)
    source_progress = Signal(str, float)
    source_indeterminate = Signal(str, bool)
    source_completed = Signal(str, float)
    log = Signal(str)
    completed = Signal(object)
    error = Signal(str)

    def __init__(
        self,
        items: list[ExtractionItem],
        destination: str = "",
        output_paths: list[str] | None = None,
    ):
        super().__init__()
        self.items = list(items)
        self.destination = destination
        if output_paths is not None and len(output_paths) != len(self.items):
            raise ValueError(tr("extract_output_count_error"))
        self.output_paths = [Path(path) for path in output_paths] if output_paths else None
        self._cancelled = False
        self.published_paths: list[str] = []
        self.process = None
        self._mkvextract_path: str | None = None
        self._mkvextract_checked = False
        self._mkvmerge_path: str | None = None
        self._mkvmerge_checked = False
        self._ffmpeg_path: str | None = None
        self._ffmpeg_checked = False
        self._fallback_items_by_source: dict[str, list[ExtractionItem]] = {}

    def cancel(self) -> None:
        self._cancelled = True
        if self.process:
            terminate_process_async(self.process)

    @staticmethod
    def _creationflags() -> int:
        return process_creationflags()

    def _output_path(self, item: ExtractionItem, index: int = 0) -> Path:
        if self.output_paths is not None:
            output = self.output_paths[index]
            if not output.parent.is_dir() or not os.access(output.parent, os.W_OK):
                raise RuntimeError(tr("extract_directory_write_error").format(value0=output.parent))
            return output
        directory = Path(self.destination) if self.destination else sync_output_directory_for(item.source_path)
        if not directory.is_dir() or not os.access(directory, os.W_OK):
            raise RuntimeError(tr("extract_directory_write_error").format(value0=directory))
        return non_colliding_path(directory, output_filename(item))

    def _get_mkvextract_path(self) -> str:
        """Valida o mkvextract apenas uma vez por fila de extração."""
        if not self._mkvextract_checked:
            self._mkvextract_checked = True
            validation = mth.validar_mkvextract_configurado()
            self._mkvextract_path = validation.path if validation.valid else None
            self._mkvextract_error = validation.error
        if not self._mkvextract_path:
            raise RuntimeError(
                tr("extract_mkv_engine_missing").format(value0=getattr(self, '_mkvextract_error', '') or tr("extract_mkvextract_missing"))
            )
        return self._mkvextract_path

    def _get_mkvmerge_path(self) -> str:
        """Valida o mkvmerge uma única vez para extrações de DTS Core."""
        if not self._mkvmerge_checked:
            self._mkvmerge_checked = True
            validation = mth.validar_mkvmerge_configurado()
            self._mkvmerge_path = validation.path if validation.valid else None
            self._mkvmerge_error = validation.error
        if not self._mkvmerge_path:
            raise RuntimeError(
                tr("extract_mkv_engine_missing").format(value0=getattr(self, '_mkvmerge_error', '') or tr("extract_mkvmerge_missing"))
            )
        return self._mkvmerge_path

    def _get_ffmpeg_path(self) -> str:
        """Localiza o FFmpeg uma única vez por fila."""
        if not self._ffmpeg_checked:
            self._ffmpeg_checked = True
            self._ffmpeg_path = str(ft.find_ffmpeg_exe() or "") or None
        if not self._ffmpeg_path:
            raise RuntimeError(tr("extract_ffmpeg_missing"))
        return self._ffmpeg_path

    def _ffmpeg_stream_index(self, item: ExtractionItem) -> int:
        if item.stream_index is not None:
            return item.stream_index
        ffmpeg = self._get_ffmpeg_path()
        fallback_items = self._fallback_items_by_source.get(item.source_path)
        if fallback_items is None:
            fallback_items = inspect_media(
                item.source_path, InspectionEngines(None, None, ffmpeg)
            )
            self._fallback_items_by_source[item.source_path] = fallback_items
        fallback_item = next(
            (candidate for candidate in fallback_items
             if candidate.kind == item.kind and candidate.order == item.order),
            None,
        )
        if not fallback_item or not fallback_item.supported or fallback_item.stream_index is None:
            raise RuntimeError(
                fallback_item.reason if fallback_item else
                tr("extract_conversion_required")
            )
        return fallback_item.stream_index

    def _command(self, item: ExtractionItem, output: Path) -> list[str]:
        if item.bitstream_filter:
            return self._ffmpeg_copy_command(item, output)
        if (item.kind == "audio" and is_aac_codec(item.codec)
                and item.extension.lower() == "m4a"):
            # M4A é um contêiner. O mkvextract gera AAC bruto; portanto,
            # usamos o FFmpeg só para remuxar a faixa, sem recodificá-la.
            return self._ffmpeg_copy_command(item, output)
        if item.engine == "mkvtoolnix" and mth.uso_mkvtoolnix_habilitado():
            mkvextract = self._get_mkvextract_path()
            if item.kind == "tracks" or item.kind in {"video", "audio", "subtitle"}:
                return [mkvextract, item.source_path, "tracks", f"{item.mkv_id}:{output}"]
            if item.kind == "attachment":
                return [mkvextract, item.source_path, "attachments", f"{item.mkv_id}:{output}"]
            if item.kind == "chapters":
                return [mkvextract, item.source_path, "chapters", "--simple", str(output)]
            if item.kind == "tags":
                return [mkvextract, item.source_path, "tags", str(output)]
            raise RuntimeError(tr("extract_mkv_kind_unsupported"))

        if item.kind == "attachment":
            return self._ffmpeg_attachment_command(item, output)
        return self._ffmpeg_copy_command(item, output)

    def _ffmpeg_attachment_command(self, item: ExtractionItem, output: Path) -> list[str]:
        ffmpeg = self._get_ffmpeg_path()
        if item.stream_index is None:
            raise RuntimeError(tr("extract_attachment_index_missing"))
        return [str(ffmpeg), "-y", "-v", "error", f"-dump_attachment:{item.stream_index}",
                str(output), "-i", item.source_path]

    def _ffmpeg_copy_command(self, item: ExtractionItem, output: Path) -> list[str]:
        ffmpeg = self._get_ffmpeg_path()
        stream_index = self._ffmpeg_stream_index(item)
        codec_args = self._ffmpeg_output_args(item)
        return [ffmpeg, "-y", "-v", "error", "-nostats", "-progress", "pipe:1", "-i", item.source_path,
                "-map", f"0:{stream_index}", *codec_args, str(output)]

    def _mka_bundle_command(self, item: ExtractionItem, output: Path) -> list[str]:
        """Remuxa áudio, legendas e capítulos selecionados em um único MKA."""
        tracks = [
            entry for entry in item.bundle_items
            if entry.kind in {"audio", "subtitle"}
        ]
        if not tracks:
            raise RuntimeError(tr("extract_mka_tracks_required"))
        command = [
            self._get_ffmpeg_path(), "-y", "-v", "error", "-nostats",
            "-progress", "pipe:1", "-i", item.source_path,
        ]
        for track in tracks:
            command.extend(["-map", f"0:{self._ffmpeg_stream_index(track)}"])
        include_chapters = any(
            entry.kind == "chapters" for entry in item.bundle_items
        )
        command.extend([
            "-map_metadata", "0",
            "-map_chapters", "0" if include_chapters else "-1",
            "-c", "copy",
            str(output),
        ])
        return command

    def _ffmpeg_output_args(self, item: ExtractionItem) -> list[str]:
        if self._requires_srt_conversion(item):
            return ["-c:s", "srt"]
        if item.bitstream_filter:
            # O filtro remove uma camada já existente do bitstream. ``copy``
            # garante que não há decodificação nem recodificação de áudio.
            return ["-c:a", "copy", "-bsf:a", item.bitstream_filter]
        return ["-c", "copy"]

    @staticmethod
    def _requires_srt_conversion(item: ExtractionItem) -> bool:
        codec = re.sub(r"[^a-z0-9]+", "_", str(item.codec or "").lower()).strip("_")
        return item.kind == "subtitle" and codec in {"mov_text", "tx3g"}

    @staticmethod
    def _operation_percent(output_line: str, duration_seconds: float | None) -> float | None:
        """Lê tanto percentuais do mkvextract quanto o progresso do FFmpeg."""
        percent_match = re.search(r"(?<!\d)(\d{1,3}(?:[.,]\d+)?)\s*%", output_line)
        if percent_match:
            return max(0.0, min(100.0, float(percent_match.group(1).replace(",", "."))))
        if not duration_seconds:
            return None
        time_match = re.match(r"out_time_us=(\d+)$", output_line.strip())
        if not time_match:
            return None
        elapsed_seconds = int(time_match.group(1)) / 1_000_000
        return max(0.0, min(100.0, elapsed_seconds * 100 / duration_seconds))

    @staticmethod
    def _job_kind(item: ExtractionItem) -> str:
        """Define quais faixas podem compartilhar uma única leitura do arquivo."""
        if item.kind == "mka":
            return "mka"
        if (
            item.bitstream_filter
            and item.engine == "mkvtoolnix"
            and mth.uso_mkvtoolnix_habilitado()
            and mth.core_extraction_option(item.bitstream_filter)
        ):
            return "mkvtoolnix_audio_core"
        if (
            item.engine == "mkvtoolnix"
            and mth.uso_mkvtoolnix_habilitado()
            and item.kind in {"video", "audio", "subtitle"}
            and not ExtractionWorker._requires_srt_conversion(item)
            and not item.bitstream_filter
            and not (item.kind == "audio" and is_aac_codec(item.codec) and item.extension.lower() == "m4a")
        ):
            return "mkvextract_tracks"
        if item.kind in {"video", "audio", "subtitle"}:
            return "ffmpeg_tracks"
        return "single"

    def _jobs(self) -> list[tuple[str, list[tuple[int, ExtractionItem]]]]:
        """Agrupa faixas do mesmo vídeo preservando a ordem da fila."""
        grouped: dict[tuple[str, str], list[tuple[int, ExtractionItem]]] = {}
        first_index: dict[tuple[str, str], int] = {}
        for index, item in enumerate(self.items):
            kind = self._job_kind(item)
            key = (
                (item.source_path, kind)
                if kind not in {"single", "mka", "mkvtoolnix_audio_core"}
                else (f"{index}:{item.source_path}", kind)
            )
            grouped.setdefault(key, []).append((index, item))
            first_index.setdefault(key, index)
        return [
            (key[1], records)
            for key, records in sorted(grouped.items(), key=lambda entry: first_index[entry[0]])
        ]

    def _mkvextract_tracks_command(
        self, records: list[tuple[int, ExtractionItem, Path, Path]]
    ) -> list[str]:
        mkvextract = self._get_mkvextract_path()
        source = records[0][1].source_path
        tracks = []
        for _index, item, _output, temporary in records:
            if item.mkv_id is None:
                raise RuntimeError(tr("extract_mkv_track_id_missing"))
            tracks.append(f"{item.mkv_id}:{temporary}")
        return [mkvextract, source, "tracks", *tracks]

    def _ffmpeg_tracks_command(
        self, records: list[tuple[int, ExtractionItem, Path, Path]]
    ) -> list[str]:
        source = records[0][1].source_path
        command = [
            self._get_ffmpeg_path(), "-y", "-v", "error", "-nostats", "-progress", "pipe:1",
            "-i", source,
        ]
        for _index, item, _output, temporary in records:
            codec_args = self._ffmpeg_output_args(item)
            command.extend([
                "-map", f"0:{self._ffmpeg_stream_index(item)}", *codec_args,
                str(temporary),
            ])
        return command

    def _mkvtoolnix_audio_core_commands(
        self, record: tuple[int, ExtractionItem, Path, Path],
    ) -> tuple[list[list[str]], Path]:
        """Gera um núcleo suportado pelo MKVToolNix e o extrai em seguida."""
        _index, item, _output, temporary = record
        if item.mkv_id is None:
            raise RuntimeError(tr("extract_audio_mkv_id_missing"))
        core_option = mth.core_extraction_option(item.bitstream_filter)
        if not core_option:
            raise RuntimeError(tr("extract_core_unsupported"))
        intermediate = temporary.with_name(
            f".{temporary.stem}.core-{uuid4().hex}.mka"
        )
        mkvmerge = self._get_mkvmerge_path()
        mkvextract = self._get_mkvextract_path()
        merge = [
            mkvmerge, "-o", str(intermediate), "--no-video", "--no-subtitles",
            "--no-attachments", "--no-chapters", "--no-global-tags",
            "--no-track-tags", "--audio-tracks", str(item.mkv_id),
            core_option, str(item.mkv_id), item.source_path,
        ]
        extract = [mkvextract, str(intermediate), "tracks", f"0:{temporary}"]
        return [merge, extract], intermediate

    def run(self) -> None:
        self.published_paths = []
        completed = self.published_paths
        temporary_paths: set[Path] = set()
        try:
            total = max(1, len(self.items))
            items_per_source = Counter(item.source_path for item in self.items)
            completed_per_source: dict[str, int] = defaultdict(int)
            source_started_at: dict[str, float] = {}
            completed_count = 0
            for job_kind, job_items in self._jobs():
                if self._cancelled:
                    raise InterruptedError(tr("extract_cancelled_by_user"))
                records: list[tuple[int, ExtractionItem, Path, Path]] = []
                for index, item in job_items:
                    if not item.supported:
                        raise RuntimeError(item.reason)
                    output = self._output_path(item, index)
                    temporary = working_output_path(output, label="extract")
                    records.append((index, item, output, temporary))
                    temporary_paths.add(temporary)

                first_item = records[0][1]
                source_name = Path(first_item.source_path).name
                source_total = items_per_source[first_item.source_path]
                source_completed = completed_per_source[first_item.source_path]
                source_started_at.setdefault(first_item.source_path, monotonic())
                self.progress.emit(
                    tr("extract_progress_file").format(value0=source_name), completed_count * 100 / total
                )
                self.source_progress.emit(first_item.source_path, source_completed * 100 / source_total)
                auxiliary_paths: set[Path] = set()
                if job_kind == "mkvextract_tracks":
                    commands = [self._mkvextract_tracks_command(records)]
                elif job_kind == "mka":
                    commands = [self._mka_bundle_command(first_item, records[0][3])]
                elif job_kind == "mkvtoolnix_audio_core":
                    commands, intermediate = self._mkvtoolnix_audio_core_commands(records[0])
                    auxiliary_paths.add(intermediate)
                    temporary_paths.add(intermediate)
                elif job_kind == "ffmpeg_tracks":
                    commands = [self._ffmpeg_tracks_command(records)]
                else:
                    commands = [self._command(first_item, records[0][3])]
                details = []
                duration_seconds = max(
                    (record[1].duration_seconds or 0 for record in records), default=0
                ) or None
                self.source_indeterminate.emit(
                    first_item.source_path, duration_seconds is None
                )
                for command_index, command in enumerate(commands):
                    self.log.emit(tr("extract_log_prefix") + " " + " ".join(str(part) for part in command))

                    def on_line(line):
                        if line.strip():
                            details.append(line.strip())
                            operation_percent = self._operation_percent(
                                line, duration_seconds
                            )
                            if operation_percent is not None:
                                command_fraction = (
                                    command_index + operation_percent / 100
                                ) / len(commands)
                                source_percent = (
                                    source_completed + command_fraction * len(records)
                                ) * 100 / source_total
                                self.source_progress.emit(first_item.source_path, source_percent)
                                overall_percent = (
                                    completed_count + command_fraction * len(records)
                                ) * 100 / total
                                self.progress.emit(
                                    tr("extract_progress_file").format(value0=source_name), overall_percent
                                )
                    process = run_streaming(
                        command, on_line, cancel_check=lambda: self._cancelled,
                        on_started=lambda process: setattr(self, "process", process),
                        creationflags=self._creationflags(),
                    )
                    self.process = None
                    if self._cancelled:
                        raise InterruptedError(tr("extract_cancelled_by_user"))
                    if process.returncode != 0:
                        detail = "\n".join(details[-8:])
                        raise RuntimeError(detail or tr("extract_file_error").format(value0=source_name))
                for auxiliary in auxiliary_paths:
                    try:
                        auxiliary.unlink(missing_ok=True)
                        temporary_paths.discard(auxiliary)
                    except OSError:
                        pass
                # Do not publish any member of a job if another member is missing.
                sources = [item.source_path for item in self.items]
                for _index, _item, output, temporary in records:
                    validate_output_file(temporary, tr("extract_output_invalid"))
                    if source_collision(output, sources):
                        raise RuntimeError(tr("extract_output_invalid"))
                for _index, _item, output, temporary in records:
                    if self._cancelled:
                        raise InterruptedError(tr("extract_cancelled_by_user"))
                    commit_output_file(temporary, output, tr("extract_output_invalid"),
                                       protected_sources=sources)
                    temporary_paths.discard(temporary)
                    completed.append(str(output))
                    self.log.emit(tr("extract_published_path").format(path=output))
                completed_count += len(records)
                completed_per_source[first_item.source_path] += len(records)
                self.source_progress.emit(
                    first_item.source_path,
                    completed_per_source[first_item.source_path] * 100 / source_total,
                )
                if completed_per_source[first_item.source_path] == source_total:
                    self.source_completed.emit(
                        first_item.source_path,
                        monotonic() - source_started_at[first_item.source_path],
                    )
                self.progress.emit(tr("extract_progress_file_done").format(value0=source_name), completed_count * 100 / total)
            self.completed.emit(completed)
        except InterruptedError:
            self.error.emit(tr("extract_cancelled_by_user"))
        except Exception as exc:
            self.error.emit(str(exc))
        finally:
            if self.process:
                terminate_process_async(self.process)
                self.process = None
            for temporary in temporary_paths:
                remove_output_file(temporary)


class ExtractionInspectionWorker(QThread):
    """Inspeciona um lote em paralelo e entrega os resultados de uma vez."""

    inspected_batch = Signal(object)

    def __init__(self, paths: list[str]):
        super().__init__()
        self.paths = list(paths)
        self._cancelled = Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def run(self) -> None:
        engines: InspectionEngines = resolve_inspection_engines(self.paths)

        def inspect_path(path: str) -> tuple[str, list[ExtractionItem], str]:
            if self._cancelled.is_set():
                return path, [], ""
            try:
                with process_cancellation(self._cancelled.is_set):
                    return path, inspect_media(path, engines), ""
            except Exception as exc:
                return path, [], str(exc)

        workers = min(3, max(1, len(self.paths)))
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="extract-inspect") as executor:
            results = list(executor.map(inspect_path, self.paths))
        if not self._cancelled.is_set():
            self.inspected_batch.emit(results)
