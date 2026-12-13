"""Tópicos contextuais da janela principal do DublaSync."""

from ui.dialogs.analysis_help import ContextualHelp
from utils.shortcut_manager import ShortcutManager


class MainWindowHelp(ContextualHelp):
    def __init__(self, window):
        super().__init__(window, ShortcutManager(window), self._show_in_tab)
        self._tab_topics = {
            window.tab_sync: "synchronizer",
            window.tab_batch: "batch",
            window.tab_extract: "extraction",
            window.tab_lipsync: "diagnostics.lipsync",
            window.tab_log: "diagnostics.log",
            window.tab_config: "settings",
            window.tab_about: "main-window.tabs",
            window.tab_help: "main-window.help",
        }
        self._associate_main_controls()

    def _associate_main_controls(self):
        window = self.owner
        batch, extraction, settings = window.tab_batch, window.tab_extract, window.settings_page
        for topic, *controls in (
            ("media-inputs.tracks", window.card_guide, window.card_dubbed),
            ("media-inputs.auxiliary", window.auxiliary_audio),
            ("synchronizer.report", window.btn_analyze, window.result_label),
            ("synchronizer.troubleshooting", window.btn_cancel, window.console_text),
            ("main-window.controls", window.progress_bar, window.progress_lbl),
            ("batch.pairing", batch.card_references, batch.card_dubbings, batch.auxiliary_checkbox,
             batch.pairing_table),
            ("batch.analysis", batch.btn_analyze_sync),
            ("batch.projects", batch.btn_open_project, batch.btn_save_project, batch.btn_export_report),
            ("batch.output", batch.btn_sync_audio, batch.btn_sync_video, batch.btn_cancel,
             batch.btn_output_folder, batch.progress_bar, batch.progress_label),
            ("extraction.inventory", extraction.tree, extraction.btn_expand,
             extraction.btn_remove, extraction.btn_toggle_all, extraction.btn_extract),
            ("extraction.filters", extraction.btn_preferred_language),
            ("extraction.formats", extraction.btn_open_output, extraction.btn_cancel,
             extraction.progress_bar, extraction.progress_label),
            ("settings.preferences", settings.language, settings.show_tooltips, settings.source,
             settings.custom, settings.output_path, settings.choose_output, settings.open_output,
             settings.track_language, *(button for button, _ in settings.theme_buttons.values())),
            ("settings.analysis", settings.complete_analysis, settings.temporal,
             settings.segmented, settings.apply_limits),
            ("settings.tools", settings.player, settings.ffmpeg_status, settings.ffmpeg_button,
             settings.use_mkv, settings.mkv_path, settings.choose_mkv),
            ("settings.storage", settings.storage_button, settings.restore_button),
            ("shortcuts.reference", settings.keyboard_shortcuts_button),
            ("diagnostics.lipsync", window.lipsync_text),
            ("diagnostics.log", window.log_text, window.btn_open_synclog,
             window.btn_open_synclog_folder, window.synclog_status_label),
            ("main-window.tabs", window.about_text),
        ):
            for control in controls:
                self.associate(control, topic)

    def associate_sync_outputs(self, controller):
        for control, topic in (
            (controller.btn_mux, "synchronizer.video"),
            (controller.btn_sync_audio, "synchronizer.audio"),
            (controller.btn_temporal, "introduction.temporal"),
            (controller.btn_segmented, "introduction.segmented"),
            (controller.btn_cmd, "synchronizer.report"),
            (controller.btn_output_folder, "settings.preferences"),
        ):
            self.associate(control, topic)

    def _widget_topic(self, widget, global_pos):
        tabs = self.owner.tabs
        bar = tabs.tabBar()
        if widget is bar and global_pos is not None:
            index = bar.tabAt(bar.mapFromGlobal(global_pos))
            return self._tab_topics.get(tabs.widget(index), "")
        return super()._widget_topic(widget, global_pos)

    def _show_in_tab(self, topic):
        window = self.owner
        page = window.tabs.currentWidget()
        if page is window.tab_help and not topic:
            return
        window.tabs.setCurrentWidget(window.tab_help)
        destination = topic or self._tab_topics.get(page, "introduction")
        window.help_center.open_topic(destination)
