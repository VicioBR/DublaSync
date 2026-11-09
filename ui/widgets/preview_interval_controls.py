"""Botão, intervalo e separadores da prévia nas duas análises."""

import math

from PySide6.QtWidgets import QFrame, QHBoxLayout, QLabel, QPushButton, QSizePolicy, QWidget

from ui.dialogs.temporal_analysis_dialogs import _parse_time_text
from ui.widgets.preview_controls import PREVIEW_BUTTON_HEIGHT
from ui.widgets.video_time_edit import VideoTimeEdit
from utils.core_logic import format_time
from utils.media_preview_texts import preview_text as _t


class PreviewIntervalControls(QWidget):
    def __init__(self, dialog):
        super().__init__(dialog.points_panel)
        self.dialog = dialog
        self.setObjectName("analysisPreviewInterval")
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.separators = []
        self._top_separators = [self._separator(dialog.preview.control_panel) for _ in range(3)]
        self._sync_top_separators()
        dialog.compact_layout.modeChanged.connect(self._sync_top_separators)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        self.separator = self._separator(self)
        layout.addWidget(self.separator)
        self.button = QPushButton(_t("preview_watermark"), self)
        self.button.setAutoDefault(False)
        self.button.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
        self.button.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.button.setToolTip(_t("preview_current_tip"))
        self.button.clicked.connect(self.check)
        layout.addWidget(self.button)
        self.start = VideoTimeEdit(self)
        self.end = VideoTimeEdit(self)
        for field, key in ((self.start, "preview_interval_start"), (self.end, "preview_interval_end")):
            group = QWidget(self)
            group.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            group_layout = QHBoxLayout(group)
            group_layout.setContentsMargins(0, 0, 0, 0)
            group_layout.setSpacing(4)
            label = QLabel(_t(key), group)
            label.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
            label.setBuddy(field)
            group_layout.addWidget(label)
            group_layout.addWidget(field)
            layout.addWidget(group)
            field.setFixedHeight(PREVIEW_BUTTON_HEIGHT)
            field.setToolTip(_t("preview_current_tip"))
            field.textChanged.connect(lambda _text, edit=field: self._fit(edit))
            field.textEdited.connect(self.edited)
            field.editingFinished.connect(lambda: dialog.preview.plan_changed(waveform_changed=False))
            field.stepRequested.connect(
                lambda direction, section, edit=field: self._step(edit, direction, section))
        self.load(dialog._active_row)
        self.set_theme()

    def _separator(self, parent):
        separator = QFrame(parent)
        separator.setFixedSize(1, PREVIEW_BUTTON_HEIGHT - 8)
        self.separators.append(separator)
        return separator

    def _sync_top_separators(self, *args):
        preview = self.dialog.preview
        row = preview._time_row_layout
        for separator, control in zip(self._top_separators,
                                      (preview.selection_mode, preview.audio_source, preview.btn_use)):
            row.removeWidget(separator)
            index = row.indexOf(control)
            if index >= 0:
                row.insertWidget(index, separator)
            separator.setVisible(index >= 0)

    def _fit(self, edit):
        width = edit.fontMetrics().horizontalAdvance(edit.text() or "00:00:00.000")
        edit.setFixedWidth(width + VideoTimeEdit.TEXT_PADDING + VideoTimeEdit.ARROW_WIDTH)

    def load(self, row, center=None):
        if center is None:
            try:
                center = self.dialog._preview_interval_center(row) if row >= 0 else 0.
            except (ValueError, TypeError, IndexError):
                return
        if center is None:
            return
        start, end = self.dialog._preview_intervals.get(row, (
            format_time(max(0., center - 60.)),
            format_time(min(self.dialog._guide_dur, center + 60.))))
        self.start.setText(start)
        self.end.setText(end)

    def interval(self):
        start, end = _parse_time_text(self.start.text()), _parse_time_text(self.end.text())
        if (start is None or end is None or not math.isfinite(start) or not math.isfinite(end)
                or not 0 <= start < end <= self.dialog._guide_dur):
            raise ValueError(_t("preview_interval_invalid"))
        return start, end

    def edited(self, *args):
        self.dialog._preview_intervals[self.dialog._active_row] = (self.start.text(), self.end.text())
        self.dialog.preview.plan_changed(refresh=False, waveform_changed=False)

    def _step(self, edit, direction, section):
        value = _parse_time_text(edit.text())
        if value is None:
            return
        step = (3600., 60., 1., .001)[min(section, 3)]
        edit.setText(format_time(max(0., min(self.dialog._guide_dur, value + direction * step))))
        edit.select_section(section)
        self.edited()
        self.dialog.preview.plan_changed(waveform_changed=False)

    def check(self):
        try:
            self.interval()
        except ValueError as error:
            self.dialog._avisar(str(error))
            return
        self.dialog.preview.btn_loop.setChecked(False)
        self.dialog.preview.confirm_audio_preview(explicit=True)

    def set_theme(self):
        preview = self.dialog.preview
        for separator in self.separators:
            separator.setStyleSheet(f"background:{preview._theme_colors['border']}; border:none;")
        for field in (self.start, self.end):
            field.set_arrow_theme(*preview._time_arrow_palette)
            self._fit(field)
