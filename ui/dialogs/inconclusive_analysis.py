"""Confirmação explícita, com cancelamento como opção segura."""
from PySide6.QtWidgets import QMessageBox
from ui.dialogs.analysis_message import analysis_message_box
from utils.translations import tr


def confirm_manual_analysis(parent, style=None, *, analysis_window=None):
    box = analysis_message_box(parent, analysis_window)
    box.setWindowTitle(tr("analysis_inconclusive_title") + " - DublaSync")
    message = tr("analysis_inconclusive_message").replace("\n\n", "\n")
    box.setText(message)
    box.setInformativeText(tr("analysis_manual_question"))
    box.setIcon(QMessageBox.Icon.Warning)
    opening = box.addButton(tr("analysis_manual_open"), QMessageBox.ButtonRole.AcceptRole)
    cancel = box.addButton(QMessageBox.StandardButton.Cancel)
    cancel.setText(tr("btn_cancelar"))
    box.setDefaultButton(cancel)
    box.setEscapeButton(cancel)
    if style is not None:
        style(box, "aviso")
    box.exec()
    return box.clickedButton() is opening
