"""Diálogo para informar o offset de sincronização de áudio."""

import os

from PySide6.QtGui import QColor, QPalette
from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QMessageBox, QPushButton,
    QVBoxLayout,
)

from utils.audio_sync_texts import _as_tr
from utils.number_format import format_milliseconds, parse_localized_number
from utils.translations import tr
from ui.styles import tema_ativo, tema_cobalto_ativo


class AudioSyncOffsetDialog(QDialog):
    def __init__(self, initial_ms: float, arquivo: str, parent=None, has_analysis: bool = True):
        super().__init__(parent)
        self.setWindowTitle(_as_tr("titulo", "Sincronizar Áudio"))
        self.setMinimumWidth(360)
        self._valor = None
        self.speed_only_requested = False

        is_dark = True
        if parent and hasattr(parent, 'result_label') and hasattr(parent.result_label, 'is_dark'):
            is_dark = parent.result_label.is_dark
        else:
            is_dark = tema_ativo() != "claro"

        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 14, 18, 14)
        layout.setSpacing(10)

        lbl_arquivo = QLabel(f"{_as_tr('arquivo', 'Arquivo dublado:')} {os.path.basename(arquivo)}")
        lbl_arquivo.setWordWrap(True)
        lbl_arquivo.setStyleSheet("font-weight: bold;")

        lbl_offset = QLabel(_as_tr("offset_lbl", "Ajuste de sincronização (ms):"))

        self.edit = QLineEdit()
        self.edit.setMaxLength(16)
        placeholder = _as_tr("offset_placeholder", "1000 ou -1000")
        self.edit.setPlaceholderText(placeholder)

        if has_analysis:
            self.edit.setText(format_milliseconds(initial_ms))
        else:
            self.edit.clear()

        # Ajuste da largura do campo para comportar 16 caracteres (e a marca d'água sem corte)
        fm = self.edit.fontMetrics()
        w_16_chars = max(fm.horizontalAdvance("0" * 16), fm.horizontalAdvance(placeholder)) + 28
        self.edit.setFixedWidth(w_16_chars)

        # Estilo do campo e cor da marca d'água para ambos os temas
        cobalt = is_dark and tema_cobalto_ativo()
        bg_edit = "#101826" if cobalt else "#252526" if is_dark else "#ffffff"
        fg_edit = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#000000"
        border_edit = "#202a3b" if cobalt else "#665a43" if is_dark else "#cccccc"
        ph_color = "#64748b" if cobalt else "#a89772" if is_dark else "#767676"
        focus_border = "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc"

        pal = self.edit.palette()
        pal.setColor(QPalette.PlaceholderText, QColor(ph_color))
        self.edit.setPalette(pal)

        self.edit.setStyleSheet(f"""
            QLineEdit {{
                background-color: {bg_edit};
                color: {fg_edit};
                border: 1px solid {border_edit};
                border-radius: 4px;
                padding: 4px 8px;
                font-size: 13px;
                placeholder-text-color: {ph_color};
            }}
            QLineEdit:focus {{
                border: 1px solid {focus_border};
            }}
        """)

        offset_box = QVBoxLayout()
        offset_box.setSpacing(4)
        offset_box.addWidget(lbl_offset)
        offset_box.addWidget(self.edit)

        nota_key = "offset_nota" if has_analysis else "offset_nota_sem_analise"
        nota = QLabel(_as_tr(nota_key, ""))
        nota.setWordWrap(True)
        nota_cor = "#9aa8ba" if cobalt else "#beb18f" if is_dark else "#666666"
        nota.setStyleSheet(f"color: {nota_cor}; font-size: 12px;")

        btn_layout = QHBoxLayout()
        btn_cancel = QPushButton(tr("btn_cancelar"))
        btn_ok = QPushButton("OK")
        btn_ok.setDefault(True)
        btn_ok.setFocus()
        btn_cancel.clicked.connect(self.reject)
        btn_ok.clicked.connect(self.accept)
        if not has_analysis:
            btn_speed = QPushButton(_as_tr("btn_ajustar_fps", "Ajustar FPS"))
            btn_speed.setObjectName("btnAjustarFps")
            btn_speed.clicked.connect(self._request_speed_only)
            btn_layout.addWidget(btn_speed)
        btn_layout.addStretch()
        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(btn_ok)

        layout.addWidget(lbl_arquivo)
        layout.addLayout(offset_box)
        layout.addWidget(nota)
        layout.addLayout(btn_layout)

        self.adjustSize()

    def showEvent(self, event):
        super().showEvent(event)
        self.adjustSize()

    def _parse(self):
        texto = (self.edit.text() or "").strip()
        if not texto:
            return 0.0
        if texto.startswith("+"):
            texto = texto[1:]
        return parse_localized_number(texto)

    def _request_speed_only(self):
        self.speed_only_requested = True
        self.reject()

    def get_offset_ms(self) -> float:
        if self._valor is None:
            return 0.0
        return float(self._valor)

    def accept(self):
        try:
            self._valor = float(self._parse())
            super().accept()
        except Exception:
            QMessageBox.warning(
                self,
                _as_tr("titulo", "Sincronizar Áudio"),
                _as_tr("offset_invalido", "Valor inválido. Digite um número em milissegundos.")
            )


