"""Read media metadata in a cancellable worker while a modal progress UI is open."""
from PySide6.QtCore import QThread, Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QLabel, QProgressBar, QVBoxLayout
from shiboken6 import isValid
from utils.qt_worker_lifecycle import retire_worker
from utils.translations import tr


class MediaMetadataWorker(QThread):
    def __init__(self, paths, probe):
        super().__init__()
        self.paths = tuple(paths)
        self.probe = probe
        self.result = None
        self.error = None

    def cancel(self):
        self.requestInterruption()

    def run(self):
        try:
            result = []
            for path in self.paths:
                if self.isInterruptionRequested():
                    return
                result.append(self.probe(path, cancel_check=self.isInterruptionRequested))
            if not self.isInterruptionRequested():
                self.result = tuple(result)
        except Exception as error:
            if not self.isInterruptionRequested():
                self.error = error


def inspect_media_with_progress(parent, paths, probe, *, retained_workers):
    """Return metadata or None on cancel; never wait for a running child in the GUI."""
    dialog = QDialog(parent)
    dialog.setWindowTitle(tr("extract_inspecting"))
    dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
    layout = QVBoxLayout(dialog)
    layout.addWidget(QLabel(tr("extract_inspecting"), dialog))
    progress = QProgressBar(dialog)
    progress.setRange(0, 0)
    layout.addWidget(progress)
    buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Cancel, parent=dialog)
    buttons.button(QDialogButtonBox.StandardButton.Cancel).setText(tr("btn_cancelar"))
    buttons.rejected.connect(dialog.reject)
    layout.addWidget(buttons)
    worker = MediaMetadataWorker(paths, probe)
    retained_workers.append(worker)
    worker.finished.connect(dialog.accept, Qt.ConnectionType.QueuedConnection)
    accepted = False
    try:
        worker.start()
        accepted = dialog.exec() == QDialog.DialogCode.Accepted
        if not accepted or not isValid(parent) or worker.isInterruptionRequested():
            return None
        if worker.error is not None:
            raise worker.error
        return worker.result
    finally:
        # Closing the dialog must not destroy a thread that is still probing.
        if isValid(dialog):
            try:
                worker.finished.disconnect(dialog.accept)
            except (RuntimeError, TypeError):
                pass
            dialog.deleteLater()
        retire_worker(worker, cancel=not accepted, retained_workers=retained_workers)
