"""Ações de histórico comuns às duas revisões de checkpoints."""

from contextlib import contextmanager
from copy import deepcopy

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtGui import QAction, QKeySequence
from PySide6.QtWidgets import QPushButton

from utils.core_logic import format_time
from utils.review_history import ReviewHistory, normalize_review_state
from utils.review_texts import review_text


class ReviewActionsMixin:
    def _init_review_actions(self):
        self._history_batch = 0
        self._history_loading = False
        self._review_running = False
        self.btn_review_undo = QPushButton(self)
        self.btn_review_redo = QPushButton(self)
        self.action_review_undo = QAction(review_text("undo"), self)
        self.action_review_redo = QAction(review_text("redo"), self)
        for index, (action, button, shortcut, step) in enumerate((
                (self.action_review_undo, self.btn_review_undo, QKeySequence.StandardKey.Undo, -1),
                (self.action_review_redo, self.btn_review_redo, QKeySequence.StandardKey.Redo, 1))):
            action.setShortcuts(QKeySequence.keyBindings(shortcut))
            action.setShortcutContext(Qt.ShortcutContext.WidgetWithChildrenShortcut)
            action.triggered.connect(lambda checked=False, direction=step: self._move_review_history(direction))
            self.addAction(action)
            button.setAutoDefault(False)
            button.clicked.connect(action.trigger)
            self.selection_buttons.insertWidget(index, button)
        self._retranslate_review_actions()
        self._reset_review_history()
        self.table.itemChanged.connect(self._record_review_state)
        parent = self.parentWidget()
        host = parent.window() if parent is not None else None
        if hasattr(host, "idioma_changed"):
            host.idioma_changed.connect(self._retranslate_review_actions)

    def _retranslate_review_actions(self, *args):
        for action, button, key, symbol in (
                (self.action_review_undo, self.btn_review_undo, "undo", "↶"),
                (self.action_review_redo, self.btn_review_redo, "redo", "↷")):
            action.setText(review_text(key))
            button.setText(f"{symbol} {review_text(key + '_button')}")
            shortcuts = ", ".join(shortcut.toString(QKeySequence.SequenceFormat.NativeText)
                                  for shortcut in action.shortcuts())
            button.setToolTip(f"{review_text(key)} ({shortcuts})" if shortcuts else review_text(key))

    def _review_extra_state(self):
        return {}

    def _restore_review_extra_state(self, state):
        pass

    def review_state(self):
        state = {
            "selected": sorted(self._selected_jump_rows()),
            "loops": [row for row in range(self.table.rowCount())
                      if self.table.item(row, 4).checkState() == Qt.CheckState.Checked],
            "video_times": [self.table.item(row, 2).text() for row in range(self.table.rowCount())],
            "jump_drafts": dict(self._jump_drafts),
            "video_refined_times": dict(self._video_refined_times),
            "video_refined_cuts": dict(self._video_refined_cuts),
            **self._review_extra_state(),
        }
        preview = getattr(self, "preview", None)
        if hasattr(preview, "audio_preview_state"):
            state["audio_previews"] = preview.audio_preview_state()
        return state

    def _reset_review_history(self):
        self._review_history = ReviewHistory(self.review_state())
        self._update_review_actions()

    def _update_review_actions(self):
        if not hasattr(self, "action_review_undo"):
            return
        history = self._review_history
        enabled = self._review_enabled and not self._review_running
        self.action_review_undo.setEnabled(enabled and history.index > 0)
        self.action_review_redo.setEnabled(enabled and history.index < len(history.states) - 1)
        self.btn_review_undo.setEnabled(self.action_review_undo.isEnabled())
        self.btn_review_redo.setEnabled(self.action_review_redo.isEnabled())

    @contextmanager
    def _review_edit(self):
        self._history_batch += 1
        try:
            yield
        finally:
            self._history_batch -= 1
            self._record_review_state()

    def _record_review_state(self, *args):
        if (not hasattr(self, "_review_history") or self._formatting or self._history_loading
                or self._history_batch or not self._review_enabled or self._review_running):
            return
        if self._review_state_error():
            return
        self._review_history.push(self.review_state())
        self._update_review_actions()

    def _review_state_error(self):
        from ui.dialogs.temporal_analysis_dialogs import _parse_time_text
        previous = None
        selected = self._selected_jump_rows()
        for row in range(self.table.rowCount()):
            time = self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))
            if time is None or self._guide_dur > 0 and not 0 <= time <= self._guide_dur:
                return review_text("invalid_points")
            if row in selected:
                if previous is not None and time <= previous:
                    return review_text("invalid_points")
                previous = time
        if self._review_enabled:
            return self._jump_plan_error()
        return None

    def _apply_review_state(self, state, *, from_history=False):
        self._history_loading = True
        preview = getattr(self, "preview", None)
        restore_waveform = getattr(preview, "restore_history_waveform", None) if from_history else None
        if preview is not None:
            preview._pause_player()
            if restore_waveform is None and hasattr(preview, "discard_audio_preview"):
                preview.discard_audio_preview()
        try:
            self._formatting = True
            try:
                with QSignalBlocker(self.table):
                    self._jump_drafts = dict(state["jump_drafts"])
                    self._video_refined_times = dict(state["video_refined_times"])
                    self._video_refined_cuts = dict(state["video_refined_cuts"])
                    self._restore_review_extra_state(state)
                    for row, time in enumerate(state["video_times"]):
                        self.table.item(row, 0).setCheckState(
                            Qt.CheckState.Checked if row in state["selected"] else Qt.CheckState.Unchecked)
                        self.table.item(row, 4).setCheckState(
                            Qt.CheckState.Checked if row in state["loops"] else Qt.CheckState.Unchecked)
                        self.table.item(row, 2).setText(time)
                        cut = self._video_refined_cuts.get(row, self._original_audio_cuts[row])
                        self.table.item(row, 1).setText(format_time(cut)[:12])
            finally:
                self._formatting = False
            self._refresh_jump_cells()
            self._refresh_video_cuts()
            # As cores não são edições de tempo: não deixe itemChanged
            # reinterpretar o snapshot enquanto os destaques são atualizados.
            self._formatting = True
            try:
                for row in range(self.table.rowCount()):
                    self._check_item_color(self.table.item(row, 2))
                    self._check_item_color(self.table.item(row, 3))
            finally:
                self._formatting = False
            self._atualizar_botao_marcacao()
            if preview is not None:
                if hasattr(self, "_invalidate_comparison_moments"):
                    self._invalidate_comparison_moments()
                self._activate_row(max(0, self._active_row))
                if restore_waveform is not None:
                    restore_waveform()
                elif hasattr(preview, "restore_audio_preview_state"):
                    preview.restore_audio_preview_state(state.get("audio_previews", {}))
        finally:
            self._history_loading = False

    def restore_review_state(self, state, *, from_history=False):
        kind = "breaks" if getattr(self, "_checkpoint_ready", False) else "temporal"
        state = normalize_review_state(state, self.table.rowCount(), kind)
        previous = deepcopy(self.review_state())
        try:
            self._apply_review_state(state, from_history=from_history)
            error = self._review_state_error()
            if error:
                raise ValueError(error)
        except (ValueError, TypeError, IndexError):
            self._apply_review_state(previous, from_history=from_history)
            raise
        self._update_review_actions()

    def _move_review_history(self, step):
        if not self._review_enabled or self._review_running:
            return
        history = self._review_history
        index = history.index
        state = history.move(step)
        if state is None:
            return
        try:
            self.restore_review_state(state, from_history=True)
        except (ValueError, TypeError, IndexError) as error:
            history.index = index
            self._avisar(str(error))
        self._update_review_actions()
