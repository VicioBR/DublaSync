"""Alterna somente a disposição dos mesmos controles da prévia Qt."""

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QGridLayout, QHBoxLayout, QSizePolicy, QVBoxLayout, QWidget,
)

from utils.media_preview_texts import preview_text as _t
from ui.widgets.preview_controls import PreviewSettingsButton
from ui.widgets.theme_chevron_button import ThemeChevronToolButton


class CollapsibleSection(QWidget):
    layoutChanged = Signal()

    def __init__(self, title, parent=None, *, button_class=ThemeChevronToolButton):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(4)
        self.button = button_class(self)
        self.button.setText(title)
        self.button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        self.button.setCheckable(True)
        self.button.setFixedHeight(28)
        self.button.setArrowType(Qt.ArrowType.RightArrow)
        layout.addWidget(self.button, 0, Qt.AlignmentFlag.AlignLeft)
        self.body = QWidget(self)
        self.body.setObjectName("compactSectionBody")
        layout.addWidget(self.body)
        self.body.hide()
        self.button.toggled.connect(self._set_expanded)

    def _set_expanded(self, expanded):
        self.body.setVisible(expanded)
        self.button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.layoutChanged.emit()


def _snapshot(layout):
    entries = []
    for index in range(layout.count()):
        item = layout.itemAt(index)
        spacer = item.spacerItem()
        if spacer is not None:
            size, policy = spacer.sizeHint(), spacer.sizePolicy()
            value = (size.width(), size.height(), policy.horizontalPolicy(), policy.verticalPolicy())
        else:
            value = item.widget() or item.layout()
        entries.append((value, layout.stretch(index), item.alignment()))
    return entries


def _clear(layout):
    while layout.count():
        item = layout.takeAt(0)
        if item.layout() is not None:
            item.layout().setParent(None)


def _restore(layout, entries):
    from PySide6.QtWidgets import QLayout, QSpacerItem

    _clear(layout)
    for value, stretch, alignment in entries:
        if isinstance(value, tuple):
            layout.addSpacerItem(QSpacerItem(*value))
            layout.setStretch(layout.count() - 1, stretch)
        elif isinstance(value, QLayout):
            layout.addLayout(value, stretch)
        else:
            layout.addWidget(value, stretch, alignment)


