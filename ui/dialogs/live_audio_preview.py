"""Atualização e confirmação da prévia compartilhadas pelas duas análises."""

from copy import deepcopy
from PySide6.QtCore import QTimer, Qt
from utils.media_preview_texts import preview_text as _t


class LiveAudioPreviewMixin:
    def __init__(self, *args, **kwargs):
        self._preview_requires_confirmation = False
        self._last_unadjusted_audio_source = 0
        super().__init__(*args, **kwargs)
        self._live_refresh_timer = QTimer(self)
        self._live_refresh_timer.setSingleShot(True)
        self._live_refresh_timer.timeout.connect(self._refresh_live_preview)

    def _set_adjusted_source_available(self, available):
        if self.audio_source.count() < 3:
            return
        visible = not self._preview_requires_confirmation
        if not visible and self.audio_source.currentIndex() == 2:
            fallback = self._last_unadjusted_audio_source
            if not self.audio_source.model().item(fallback).isEnabled():
                fallback = 0
            self.audio_source.setCurrentIndex(fallback)
        self.audio_source.model().item(2).setEnabled(visible)
        self.audio_source.view().setRowHidden(2, not visible)
        self.audio_source.setItemData(2, _t("preview_current_tip"), Qt.ItemDataRole.ToolTipRole)
        self.audio_source.updateGeometry()

    def _update_audio_source_tooltip(self, index):
        if index == 2:
            self.audio_source.setToolTip(_t("preview_current_tip"))
        else:
            super()._update_audio_source_tooltip(index)

    def _on_audio_source_changed(self, index):
        if index in (0, 1):
            self._last_unadjusted_audio_source = index
        super()._on_audio_source_changed(index)
        if index == 2 and self._audio_preview_plan is not None:
            self._prepare_audio_preview(auto_play=False)

    def _prepare_audio_preview(self, *, auto_play):
        if self._preview_requires_confirmation:
            return
        plan = self._prepare_waveform_preview()
        if plan is None:
            return
        self._confirmed_preview_plan = plan
        self._confirmed_preview_row = self._review_dialog._active_row
        super()._prepare_audio_preview(auto_play=auto_play)

    def _prepare_waveform_preview(self, *, retain_chunks=False):
        if self._closed or self._audio_preview_plan is None:
            return
        try:
            plan = deepcopy(self._audio_preview_plan())
            plan["center"] = (self._pending_seek_time if self._pending_seek_time is not None
                              else self._selected_time)
            self._set_waveform_preview_plan(plan, retain_chunks=retain_chunks)
        except (ValueError, TypeError, IndexError, KeyError) as error:
            self._clear_waveform_preview_plan()
            self.invalidate_audio_preview()
            self._confirmed_preview_plan = None
            self._confirmed_preview_row = None
            message = _t("preview_adjusted_error", error=str(error))
            self.status.setText(message)
            self._set_adjusted_waveform_message(message)
            return
        return plan

    def confirm_audio_preview(self, *, explicit=True):
        """Prévia, Revisar e Usar esse ponto confirmam uma nova prévia."""
        if self._closed or self._preview_requires_confirmation and not explicit:
            return
        self._preview_requires_confirmation = False
        self._set_adjusted_source_available(True)
        self.audio_source.setCurrentIndex(2)
        self._prepare_audio_preview(auto_play=False)

    def _audio_preview_bounds(self, plan, total):
        start, end = self._review_dialog.preview_interval()
        bounds = self._loop_bounds()
        if bounds is not None:
            start, end = bounds[0] / 1000., bounds[1] / 1000.
        return max(0.0, start), min(self._duration, total, end)

    def _adjusted_playback_start(self):
        bounds = self._loop_bounds()
        if bounds is not None:
            return bounds[0] / 1000.
        position = self._pending_seek_time if self._pending_seek_time is not None else self._selected_time
        data = self._adjusted_data
        return position if data["start"] <= position < data["end"] else data["start"]

    def _refresh_live_preview(self):
        if self._closed:
            return
        if self._preview_requires_confirmation:
            if self.dual_waveform.shows_preview():
                self._prepare_waveform_preview()
        elif self.audio_source.currentIndex() == 2 or self.dual_waveform.shows_preview():
            self._prepare_audio_preview(auto_play=False)

    def plan_changed(self, *, refresh=True, waveform_changed=True, moved_splice=None):
        """Uma edição invalida também as prévias de outros checkpoints afetados."""
        if self._closed:
            return
        self._live_refresh_timer.stop()
        reused_waveform = (waveform_changed and moved_splice is not None
                           and self._revise_waveform_splice(moved_splice))
        if waveform_changed and not reused_waveform:
            self._clear_waveform_preview_plan()
        self.invalidate_audio_preview()
        entries = list(self._checkpoint_previews.values())
        self._checkpoint_previews.clear()
        for entry in entries:
            if entry["worker"] is not None:
                entry["worker"].cancel()
            if entry["data"] is not None:
                self._remove_preview_file(entry["data"]["path"])
        self._confirmed_preview_plan = None
        self._confirmed_preview_row = None
        refresh_audio = self.audio_source.currentIndex() == 2 and not self._preview_requires_confirmation
        if refresh and (refresh_audio or not reused_waveform and self.dual_waveform.shows_preview()):
            self._live_refresh_timer.start(0)

    def select_audio_preview_checkpoint(self, row):
        super().select_audio_preview_checkpoint(row)
        if not self._preview_requires_confirmation and self._preferred_audio_source == 2:
            self.audio_source.setCurrentIndex(2)
        if self.audio_source.currentIndex() == 2 or self.dual_waveform.shows_preview():
            # A janela atualiza o mapeamento e o intervalo antes desta chamada.
            self._live_refresh_timer.start(0)

    def restore_audio_preview_state(self, state):
        self.discard_audio_preview()

    def restore_history_waveform(self):
        self.discard_audio_preview(keep_waveform=True)
        self._prepare_waveform_preview(retain_chunks=True)

    def discard_audio_preview(self, *, keep_waveform=False):
        if self._closed:
            return
        # A escuta dos ajustes aguarda outra confirmação do usuário.
        self._preview_requires_confirmation = True
        self._preferred_audio_source = self._last_unadjusted_audio_source
        self.plan_changed(refresh=False, waveform_changed=not keep_waveform)
        self._set_adjusted_source_available(False)

