"""Menu e aplicação da preferência de layout nas revisões de análise."""

from PySide6.QtCore import QSize, Qt
from PySide6.QtWidgets import QMenu

from ui.widgets.theme_chevron_button import ThemeChevronPushButton
from ui.widgets.tooltips import show_preview_tooltip
from ui.widgets.window_layout import install_half_screen_resize, place_analysis_centered
from utils.analysis_layout_settings import (
    AnalysisLayout, clear_analysis_layout, load_analysis_layout, save_analysis_layout,
)
from utils.media_preview_texts import preview_text


class AnalysisLayoutMixin:
    def _install_layout_menu(self):
        self._opening_custom_layout = None
        self.btn_layout = ThemeChevronPushButton("", self)
        self.btn_layout.setObjectName("analysisLayoutButton")
        self.btn_layout.setAutoDefault(False)
        menu = QMenu(self.btn_layout)
        self.action_save_layout = menu.addAction("")
        self.action_load_layout = menu.addAction("")
        menu.addSeparator()
        self.action_reset_layout = menu.addAction("")
        self.action_save_layout.triggered.connect(self._save_current_layout)
        self.action_load_layout.triggered.connect(self._load_saved_layout)
        self.action_reset_layout.triggered.connect(self._reset_saved_layout)
        menu.aboutToShow.connect(self._update_layout_menu)
        self.btn_layout.setMenu(menu)
        self.selection_buttons.insertWidget(self.selection_buttons.indexOf(self.btn_project) + 1, self.btn_layout)
        self._retranslate_layout_menu()
        self._update_layout_menu()

    def _retranslate_project_menu(self):
        super()._retranslate_project_menu()
        if hasattr(self, "btn_layout"):
            self._retranslate_layout_menu()

    def _retranslate_layout_menu(self):
        self.btn_layout.setText(preview_text("layout_button"))
        self.btn_layout.setToolTip(preview_text("layout_tip"))
        self.action_save_layout.setText(preview_text("layout_save"))
        self.action_load_layout.setText(preview_text("layout_load"))
        self.action_reset_layout.setText(preview_text("layout_reset"))

    def _update_layout_menu(self):
        self.action_load_layout.setEnabled(load_analysis_layout(self.preview._settings) is not None)

    def _layout_notice(self, key):
        button = self.btn_layout
        show_preview_tooltip(button.mapToGlobal(button.rect().bottomLeft()),
                             preview_text(key), button, button.rect())

    def _layout_chart_button(self):
        if hasattr(self, "segmented_analysis"):
            return self.segmented_analysis.button
        if self.analysis_panel is not None:
            return self.compact_analysis.button if self.compact_layout.enabled else self.analysis_panel.btn_chart
        return None

    def _save_current_layout(self):
        preview = self.preview
        window = self.window()
        maximized = window.isMaximized()
        normal = window.normalGeometry().size()
        size = normal if maximized and not normal.isEmpty() else window.size()
        tracks = preview.dual_waveform.splitter
        original, adjusted = (max(1, height or tracks.widget(index).minimumSizeHint().height())
                              for index, height in enumerate(tracks.sizes()))
        previous = load_analysis_layout(preview._settings)
        video_height = (preview.preview_splitter.sizes()[0] if preview._reference_has_video
                        else previous.video_height if previous is not None else None)
        chart = self._layout_chart_button()
        layout = AnalysisLayout(size.width(), size.height(), maximized, video_height, original, adjusted,
                                preview.show_waveform.isChecked(), self.btn_points.isChecked(),
                                chart is not None and chart.isChecked())
        saved = save_analysis_layout(preview._settings, layout)
        self._update_layout_menu()
        self._layout_notice("layout_saved" if saved else "layout_storage_error")

    def _load_saved_layout(self):
        layout = load_analysis_layout(self.preview._settings)
        if layout is None:
            self.action_load_layout.setEnabled(False)
            return
        self._change_analysis_layout(layout)
        self._layout_notice("layout_loaded")

    def _reset_saved_layout(self):
        if not clear_analysis_layout(self.preview._settings):
            self._layout_notice("layout_storage_error")
            return
        self._update_layout_menu()
        self._change_analysis_layout(None)
        self._layout_notice("layout_reset_done")

    def _change_analysis_layout(self, layout):
        window = self.window()
        updates = window.updatesEnabled()
        window.setUpdatesEnabled(False)
        try:
            self._apply_analysis_layout(layout)
            self.finish_opening_layout()
        finally:
            window.setUpdatesEnabled(updates)

    def _prepare_custom_layout(self):
        self._opening_custom_layout = load_analysis_layout(self.preview._settings)
        if self._opening_custom_layout is not None:
            self._automatic_workspace_size = False
            self.preview.set_layout_waveform_visibility(self._opening_custom_layout.waveforms_visible)

    def _apply_analysis_layout(self, layout):
        preview = self.preview
        window = self.window()
        tracks = preview.dual_waveform.splitter
        self._automatic_workspace_size = layout is None
        self._workspace_fit_timer.stop()
        self._workspace_fit_pending = False
        window.setWindowState(Qt.WindowState.WindowNoState)
        size = QSize(layout.window_width, layout.window_height) if layout is not None else None
        window._analysis_positioned = place_analysis_centered(window, size)
        chart = self._layout_chart_button()
        self.btn_points.setChecked(layout.checkpoints_expanded if layout is not None else True)
        if chart is not None:
            chart.setChecked(layout is not None and layout.chart_expanded)
        preview._waveform_split_sizes = None
        if layout is None:
            tracks.release_requested_height()
            preview.set_layout_waveform_visibility(preview.preferred_waveform_visibility())
            preview._waveform_split_sizes = None
            return

        scale = min(1., window.width() / size.width(), window.height() / size.height())
        preview.set_layout_waveform_visibility(layout.waveforms_visible)
        preview._waveform_split_sizes = None
        tracks.setSizes([round(layout.original_height * scale), round(layout.adjusted_height * scale)])
        panel = tracks.parentWidget()
        splitter = preview.preview_splitter
        while panel is not splitter:
            panel.layout().invalidate()
            panel.layout().activate()
            panel = panel.parentWidget()
        video, _ = splitter.sizes()
        if layout.video_height is not None and preview._reference_has_video:
            video = round(layout.video_height * scale)
            if layout.video_height:
                video = max(1, video)
        splitter.setSizes([video, preview.wave_region.minimumSizeHint().height()])
        if layout.maximized:
            install_half_screen_resize(window).maximize_saved_layout()
