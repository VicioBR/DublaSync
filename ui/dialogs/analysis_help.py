"""Resolve a ajuda contextual dos controles e das áreas de revisão do Qt."""

from functools import lru_cache

from PySide6.QtCore import QPointF, QRectF
from PySide6.QtGui import QCursor, QFontMetricsF
from PySide6.QtWidgets import QApplication, QWidget
from shiboken6 import isValid

from utils.help_center_texts import help_locale, help_text
from utils.help_manual import HelpManual, ManualError
from utils.translations import get_idioma


@lru_cache(maxsize=2)
def _catalog(locale):
    return HelpManual(locale=locale)


class ContextualHelp:
    """Usa o tópico mais específico sob o ponteiro ou no controle com foco."""

    def __init__(self, owner, shortcuts, show_topic):
        self.owner = owner
        self.shortcuts = shortcuts
        self._show_topic = show_topic
        self.associations = {}
        owner._contextual_help = self
        shortcuts.bind("help", self.open_context)

    def associate(self, widget, topic):
        if widget is not None:
            self.associations[widget] = topic

    def open_context(self):
        app = QApplication.instance()
        position = QCursor.pos()
        pointer = app.widgetAt(position)
        topic = self.topic_at(pointer, position) or self.topic_at(app.focusWidget())
        self._show_topic(topic)

    def topic_at(self, widget, global_pos=None):
        owner = self.owner
        if (not isinstance(widget, QWidget) or not isValid(widget)
                or widget.window() is not owner.window()
                or (widget is not owner and not owner.isAncestorOf(widget))):
            return ""
        return self._resolve_topic(widget, global_pos)

    def _resolve_topic(self, widget, global_pos):
        while widget is not None:
            topic = self._widget_topic(widget, global_pos)
            if topic or widget is self.owner:
                return topic
            widget = widget.parentWidget()
        return ""

    def _widget_topic(self, widget, global_pos):
        return self.associations.get(widget, "")