class CompactPreviewLayout(QObject):
    modeChanged = Signal(bool)
    layoutChanged = Signal()
    SETTING = "segmented_preview/compact_mode"

    def __init__(self, preview, *, complete_option=False, compact_audio_controls=None,
                 fixed_compact=False):
        super().__init__(preview)
        self.preview = preview
        self.enabled = False
        self._complete_option = complete_option
        self._fixed_compact = bool(fixed_compact)
        self.compact_audio_controls = compact_audio_controls
        self._audio_columns = []
        self._audio_slider_sizes = []
        if compact_audio_controls is not None:
            audio_layout = QHBoxLayout(compact_audio_controls)
            audio_layout.setContentsMargins(0, 0, 0, 0)
            audio_layout.setSpacing(8)
            compact_audio_controls.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
            for slider in (preview.gain, preview.volume):
                self._audio_slider_sizes.append((slider.minimumSize(), slider.maximumSize(),
                                                 slider.sizePolicy(), slider.orientation()))
                column = QVBoxLayout()
                column.setContentsMargins(0, 0, 0, 0)
                column.setSpacing(4)
                audio_layout.addLayout(column)
                self._audio_columns.append(column)
            wave_layout = preview.wave_panel.layout()
            waveform_panel = getattr(preview, "wave_tracks_panel", preview.waveform)
            wave_layout.removeWidget(waveform_panel)
            row = QHBoxLayout()
            row.setContentsMargins(0, 0, preview.CONTENT_MARGIN, 0)
            row.setSpacing(6)
            row.addWidget(waveform_panel, 1)
            row.addWidget(compact_audio_controls)
            wave_layout.addLayout(row, 1)
        option = "complete_mode" if complete_option else "compact_mode"
        self.checkbox = QCheckBox(_t(option), preview)
        self.checkbox.setObjectName("previewCompleteMode" if complete_option else "previewCompactMode")
        self.checkbox.setToolTip(_t(option + "_tip"))
        if self._fixed_compact:
            self.checkbox.hide()
            self.checkbox.setEnabled(False)
        self.checkbox.toggled.connect(self._toggle_mode)
        self._transport = _snapshot(preview._transport_layout)
        self._wave_controls = _snapshot(preview._wave_controls_layout)
        self._controls = _snapshot(preview.control_panel.layout())
        self._source_texts = tuple(preview.audio_source.itemText(index)
                                   for index in range(preview.audio_source.count()))
        self._hint_visible = not preview._preview_hint.isHidden()
        self.source_header = QWidget(preview)
        header_layout = QHBoxLayout(self.source_header)
        margin = preview.CONTENT_MARGIN if preview._embedded else 0
        header_layout.setContentsMargins(margin, 0, margin, 0)
        header_layout.addStretch()
        preview.layout().insertWidget(preview.layout().indexOf(preview.preview_splitter), self.source_header)
        self.source_header.hide()
        self.wave_header = QWidget(preview.wave_region)
        wave_layout = QHBoxLayout(self.wave_header)
        wave_layout.setContentsMargins(margin, 0, margin, 0)
        preview.wave_region.layout().insertWidget(2, self.wave_header)
        self.wave_header.hide()
        self.settings = CollapsibleSection(_t("preview_settings"), preview.control_panel,
                                           button_class=PreviewSettingsButton)
        self.settings.setObjectName("previewCompactSettings")
        self.settings.hide()
        self.settings_grid = QGridLayout(self.settings.body)
        self.settings_grid.setContentsMargins(margin, 0, margin, 0)
        self.settings.body.setMaximumWidth(480)
        self.settings_grid.setColumnStretch(1, 1)
        self.settings.layoutChanged.connect(self._refresh_size)
        preview.show_waveform.toggled.connect(self._waveform_visibility_changed)

    def apply_saved_mode(self, *, default_compact=False):
        if self._fixed_compact:
            self.set_compact_mode(True)
            return
        saved = self.preview._settings.value(self.SETTING, default_compact)
        self.set_compact_mode(str(saved).lower() in ("true", "1", "yes"))

    def set_compact_mode(self, enabled):
        enabled = bool(enabled) or self._fixed_compact
        self.checkbox.setChecked(not enabled if self._complete_option else enabled)
        # O compacto inicial mantém "Modo completo" desmarcado; aplica o
        # layout mesmo quando setChecked não precisa emitir toggled.
        self._set_mode(enabled)

    def _toggle_mode(self, checked):
        self._set_mode(not checked if self._complete_option else checked)

    def _set_mode(self, enabled):
        enabled = bool(enabled) or self._fixed_compact
        if enabled == self.enabled:
            return
        preview = self.preview
        self.enabled = enabled
        # Não há cópias dos controles: valores, sinais e foco continuam nos
        # mesmos objetos, independentemente do painel que os apresenta.
        _clear(preview._transport_layout)
        _clear(preview._wave_controls_layout)
        _clear(preview.control_panel.layout())
        if enabled:
            preview.audio_source.setItemText(0, _t("audio_original_compact"))
            preview.audio_source.setItemText(1, _t("audio_dubbed_compact"))
            transport = preview._transport_layout
            transport.addStretch()
            for widget in (preview.btn_play, preview.btn_previous, preview.btn_next,
                           preview.btn_loop, preview.btn_zoom_in, preview.btn_zoom_out,
                           preview.jump_buttons[-5], preview.jump_buttons[-1],
                           preview.jump_buttons[1], preview.jump_buttons[5],
                           preview.btn_fullscreen):
                transport.addWidget(widget)
                widget.show()
            transport.addStretch()
            preview.wave_footer.hide()
            if self.compact_audio_controls is not None:
                for column, icon, slider in zip(self._audio_columns,
                                               (preview.gain_label, preview._volume_label),
                                               (preview.gain, preview.volume)):
                    slider.setOrientation(Qt.Orientation.Vertical)
                    slider.setFixedWidth(24)
                    slider.setMinimumHeight(32)
                    slider.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Expanding)
                    column.addWidget(slider, 1, Qt.AlignmentFlag.AlignHCenter)
                    column.addWidget(icon, 0, Qt.AlignmentFlag.AlignHCenter)
                    slider.show()
                    icon.show()
                self.compact_audio_controls.show()
            else:
                for row, widgets in enumerate((
                    (preview._volume_label,),
                    (preview.gain_label, preview.gain),
                )):
                    for column, widget in enumerate(widgets):
                        self.settings_grid.addWidget(widget, row, column)
                        widget.show()
                volume_row = QHBoxLayout()
                volume_row.setContentsMargins(0, 0, 0, 0)
                volume_row.setSpacing(preview._wave_controls_layout.spacing())
                volume_row.addWidget(preview.volume)
                volume_row.addStretch()
                self.settings_grid.addLayout(volume_row, 0, 1)
                preview.volume.show()
            controls = preview.control_panel.layout()
            controls.addLayout(preview._time_row_layout)
            preview._time_row_layout.insertWidget(
                preview._time_row_layout.indexOf(preview.selection_mode) + 1, preview.audio_source)
            if preview._embedded:
                preview._time_row_layout.removeWidget(preview.btn_use)
                preview._time_row_layout.insertWidget(
                    preview._time_row_layout.indexOf(preview.audio_source) + 1, preview.btn_use)
                preview._time_row_layout.addWidget(preview.show_waveform)
            else:
                preview._time_row_layout.insertWidget(
                    preview._time_row_layout.indexOf(preview.audio_source) + 1, preview.show_waveform)
            preview.audio_source.show()
            preview.show_waveform.show()
            if self.compact_audio_controls is None:
                controls.addWidget(self.settings.body)
                self.settings.body.show()
            controls.addWidget(preview.status)
            controls.addStretch(1)
            if not preview._embedded:
                preview._time_row_layout.addWidget(preview.btn_use)
                controls.addLayout(preview._buttons_layout)
            preview._preview_hint.hide()
            preview.wave_status.hide()
        else:
            self.source_header.hide()
            self.wave_header.hide()
            self.settings.hide()
            self.settings.body.hide()
            if self.compact_audio_controls is not None:
                self.compact_audio_controls.hide()
                for column, slider, sizes in zip(self._audio_columns,
                                               (preview.gain, preview.volume),
                                               self._audio_slider_sizes):
                    _clear(column)
                    minimum, maximum, policy, orientation = sizes
                    slider.setMinimumSize(minimum)
                    slider.setMaximumSize(maximum)
                    slider.setSizePolicy(policy)
                    slider.setOrientation(orientation)
            preview._time_row_layout.removeWidget(preview.audio_source)
            preview._time_row_layout.removeWidget(preview.show_waveform)
            if preview._embedded:
                preview._time_row_layout.removeWidget(preview.btn_use)
                preview._time_row_layout.addWidget(preview.btn_use)
            # Desanexa as caixas antes de devolvê-las ao layout completo.
            _clear(self.source_header.layout())
            self.source_header.layout().addStretch()
            _clear(self.wave_header.layout())
            _clear(self.settings_grid)
            for index, text in enumerate(self._source_texts):
                preview.audio_source.setItemText(index, text)
            _restore(preview._transport_layout, self._transport)
            _restore(preview._wave_controls_layout, self._wave_controls)
            _restore(preview.control_panel.layout(), self._controls)
            if not preview._embedded:
                preview._time_row_layout.removeWidget(preview.btn_use)
                preview._buttons_layout.insertWidget(preview._buttons_layout.count(), preview.btn_use)
                preview._buttons_layout.insertWidget(0, preview.btn_fullscreen)
            preview._preview_hint.setVisible(self._hint_visible)
        preview._set_waveform_layout_visible(preview.show_waveform.isChecked(), remember_sizes=False)
        if enabled:
            preview.wave_status.hide()
            preview.wave_footer.hide()
        if not self._fixed_compact:
            preview._settings.setValue(self.SETTING, enabled)
        self.modeChanged.emit(enabled)
        self._refresh_size()

    def _refresh_size(self):
        self.preview._update_minimum_size()
        if not self.preview._embedded:
            sizes = self.preview.preview_splitter.sizes()
            required = self.preview.control_panel.minimumSizeHint().height()
            sizes[2] = required + 16
            self.preview.preview_splitter.setSizes(sizes)
        self.layoutChanged.emit()

    def _waveform_visibility_changed(self, visible):
        if self.enabled:
            self.preview.wave_status.hide()
            self.preview.wave_footer.hide()
        self._refresh_size()
