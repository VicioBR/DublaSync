"""Posicionamento de avisos e confirmações sobre a revisão que os abriu."""

from PySide6.QtCore import QEvent, QTimer
from PySide6.QtWidgets import QApplication, QMessageBox, QWidget
from shiboken6 import isValid


def visible_analysis_window(window):
    return isinstance(window, QWidget) and isValid(window) and window.isVisible()


def active_analysis_window(controller):
    panel = getattr(controller, "_segmented_panel", None)
    candidates = [window for window in (getattr(controller, "temporal_dialog", None),
                                        getattr(panel, "_unified_window", None))
                  if visible_analysis_window(window)]
    active = QApplication.activeWindow()
    for window in candidates:
        if active is window:
            return window
    if len(candidates) == 1 and not controller.view.isVisible():
        return candidates[0]
    return None


class AnalysisMessageBox(QMessageBox):
    def __init__(self, owner):
        super().__init__(owner)
        self._placement_pending = False
        screen = owner.screen()
        if screen is not None and self.screen() is not screen:
            self.setScreen(screen)

    def _place_over_analysis(self):
        owner = self.parentWidget()
        if owner is None:
            return
        screen = owner.screen() or QApplication.primaryScreen()
        if screen is None:
            return
        bounds = screen.availableGeometry()
        anchor = bounds if owner.isMinimized() else owner.frameGeometry()
        frame = self.frameGeometry()
        if frame.width() > bounds.width():
            # O limite interno do QMessageBox pode excluir a moldura nativa.
            self.setFixedWidth(max(1, self.width() - (frame.width() - bounds.width())))
            frame = self.frameGeometry()
        frame.moveCenter(anchor.center())
        self.move(max(bounds.left(), min(frame.left(), bounds.right() - frame.width() + 1)),
                  max(bounds.top(), min(frame.top(), bounds.bottom() - frame.height() + 1)))

    def event(self, event):
        handled = super().event(event)
        # O QMessageBox pode restaurar a largura ao recalcular seu layout.
        if event.type() == QEvent.Type.LayoutRequest and self.isVisible():
            self._place_over_analysis()
        return handled

    def showEvent(self, event):
        super().showEvent(event)
        self._place_over_analysis()
        # A moldura e o posicionamento nativos podem ser concluídos após Show.
        self._queue_placement()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if self.isVisible():
            self._queue_placement()

    def _queue_placement(self):
        if not self._placement_pending:
            self._placement_pending = True
            QTimer.singleShot(0, self, self._finish_placement)

    def _finish_placement(self):
        self._placement_pending = False
        if self.isVisible():
            self._place_over_analysis()


def analysis_message_box(main, window):
    if visible_analysis_window(window):
        return AnalysisMessageBox(window)
    return QMessageBox(main)
