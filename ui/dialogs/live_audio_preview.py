"""Atualização e confirmação da prévia compartilhadas pelas duas análises."""

from PySide6.QtCore import QTimer, Qt
from utils.media_preview_texts import preview_text as _t


class LiveAudioPreviewMixin:
    def __init__(self, *args, **kwargs):
        self._listening_on_demand = False
        super().__init__(*args, **kwargs)
        self._previewing_correction = False
        self._live_refresh_timer = QTimer(self)
        self._live_refresh_timer.setSingleShot(True)
        self._live_refresh_timer.timeout.connect(self._refresh_live_preview)

    def set_audio_preview_plan(self, provider, review_dialog, *, initial_offset, initial_offset_uncertain=False):
        self._listening_on_demand = False
        super().set_audio_preview_plan(provider, review_dialog, initial_offset=initial_offset,
                                       initial_offset_uncertain=initial_offset_uncertain)
        self._remember_audio_source(2)
        self.audio_source.setCurrentIndex(2)
        self._live_refresh_timer.start(0)
        if hasattr(review_dialog, "_refresh_audio_move_controls"):
            review_dialog._refresh_audio_move_controls()

    def _set_adjusted_source_available(self, available):
        if self.audio_source.count() < 3:
            return
        self.audio_source.model().item(2).setEnabled(True)
        self.audio_source.view().setRowHidden(2, False)
        self.audio_source.setItemData(2, _t("preview_current_tip"), Qt.ItemDataRole.ToolTipRole)
        self.audio_source.updateGeometry()

    def _update_audio_source_tooltip(self, index):
        if index == 2:
            self.audio_source.setToolTip(_t("preview_current_tip"))
        else:
            super()._update_audio_source_tooltip(index)

    def _on_audio_source_changed(self, index):
        # currentIndexChanged é comum ao seletor (mouse) e aos atalhos.
        # Ativar a proteção antes de preparar ou redirecionar o áudio, pois
        # activated só chega depois da mudança de índice na seleção manual.
        previous = self._preserve_audio_switch_transport
        self._preserve_audio_switch_transport = (
            self._playing and not self._waveform_preview_is_draft)
        try:
            if self._preserve_audio_switch_transport:
                self._adjusted_seek_start = None
            if (index == 2 and self._audio_preview_plan is not None
                    and self._preserve_audio_switch_transport and self._playing):
                # Prepare a faixa na posição de reprodução antes de conectá-la;
                # uma prévia antiga pode não conter o trecho que está tocando.
                self._live_refresh_timer.stop()
                self._prepare_audio_preview(auto_play=False)
                super()._on_audio_source_changed(index)
                return
            super()._on_audio_source_changed(index)
            if index == 2 and self._audio_preview_plan is not None:
                self._prepare_audio_preview(auto_play=False)
        finally:
            self._preserve_audio_switch_transport = previous

    def _prepare_audio_preview(self, *, auto_play):
        if self._previewing_correction or (self._listening_on_demand and not (auto_play or self._playing)):
            return
        plan = self._prepare_waveform_preview()
        if plan is None:
            return
        self._listening_on_demand = False
        self._confirmed_preview_plan = plan
        self._confirmed_preview_row = self._review_dialog._active_row
        super()._prepare_audio_preview(auto_play=auto_play)

    def _prepare_waveform_preview(self, *, retain_chunks=False, changed_interval=None):
        if self._closed or self._audio_preview_plan is None:
            return
        try:
            plan = self._audio_preview_plan()
            if plan is None:
                self._clear_waveform_preview_plan()
                self.invalidate_audio_preview()
                self._confirmed_preview_plan = None
                self._confirmed_preview_row = None
                return None
            if not self._previewing_correction:
                self._set_waveform_preview_plan(plan, retain_chunks=retain_chunks,
                                                changed_interval=changed_interval)
        except (ValueError, TypeError, IndexError, KeyError) as error:
            self._clear_waveform_preview_plan()
            self.invalidate_audio_preview()
            self._confirmed_preview_plan = None
            self._confirmed_preview_row = None
            message = _t("preview_adjusted_error", error=str(error))
            self.status.setText(message)
            self._set_adjusted_waveform_message(message)
            return
        if self._preserve_audio_switch_transport and self._playing:
            center = self._playback_position_ms() / 1000.0
        else:
            center = self._pending_seek_time if self._pending_seek_time is not None else self._selected_time
        current = plan if self._previewing_correction else self._waveform_preview_plan
        return {**current, "center": center}

    def _clear_listening_preparation_notice(self):
        if self.status.text() == _t("preview_adjusted_preparing"):
            self.status.clear()

    def set_correction_waveform_draft(self, plan, *, defer_listening=False):
        starting = not self._previewing_correction
        self._previewing_correction = True
        if starting and self.audio_source.currentIndex() == 2:
            self._pause_player()
            self._play_when_ready = False
        if starting and defer_listening:
            self._listening_on_demand = True
            self._live_refresh_timer.stop()
            if self._render_worker is not None:
                self.invalidate_audio_preview()
            self._clear_listening_preparation_notice()
        self._set_waveform_preview_plan(plan, retain_chunks=True, visual_only=True)
        review = getattr(self, "_review_dialog", None)
        if not self._closed and hasattr(review, "_update_audio_move_marks"):
            review._update_audio_move_marks(plan)

    def clear_correction_waveform_draft(self):
        if self._previewing_correction:
            self._previewing_correction = False
            self._prepare_waveform_preview(retain_chunks=True)
            review = getattr(self, "_review_dialog", None)
            if not self._closed and hasattr(review, "_update_audio_move_marks"):
                review._update_audio_move_marks(self._waveform_preview_plan)

    def confirm_audio_preview(self):
        """Seleciona a dublagem ajustada ao revisar um checkpoint."""
        if self._closed:
            return
        self._listening_on_demand = False
        self._set_adjusted_source_available(True)
        self._remember_audio_source(2)
        self.audio_source.setCurrentIndex(2)
        self._prepare_audio_preview(auto_play=False)

    def _audio_preview_bounds(self, plan, total):
        start, end = plan["center"] - 60.0, plan["center"] + 60.0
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
        if self._listening_on_demand:
            self._prepare_waveform_preview(retain_chunks=True)
        elif self.audio_source.currentIndex() == 2 or self.dual_waveform.shows_preview():
            self._prepare_audio_preview(auto_play=False)

    def plan_changed(self, *, refresh=True, waveform_changed=True, retain_waveform=True, changed_interval=None,
                     defer_listening=False):
        """Uma edição invalida também as prévias de outros checkpoints afetados."""
        if self._closed:
            return
        self._live_refresh_timer.stop()
        self._listening_on_demand = defer_listening and not self._playing
        reused_waveform = False
        if waveform_changed and retain_waveform and (
                self._waveform_preview_plan is not None or self._listening_on_demand):
            reused_waveform = self._prepare_waveform_preview(
                retain_chunks=True, changed_interval=changed_interval) is not None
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
        review = getattr(self, "_review_dialog", None)
        if hasattr(review, "_refresh_audio_move_controls"):
            review._refresh_audio_move_controls()
        if self._listening_on_demand:
            self._clear_listening_preparation_notice()
            return
        refresh_audio = self.audio_source.currentIndex() == 2
        if refresh and (refresh_audio or not reused_waveform and self.dual_waveform.shows_preview()):
            self._live_refresh_timer.start(0)

    def select_audio_preview_checkpoint(self, row):
        super().select_audio_preview_checkpoint(row)
        if self._preferred_audio_source == 2:
            self.audio_source.setCurrentIndex(2)
        if self.audio_source.currentIndex() == 2 or self.dual_waveform.shows_preview():
            self._live_refresh_timer.start(0)

    def restore_audio_preview_state(self, state):
        self.discard_audio_preview()

    def restore_edited_audio_preview(self):
        self.plan_changed(waveform_changed=False)
        self._prepare_waveform_preview(retain_chunks=True)

    def discard_audio_preview(self):
        if self._closed:
            return
        self.plan_changed(retain_waveform=False)

