"""Apresentação e conferência acústica da coluna Sincronia na Temporal."""

from html import escape
from math import isclose

from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtWidgets import QLabel, QTableWidgetItem

from utils.qt_worker_lifecycle import retire_worker
from utils.segmented_texts import tr
from utils.sincronia_trechos import LIP_ADJUSTMENT_THRESHOLD_MS, _classe_lip
from utils.smart_sync import describe_block
from workers.smart_sync_worker import TemporalSynchronyWorker


class TemporalSynchronyMixin:
    def _init_temporal_synchrony(self):
        self._synchrony_plan_key = None
        self._synchrony_requests = {}
        self._synchrony_results = {}
        self._synchrony_request = None
        self._synchrony_worker = None
        self._synchrony_timer = QTimer(self)
        self._synchrony_timer.setSingleShot(True)
        self._synchrony_timer.setInterval(250)
        self._synchrony_timer.timeout.connect(self._start_synchrony_check)

    def _smart_refresh_display(self):
        if hasattr(self, "_synchrony_timer"):
            self._refresh_temporal_synchrony()
        super()._smart_refresh_display()

    def _synchrony_plan_requests(self):
        if not self.table.rowCount() or not self._review_enabled:
            return {}
        provider = getattr(self.preview, "_audio_preview_plan", None)
        if provider is None or self.preview._closed:
            return {}
        try:
            stamp = self._smart_source_stamp()
            if any(size == 0 for _, _, size, _ in stamp):
                return {}
            limits = self._smart_limits()
            plan = provider()
            key = (stamp, limits, {name: value for name, value in plan.items() if name != "center"})
            if key != self._synchrony_plan_key:
                self._synchrony_requests = {row: (stamp, describe_block(plan, *bounds))
                                            for row, bounds in limits.items() if row is not None}
                self._synchrony_plan_key = key
            return self._synchrony_requests
        except (OSError, ValueError, TypeError, IndexError, KeyError):
            return {}

    def _refresh_temporal_synchrony(self):
        column = self.table.property("synchronyColumn")
        requests = self._synchrony_plan_requests()
        current = set(requests.values())
        self._synchrony_results = {key: value for key, value in self._synchrony_results.items() if key in current}
        if (not current or self._smart_worker is not None or self._review_running
                or self._synchrony_request is not None and self._synchrony_request not in current):
            self._pause_temporal_synchrony()
        selected = self._selected_jump_rows()
        jumps = self._effective_jumps(selected)
        with QSignalBlocker(self.table):
            self.table.horizontalHeaderItem(column).setText(tr("segmentada_checkpoints_sincronia"))
            for row in range(self.table.rowCount()):
                request = requests.get(row)
                error_ms = self._synchrony_results.get(request)
                review_break = row in selected and self._temporal_break_needs_review(row, jumps[row])
                pending = request is not None and request not in self._synchrony_results
                review_both = (review_break and not pending
                               and (error_ms is None or error_ms > LIP_ADJUSTMENT_THRESHOLD_MS))
                tip = tr("segmentada_checkpoints_sincronia_dica" if error_ms is not None
                         else "segmentada_checkpoints_sincronia_incerta_dica")
                if row not in selected:
                    label = tr("trechos_acao_ignorada")
                    tip = label
                elif review_both:
                    label = tr("trechos_emenda_delay_revisar")
                    tip = tr("segmentada_checkpoints_revisar_dica")
                elif review_break:
                    label = tr("trechos_emenda_revisar")
                    tip = tr("trechos_emenda_dica")
                elif request is not None and request == self._synchrony_request:
                    label = tr("segmentada_checkpoints_sincronia_analisando")
                    tip = label
                else:
                    label = _classe_lip(error_ms) if error_ms is not None else "🟡 " + tr("trechos_lip_incerta").removeprefix("⚠️ ")
                if review_break and error_ms is not None:
                    tip += "\n" + _classe_lip(error_ms)
                self._set_temporal_synchrony_cell(row, column, label, tip, review_both)
        if (self.isVisible() and not self._review_running and self._smart_worker is None
                and self._synchrony_worker is None and current.difference(self._synchrony_results)
                and not self._synchrony_timer.isActive()):
            self._synchrony_timer.start()

    def _temporal_break_needs_review(self, row, jump):
        source = self._break_source_rows[row]
        if source is None or abs(jump) < 1e-9:
            return False
        transition = self._base_transitions[source]
        confidence = transition.get("splice_confidence")
        if confidence in ("review", "speed_review") or transition.get("estimated", False):
            return True
        time, cut, original_jump = self._base_break_rows[source]
        current = (self._video_refined_times.get(row, time), self._video_refined_cuts.get(row, cut), jump)
        return not all(isclose(a, b, rel_tol=0., abs_tol=1e-6) for a, b in zip(current, (time, cut, original_jump)))

    def _set_temporal_synchrony_cell(self, row, column, label, tip, linked):
        table = self.table
        item = table.item(row, column)
        if item is None:
            item = QTableWidgetItem()
            item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            table.setItem(row, column, item)
        item.setText("" if linked else label)
        item.setData(Qt.ItemDataRole.AccessibleTextRole, label)
        item.setData(Qt.ItemDataRole.UserRole + 2, tip)
        link = table.cellWidget(row, column)
        if linked:
            if link is None:
                link = QLabel(table)
                link.setTextFormat(Qt.TextFormat.RichText)
                link.setTextInteractionFlags(Qt.TextInteractionFlag.LinksAccessibleByMouse
                                             | Qt.TextInteractionFlag.LinksAccessibleByKeyboard)
                link.linkActivated.connect(lambda _target, point=row: self._review_temporal_synchrony(point))
                table.setCellWidget(row, column, link)
            link.setFont(table.font())
            link.setStyleSheet(f"color:{self._default_fg.color().name()}; background:transparent; padding:2px;")
            link.setText(f"🟡 <a href='revisar'>{escape(label.removeprefix('🟡 '))}</a>")
        elif link is not None:
            table.removeCellWidget(row, column)

    def _review_temporal_synchrony(self, row):
        self._activate_row(row, keep_waveform_zoom=True)
        self.preview.confirm_audio_preview()

    def _start_synchrony_check(self):
        if (not self.isVisible() or self._review_running or self._smart_worker is not None
                or self._synchrony_worker is not None or self.preview._closed):
            return
        requests = self._synchrony_plan_requests()
        for row in sorted(requests, key=lambda point: (point != self._active_row, point)):
            request = requests[row]
            if request in self._synchrony_results:
                continue
            self._synchrony_request = request
            self._synchrony_output = None
            worker = TemporalSynchronyWorker(*self._smart_sources(), request[1])
            self._synchrony_worker = worker
            worker.ready.connect(self._store_synchrony_check)
            worker.finished.connect(self._finish_synchrony_check)
            worker.start()
            self._smart_refresh_display()
            break

    def _store_synchrony_check(self, error_ms):
        if self.sender() is self._synchrony_worker:
            self._synchrony_output = error_ms

    def _finish_synchrony_check(self):
        if self.sender() is not self._synchrony_worker:
            return
        worker, self._synchrony_worker = self._synchrony_worker, None
        request, self._synchrony_request = self._synchrony_request, None
        if request in self._synchrony_plan_requests().values():
            self._synchrony_results[request] = self._synchrony_output
        retire_worker(worker)
        self._smart_refresh_display()

    def _pause_temporal_synchrony(self):
        self._synchrony_timer.stop()
        if self._synchrony_request is not None:
            self._synchrony_request = None
            self._synchrony_worker.cancel()

    def _shutdown_temporal_synchrony(self):
        self._pause_temporal_synchrony()
        worker, self._synchrony_worker = self._synchrony_worker, None
        if worker is not None:
            worker.ready.disconnect(self._store_synchrony_check)
            worker.finished.disconnect(self._finish_synchrony_check)
            retire_worker(worker)
