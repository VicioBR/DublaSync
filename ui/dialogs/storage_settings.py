"""Persistent modal storage preferences; closing hides it without stopping maintenance."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QDialog, QDialogButtonBox, QVBoxLayout

from ui.widgets.storage_settings import StorageSettings, storage_text


class StorageSettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, False)
        self.resize(760, 620)
        self.setMinimumSize(720, 580)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 12, 12, 12)
        layout.setSpacing(8)
        self.storage = StorageSettings(self)
        layout.addWidget(self.storage)
        self.buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close, self)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        self.retranslate()

    def retranslate(self):
        self.setWindowTitle(storage_text(0))
        self.buttons.button(QDialogButtonBox.StandardButton.Close).setText(storage_text(25))
        self.storage.retranslate()
