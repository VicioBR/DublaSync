"""Ações de abrir/salvar lote e exportar relatório, independentes da sincronização."""

from pathlib import Path

from PySide6.QtCore import QObject
from PySide6.QtWidgets import QFileDialog, QMessageBox

from ui.batch_sync import episode_label
from utils.batch_project import (
    BatchProjectError, export_report, load_project, missing_project_files,
    relocate_project, restore_project, save_project,
)
from utils.batch_project_texts import project_text as pt
from utils.translations import tr


class BatchProjectController(QObject):
    def __init__(self, view):
        super().__init__(view)
        self.view = view
        self.tab = view.tab_batch
        self.tab.open_project_requested.connect(self.open)
        self.tab.save_project_requested.connect(self.save)
        self.tab.export_report_requested.connect(self.export)

    def _error(self, error):
        QMessageBox.critical(self.view, tr("popup_erro"), pt("error").format(error=error))

    def _destination(self, title: str, name: str, file_filter: str, suffix: str) -> str:
        path, _ = QFileDialog.getSaveFileName(self.view, title, name, file_filter)
        if path and Path(path).suffix.lower() != suffix:
            path += suffix
            if Path(path).exists() and QMessageBox.question(
                self.view, title, pt("overwrite").format(path=path),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
            ) != QMessageBox.StandardButton.Yes:
                return ""
        return path

    def save(self) -> None:
        if self.tab._processing or not self.tab.btn_save_project.isEnabled():
            return
        path = self._destination(pt("save_title"), pt("default_name"), pt("project_filter"), ".json")
        if not path:
            return
        try:
            save_project(path, self.tab.project_state())
        except (OSError, ValueError, TypeError) as exc:
            self._error(exc)
            return
        self.tab._set_progress_status(pt("saved_status"))
        self.tab.progress_label.setToolTip(pt("saved").format(path=path))

    def export(self) -> None:
        if self.tab._processing or not self.tab.btn_export_report.isEnabled():
            return
        path = self._destination(pt("report_title"), pt("report_name"), pt("report_filter"), ".csv")
        if not path:
            return
        headers = [
            pt("selected"), tr("batch_col_episode"), tr("batch_col_reference"), tr("batch_col_dubbing"),
            pt("reference_track"), pt("dubbing_track"), pt("delay_ms"), pt("offset_seconds"),
            tr("batch_col_fps"), pt("factor"), tr("batch_col_status"), pt("reference_path"), pt("dubbing_path"),
        ]
        try:
            export_report(path, self.tab.project_state(), episode_label=episode_label, headers=headers)
        except (OSError, ValueError, TypeError) as exc:
            self._error(exc)
            return
        self.tab._set_progress_status(pt("exported_status"))
        self.tab.progress_label.setToolTip(pt("exported").format(path=path))

    def open(self) -> None:
        if self.tab._processing:
            return
        path, _ = QFileDialog.getOpenFileName(self.view, pt("open_title"), "", pt("project_filter"))
        if not path:
            return
        try:
            document = load_project(path)
            missing = missing_project_files(document)
            if missing and QMessageBox.question(
                self.view, pt("locate_title"), pt("locate").format(count=len(missing), files="\n".join(missing[:8])),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            ) == QMessageBox.StandardButton.Yes:
                folder = QFileDialog.getExistingDirectory(self.view, pt("locate_title"), str(Path(path).parent))
                if folder:
                    document = relocate_project(document, folder)
            state, issues = restore_project(document)
        except (OSError, BatchProjectError) as exc:
            self._error(exc)
            return
        if (self.tab.reference_files or self.tab.dubbed_files or self.tab.subtitle_files) and QMessageBox.question(
            self.view, pt("open_title"), pt("replace"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
        ) != QMessageBox.StandardButton.Yes:
            return
        self.tab.restore_project_state(state)
        ready = len(state["analyses"])
        self.tab._set_progress_status(pt("loaded").format(ready=ready, pending=len(state["references"]) - ready))
        if issues:
            details = "\n".join(f"{Path(reference).name}: {pt(reason)}" for reference, reason in list(issues.items())[:8])
            QMessageBox.warning(self.view, pt("open_title"), pt("review").format(count=len(issues), files=details))
