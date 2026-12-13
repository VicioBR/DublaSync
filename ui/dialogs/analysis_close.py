"""Shared close and save confirmation for both analysis windows."""

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication, QMessageBox

from ui.styles import tema_cobalto_ativo
from utils.analysis_project_texts import analysis_project_text as text
from utils.translations import tr


class _AnalysisCloseMessageBox(QMessageBox):
    """Keep the modal owner, but place the prompt relative to its monitor."""

    def __init__(self, window):
        # Capture the monitor before Qt shows/restores a minimized owner.
        screen = window.screen() or QApplication.primaryScreen()
        super().__init__(window)
        self._close_screen = screen
        if screen is not None and self.screen() is not screen:
            self.setScreen(screen)

    def _center_on_screen(self):
        screen = self._close_screen
        if screen not in QApplication.screens():
            screen = QApplication.primaryScreen()
        if screen is None:
            return
        available = screen.availableGeometry()
        frame = self.frameGeometry()
        frame.moveCenter(available.center())
        # Include native decorations and the work-area origin (secondary
        # monitors may have negative coordinates). Never anchor to the owner.
        self.move(max(available.left(), min(frame.left(), available.right() - frame.width() + 1)),
                  max(available.top(), min(frame.top(), available.bottom() - frame.height() + 1)))

    def showEvent(self, event):
        super().showEvent(event)
        self._center_on_screen()
        # Qt/native window managers may complete the frame margins and default
        # placement only after Show; correct once more without a persistent timer.
        QTimer.singleShot(0, self, self._finish_show)

    def _finish_show(self):
        if not self.isVisible():
            return
        self._center_on_screen()
        self.raise_()
        self.activateWindow()


def confirm_analysis_escape(window, review, event):
    """Consume Escape and close only after explicit confirmation."""
    event.accept()
    if not event.isAutoRepeat():
        request_analysis_close(window, review)


def request_analysis_close(window, review):
    """User-initiated close; internal disposal still uses reject()."""
    if confirm_analysis_close(window, review):
        window.reject()


def confirm_analysis_close(window, review):
    """Return True only after explicit discard or successful project export."""
    if getattr(window, "_analysis_confirmation_open", False):
        return False
    window._analysis_confirmation_open = True
    try:
        box = _AnalysisCloseMessageBox(window)
        box.setWindowTitle(text("close_title"))
        box.setIcon(QMessageBox.Icon.Question)
        dirty = review is not None and review.has_unsaved_review_changes()
        yes, no, cancel = (QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No,
                           QMessageBox.StandardButton.Cancel)
        box.setText(text("close_save_question" if dirty else "close_question"))
        if dirty:
            box.setInformativeText(text("close_unsaved"))
        box.setStandardButtons(yes | no | cancel if dirty else yes | no)
        box.button(yes).setText(tr("qt_yes"))
        box.button(no).setText(tr("qt_no"))
        if dirty:
            box.button(cancel).setText(tr("qt_cancel"))
            box.button(yes).setEnabled(review.can_export_review_project())
        default = cancel if dirty else no
        box.setDefaultButton(default)
        box.setEscapeButton(default)
        dark = bool(getattr(window, "_is_dark", getattr(window, "is_dark", False)))
        from ui.main_window import _theme_qss
        theme = "cobalto" if dark and tema_cobalto_ativo() else "escuro" if dark else "claro"
        bg, fg = {"cobalto": ("#101826", "#9aa8ba"),
                  "escuro": ("#2d2d30", "#e7d9b8"),
                  "claro": ("#f7f3ea", "#443b32")}[theme]
        box.setStyleSheet(_theme_qss(theme)[2] +
                          f"QMessageBox {{background:{bg}; color:{fg};}}"
                          f"QMessageBox QLabel {{color:{fg}; background:transparent;}}")
        try:
            choice = box.exec()
        finally:
            box.deleteLater()
        if dirty:
            if choice == no:
                return True
            if choice == yes:
                return review.export_review_project()
            return False
        return choice == yes
    finally:
        window._analysis_confirmation_open = False
