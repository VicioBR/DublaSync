"""Reprodução de prévias locais compartilhada pelas duas análises."""

from copy import deepcopy
from utils.audio_move import moved_audio, piece_duration
from pathlib import Path
import tempfile
from time import monotonic
from uuid import uuid4

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtMultimedia import QMediaPlayer

from ui.dialogs.live_audio_preview import LiveAudioPreviewMixin
from ui.dialogs.video_refinement import VideoRefinementDialog, _retain_worker
from utils.media_preview_texts import preview_text as _t
from utils.crash_journal import record_event
from utils.preview_audio_plan import preview_audio_identity, unchanged_preview_prefix
from workers.media_preview_worker import AlignedWaveformPreviewWorker
from workers.adjusted_waveform_preview_worker import AdjustedWaveformPreviewWorker
from workers.temporal_audio_preview_worker import TemporalAudioPreviewWorker


class _AudioPreviewDialog(VideoRefinementDialog):
    PREVIEW_WORKER = TemporalAudioPreviewWorker
    PREVIEW_DIRECTORY_PREFIX = "dublasync_temporal_preview_"
    PREVIEW_RADIUS = 10.0
    PREVIEW_VIEW_MARGIN = 0.375
    MAX_LOOP_PREVIEW = 60.0
    AUDIO_SYNC_TOLERANCE_MS = 150
    AUDIO_SYNC_DRIFT_TIME = 0.3
    AUDIO_SYNC_SEEK_INTERVAL = 0.5
    NEXT_AUDIO_SECONDS = 60.0

    def __init__(self, *args, **kwargs):
        self._audio_preview_plan = None
        self._review_dialog = None
        self._initial_dubbed_offset = 0.
        self._initial_delay_diagnosed_uncertain = False
        self._initial_dubbed_offset_uncertain = False
        self._confirmed_preview_plan = None
        self._confirmed_preview_row = None
        self._checkpoint_previews = {}
        self._preview_directory = None
        self._render_worker = None
        self._render_workers = set()
        self._render_key = None
        self._adjusted_data = None
        self._adjusted_player = None
        self._adjusted_ready = False
        self._next_audio_worker = None
        self._next_audio_data = None
        self._next_audio_player = None
        self._next_audio_ready = False
        self._next_audio_error = None
        self._adjusted_resume_at = None
        self._adjusted_seek_start = None
        self._adjusted_drift_since = None
        self._adjusted_drift_direction = 0
        self._adjusted_last_seek_at = None
        self._play_when_ready = False
        self._preserve_audio_switch_transport = False
        self._select_adjusted_when_ready = False
        self._preferred_audio_source = None
        self._adjusted_waveform_message = ""
        self._waveform_preview_plan = None
        self._waveform_preview_key = None
        self._waveform_preview_is_draft = False
        super().__init__(*args, **kwargs)
        self.audio_source.view().setRowHidden(1, True)
        self.audio_source.model().item(1).setEnabled(False)
        self._update_audio_source_tooltip(self.audio_source.currentIndex())
        self.audio_source.activated.connect(self._remember_audio_source)
        self.audio_source.currentIndexChanged.connect(self._update_adjusted_watermark)
        self.audio_source.currentIndexChanged.connect(self._update_audio_source_tooltip)
        self.audio_source.currentIndexChanged.connect(self._cancel_pending_point_request)
        self.selectionEdited.connect(self._cancel_pending_play)

    def set_audio_preview_plan(self, provider, review_dialog, *, initial_offset, initial_offset_uncertain=False):
        record_event("preview.plan", analysis=type(review_dialog).__name__,
                     renderer=self.PREVIEW_WORKER.__name__, initial_offset=initial_offset,
                     file_path=self.file_path, dubbed_path=self.dubbed_path)
        self._audio_preview_plan = provider
        self._review_dialog = review_dialog
        self._initial_dubbed_offset = float(initial_offset)
        self._initial_delay_diagnosed_uncertain = bool(initial_offset_uncertain)
        self._initial_dubbed_offset_uncertain = (self._initial_delay_diagnosed_uncertain
                                                 and not getattr(review_dialog, "_initial_delay_reviewed", False))
        self.dual_waveform.lower.set_initial_delay(
            self._initial_dubbed_offset, uncertain=self._initial_dubbed_offset_uncertain)
        self.audio_source.addItem(_t("wave_adjusted_dub"))
        self.audio_source.setItemData(2, _t("preview_adjusted_ready"), Qt.ItemDataRole.ToolTipRole)
        self._set_adjusted_source_available(False)
        if review_dialog.table.rowCount():
            review_dialog._refresh_mapping()
        if hasattr(review_dialog, "_refresh_initial_smart_button"):
            review_dialog._refresh_initial_smart_button()

    def set_initial_delay_reviewed(self, reviewed):
        """Atualiza somente a apresentação, sem substituir o diagnóstico original."""
        uncertain = self._initial_delay_diagnosed_uncertain and not reviewed
        if uncertain != self._initial_dubbed_offset_uncertain:
            self._initial_dubbed_offset_uncertain = uncertain
            self.dual_waveform.refresh()

    def _update_audio_source_tooltip(self, index):
        self.audio_source.setToolTip(
            _t("preview_adjusted_ready") if index == 2 else _t("analysis_audio_source_tip")
        )

    def _remember_audio_source(self, index):
        self._preferred_audio_source = index
        if index != 2:
            self._select_adjusted_when_ready = False

    def _set_adjusted_source_available(self, available):
        """Mostra a opção somente quando há uma prévia pronta para ouvir."""
        if self.audio_source.count() < 3:
            return
        available = bool(available and self._confirmed_preview_row == self._review_dialog._active_row)
        if not available and self.audio_source.currentIndex() == 2:
            self.audio_source.setCurrentIndex(0)
        self.audio_source.model().item(2).setEnabled(available)
        self.audio_source.view().setRowHidden(2, not available)
        self.audio_source.updateGeometry()

    def select_audio_preview_checkpoint(self, row):
        """Carrega a prévia guardada para o checkpoint selecionado."""
        if self._closed:
            return
        selected_source = (self.audio_source.currentIndex() if self._preferred_audio_source is None
                           else self._preferred_audio_source)
        self._pause_player()
        self.invalidate_audio_preview(discard_checkpoint=False)
        if selected_source in (0, 1):
            self.audio_source.setCurrentIndex(selected_source)
        entry = self._checkpoint_previews.get(row)
        self._confirmed_preview_row = row if entry is not None else None
        self._confirmed_preview_plan = entry["plan"] if entry is not None else None
        if entry is not None:
            self._select_adjusted_when_ready = selected_source == 2
            self._render_key = entry["key"]
            self._render_worker = entry["worker"]
            if entry["data"] is not None:
                self._load_audio_preview_data(entry["data"])

    def _update_adjusted_watermark(self, index):
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.refresh()
            return
        self.waveform.set_preview_highlight(index == 2)
        if index == 2:
            self.waveform.set_audio_watermark(_t("preview_watermark"))

    def audio_preview_state(self):
        """Guarda os ajustes e o intervalo de cada prévia no histórico."""
        return {row: {"plan": deepcopy(entry["plan"]),
                      "start": entry["start"], "end": entry["end"]}
                for row, entry in self._checkpoint_previews.items()
                if row >= 0}  # -1 identifica a prévia sem checkpoint.

    def restore_audio_preview_state(self, state):
        """Restaura somente as prévias alteradas pela ação do histórico."""
        if self._closed:
            return
        try:
            restored = {row: (deepcopy(preview["plan"]), preview["start"], preview["end"],
                              self._audio_preview_key(preview["plan"], preview["start"], preview["end"]))
                        for row, preview in state.items()}
        except (KeyError, TypeError, IndexError) as error:
            raise ValueError(_t("preview_adjusted_error", error=str(error))) from error
        previous = self.audio_preview_state()
        changed = {row for row in previous.keys() | state.keys()
                   if previous.get(row) != state.get(row)}
        changed.update(row for row in state if row in self._checkpoint_previews
                       and self._checkpoint_previews[row]["data"] is None
                       and self._checkpoint_previews[row]["worker"] is None)
        if self._confirmed_preview_row in changed:
            self.audio_source.setCurrentIndex(0)
            self.invalidate_audio_preview()
            self._confirmed_preview_plan = None
            self._confirmed_preview_row = None
        for row in changed:
            entry = self._checkpoint_previews.pop(row, None)
            if entry is not None:
                if entry["worker"] is not None:
                    entry["worker"].cancel()
                if entry["data"] is not None:
                    self._remove_preview_file(entry["data"]["path"])
        for row in sorted(changed & state.keys()):
            plan, start, end, key = restored[row]
            if row == self._review_dialog._active_row:
                self._confirmed_preview_plan = plan
                self._confirmed_preview_row = row
                self._render_key = key
                self._play_when_ready = False
                self._select_adjusted_when_ready = True
            self._start_audio_preview_render(row, plan, start, end, key)

    def _cancel_pending_play(self):
        self._play_when_ready = False
        if self._adjusted_resume_at is not None:
            self._pause_player()

    def _cancel_pending_point_request(self, index):
        if self._accept_after_seek:
            self._accept_after_seek = False
            self.selectionEdited.emit()

    def audio_preview_offset_for_checkpoint(self, context):
        if context["jump"] > 0:
            # O ponto escolhido é o início do preenchimento. Antecipar na
            # waveform o atraso que o loop ou silêncio ainda vai acrescentar
            # colocaria o preenchimento antes da agulha.
            return context["base"]
        return context.get("after")

    def set_cut_mapping(self, to_audio_cut, validate_cut, *, preview_audio_offset=None):
        # Atualizar o deslocamento do ponto não cancela a escolha da prévia ajustada.
        select_when_ready = self._select_adjusted_when_ready
        super().set_cut_mapping(to_audio_cut, validate_cut,
                                preview_audio_offset=preview_audio_offset)
        self._select_adjusted_when_ready = select_when_ready

    def _dubbed_waveform_offset(self):
        return self._initial_dubbed_offset

    def invalidate_audio_preview(self, *, discard_checkpoint=True, preserve_transport=False):
        if not preserve_transport:
            self._pause_player()
        self._discard_next_audio()
        self._play_when_ready = False
        self._select_adjusted_when_ready = False
        if self._render_worker is not None:
            if discard_checkpoint:
                self._render_worker.cancel()
            self._render_worker = None
        entry = (self._checkpoint_previews.pop(self._confirmed_preview_row, None)
                 if discard_checkpoint else None)
        if entry is not None and entry["worker"] is not None:
            entry["worker"].cancel()
        previous = self._adjusted_data
        self._adjusted_data = None
        self._adjusted_waveform_message = ""
        self._adjusted_ready = False
        self._adjusted_seek_start = None
        self._render_key = None
        if self._adjusted_player is not None:
            self._release_adjusted_audio()
            self._adjusted_player.stop()
            self._adjusted_player.setSource(QUrl())
        if previous:
            self._remove_preview_file(previous["path"])
        if entry is not None and entry["data"] is not None:
            self._remove_preview_file(entry["data"]["path"])
        if self.audio_source.currentIndex() == 2:
            self._clear_adjusted_waveform()
        self._set_adjusted_source_available(False)
        self.dual_waveform.refresh()
        self.dual_waveform.queue()

    def _release_adjusted_audio(self):
        # O backend precisa soltar o medidor e a saída audível antes de parar
        # ou substituir a mídia. A saída pode continuar ligada após pause().
        if self._adjusted_player is not None:
            self.audio_meter.release_player(self._adjusted_player)
            self._adjusted_player.setAudioOutput(None)

    def discard_audio_preview(self):
        """Desfazer exige outra confirmação antes de ouvir os ajustes."""
        if self._closed:
            return
        was_preview_selected = self.audio_source.currentIndex() == 2
        self.invalidate_audio_preview()
        self._confirmed_preview_plan = None
        self._confirmed_preview_row = None
        if was_preview_selected:
            checkpoint_time = (self._pending_seek_time if self._pending_seek_time is not None
                               else self._selected_time)
            self.set_checkpoint(checkpoint_time, self._to_audio_cut, self._validate_cut,
                                preview_audio_offset=self._preview_audio_offset)

    def confirm_audio_preview(self):
        if self._closed:
            return
        self.invalidate_audio_preview()
        self._confirmed_preview_plan = None
        self._confirmed_preview_row = None
        try:
            self._confirmed_preview_plan = deepcopy(self._audio_preview_plan())
            self._confirmed_preview_row = self._review_dialog._active_row
        except (ValueError, TypeError, IndexError, KeyError) as error:
            self.status.setText(_t("preview_adjusted_error", error=str(error)))
            return
        self._select_adjusted_when_ready = True
        self._prepare_audio_preview(auto_play=False)

    def _prepare_audio_preview(self, *, auto_play):
        if self._confirmed_preview_plan is None:
            self._play_when_ready = False
            message = _t("preview_adjusted_confirm_first")
            self.status.setText(message)
            if self.audio_source.currentIndex() == 2:
                self._set_adjusted_waveform_message(message)
            return
        try:
            # A camada de atualização captura os valores atuais antes de renderizar.
            # Cada worker continua usando o plano do próprio motor de correção.
            plan = deepcopy(self._confirmed_preview_plan)
            total = self._adjusted_audio_duration(plan)
            start, end = self._audio_preview_bounds(plan, total)
            if end <= start:
                raise ValueError(_t("preview_adjusted_unavailable"))
            key = self._audio_preview_key(plan, start, end)
        except (ValueError, TypeError, IndexError, KeyError) as error:
            self.invalidate_audio_preview()
            message = _t("preview_adjusted_error", error=str(error))
            self.status.setText(message)
            self._set_adjusted_waveform_message(message)
            return
        data = self._adjusted_data
        if (self._loop_bounds() is None and data is not None
                and data["start"] <= plan["center"] < data["end"]
                and self._audio_preview_key(plan, data["start"], data["end"]) == self._render_key):
            key = self._render_key
        if key == self._render_key:
            self._play_when_ready |= auto_play
            if self._adjusted_data and self._adjusted_ready and auto_play:
                self._start_adjusted_playback()
            return
        select_when_ready = self._select_adjusted_when_ready or self.audio_source.currentIndex() == 2
        self.invalidate_audio_preview(
            preserve_transport=self._preserve_audio_switch_transport and self._playing)
        self._select_adjusted_when_ready = select_when_ready
        self._render_key = key
        self._play_when_ready = auto_play
        self._start_audio_preview_render(self._confirmed_preview_row, plan, start, end, key)

    @staticmethod
    def _adjusted_audio_duration(plan):
        if plan.get("audio_moves"):
            return piece_duration(moved_audio(plan)[0])
        return plan["duration"] + plan["first_offset"] + sum(
            transition["jump"] for transition in plan["transitions"])

    def _audio_preview_bounds(self, plan, total):
        start = max(0.0, plan["center"] - self.PREVIEW_RADIUS)
        end = min(self._duration, total, plan["center"] + self.PREVIEW_RADIUS)
        bounds = self._loop_bounds()
        if bounds is not None:
            if (bounds[1] - bounds[0]) / 1000 > self.MAX_LOOP_PREVIEW:
                raise ValueError(_t("preview_adjusted_loop_limit"))
            start = max(0.0, bounds[0] / 1000)
            end = min(self._duration, total, bounds[1] / 1000)
        return start, end

    def _audio_preview_key(self, plan, start, end):
        return preview_audio_identity(plan, self.PREVIEW_WORKER), start, end

    def _new_audio_preview_worker(self, plan, start, end):
        if self._preview_directory is None:
            self._preview_directory = tempfile.TemporaryDirectory(prefix=self.PREVIEW_DIRECTORY_PREFIX)
        path = Path(self._preview_directory.name) / f"{uuid4().hex}.wav"
        worker = self.PREVIEW_WORKER(plan, start, end, path)
        worker.sample_exact = self._embedded
        worker.prepared_pcm = self.dual_waveform.lanes[1].editing_pcm(plan, interval=(start, end))
        self._render_workers.add(worker)
        worker.finished.connect(lambda: self._audio_preview_finished(worker))
        _retain_worker(worker)
        return worker

    def _start_audio_preview_render(self, row, plan, start, end, key):
        record_event("preview.audio.render", row=row, start=start, end=end,
                     renderer=self.PREVIEW_WORKER.__name__)
        worker = self._new_audio_preview_worker(plan, start, end)
        self._checkpoint_previews[row] = {
            "plan": plan, "start": start, "end": end, "key": key,
            "worker": worker, "data": None,
        }
        if row == self._review_dialog._active_row and row == self._confirmed_preview_row:
            self._render_worker = worker
            self.status.setText(_t("preview_adjusted_preparing"))
            self._set_adjusted_waveform_message(_t("preview_adjusted_preparing"))
        worker.ready.connect(lambda data: self._audio_preview_ready(worker, data))
        worker.failed.connect(lambda error: self._audio_preview_failed(worker, error))
        worker.start()

    def _new_adjusted_player(self):
        player = QMediaPlayer(self)
        player.mediaStatusChanged.connect(lambda status: self._adjusted_player_status(player, status))
        player.errorOccurred.connect(lambda error, message: self._adjusted_output_error(player, error, message))
        return player

    def _ensure_adjusted_player(self):
        if self._adjusted_player is None:
            self._adjusted_player = self._new_adjusted_player()
        return self._adjusted_player

    def _audio_preview_ready(self, worker, data):
        row = self._audio_preview_worker_row(worker)
        if self._closed or row is None:
            return
        entry = self._checkpoint_previews[row]
        entry["worker"] = None
        entry["data"] = data
        if row != self._review_dialog._active_row or row != self._confirmed_preview_row:
            return
        self._render_worker = None
        self._load_audio_preview_data(data)
        self.status.clear()

    def _load_audio_preview_data(self, data):
        self._adjusted_data = data
        self._adjusted_waveform_message = ""
        self._adjusted_ready = False
        player = self._ensure_adjusted_player()
        player.setSource(QUrl.fromLocalFile(data["path"]))
        if self.audio_source.currentIndex() == 2:
            if self._playing:
                # A renderização pode terminar após a troca, com o relógio ainda ativo.
                # Reconectar apenas a saída, sem pausar ou preparar outro trecho.
                self._route_adjusted_audio()
            else:
                self._on_audio_source_changed(2)
        self.dual_waveform.refresh()
        self.dual_waveform.queue()

    def _audio_preview_worker_row(self, worker):
        return next((row for row, entry in self._checkpoint_previews.items()
                     if entry["worker"] is worker), None)

    def _audio_preview_failed(self, worker, error):
        row = self._audio_preview_worker_row(worker)
        if self._closed or row is None:
            return
        entry = self._checkpoint_previews[row]
        entry["worker"] = None
        entry["key"] = None
        if row != self._review_dialog._active_row or row != self._confirmed_preview_row:
            return
        self._render_worker = None
        self._render_key = None
        self._play_when_ready = False
        self._select_adjusted_when_ready = False
        self._set_adjusted_source_available(False)
        self.status.setText(_t("preview_adjusted_error", error=error))
        self._set_adjusted_waveform_message(_t("preview_adjusted_error", error=error))

    def _audio_preview_finished(self, worker):
        self._render_workers.discard(worker)
        self._remove_preview_file(worker.output_path)
        if self._closed and not self._render_workers:
            QTimer.singleShot(100, self._cleanup_preview_directory)

    def _remove_preview_file(self, path):
        cached = any(entry["data"] is not None and entry["data"]["path"] == str(path)
                     for entry in self._checkpoint_previews.values())
        loaded = any(data and data["path"] == str(path)
                     for data in (self._adjusted_data, self._next_audio_data))
        if not cached and not loaded:
            try:
                Path(path).unlink(missing_ok=True)
            except OSError:
                pass

    def _cleanup_preview_directory(self):
        if self._preview_directory is not None and not self._render_workers:
            try:
                self._preview_directory.cleanup()
                self._preview_directory = None
            except OSError:
                QTimer.singleShot(500, self._cleanup_preview_directory)

    def _adjusted_player_status(self, player, status):
        if player is self._adjusted_player:
            self._adjusted_media_status(status)
        elif (player is self._next_audio_player and self._next_audio_data is not None
              and status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia)):
            self._next_audio_ready = True
            if self._adjusted_resume_at is not None:
                self._promote_next_audio(self._adjusted_resume_at)

    def _adjusted_output_error(self, player, error, message):
        if player is self._adjusted_player:
            self._adjusted_player_error(error, message)
        elif player is self._next_audio_player and self._next_audio_data is not None:
            self._next_audio_failed(message)

    def _adjusted_media_status(self, status):
        if self._closed or self._adjusted_data is None:
            return
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            was_ready = self._adjusted_ready
            self._adjusted_ready = True
            if not was_ready:
                self._set_adjusted_source_available(True)
                if (self._select_adjusted_when_ready
                        and self._confirmed_preview_row == self._review_dialog._active_row):
                    self.audio_source.setCurrentIndex(2)
                self._select_adjusted_when_ready = False
            if self._play_when_ready:
                self._start_adjusted_playback()
            elif not was_ready:
                self._sync_dubbed_audio(force=True)
                if self._playing and self.audio_source.currentIndex() == 2:
                    self._prefetch_adjusted_audio()
            # Buffers posteriores não devem gerar novas buscas. A reprodução
            # já acompanha o relógio do vídeo nos callbacks de posição.
        elif (status == QMediaPlayer.MediaStatus.EndOfMedia and self._playing
              and self.audio_source.currentIndex() == 2 and self._loop_bounds() is None
              and self._playback_position_ms() >= round(self._adjusted_data["end"] * 1000) - 40
              and self._next_audio_ready):
            self._advance_adjusted_audio(self._playback_position_ms() / 1000)

    def _adjusted_player_error(self, error, message):
        if not self._closed and self._adjusted_data is not None:
            entry = self._checkpoint_previews.get(self._confirmed_preview_row)
            if entry is not None and entry["data"] is self._adjusted_data:
                entry["data"] = None
                entry["key"] = None
            if self.audio_source.currentIndex() == 2:
                self._pause_player()
            self._play_when_ready = False
            self._select_adjusted_when_ready = False
            self._adjusted_ready = False
            self._render_key = None
            self._set_adjusted_source_available(False)
            self.status.setText(_t("preview_adjusted_error", error=message))

    def _start_adjusted_playback(self, start=None):
        self._play_when_ready = False
        if (self._closed or self._waveform_preview_is_draft
                or self.audio_source.currentIndex() != 2 or not self._adjusted_ready):
            return
        if start is None:
            start = self._adjusted_playback_start()
        self.seek_to(start, mark_edited=False)
        self._adjusted_seek_start = start
        super()._toggle_play()
        if self._playing:
            self._prefetch_adjusted_audio()

    def _adjusted_playback_start(self):
        return self._adjusted_data["start"]

    def _toggle_play(self):
        record_event("preview.adjusted.play.toggle", playing=self._playing, position=self._selected_time)
        if self._adjusted_resume_at is not None:
            self._pause_player()
            return
        if self.audio_source.currentIndex() != 2 or self._playing:
            return super()._toggle_play()
        if not self._closed and self._qt_ready and not self._qt_error and not self._time_edit_dirty:
            self._next_audio_error = None
            self._prepare_audio_preview(auto_play=True)

    def _pause_player(self):
        if self._adjusted_resume_at is not None:
            self._adjusted_resume_at = None
            self.status.clear()
        self._reset_adjusted_sync()
        super()._pause_player()
        if self._adjusted_player is not None:
            self._adjusted_player.pause()

    def _switch_listening_audio(self, index):
        """Seleciona a faixa pelo mesmo fluxo de alteração do seletor."""
        self.audio_source.setCurrentIndex(index)

    def _on_audio_source_changed(self, index):
        if self._closed:
            return
        record_event("preview.adjusted.audio_source", index=index)
        self._reset_adjusted_sync()
        if index != 2:
            self._discard_next_audio()
            self._select_adjusted_when_ready = False
            self._play_when_ready = False
            if self._adjusted_player is not None:
                self._adjusted_player.pause()
                self._release_adjusted_audio()
            super()._on_audio_source_changed(index)
            self._display_position()
            return
        preserve = self._preserve_audio_switch_transport and self._playing
        if not preserve:
            self._pause_player()
        self._route_adjusted_audio()
        if preserve:
            if self._adjusted_ready:
                self._prefetch_adjusted_audio()
        else:
            self._focus_audio_preview()

    def _route_adjusted_audio(self):
        """Redireciona a escuta sem alterar a posição ou o estado do vídeo."""
        player = self._ensure_adjusted_player()
        self.audio_meter.set_player(player)
        self.player.setAudioOutput(None)
        if self._dubbed_player is not None:
            self._dubbed_player.pause()
            self._dubbed_player.setAudioOutput(None)
        player.setAudioOutput(self.audio_output)
        self._sync_dubbed_audio(force=True)
        self._clear_adjusted_waveform()
        self._schedule_audio_session_restore()

    def _focus_audio_preview(self):
        """Posiciona a agulha e enquadra o trecho da prévia selecionada."""
        if self._waveform_preview_plan is not None:
            # A escolha do áudio de escuta não recorta nem reenquadra as ondas.
            return
        if (not self._adjusted_ready or self._adjusted_data is None
                or self._confirmed_preview_plan is None
                or self._confirmed_preview_row != self._review_dialog._active_row):
            return
        start, end = self._adjusted_data["start"], self._adjusted_data["end"]
        target = max(start, min(end, self._confirmed_preview_plan["center"]))
        self.seek_to(target, mark_edited=False, from_waveform=True)
        margin = max(1.0, (end - start) * self.PREVIEW_VIEW_MARGIN)
        self.waveform.set_visible_range(start - margin, end + margin)

    def _clear_adjusted_waveform(self):
        if hasattr(self, "dual_waveform"):
            self.dual_waveform.refresh()
            self.dual_waveform.queue()
            return
        self._wave_timer.stop()
        self._cancel_wave_request()
        self.waveform.clear_chunks()
        self._wave_failed_starts.clear()
        self._wave_errors.clear()
        self._queue_waveform()

    def _set_adjusted_waveform_message(self, message):
        self._adjusted_waveform_message = message
        if self._waveform_preview_plan is not None:
            return
        for lane in self.dual_waveform.lanes:
            if lane.source_index() == 2:
                if message == _t("preview_adjusted_preparing"):
                    lane.waveform.set_message("")
                    lane.waveform.set_loading_stage("wave_updating")
                else:
                    lane.waveform.set_message(message)
                    lane.waveform.set_loading_stage(None)

    def _set_waveform_preview_plan(self, plan, *, retain_chunks=False, visual_only=False, changed_interval=None):
        identity = preview_audio_identity(plan, self.PREVIEW_WORKER)
        previous_offset = self._initial_dubbed_offset
        if not visual_only:
            self._initial_dubbed_offset = float(plan["first_offset"])
        old, previous = self._waveform_preview_plan, self._waveform_preview_key
        if identity != previous:
            lane = self.dual_waveform.lanes[1]
            same_media = previous is not None and previous[:2] == identity[:2]
            if retain_chunks and same_media:
                if not self._waveform_preview_is_draft:
                    lane.remember_plan_chunks()
                if changed_interval is None:
                    changed_interval = (unchanged_preview_prefix(old, plan, lane.splice_times), float("inf"))
                lane.retain_plan(("adjusted_plan", identity), *changed_interval, prioritize_local=True)
                lane.restore_plan_chunks()
            self._waveform_preview_key = identity
            self._waveform_preview_plan = deepcopy(plan)
            if retain_chunks and same_media and lane.prioritize_local:
                lane.render_editing_peaks(self._waveform_preview_plan)
        elif old != plan:
            # Marcas, rótulos e seleção podem mudar sem trocar o áudio.
            self._waveform_preview_plan = deepcopy(plan)
        self._waveform_preview_is_draft = visual_only
        self.dual_waveform.refresh()
        self.dual_waveform.queue()
        if previous_offset != self._initial_dubbed_offset and self.audio_source.currentIndex() == 1:
            self._dubbed_audio_sync.reset()
            self._sync_dubbed_audio(force=True)

    def _clear_waveform_preview_plan(self):
        self._waveform_preview_plan = None
        self._waveform_preview_key = None
        self._waveform_preview_is_draft = False
        self.dual_waveform.refresh()

    def _create_adjusted_waveform_worker(self, start, duration, **options):
        plan = self._waveform_preview_plan
        if plan is None:
            return None
        return AdjustedWaveformPreviewWorker(
            plan, self.PREVIEW_WORKER, start, duration,
            sample_exact=self._embedded,
            prepared_pcm=self.dual_waveform.lanes[1].editing_pcm(plan, interval=(start, start + duration)),
            **options)

    def _active_audio_player(self):
        if self.audio_source.currentIndex() == 2 and self._adjusted_player is not None:
            return self._adjusted_player
        return super()._active_audio_player()

    def _reset_adjusted_sync(self):
        self._adjusted_drift_since = None
        self._adjusted_drift_direction = 0
        self._adjusted_last_seek_at = None

    def _sync_adjusted_position(self, target, *, force):
        player = self._adjusted_player
        position = player.position()
        now = monotonic()
        if force or not self._playing:
            self._reset_adjusted_sync()
            if force or position != target:
                self._adjusted_last_seek_at = now
                player.setPosition(target)
            return

        # Os relógios Qt/MPV são amostrados em momentos diferentes. Buscar por
        # uma oscilação isolada descarta buffers e interrompe o áudio audível.
        drift = target - position
        if (abs(drift) <= self.AUDIO_SYNC_TOLERANCE_MS
                or (self._adjusted_last_seek_at is not None
                    and now - self._adjusted_last_seek_at < self.AUDIO_SYNC_SEEK_INTERVAL)):
            self._adjusted_drift_since = None
            self._adjusted_drift_direction = 0
            return
        direction = 1 if drift > 0 else -1
        if self._adjusted_drift_since is None or direction != self._adjusted_drift_direction:
            self._adjusted_drift_since = now
            self._adjusted_drift_direction = direction
        elif now - self._adjusted_drift_since >= self.AUDIO_SYNC_DRIFT_TIME:
            self._reset_adjusted_sync()
            self._adjusted_last_seek_at = now
            player.setPosition(target)

    def _next_audio_bounds(self):
        plan, data = self._confirmed_preview_plan, self._adjusted_data
        if plan is None or data is None or self._loop_bounds() is not None:
            return None
        start = data["end"]
        end = min(self._duration, self._adjusted_audio_duration(plan), start + self.NEXT_AUDIO_SECONDS)
        return (start, end) if end > start + .001 else None

    def _prefetch_adjusted_audio(self):
        if self._next_audio_worker is not None or self._next_audio_data is not None or self._next_audio_error:
            return
        bounds = self._next_audio_bounds()
        if bounds is None:
            return
        worker = self._new_audio_preview_worker(deepcopy(self._confirmed_preview_plan), *bounds)
        self._next_audio_worker = worker
        worker.ready.connect(lambda data: self._next_audio_rendered(worker, data))
        worker.failed.connect(lambda error: self._next_audio_failed(error) if worker is self._next_audio_worker else None)
        worker.start()

    def _next_audio_rendered(self, worker, data):
        if self._closed or worker is not self._next_audio_worker:
            return
        self._next_audio_worker = None
        if self._next_audio_player is None:
            self._next_audio_player = self._new_adjusted_player()
        self._next_audio_data = data
        self._next_audio_player.setSource(QUrl.fromLocalFile(data["path"]))

    def _discard_next_audio(self):
        if self._next_audio_worker is not None:
            self._next_audio_worker.cancel()
            self._next_audio_worker = None
        data, self._next_audio_data = self._next_audio_data, None
        self._next_audio_ready = False
        self._next_audio_error = None
        if data is not None:
            self._next_audio_player.stop()
            self._next_audio_player.setSource(QUrl())
            self._remove_preview_file(data["path"])

    def _next_audio_failed(self, error):
        waiting = self._adjusted_resume_at is not None
        self._discard_next_audio()
        self._next_audio_error = error
        if waiting:
            self._pause_player()
            self.status.setText(_t("preview_adjusted_error", error=error))

    def _advance_adjusted_audio(self, position):
        if self._next_audio_ready:
            self._promote_next_audio(position)
        elif self._next_audio_bounds() is None:
            # Uma dublagem mais curta não interrompe o vídeo de referência.
            if self._adjusted_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self._adjusted_player.pause()
        elif self._next_audio_error:
            self._pause_player()
            self.status.setText(_t("preview_adjusted_error", error=self._next_audio_error))
        else:
            self._prefetch_adjusted_audio()
            self._pause_player()
            self._adjusted_resume_at = position
            self.btn_play.set_control_action("pause", _t("pause"))
            self.status.setText(_t("preview_adjusted_preparing"))

    def _promote_next_audio(self, position):
        previous_player = self._adjusted_player
        previous_data = self._adjusted_data
        self._release_adjusted_audio()
        self._adjusted_player, self._next_audio_player = self._next_audio_player, previous_player
        data, self._next_audio_data = self._next_audio_data, None
        self._adjusted_data = data
        self._next_audio_ready = False
        self._render_key = self._audio_preview_key(self._confirmed_preview_plan, data["start"], data["end"])
        entry = self._checkpoint_previews.get(self._confirmed_preview_row)
        if entry is not None and entry["data"] is previous_data:
            entry.update(data=data, start=data["start"], end=data["end"], key=self._render_key)
        self.audio_meter.set_player(self._adjusted_player)
        self._adjusted_player.setAudioOutput(self.audio_output)
        previous_player.stop()
        previous_player.setSource(QUrl())
        self._remove_preview_file(previous_data["path"])
        start = max(data["start"], min(position, data["end"] - .001))
        if self._adjusted_resume_at is not None:
            self._start_adjusted_playback(start)
        else:
            self._sync_adjusted_position(round((start - data["start"]) * 1000), force=True)
            self._adjusted_player.play()
            self._prefetch_adjusted_audio()

    def _timeline_can_keep_playing(self, target):
        if not super()._timeline_can_keep_playing(target):
            return False
        if self.audio_source.currentIndex() != 2:
            return True
        data = self._adjusted_data
        return bool(self._adjusted_ready and data is not None
                    and data["start"] <= target < data["end"])

    def _sync_dubbed_audio(self, *, force=False):
        if self.audio_source.currentIndex() != 2:
            return super()._sync_dubbed_audio(force=force)
        if getattr(self, "_timeline_dispatch_target", None) is not None:
            # Não reutilizar o destino de uma retomada anterior, inclusive
            # quando o áudio estiver suspenso durante a busca do MPV.
            self._adjusted_seek_start = None
        if self._closed or self._adjusted_data is None or not self._adjusted_ready:
            return
        if self._mpv_video is not None and self._mpv_audio_suspended:
            return
        video_time = (self._playback_position_ms() / 1000 if self._playing else self._selected_time)
        if self._loop_seek_bounds is not None:
            if not force:
                return
            video_time = self._loop_seek_bounds[0] / 1000
        data = self._adjusted_data
        player = self._adjusted_player
        if self._adjusted_seek_start is not None and self._playing:
            if force:
                video_time = self._adjusted_seek_start
            elif not data["start"] <= video_time < data["end"]:
                return
            else:
                self._adjusted_seek_start = None
        if self._playing and not data["start"] <= video_time < data["end"]:
            loop_bounds = self._loop_bounds()
            # O tick de áudio do MPV pode chegar ao fim da prévia antes do timer do Loop.
            if loop_bounds is not None and self._check_loop_boundary():
                return
            if video_time >= data["end"] and loop_bounds is None:
                self._advance_adjusted_audio(video_time)
            else:
                self.seek_to(min(max(video_time, data["start"]), data["end"]),
                             from_playback=True, mark_edited=False)
            return
        target = round(max(0.0, min(data["end"] - data["start"], video_time - data["start"])) * 1000)
        self._sync_adjusted_position(target, force=force)
        if self._playing:
            if (player.playbackState() != QMediaPlayer.PlaybackState.PlayingState
                    and (force or player.mediaStatus() != QMediaPlayer.MediaStatus.EndOfMedia)):
                player.play()
        else:
            player.pause()

    def _on_mpv_transport_suspended(self, suspended):
        super()._on_mpv_transport_suspended(suspended)
        if suspended and self.audio_source.currentIndex() == 2 and self._adjusted_player is not None:
            self._reset_adjusted_sync()
            self._adjusted_player.pause()

    def _create_waveform_worker(self, chunk_start, duration):
        if self.audio_source.currentIndex() != 2:
            return super()._create_waveform_worker(chunk_start, duration)
        if self._adjusted_data is not None:
            return AlignedWaveformPreviewWorker(
                self._adjusted_data["path"], 0, chunk_start, duration, self._adjusted_data["start"])
        return None

    def done(self, result):
        # The review and the embedded preview can both receive a close request.
        # Do not release the same media resources or queue cleanup twice.
        if self._closed:
            return
        self._play_when_ready = False
        self._adjusted_resume_at = None
        self._discard_next_audio()
        self._confirmed_preview_plan = None
        self._confirmed_preview_row = None
        for worker in tuple(self._render_workers):
            worker.cancel()
        self._render_worker = None
        self._adjusted_data = None
        self._checkpoint_previews.clear()
        # O player base encerra primeiro o medidor e suas conexões de buffers.
        # Só então a saída audível da prévia pode ser desconectada com segurança.
        super().done(result)
        if self._adjusted_player is not None:
            self._release_adjusted_audio()
            self._adjusted_player.stop()
            self._adjusted_player.setSource(QUrl())
        if not self._render_workers:
            QTimer.singleShot(100, self._cleanup_preview_directory)


class TemporalVideoRefinementDialog(LiveAudioPreviewMixin, _AudioPreviewDialog):
    """Prévia temporal do plano atual, com intervalo e controles compartilhados."""

    CENTER_EMBEDDED_TRANSPORT = True
