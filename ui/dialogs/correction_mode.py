"""Confirmação da recodificação integral da análise segmentada."""

from PySide6.QtWidgets import QMessageBox
from ui.dialogs.analysis_message import analysis_message_box

from utils.translations import tr
from utils.segmented_texts import tr as tr_trechos


def confirm_segmented_full_reencode(parent, reason: str, style_message, *, analysis_window=None) -> bool:
    message = analysis_message_box(parent, analysis_window)
    message.setIcon(QMessageBox.Icon.Warning)
    message.setWindowTitle(tr("temporal_recode_titulo"))
    message.setText(tr_trechos("segmentada_recode_texto"))
    message.setInformativeText(tr("temporal_recode_info"))
    if reason:
        message.setDetailedText(str(reason))
    recode_button = message.addButton(
        tr("temporal_recode_continuar"), QMessageBox.ButtonRole.AcceptRole)
    cancel_button = message.addButton(
        tr("btn_cancelar"), QMessageBox.ButtonRole.RejectRole)
    message.setDefaultButton(cancel_button)
    style_message(message, "aviso")
    message.exec()
    return message.clickedButton() is recode_button


