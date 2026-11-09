"""Choose the current preview player or an optional external libmpv."""

from __future__ import annotations

import sys
from pathlib import Path

from PySide6.QtCore import QSettings, QTimer, Qt, QUrl, Signal, Slot
from PySide6.QtGui import QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QComboBox, QDialog, QFileDialog, QGridLayout, QHBoxLayout, QLabel, QLineEdit,
    QMessageBox, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)
from utils.mpv_download import MpvInstallWorker, system_install_command
from utils.mpv_settings import (
    FOLDER_KEY, MpvConfigurationError, configured_backend, default_download_directory,
    restore_default_if_mpv_missing, save_mpv_configuration,
    validate_external_folder, validate_mpv_library,
)
from utils.mpv_texts import mtr


class _PlayerComboBox(QComboBox):
    """Ajusta a largura ao player selecionado, mantendo as margens do estilo."""

    def sizeHint(self):
        size = super().sizeHint()
        metrics = self.fontMetrics()
        widest_text = max((metrics.horizontalAdvance(self.itemText(index))
                           for index in range(self.count())), default=0)
        size.setWidth(size.width() - widest_text + metrics.horizontalAdvance(self.currentText()))
        return size

    def minimumSizeHint(self):
        return self.sizeHint()


class MpvSettingsDialog(QDialog):
    worker_idle = Signal()

    def __init__(self, parent=None, settings=None, *, embedded=False):
        super().__init__(parent)
        self._embedded = embedded
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        self.settings = settings if settings is not None else QSettings("Vicio", "DublaSync")
        self._worker = None
        self._close_when_finished = False
        self.setWindowTitle(mtr("title"))
        self.setMinimumWidth(0 if embedded else 540)
        layout = QVBoxLayout(self)
        margins = (0, 0, 0, 0) if embedded else (14, 14, 14, 14)
        layout.setContentsMargins(*margins)
        layout.setSpacing(8)
        self.introduction = QLabel(mtr("intro"))
        self.introduction.setWordWrap(True)
        layout.addWidget(self.introduction)
        form = QGridLayout()
        form.setContentsMargins(0, 0, 0, 0)
        form.setHorizontalSpacing(8)
        form.setVerticalSpacing(8)
        form.setColumnStretch(1, 1)
        restore_default_if_mpv_missing(self.settings)
        self.backend = _PlayerComboBox()
        self.backend.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToContents)
        self.backend.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.backend.setCursor(Qt.CursorShape.ArrowCursor)
        self.backend.setAccessibleName(mtr("player_label"))
        self.backend.addItem(mtr("default"), "default")
        self.backend.addItem(mtr("mpv"), "mpv")
        self.backend.setCurrentIndex(1 if configured_backend(self.settings) == "mpv" else 0)
        self.backend.currentIndexChanged.connect(self.backend.updateGeometry)
        self.player_button = QPushButton(mtr("player_label"))
        self.player_button.setAutoDefault(False)
        self.player_button.clicked.connect(self.backend.showPopup)
        form.addWidget(self.player_button, 0, 0)
        form.addWidget(self.backend, 0, 1, Qt.AlignmentFlag.AlignLeft)
        saved_folder = str(self.settings.value(FOLDER_KEY, "") or "")
        self.folder = QLineEdit(saved_folder)
        self.folder.setReadOnly(True)
        self.folder.setCursorPosition(0)
        self.folder.setMinimumWidth(0)
        self.folder.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.folder.setPlaceholderText(mtr("folder_placeholder"))
        folder_palette = self.folder.palette()
        placeholder_color = folder_palette.color(QPalette.ColorRole.Text)
        placeholder_color.setAlpha(200)
        folder_palette.setColor(QPalette.ColorRole.PlaceholderText, placeholder_color)
        self.folder.setPalette(folder_palette)
        self.folder.setToolTip(self.folder.text())
        self.folder.textChanged.connect(self.folder.setToolTip)
        self.folder.setAccessibleName(mtr("folder"))
        self.choose_button = QPushButton(mtr("folder"))
        self.choose_button.setToolTip(mtr("choose_title"))
        self.choose_button.clicked.connect(self._choose_folder)
        form.addWidget(self.choose_button, 1, 0)
        form.addWidget(self.folder, 1, 1)
        self.download_button = QPushButton(mtr("download" if sys.platform == "win32" else "install"))
        self.download_button.clicked.connect(self._acquire_library)
        source_button = self.source_button = QPushButton(mtr("source"))
        source_button.setObjectName("btnCli")
        source_button.setFlat(True)
        source_button.clicked.connect(lambda: QDesktopServices.openUrl(QUrl("https://mpv.io/installation/")))
        form.addWidget(self.download_button, 2, 0)
        form.addWidget(source_button, 2, 1, Qt.AlignmentFlag.AlignLeft)
        layout.addLayout(form)
        self.hint_label = QLabel(mtr("download_hint" if sys.platform == "win32" else "system_hint"))
        self.hint_label.setWordWrap(True)
        layout.addWidget(self.hint_label)
        self.status_label = QLabel()
        self.status_label.setTextFormat(Qt.TextFormat.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.status_label.hide()
        layout.addWidget(self.status_label)
        self.saved_hint = QLabel(mtr("saved_hint"))
        self.saved_hint.setWordWrap(True)
        layout.addWidget(self.saved_hint)
        buttons = QHBoxLayout()
        buttons.setContentsMargins(0, 0, 0, 0)
        buttons.setSpacing(8)
        buttons.addStretch()
        self.cancel_button = QPushButton(mtr("cancel"))
        self.cancel_button.clicked.connect(self.reject)
        self.apply_button = QPushButton(mtr("apply"))
        self.apply_button.setDefault(not embedded)
        if embedded:
            self.apply_button.setAutoDefault(False)
            self.cancel_button.setAutoDefault(False)
        self.apply_button.clicked.connect(self._apply)
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.apply_button)
        layout.addLayout(buttons)
        if embedded:
            self.cancel_button.hide()
        controls = (self.backend, self.folder, self.player_button, self.choose_button, self.download_button,
                    source_button, self.cancel_button, self.apply_button)
        for control in controls:
            control.ensurePolished()
        control_height = max(30, *(control.fontMetrics().height() + 12 for control in controls))
        for control in controls:
            control.setFixedHeight(control_height)
        for button in controls[2:]:
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        action_width = max(80, self.cancel_button.sizeHint().width(), self.apply_button.sizeHint().width())
        self.cancel_button.setMinimumWidth(action_width)
        self.apply_button.setMinimumWidth(action_width)
        self.resize(self.minimumWidth(), self.sizeHint().height())
        self._fit_height()

    def keyPressEvent(self, event):
        if self._embedded:
            QWidget.keyPressEvent(self, event)
        else:
            super().keyPressEvent(event)

    def _fit_height(self):
        self.layout().invalidate()
        if self._embedded:
            self.updateGeometry()
            return
        height = self.layout().totalHeightForWidth(self.width())
        if height > 0:
            self.resize(self.width(), height)

    def refresh_saved(self):
        """Atualiza o painel após a restauração das configurações."""
        if self._worker is not None:
            return
        self.backend.setCurrentIndex(1 if configured_backend(self.settings) == "mpv" else 0)
        self.folder.setText(str(self.settings.value(FOLDER_KEY, "") or ""))
        self.folder.setCursorPosition(0)
        self._set_status("")

    def retranslate(self):
        self.setWindowTitle(mtr("title"))
        self.introduction.setText(mtr("intro"))
        self.backend.setItemText(0, mtr("default"))
        self.backend.setItemText(1, mtr("mpv"))
        self.backend.setAccessibleName(mtr("player_label"))
        self.player_button.setText(mtr("player_label"))
        self.folder.setPlaceholderText(mtr("folder_placeholder"))
        self.folder.setAccessibleName(mtr("folder"))
        self.choose_button.setText(mtr("folder"))
        self.choose_button.setToolTip(mtr("choose_title"))
        self.download_button.setText(mtr("download" if sys.platform == "win32" else "install"))
        self.source_button.setText(mtr("source"))
        self.hint_label.setText(mtr("download_hint" if sys.platform == "win32" else "system_hint"))
        self.saved_hint.setText(mtr("saved_hint"))
        self.cancel_button.setText(mtr("cancel"))
        self.apply_button.setText(mtr("apply"))
        self._fit_height()

    @Slot(str)
    def _set_status(self, text):
        self.status_label.setText(text)
        self.status_label.setVisible(bool(text))
        QTimer.singleShot(0, self._fit_height)

    def _message(self, text: str, *, confirm=False):
        message = QMessageBox(self)
        message.setWindowTitle(mtr("title"))
        message.setTextFormat(Qt.TextFormat.PlainText)
        message.setText(text)
        message.setIcon(QMessageBox.Icon.Question if confirm else QMessageBox.Icon.Warning)
        message.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No if confirm else QMessageBox.StandardButton.Ok)
        if confirm:
            message.setDefaultButton(QMessageBox.StandardButton.No)
        return message.exec() == QMessageBox.StandardButton.Yes

    def _choose_folder(self):
        chosen = QFileDialog.getExistingDirectory(self, mtr("choose_title"), self.folder.text() or str(Path.home()))
        if not chosen:
            return
        try:
            path = validate_external_folder(chosen)
            library = validate_mpv_library(path)
        except MpvConfigurationError as exc:
            self._message(str(exc))
            return
        self.folder.setText(str(path))
        self.folder.setCursorPosition(0)
        self.backend.setCurrentIndex(1)
        self._set_status(mtr("ready", path=str(library)))

    def _acquire_library(self):
        if sys.platform == "win32":
            self._start_worker(MpvInstallWorker(
                destination=str(default_download_directory()), parent=self,
            ))
        else:
            installation = system_install_command()
            if not installation:
                self._message(mtr("no_manager"))
                return
            command, manager = installation
            if not self._message(mtr("install_confirm", manager=manager), confirm=True):
                return
            self._start_worker(MpvInstallWorker(install_command=command, parent=self))

    def _start_worker(self, worker):
        self._worker = worker
        self._close_when_finished = False
        self._set_status(mtr("download_working"))
        for control in (self.backend, self.player_button, self.choose_button, self.download_button, self.apply_button):
            control.setEnabled(False)
        self.cancel_button.setEnabled(worker.install_command is None)
        if self._embedded:
            self.cancel_button.show()
        worker.status.connect(self._set_status)
        worker.succeeded.connect(self._installed)
        worker.failed.connect(self._failed)
        worker.finished.connect(self._worker_finished)
        worker.finished.connect(worker.deleteLater)
        worker.start()

    def _installed(self, folder: str):
        self.folder.setText(folder)
        self.folder.setCursorPosition(0)
        self.backend.setCurrentIndex(1)
        self._set_status(mtr("download_done", path=folder))

    def _failed(self, error: str):
        self._set_status(mtr("download_error", error=error))

    def _worker_finished(self):
        self._worker = None
        for control in (self.backend, self.player_button, self.choose_button, self.download_button, self.apply_button, self.cancel_button):
            control.setEnabled(True)
        if self._embedded:
            self.cancel_button.hide()
        elif self._close_when_finished:
            super().reject()
        self.worker_idle.emit()

    def _apply(self):
        if self._worker is not None:
            return
        try:
            save_mpv_configuration(self.backend.currentData(), self.folder.text(), self.settings)
        except MpvConfigurationError as exc:
            self._message(str(exc))
            return
        if self._embedded:
            self._set_status(mtr("applied"))
        else:
            super().accept()

    def reject(self):
        if self._worker is not None:
            if self._worker.install_command is not None:
                self._set_status(mtr("busy"))
            else:
                self._close_when_finished = True
                self._worker.requestInterruption()
                self.cancel_button.setEnabled(False)
            return
        if self._embedded:
            self.refresh_saved()
        else:
            super().reject()

    def closeEvent(self, event):
        if self._worker is not None:
            self.reject()
            event.ignore()
        else:
            event.accept()
