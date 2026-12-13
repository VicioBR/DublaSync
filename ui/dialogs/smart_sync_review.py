"""Ações SmartSync compartilhadas pelas duas tabelas de checkpoints."""

from copy import deepcopy
from hashlib import sha256
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QHBoxLayout, QSizePolicy, QTableWidgetItem, QToolButton, QWidget

from ui.dialogs.temporal_analysis_dialogs import _parse_time_text
from ui.widgets.preview_controls import _make_icon
from utils.audio_move import interval_move_value, limit_initial_move
from utils.core_logic import format_time
from utils.media_preview_texts import preview_text
from utils.number_format import format_milliseconds
from utils.preview_audio_plan import preview_audio_identity
from utils.qt_worker_lifecycle import retire_worker
from utils.segmented_texts import tr
from utils.smart_sync import block_validation_error, describe_block, following_splice_end, isolated_moves
from utils.smart_sync_texts import smart_sync_text as text
from utils.temporal_diagnostics import report_initial_delay_reviewed, report_smart_sync
from workers.smart_sync_worker import SmartSyncSpliceWorker, SmartSyncWorker


# Fundo e primeiro plano tonais independentes para cada tema.
_SMART_TONES = {
    "claro": {"success": ("#D8EFDF", "#006B2E"), "inconclusive": ("#FFF0B8", "#806000"),
              "running": ("#DCEBFA", "#1459A0"), "error": ("#FBE0E1", "#B12631"),
              "idle_hover": "#EEE5D3"},
    "escuro": {"success": ("#203D30", "#4BC889"), "inconclusive": ("#40371D", "#E4C34F"),
               "running": ("#203549", "#69AFF0"), "error": ("#492829", "#FF8989"),
               "idle_hover": "#343434"},
    "cobalto": {"success": ("#194539", "#6CDBA0"), "inconclusive": ("#484328", "#F2D36A"),
                "running": ("#21476D", "#8BC7FF"), "error": ("#492C3B", "#FF9AA4"),
                "idle_hover": "#243247"},
}
_SMART_STATUS_PADDING = "1px 5px"
_SMART_LABELS = {"confirmed": "status_success", "corrected": "status_success",
                 "running": "status_running", "inconclusive": "status_inconclusive",
                 "error": "status_error"}


