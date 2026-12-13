"""Seleção das configurações que serão restauradas aos padrões."""

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QHBoxLayout, QLabel, QPushButton, QVBoxLayout,
)

from ui.widgets.tooltips import TOOLTIPS_ENABLED_KEY
from utils.mpv_settings import BACKEND_KEY, DECODING_KEY, FOLDER_KEY, FORCE_CPU_KEY
from utils.translations import tr
from utils.mpv_texts import mpv_text


# As opções não incluem os caminhos ou a instalação do FFmpeg.
RESET_SETTINGS_GROUPS = {
    "theme": ("tema",),
    "language": ("idioma",),
    "output_folder": ("pasta_saida",),
    "mkvtoolnix": ("mkvmerge_path", "usar_mkvtoolnix"),
    "player": (BACKEND_KEY, FOLDER_KEY, DECODING_KEY, FORCE_CPU_KEY),
    "analysis": ("segmented_min_variation_seconds", "segmented_variation_unit",
                 "segmented_min_negative_variation_seconds", "segmented_negative_variation_unit"),
    "segmented_analysis": ("breaks_min_variation_seconds", "breaks_variation_unit",
                        "breaks_min_negative_variation_seconds", "breaks_negative_variation_unit"),
    "preferences": (
        TOOLTIPS_ENABLED_KEY,
        "extract_preferred_language",
        "extract_aac_format_prompt_hidden", "extract_aac_format",
        "extract_mka_format_prompt_hidden", "extract_mka_format",
        "segmented_recode_prompt_hidden", "segmented_recode_mode",
        "breaks_recode_prompt_hidden", "breaks_recode_mode",
        "mkvmerge_recommendation_dismissed", "segmented_preview",
        "complete_analysis",
    ),
}


class ResetSettingsDialog(QDialog):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("reset_settings_title"))
        self.setMinimumWidth(560)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 18, 16, 14)
        layout.setSpacing(12)
        self.warning_label = QLabel(tr("reset_settings_warning"))
        self.warning_label.setWordWrap(True)
        layout.addWidget(self.warning_label)
        layout.addSpacing(6)
        prompt = QLabel(tr("reset_settings_prompt"))
        prompt.setWordWrap(True)
        layout.addWidget(prompt)

        self.checkboxes = {}
        for option in (*RESET_SETTINGS_GROUPS, "logs"):
            checkbox = QCheckBox(mpv_text("reset") if option == "player" else tr(f"reset_settings_option_{option}"))
            checkbox.setObjectName(f"reset_{option}")
            checkbox.setCursor(Qt.CursorShape.PointingHandCursor)
            checkbox.setChecked(option != "logs")
            checkbox.toggled.connect(self._update_reset_button)
            self.checkboxes[option] = checkbox
            layout.addWidget(checkbox)

        layout.addSpacing(6)
        buttons = QHBoxLayout()
        buttons.addStretch()
        self.btn_cancel = QPushButton(tr("btn_cancelar"))
        self.btn_reset = QPushButton(tr("reset_settings_confirm"))
        self.btn_cancel.setDefault(True)
        self.btn_reset.setAutoDefault(False)
        self.btn_cancel.clicked.connect(self.reject)
        self.btn_reset.clicked.connect(self.accept)
        for button in (self.btn_cancel, self.btn_reset):
            button.setMinimumHeight(36)
            button.setCursor(Qt.CursorShape.PointingHandCursor)
            buttons.addWidget(button)
        layout.addLayout(buttons)

    def selected_options(self) -> set[str]:
        return {key for key, checkbox in self.checkboxes.items() if checkbox.isChecked()}

    def _update_reset_button(self) -> None:
        self.btn_reset.setEnabled(bool(self.selected_options()))