class AnalysisHelp(ContextualHelp):
    """Resolve os tópicos das análises, incluindo a tabela e as waveforms."""

    def __init__(self, owner, engine, shortcuts):
        self.engine = engine
        self.table = None
        self.preview = None
        super().__init__(owner, shortcuts, self._show_analysis_topic)
        owner._analysis_help = self

    def configure_review(self, review):
        self.table = review.table
        preview = self.preview = review.preview
        for widget, topic in (
            (review.btn_points, "checkpoints.overview"),
            (review.btn_move_audio, "move-audio"),
            (review.btn_initial_smart_sync, "smart-sync.execute"),
            (review._initial_move_stack, "move-audio.initial"),
            (review.compact_restore, "history.restore"),
            (review.btn_restore_point, "history.restore"),
            (review.btn_restore, "history.restore"),
            (review.btn_toggle_all, "checkpoints.enabled"),
            (review.btn_review_undo, "history.undo"),
            (review.btn_review_redo, "history.redo"),
            (review.btn_project, "projects"),
            (review.btn_ok, "output.review"),
            (review.btn_cancel, "interface.window"),
            (preview.btn_use, "correction.insert-break"),
            (preview.btn_play, "player.playback"),
            (preview.video_stack, "player.playback"),
            (preview.timeline, "player.timeline"),
            (preview.timeline_time, "player.timeline"),
            (preview.active_player_label, "player.backend"),
            (preview.time_edit, "player.time"),
            (preview.selection_mode, "player.time"),
            (preview.btn_previous, "player.steps"),
            (preview.btn_next, "player.steps"),
            (preview.jump_buttons[-1], "player.steps"),
            (preview.jump_buttons[1], "player.steps"),
            (preview.btn_loop, "player.loop"),
            (preview.audio_source, "player.audio"),
            (preview.volume, "player.audio"),
            (preview.audio_meter, "player.audio"),
            (preview.btn_pause_magnet, "player.pause-magnet"),
            (preview.btn_fullscreen, "player.video"),
            (preview.preview_splitter.handle(1), "player.video"),
            (preview.btn_zoom_in, "waveforms.zoom"),
            (preview.btn_zoom_out, "waveforms.zoom"),
            (preview.show_waveform, "waveforms.resize"),
        ):
            self.associate(widget, topic)
        for control in preview.dual_waveform.gain_sliders:
            self.associate(control, "waveforms.gain")
        self.associate(preview.dual_waveform.splitter.handle(1), "waveforms.resize")

    def _show_analysis_topic(self, topic):
        from ui.dialogs.help_center import open_analysis_help

        open_analysis_help(self.engine, topic)

    def _resolve_topic(self, widget, global_pos):
        if global_pos is not None and self.preview is not None and self._over_zoom_notice(global_pos):
            return "waveforms.zoom-indicator"
        return super()._resolve_topic(widget, global_pos)

    def _widget_topic(self, widget, global_pos):
        topic = super()._widget_topic(widget, global_pos)
        if topic:
            if topic == "move-audio.initial" and not self.owner._selected_jump_rows():
                return "move-audio.whole"
            return topic
        table = self.table
        if table is not None:
            if global_pos is None:
                editor_column = widget.property("analysisHelpColumn")
                if isinstance(editor_column, int):
                    return self._column_topic(editor_column)
            header = table.horizontalHeader()
            if widget in (header, header.viewport()) and global_pos is not None:
                column = header.logicalIndexAt(header.viewport().mapFromGlobal(global_pos))
                return self._column_topic(column) or "checkpoints.columns"
            if widget in (table, table.viewport()):
                if global_pos is None:
                    column = table.currentColumn()
                else:
                    column = table.columnAt(table.viewport().mapFromGlobal(global_pos).x())
                return self._column_topic(column) or "checkpoints.overview"
        if self.preview is not None:
            lanes = self.preview.dual_waveform.lanes
            if widget in (lanes[0].waveform, lanes[1].waveform):
                return self._waveform_topic(widget, global_pos)
        return ""

    def _column_topic(self, column):
        table = self.table
        if column < 0:
            return ""
        dynamic = (
            ("correctionColumn", "checkpoints.correction"),
            ("audioMoveColumn", "checkpoints.move"),
            ("synchronyColumn", "checkpoints.sync"),
            ("smartSyncColumn", "checkpoints.smart-sync"),
            ("removeBreakColumn", "checkpoints.remove"),
        )
        for key, topic in dynamic:
            if table.property(key) == column:
                return topic
        if column == 4:
            return "checkpoints.segmented-fill" if self.engine == "segmented" else "checkpoints.temporal-loop"
        if column == 5:
            return "checkpoints.number" if self.preview is not None else "checkpoints.refine"
        if self.engine == "segmented":
            topic = {3: "checkpoints.detected-offset", 7: "checkpoints.detected-break",
                     9: "checkpoints.segmented-section"}.get(column)
            if topic:
                return topic
        return {0: "checkpoints.enabled", 1: "checkpoints.dub-cut", 2: "checkpoints.reference-time",
                3: "checkpoints.correction"}.get(column, "")

    def _over_zoom_notice(self, global_pos):
        needle = self.preview.dual_waveform.shared_needle
        lines = needle.zoom_notice_text() if needle.isVisible() else None
        if not lines:
            return False
        point = QPointF(needle.mapFromGlobal(global_pos))
        fonts = needle.upper.font(), needle.lower.font()
        fonts[0].setBold(True)
        fonts[0].setPixelSize(18)
        fonts[1].setBold(False)
        fonts[1].setPixelSize(14)
        for font, rect, line in zip(fonts, needle._zoom_notice_rects(fonts), lines):
            width = QFontMetricsF(font).horizontalAdvance(line) + 8
            if QRectF(rect.center().x() - width / 2, rect.top(), width, rect.height()).contains(point):
                return True
        return False

    def _waveform_topic(self, waveform, global_pos):
        adjusted = waveform is self.preview.dual_waveform.lower
        default = "waveforms.adjusted" if adjusted else "waveforms.original"
        if global_pos is None:
            return default
        point = QPointF(waveform.mapFromGlobal(global_pos))
        plot = waveform._plot_rect()
        if adjusted:
            for area, _, key, _ in waveform._scissor_badges(plot):
                if area.contains(point):
                    return "correction.scissors" if key == "correction_negative_tip" else "move-audio.mode"
            if waveform._splice_at(point) is not None:
                return "correction.red-block"
        if waveform._over_needle(point):
            return "waveforms.needle"
        if waveform._loop_enabled and waveform._loop_part_at(point) is not None:
            return "player.loop"
        marker = waveform._reference_marker
        if marker is not None and waveform._view_start <= marker["time"] <= waveform._view_end:
            if (waveform._reference_label_rect().contains(point)
                    or plot.contains(point) and abs(point.x() - waveform._x_at(marker["time"])) <= 6):
                return "waveforms.markers"
        if adjusted and waveform._can_start_audio_move(point):
            return "move-audio.mode"
        return default


def contextual_help_hint(widget, global_pos):
    ancestor = widget
    while ancestor is not None:
        context = getattr(ancestor, "_contextual_help", None)
        if context is not None:
            break
        ancestor = ancestor.parentWidget()
    else:
        return ""
    topic = context.topic_at(widget, global_pos)
    if not topic:
        return ""
    language = help_locale(get_idioma())
    try:
        manual = _catalog(language)
        target = manual.topics.get(topic)
        if target is None:
            return ""
        manual.page(target)
    except ManualError:
        return ""
    keys = context.shortcuts.prefs.text("help")
    if not keys:
        return ""
    return help_text(language, "hint") if keys == "F1" else help_text(language, "shortcut_hint", key=keys)