class SmartSyncReviewMixin:
    def _init_smart_sync(self):
        self._smart_results = {}
        self._smart_move_rows = {}
        self._smart_worker = None
        self._smart_media = None
        self._smart_phase = 0
        self._smart_timer = QTimer(self)
        self._smart_timer.setInterval(85)
        self._smart_timer.timeout.connect(self._smart_animate)

    def _create_initial_smart_button(self, parent):
        button = QToolButton(parent)
        button.setObjectName("initialSmartSync")
        button.setFixedSize(28, 28)
        button.setIconSize(QSize(17, 17))
        button.clicked.connect(lambda: self._start_smart_sync(None))
        return button

    def _add_smart_sync_column(self, sync_column=None):
        table = self.table
        header = table.horizontalHeader()
        if sync_column is None:
            sync_column = table.columnCount()
            table.setColumnCount(sync_column + 1)
            table.setHorizontalHeaderItem(sync_column, QTableWidgetItem(tr("segmentada_checkpoints_sincronia")))
            destination = header.visualIndex(table.property("audioMoveColumn")) + 1
            header.moveSection(header.visualIndex(sync_column), destination)
        column = table.columnCount()
        table.setColumnCount(column + 1)
        table.setHorizontalHeaderItem(column, QTableWidgetItem("SmartSync"))
        header.moveSection(header.visualIndex(column), header.visualIndex(sync_column) + 1)
        table.setProperty("synchronyColumn", sync_column)
        table.setProperty("smartSyncColumn", column)
        self._fitting_columns.set_growing_width_hint(column, self._smart_column_width)

    def _smart_column_width(self):
        """Mede os rótulos atuais com a fonte e o estilo efetivos de cada célula."""
        column = self.table.property("smartSyncColumn")
        width = 0
        for row in range(self.table.rowCount()):
            cell = self.table.cellWidget(row, column)
            button = cell.findChild(QToolButton) if cell is not None else None
            if button is not None and button.text():
                button.ensurePolished()
                width = max(width, button.sizeHint().width() + 5)
        return width

    def _install_smart_sync_buttons(self):
        column = self.table.property("smartSyncColumn")
        if column is None:
            return
        for row in range(self.table.rowCount()):
            container = QWidget(self.table)
            layout = QHBoxLayout(container)
            layout.setContentsMargins(0, 0, 0, 0)
            layout.setSpacing(0)
            button = QToolButton(container)
            button.setObjectName("checkpointSmartSync")
            button.setAutoRaise(False)
            button.setIconSize(QSize(17, 17))
            button.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Ignored)
            button.setAttribute(Qt.WidgetAttribute.WA_NoMousePropagation)
            button.clicked.connect(lambda _checked=False, row=row: self._start_smart_sync(row))
            layout.addWidget(button)
            self.table.setCellWidget(row, column, container)
        self._smart_refresh_display()

    def _smart_animate(self):
        if self._smart_worker is not None:
            self._smart_phase = (self._smart_phase + 1) % 12
            self._smart_paint_button(self._smart_row, "running")

    def _smart_paint_button(self, row, status):
        if row is None:
            button = self.btn_initial_smart_sync
        else:
            column = self.table.property("smartSyncColumn")
            cell = self.table.cellWidget(row, column)
            button = cell.findChild(QToolButton) if cell is not None else None
        if button is None:
            return
        color, _, disabled = self.preview._control_icon_colors
        theme = getattr(self, "_smart_theme", "escuro" if self._is_dark else "claro")
        palette = _SMART_TONES[theme]
        tone = "success" if status in ("confirmed", "corrected") else status
        background = "transparent"
        hover = pressed = palette["idle_hover"]
        if tone in ("success", "running", "inconclusive", "error"):
            background, color = palette[tone]
            # O resultado deve permanecer legível mesmo durante outro trabalho.
            disabled = color
            tint = QColor(background)
            hover = (tint.darker(106) if theme == "claro" else tint.lighter(112)).name()
            pressed = (tint.darker(113) if theme == "claro" else tint.lighter(122)).name()
        label = text(_SMART_LABELS[status]) if row is not None and status in _SMART_LABELS else ""
        mode = (Qt.ToolButtonStyle.ToolButtonTextBesideIcon if label
                else Qt.ToolButtonStyle.ToolButtonIconOnly)
        if button.text() != label:
            button.setText(label)
        if button.toolButtonStyle() != mode:
            button.setToolButtonStyle(mode)
        selector = f"QToolButton#{button.objectName()}"
        padding = _SMART_STATUS_PADDING if label else "0px"
        radius = 4 if row is None else 0
        style = (f"{selector} {{background-color:{background}; color:{color}; "
                 f"border:none; border-radius:{radius}px; padding:{padding};}}"
                 f"{selector}:hover, {selector}:focus {{background-color:{hover};}}"
                 f"{selector}:pressed {{background-color:{pressed};}}"
                 f"{selector}:disabled {{background-color:{background}; color:{disabled};}}")
        if button.styleSheet() != style:
            button.setStyleSheet(style)
        symbol = f"smart_sync_spin_{self._smart_phase}" if status == "running" else "smart_sync"
        button.setIcon(_make_icon(symbol, color, disabled))

    @staticmethod
    def _smart_message(result):
        reason = result["reason"]
        if reason == "internal_break":
            return text(reason, time=format_time(result["break_time"]))
        if reason == "unsafe_previous":
            return text(reason, time=format_time(result["start"]))
        if reason == "unsafe_following":
            return text(reason, time=format_time(result["end"]))
        if reason == "splice" and "splice_time" in result:
            return text("splice_at", time=format_time(result["splice_time"]))
        return text(reason)

    def _smart_tooltip(self, row, result):
        lines = [f"SmartSync - {self._smart_label(row)}", "", text(result["status"])]
        if result["reason"] != result["status"]:
            lines.append(self._smart_message(result))
        if result.get("detail"):
            lines.append(result["detail"])
        lines += ["", text("block", start=format_time(result["start"]), end=format_time(result["end"]))]
        for key in ("before", "after", "delta", "candidate"):
            if key in result and not (key == "candidate" and "after" in result):
                value = format_milliseconds(result[key] * 1000, always_sign=True)
                lines.append(text(key, value=f"{value} ms"))
        if result["status"] == "corrected" and (row is not None or self._selected_jump_rows()):
            lines.append(text("preserved"))
        lines += [text("elapsed", elapsed=format_milliseconds(result["elapsed"], decimals=2)), "", text("retry")]
        return "\n".join(lines)

    def _smart_label(self, row):
        if row is None:
            return preview_text("move_audio_initial" if self._selected_jump_rows() else "move_audio_global")
        item = self.table.item(row, 5)
        return text("checkpoint", row=item.text() if item is not None else row + 1)

    def _refresh_initial_smart_button(self):
        button = getattr(self, "btn_initial_smart_sync", None)
        if button is None:
            return
        running = self._smart_worker is not None and self._smart_row is None
        result = self._smart_initial_result
        status = "running" if running else result["status"] if result else "idle"
        label = f"SmartSync - {self._smart_label(None)}"
        tip = text("running") if running else self._smart_tooltip(None, result) if result else f"{label}\n{text('idle')}"
        button.setEnabled(running or (self._smart_worker is None and self._review_enabled
                                      and not self._review_running and not self.preview._closed
                                      and self.preview._audio_preview_plan is not None and None in self._smart_limits()))
        self._smart_paint_button(None, status)
        button.setToolTip(tip)
        button.setAccessibleName(label)
        button.setAccessibleDescription(tip)

    def _smart_refresh_display(self):
        self._refresh_initial_smart_button()
        column = self.table.property("smartSyncColumn")
        if column is None:
            return
        selected = self._selected_jump_rows()
        sync = self.table.property("synchronyColumn")
        with QSignalBlocker(self.table):
            for row in range(self.table.rowCount()):
                cell = self.table.cellWidget(row, column)
                if cell is None:
                    continue
                button = cell.findChild(QToolButton)
                result = self._smart_results.get(row)
                running = self._smart_worker is not None and self._smart_row == row
                status = "running" if running else result["status"] if result else "idle"
                tip = text("running") if running else self._smart_tooltip(row, result) if result else text("idle")
                if row not in selected and not running:
                    tip += "\n" + text("disabled")
                self._smart_paint_button(row, status)
                button.setToolTip(tip)
                button.setAccessibleName(f"SmartSync - {text(status)}")
                button.setAccessibleDescription(tip)
                button.setEnabled(running or self._smart_worker is None and self._review_enabled and not self._review_running)
                item = self.table.item(row, sync)
                if item is None:
                    continue
                base = item.data(Qt.ItemDataRole.UserRole + 2) or ""
                diagnosis = self._smart_message(result) if result else ""
                if result and result["status"] == "corrected":
                    diagnosis += f" ({format_milliseconds(result['after'] * 1000, always_sign=True)} ms)"
                tooltip = "\n\n".join(part for part in (base, diagnosis) if part)
                item.setToolTip(tooltip)
                widget = self.table.cellWidget(row, sync)
                if widget is not None:
                    widget.setToolTip(tooltip)
        self._fitting_columns.fit()

    def _smart_sources(self):
        return ((self.preview.file_path, self.preview.audio_index),
                (self.preview.dubbed_path, self.preview.dubbed_audio_index))

    def _smart_source_stamp(self):
        entries = []
        for path, track in self._smart_sources():
            if not path:
                raise ValueError(text("insufficient"))
            stat = Path(path).stat()
            entries.append((path, track, stat.st_size, stat.st_mtime_ns))
        return tuple(entries)

    def _smart_limits(self):
        rows = sorted(self._selected_jump_rows())
        times = [self._video_refined_times.get(row, _parse_time_text(self.table.item(row, 2).text()))
                 for row in rows]
        end = self._guide_dur or self.preview._duration
        limits = {row: (a, b) for row, a, b in zip(rows, times, times[1:] + [end])
                  if a is not None and b is not None and 0 <= a < b <= end}
        first = times[0] if times else end
        if first is not None and 0 < first <= end:
            limits[None] = (0., first)
        return limits

    def _smart_signature(self, plan, bounds):
        # Tempos absolutos na revisão e na fonte, sem caminhos que mudam ao
        # transportar um projeto. O leitor de projetos verifica as mídias.
        stable = {key: value for key, value in plan.items() if key != "fill_durations"}
        block = describe_block(stable, *bounds)
        signature = (tuple(map(float, bounds)), block.audio, tuple(index for _, index in self._smart_sources()))
        return sha256(repr(signature).encode("utf-8")).hexdigest()

    def _smart_reconcile(self):
        if not self._smart_results and not self._smart_initial_result:
            return
        try:
            stamp = self._smart_source_stamp()
            if self._smart_media is not None and self._smart_media != stamp:
                self._smart_results.clear()
                self._smart_initial_result = None
            else:
                limits = self._smart_limits()
                plan = self.preview._audio_preview_plan()
                self._smart_results = {row: result for row, result in self._smart_results.items()
                                       if row in limits and self._smart_signature(plan, limits[row]) == result["signature"]}
                if self._smart_initial_result and (None not in limits or self._smart_signature(
                        plan, limits[None]) != self._smart_initial_result["signature"]):
                    self._smart_initial_result = None
            self._smart_media = stamp
        except (OSError, ValueError, TypeError, KeyError, IndexError):
            self._smart_results.clear()
            self._smart_initial_result = None

    def _mark_initial_delay_reviewed(self):
        """Uma intervenção confirmada não transforma a medição em certeza acústica."""
        if (self._initial_delay_reviewed
                or not getattr(self.preview, "_initial_delay_diagnosed_uncertain", False)):
            return
        self._initial_delay_reviewed = True
        self.preview.set_initial_delay_reviewed(True)
        report_initial_delay_reviewed(self)

    def _record_review_state(self, *args):
        if (hasattr(self, "preview") and not self._formatting and not self._history_loading
                and not self._history_batch and not self._review_running):
            self._smart_reconcile()
            self._smart_refresh_display()
        super()._record_review_state(*args)

    def _apply_review_state(self, state, *, preserve_audio_preview=False):
        self._smart_results = deepcopy(state.get("smart_sync_results", {}))
        self._smart_initial_result = deepcopy(state.get("smart_sync_initial_result"))
        self._initial_sync = state.get("initial_sync")
        self._initial_delay_reviewed = state.get("initial_delay_reviewed", False)
        self._smart_move_rows = dict(state.get("smart_sync_move_rows", {}))
        super()._apply_review_state(state, preserve_audio_preview=preserve_audio_preview)
        if hasattr(self.preview, "set_initial_delay_reviewed"):
            self.preview.set_initial_delay_reviewed(self._initial_delay_reviewed)
        self._smart_reconcile()
        self._smart_refresh_display()

    def _move_review_history(self, step):
        history = self._review_history
        index = history.index
        super()._move_review_history(step)
        if history.index == index:
            return
        before, after = sorted((index, history.index))
        previous, current = history.states[before], history.states[after]
        old = {None: previous.get("smart_sync_initial_result"), **previous.get("smart_sync_results", {})}
        new = {None: current.get("smart_sync_initial_result"), **current.get("smart_sync_results", {})}
        # Compare na ordem da edição também ao desfazer, para identificar o diagnóstico produzido.
        for row, outcome in new.items():
            if not outcome or old.get(row) == outcome:
                continue
            message = self._smart_message(outcome)
            if step > 0:
                restored = self._smart_initial_result if row is None else self._smart_results.get(row)
                if restored == outcome:
                    self.set_status(message)
            elif self.lbl_operation_status.text() == message:
                self.set_status("")

    def _smart_snapshot(self, plan):
        state = self.review_state()
        for key in ("audio_previews", "preview_intervals", "smart_sync_results", "smart_sync_initial_result"):
            state.pop(key, None)
        return (self._smart_source_stamp(), state,
                deepcopy({key: value for key, value in plan.items() if key != "center"}),
                self.btn_move_audio.isChecked())

    def _start_smart_sync(self, row):
        if self._smart_worker is not None:
            if self._smart_row == row:
                self._cancel_smart_sync()
            return
        if not self._review_enabled or self._review_running or self.preview._closed:
            return
        if row is not None and row not in self._selected_jump_rows():
            self.set_status(text("disabled"))
            return
        try:
            bounds = self._smart_limits()[row]
            plan = self.preview._audio_preview_plan()
            snapshot = self._smart_snapshot(plan)
            block = describe_block(plan, *bounds)
        except (OSError, ValueError, TypeError, IndexError, AttributeError, KeyError) as error:
            self.set_status(text("error"))
            report_smart_sync(self, f"block={self._smart_label(row)} error={error}")
            return
        self._smart_reconcile()
        self._smart_row = row
        self._smart_snapshot_start = snapshot
        self._smart_block = block
        self._smart_started = monotonic()
        self._smart_output = None
        self._smart_cancelled = False
        self._smart_correction = None
        self._smart_uses_interval_move = snapshot[3] and (row is not None or bool(self._selected_jump_rows()))
        auxiliary = getattr(self, "_auxiliary_reference", None)
        worker = SmartSyncWorker(*self._smart_sources(), block, snapshot[2], move_audio=self._smart_uses_interval_move,
                                 subtitles=getattr(self, "_subtitle_sources", None),
                                 **({"auxiliary": auxiliary} if auxiliary is not None else {}))
        self._smart_timer.start()
        self.set_status(text("running"))
        report_smart_sync(self, f"block={self._smart_label(row)} start={block.start:.3f} end={block.end:.3f} "
                          f"previous_ms={block.delay * 1000:.2f} mode={'move_audio' if snapshot[3] else 'splice'} "
                          f"strategies=normalized_fft,stereo,spectral")
        self._fitting_columns.enable_growing_width(self.table.property("smartSyncColumn"))
        self._start_smart_worker(worker)

    def _start_smart_worker(self, worker):
        self._smart_worker = worker
        worker.ready.connect(self._store_smart_sync_result)
        worker.failed.connect(self._store_smart_sync_error)
        worker.finished.connect(self._finish_smart_sync)
        self._smart_refresh_display()
        worker.start()

    def _store_smart_sync_result(self, result):
        self._smart_output = result

    def _store_smart_sync_error(self, detail):
        self._smart_output = {"status": "error", "reason": "error", "detail": detail}

    def _cancel_smart_sync(self):
        if self._smart_worker is None:
            return False
        self._smart_cancelled = True
        self._smart_worker.cancel()
        return True

    def _shutdown_smart_sync(self):
        worker = self._smart_worker
        if worker is not None:
            worker.ready.disconnect(self._store_smart_sync_result)
            worker.failed.disconnect(self._store_smart_sync_error)
            worker.finished.disconnect(self._finish_smart_sync)
            retire_worker(worker, cancel=True)
            self._smart_worker = None
            self._smart_timer.stop()
            report_smart_sync(self, "status=cancelled")

    def _save_smart_outcome(self, row, result, plan, block, elapsed):
        entry = {key: result[key] for key in ("status", "reason", "break_time", "splice_time") if key in result}
        entry.update(start=block.start, end=block.end, before=block.delay, elapsed=elapsed,
                     signature=self._smart_signature(plan, (block.start, block.end)))
        if "candidate_ms" in result:
            entry["candidate"] = block.delay + result["candidate_ms"] / 1000
        if result["status"] == "corrected":
            delta = result.get("applied_ms", result["candidate_ms"]) / 1000
            entry.update(after=block.delay + delta, delta=delta)
        if result.get("detail"):
            entry["detail"] = str(result["detail"])[:350]
        if row is None:
            self._smart_initial_result = entry
        else:
            self._smart_results[row] = entry
        self._smart_media = self._smart_snapshot_start[0]
        return entry

    def _apply_smart_moves(self, plan, block, result):
        moves = isolated_moves(plan, block, result["candidate_ms"], result["anchors"])
        if moves is None:
            return None
        previous = self._audio_moves
        previous_rows = self._smart_move_rows
        interval = (block.start, block.end)
        self._replace_saved_move(interval, interval_move_value(moves, interval), smart_row=self._smart_row)
        try:
            updated = self.preview._audio_preview_plan()
            if tuple(updated.get("audio_moves", ())) != moves:
                raise ValueError(text("unsafe"))
            self.preview._pause_player()
            visible = self.preview._waveform_preview_key
            if visible is not None and visible == preview_audio_identity(plan, self.preview.PREVIEW_WORKER):
                self.preview.plan_changed(changed_interval=interval)
            else:
                self.preview.plan_changed()
        except Exception:
            self._audio_moves = previous
            self._smart_move_rows = previous_rows
            self._notify_preview_plan_changed()
            raise
        return updated

    def _validate_smart_correction(self, plan, block, result):
        row = self._smart_row
        following = min((point for point in self._selected_jump_rows()
                         if row is None or point > row), default=None)
        delta = result["candidate_ms"] / 1000
        if following is not None:
            jump = self._waveform_correction_values(following)[0]
            # Um resíduo submilissegundo pode ser descartado pelo motor de
            # emendas. Use a compensação exata dentro da resolução da estimativa.
            if abs(jump - delta) < .001:
                delta = jump
        try:
            if row is None:
                value = self._initial_smart_candidate(plan, delta)
                candidate = self._initial_smart_plan(value)
            else:
                if not self._can_align_waveform(row):
                    return False
                value = self._waveform_correction_values(row)[0] + delta
                candidate = self._correction_waveform_plan(row, value)
        except (ValueError, TypeError, IndexError, KeyError):
            return False
        boundary = block.end
        if row is None and following is not None:
            # A tabela mostra milissegundos; a emenda usa o horário completo.
            boundary = next(
                (point["time"] for point in plan["transitions"]
                 if point.get("row") == following and abs(point["time"] - boundary) < .001),
                boundary)
        splice_end = following_splice_end(plan, candidate, boundary, following)
        failure = block_validation_error(plan, candidate, block, delta * 1000, result["anchors"],
                                         has_following=following is not None, splice_end=splice_end)
        if failure is not None:
            result["reason"] = failure
            return False
        self._smart_correction = value, candidate
        self._smart_output = None
        result = dict(result, applied_ms=delta * 1000)
        self._start_smart_worker(SmartSyncSpliceWorker(*self._smart_sources(), block, plan, candidate, result, splice_end))
        return True

    def _initial_smart_candidate(self, plan, delta):
        if self._smart_snapshot_start[3]:
            base = plan["first_offset"] - plan.get("initial_move_ms", 0) / 1000
            requested = self._initial_move_ms + round(delta * 1000)
            if limit_initial_move(plan["duration"], base, requested) != requested:
                raise ValueError(text("unsafe"))
            return "_initial_move_ms", requested
        base, previous = self._initial_sync or (self._initial_smart_base(), 0.)
        return "_initial_sync", (base, previous + delta)

    def _initial_smart_plan(self, value):
        field, proposed = value
        previous = getattr(self, field)
        setattr(self, field, proposed)
        try:
            return self.preview._audio_preview_plan()
        finally:
            setattr(self, field, previous)

    def _apply_smart_correction(self):
        value, candidate = self._smart_correction
        previous = self.review_state()
        self._history_batch += 1
        try:
            if self._smart_row is None:
                field, proposed = value
                self.preview._pause_player()
                setattr(self, field, proposed)
                self._refresh_jump_cells()
                self._refresh_video_cuts()
                self._refresh_mapping()
                self._refresh_audio_move_controls()
                self._notify_preview_plan_changed()
            else:
                self._set_waveform_correction(self._smart_row, value)
            plan = self.preview._audio_preview_plan()
            if preview_audio_identity(plan, self.preview.PREVIEW_WORKER) != preview_audio_identity(
                    candidate, self.preview.PREVIEW_WORKER):
                raise ValueError(text("unsafe"))
            return plan
        except Exception:
            self.restore_review_state(previous, preserve_audio_preview=True)
            raise
        finally:
            self._history_batch -= 1

    def _finish_smart_sync(self):
        worker = self._smart_worker
        if worker is None:
            return
        self._smart_worker = None
        retire_worker(worker)
        row, block = self._smart_row, self._smart_block
        elapsed = monotonic() - self._smart_started
        try:
            if self._smart_cancelled:
                self.set_status(text("cancelled"))
                report_smart_sync(self, f"block={self._smart_label(row)} status=cancelled elapsed={elapsed:.3f}")
                return
            try:
                plan = self.preview._audio_preview_plan()
                current = self._smart_snapshot(plan)
            except (OSError, ValueError, TypeError, AttributeError, KeyError, IndexError):
                current = None
            if (current != self._smart_snapshot_start or self._review_running or not self._review_enabled
                    or self._audio_move_gesture is not None or self.preview._waveform_preview_is_draft):
                self.set_status(text("stale"))
                report_smart_sync(self, f"block={self._smart_label(row)} status=stale elapsed={elapsed:.3f}")
                return
            result = self._smart_output or {"status": "error", "reason": "error"}
            for diagnostic in result.pop("subtitle_diagnostics", ()):
                report_smart_sync(self, diagnostic)
            if result["status"] == "corrected":
                try:
                    if self._smart_uses_interval_move:
                        updated = self._apply_smart_moves(plan, block, result)
                    elif self._smart_correction is not None:
                        updated = self._apply_smart_correction()
                    elif self._validate_smart_correction(plan, block, result):
                        return
                    else:
                        updated = None
                except Exception as error:
                    result.update(status="error", reason="error", detail=str(error))
                else:
                    if updated is None:
                        reason = result["reason"] if result["reason"] != "corrected" else "unsafe"
                        result.update(status="inconclusive", reason=reason)
                    else:
                        plan = updated
            entry = self._save_smart_outcome(row, result, plan, block, elapsed)
            if block.start == 0. and entry["status"] == "corrected":
                self._mark_initial_delay_reviewed()
            self._record_review_state()
            if entry["status"] == "corrected" and (row is None or self._smart_snapshot_start[3]):
                self.audioMoveChanged.emit()
            self.set_status(self._smart_message(entry))
            verified = " neighbors_preserved=True" if entry["status"] == "corrected" else ""
            report_smart_sync(self, f"block={self._smart_label(row)} result={result} elapsed={elapsed:.3f} "
                              f"previous={block.delay:.6f} after={entry.get('after')} "
                              f"applied={entry.get('delta')}{verified}")
        finally:
            if self._smart_worker is None:
                self._smart_timer.stop()
                self._smart_correction = None
            self._smart_reconcile()
            self._smart_refresh_display()
