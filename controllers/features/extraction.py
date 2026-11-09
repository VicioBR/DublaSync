"""Coordenação isolada da aba Extrair."""
from __future__ import annotations

import os
from pathlib import Path
from time import monotonic
from typing import Callable

from PySide6.QtCore import QObject, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import QMessageBox

from workers.extraction_worker import ExtractionInspectionWorker, ExtractionWorker
from utils.extraction import ExtractionItem, output_filename
from utils.core_logic import format_elapsed_time
from utils.output_directory import (
    OutputDirectoryError, configured_output_directory,
    sync_output_directory_for, validate_output_directory,
)
from utils.translations import tr
from utils.qt_worker_lifecycle import retire_worker


class ExtractionController(QObject):
    def __init__(
        self,
        view,
        output_path_resolver: Callable[[str], str | None] | None = None,
    ):
        super().__init__(view)
        self.view = view
        self.tab = view.tab_extract
        self._inspection_workers: list[ExtractionInspectionWorker] = []
        self._worker: ExtractionWorker | None = None
        self._retiring_workers: list[ExtractionWorker] = []
        self._output_path_resolver = output_path_resolver
        self._overwrite_all = False
        self._started_at: float | None = None
        self.tab.inspect_requested.connect(self.inspect)
        self.tab.extract_requested.connect(self.extract)
        self.tab.cancel_requested.connect(self.cancel)
        self.tab.open_output_folder_requested.connect(self.open_output_folder)

    def inspect(self, paths: list[str]) -> None:
        worker = ExtractionInspectionWorker(paths)
        self._inspection_workers.append(worker)
        worker.inspected_batch.connect(self.tab.add_inspections)
        worker.finished_all.connect(lambda current=worker: self._finish_inspection(current))
        worker.start()

    def _finish_inspection(self, worker: ExtractionInspectionWorker) -> None:
        if worker in self._inspection_workers:
            self._inspection_workers.remove(worker)
        worker.deleteLater()
        self.tab.set_progress("", 0)

    def extract(self, items: list, destination: str) -> None:
        if self._worker and self._worker.isRunning():
            return
        self._overwrite_all = False
        try:
            output_paths = self._prepare_output_paths(items, destination)
        except (OSError, OutputDirectoryError) as exc:
            self._show_friendly_failure(str(exc), preparation=True)
            return
        if output_paths is None:
            return
        self._started_at = monotonic()
        self.tab.set_processing(True)
        self.tab.set_progress(tr("extract_started"), 0)
        self.view.log_message(f"[EXTRAIR] {tr('extract_started')}")
        worker = ExtractionWorker(items, destination, output_paths)
        self._worker = worker
        worker.progress.connect(self.tab.set_progress)
        worker.source_progress.connect(self.tab.set_file_progress)
        worker.source_indeterminate.connect(self.tab.set_file_indeterminate)
        worker.source_completed.connect(self.tab.set_file_completed)
        worker.log.connect(self.view.log_message)
        worker.completed.connect(
            lambda paths, current=worker: self._completed(current, paths)
        )
        worker.error.connect(
            lambda error, current=worker: self._error(current, error)
        )
        worker.start()

    def _prepare_output_paths(
        self,
        items: list[ExtractionItem],
        destination: str,
    ) -> list[str] | None:
        """Confirma colisões antes de iniciar a thread de extração."""
        outputs: list[str] = []
        reserved: set[str] = set()
        for item in items:
            directory = Path(destination) if destination else sync_output_directory_for(item.source_path)
            if not directory.is_dir() or not os.access(directory, os.W_OK):
                raise OSError(tr("extract_directory_write_error").format(value0=directory))
            desired = directory / output_filename(item)
            if self._path_key(desired) in reserved:
                selected = str(self._next_available_path(desired, reserved))
            else:
                selected = self._resolve_output_path(str(desired))
            if selected is None:
                return None
            if self._path_key(selected) in reserved:
                selected = str(self._next_available_path(Path(selected), reserved))
            outputs.append(selected)
            reserved.add(self._path_key(selected))
        return outputs

    def _resolve_output_path(self, desired_path: str) -> str | None:
        """Reutiliza a janela de sobrescrita já usada no Sincronizador."""
        if self._overwrite_all:
            return desired_path
        if self._output_path_resolver is not None:
            return self._output_path_resolver(
                desired_path, on_overwrite_all=self._enable_overwrite_all
            )
        return desired_path

    def _enable_overwrite_all(self) -> None:
        self._overwrite_all = True

    @staticmethod
    def _path_key(path: str | Path) -> str:
        return os.path.normcase(os.path.abspath(str(path)))

    @classmethod
    def _next_available_path(cls, desired: Path, reserved: set[str]) -> Path:
        candidate = desired
        counter = 1
        while candidate.exists() or cls._path_key(candidate) in reserved:
            candidate = desired.with_name(f"{desired.stem} ({counter}){desired.suffix}")
            counter += 1
        return candidate

    def cancel(self) -> None:
        if self._worker:
            self._worker.cancel()

    def open_output_folder(self, source_path: str, *, is_output: bool = False) -> None:
        try:
            if is_output:
                directory = validate_output_directory(Path(source_path).resolve().parent)
            else:
                configured = configured_output_directory()
                directory = validate_output_directory(configured) if configured else (
                    sync_output_directory_for(source_path) if source_path else None
                )
        except OutputDirectoryError as exc:
            self._show_friendly_failure(str(exc), preparation=True)
            return
        if directory and not QDesktopServices.openUrl(QUrl.fromLocalFile(str(directory))):
            QMessageBox.warning(
                self.view,
                tr("output_folder_error_title"),
                tr("output_folder_open_error").format(path=directory),
            )

    def _completed(self, worker: ExtractionWorker, paths: list[str]) -> None:
        if worker is not self._worker:
            return
        self._retire_worker(worker)
        self.tab.set_processing(False)
        elapsed = format_elapsed_time(monotonic() - self._started_at) if self._started_at else "00:00:00"
        self._started_at = None
        summary = tr("extract_completed_elapsed").format(
            count=len(paths), time=elapsed
        )
        self.tab.set_progress(summary, 100)
        self.view.log_message("[EXTRAIR] " + summary)
        self._show_completion_message(paths)

    def _show_completion_message(self, paths: list[str]) -> None:
        """Exibe um resumo curto; os nomes completos permanecem no log."""
        message = QMessageBox(self.view)
        message.setIcon(QMessageBox.Icon.Information)
        message.setWindowTitle(tr("popup_sucesso"))
        message.setText(tr("extract_completed_success").format(count=len(paths)))
        open_folder = message.addButton(
            tr("output_folder_open"), QMessageBox.ButtonRole.AcceptRole
        )
        ok = message.addButton("OK", QMessageBox.ButtonRole.RejectRole)
        message.setDefaultButton(ok)
        message.exec()
        if message.clickedButton() == open_folder and paths:
            self.open_output_folder(paths[0], is_output=True)

    def _error(self, worker: ExtractionWorker, error: str) -> None:
        if worker is not self._worker:
            return
        self._retire_worker(worker)
        self.tab.set_processing(False)
        self._started_at = None
        if "cancelad" in error.lower() or "canceled" in error.lower():
            message = tr("extract_cancelled")
            self.tab.set_progress(message, self.tab.progress_bar.value())
            self.view.log_message("[EXTRAIR] " + message)
            return
        self._show_friendly_failure(error)

    def _show_friendly_failure(self, technical_error: str, preparation: bool = False) -> None:
        """Oculta detalhes técnicos da janela, mantendo-os disponíveis no log."""
        self.view.log_message(tr("extract_log_technical_error") + technical_error)
        if preparation:
            title = tr("extract_prepare_failed_title")
            message = tr("extract_prepare_failed_message")
        else:
            title = tr("extract_failed_title")
            message = tr("extract_failed_message")
        self.tab.set_progress(title, self.tab.progress_bar.value())
        QMessageBox.warning(self.view, title, message)

    def _retire_worker(self, worker: ExtractionWorker | None = None) -> None:
        """Só libera a QThread depois de ela realmente parar.

        Os sinais ``completed`` e ``error`` são emitidos dentro de ``run()``.
        Portanto, recebê-los não garante que a thread já tenha terminado a
        limpeza. Destruí-la nesse ponto encerra o processo com o erro
        "QThread: Destroyed while thread is still running".
        """
        worker = worker or self._worker
        if worker is None:
            return
        if worker is self._worker:
            self._worker = None
        retire_worker(worker, retained_workers=self._retiring_workers, poll_interval_ms=50)
