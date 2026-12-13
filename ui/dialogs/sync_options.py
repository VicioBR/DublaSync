"""Diálogos de seleção de filtro e fator de velocidade."""

import re

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor, QDoubleValidator, QPalette
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QDialog, QGroupBox, QHBoxLayout, QLabel,
    QLayout, QLineEdit, QPushButton, QRadioButton, QTextEdit, QVBoxLayout,
)

from utils.core_logic import format_time
from utils.fps_catalog import FPS_CONVERSIONS, format_fps, readable_expression
from utils.translations import tr
from ui.styles import obter_paleta_linha_comando, tema_cobalto_ativo
from ui.widgets.combo_option_delegate import ComboOptionHighlightDelegate
from ui.widgets.compact_toggle import CompactToggle


class FilterSelectionDialog(QDialog):
    def __init__(self, parent=None, *, allow_speed_only: bool = False,
                 force_speed_only: bool = False):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_filtro_titulo"))
        if not allow_speed_only:
            self.setFixedSize(380, 180)
        layout = QVBoxLayout(self)
        lbl = QLabel(tr("dlg_filtro_pergunta"))
        lbl.setWordWrap(True)
        lbl.setStyleSheet("font-size: 14px; margin-bottom: 10px;")
        layout.addWidget(lbl)
        self.btn_group = QButtonGroup(self)
        self.radio_rubberband = QRadioButton(tr("filtro_rubberband"))
        self.radio_rubberband.setChecked(True)
        self.radio_rubberband.setStyleSheet("font-size: 13px; margin-bottom: 5px;")
        self.radio_atempo = QRadioButton(tr("filtro_atempo"))
        self.radio_atempo.setStyleSheet("font-size: 13px; margin-bottom: 15px;")
        self.btn_group.addButton(self.radio_rubberband, 1)
        self.btn_group.addButton(self.radio_atempo, 2)
        layout.addWidget(self.radio_rubberband)
        layout.addWidget(self.radio_atempo)
        self.sync_mode_toggle = None
        self._force_speed_only = bool(allow_speed_only and force_speed_only)
        if allow_speed_only and not force_speed_only:
            mode_layout = QHBoxLayout()
            mode_layout.setSpacing(10)
            self.sync_mode_toggle = CompactToggle(
                self, is_dark=getattr(parent, "is_dark", True))
            self.sync_mode_toggle.setObjectName("syncModeToggle")
            self.sync_mode_toggle.setChecked(True)
            self.sync_mode_label = QLabel()
            self.sync_mode_label.setWordWrap(True)
            self.sync_mode_label.setStyleSheet("font-size: 13px;")
            self.sync_mode_label.setBuddy(self.sync_mode_toggle)
            mode_layout.addWidget(self.sync_mode_toggle, 0, Qt.AlignmentFlag.AlignVCenter)
            mode_layout.addWidget(self.sync_mode_label, 1)
            layout.addLayout(mode_layout)
            self.sync_mode_toggle.toggled.connect(self._update_sync_mode)
            self._update_sync_mode(self.sync_mode_toggle.isChecked())
        btn_layout = QHBoxLayout()
        btn_cancel = QPushButton(tr("btn_cancelar"))
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("OK")
        btn_ok.clicked.connect(self.accept)
        btn_ok.setDefault(True)
        btn_ok.setFocus()
        btn_layout.addStretch()
        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(btn_ok)
        layout.addLayout(btn_layout)
        if allow_speed_only and force_speed_only:
            layout.activate()
            size = self.sizeHint()
            self.setFixedSize(max(380, size.width()), max(180, size.height()))
        elif allow_speed_only:
            self.setFixedSize(max(480, self.sizeHint().width()),
                              max(250, self.sizeHint().height()))

    def get_selected_filter(self) -> str:
        return "atempo" if self.radio_atempo.isChecked() else "rubberband"

    def is_speed_only(self) -> bool:
        return self._force_speed_only or (
            self.sync_mode_toggle is not None
            and not self.sync_mode_toggle.isChecked()
        )

    def _update_sync_mode(self, synchronize: bool):
        key = "dlg_filtro_velocidade_sincronia" if synchronize else "dlg_filtro_so_velocidade"
        text = tr(key)
        self.sync_mode_label.setText(text)
        self.sync_mode_toggle.setAccessibleName(text)
        self.sync_mode_toggle.setToolTip(text)


class SpeedFactorDialog(QDialog):

    def __init__(self, initial_factor: float, detected_key: str = None,
                 detected_ok: bool = False, audio_dur: float = 0.0,
                 selected_filter: str = "rubberband", cli_callback=None,
                 is_dark: bool = True, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("dlg_fator_titulo"))
        self.setMinimumWidth(470)
        self.audio_dur = audio_dur
        self.cli_callback = cli_callback
        self.is_dark = is_dark
        self.is_cobalt = is_dark and tema_cobalto_ativo()
        self.selected_filter = selected_filter
        self._updating = False
        self._tempo_expr = None
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.PlaceholderText, QColor("#9e9e9e") if is_dark else QColor("#757575"))
        self.setPalette(pal)
        self.presets = [
            (
                item.key,
                item.ratio,
                format_fps(item.source_fps),
                format_fps(item.target_fps),
                item.expression,
                readable_expression(item.expression),
            )
            for item in FPS_CONVERSIONS[:6]
        ]
        self.custom_index = len(self.presets)
        layout = QVBoxLayout(self)
        self.lbl_nova_duracao = QLabel(tr("dlg_fator_nova_duracao").format(v="--:--:--.---"))
        accent_color = "#22c55e" if self.is_cobalt else "#c9a968" if is_dark else "#007acc"
        self.lbl_nova_duracao.setStyleSheet(
            f"font-size: 13px; font-weight: bold; color: {accent_color};"
        )
        layout.addWidget(self.lbl_nova_duracao)
        group = QGroupBox(tr("dlg_fator_grupo"))
        g_layout = QVBoxLayout(group)
        g_layout.addWidget(QLabel(tr("dlg_fator_preset")))
        self.combo_preset = QComboBox()
        preset_view = self.combo_preset.view()
        preset_view.setItemDelegate(ComboOptionHighlightDelegate(preset_view))
        popup_bg = "#101826" if self.is_cobalt else "#252526" if is_dark else "#fffdf8"
        popup_text = "#9aa8ba" if self.is_cobalt else "#e7d9b8" if is_dark else "#443b32"
        popup_border = "#202a3b" if self.is_cobalt else "#665a43" if is_dark else "#e0d3c0"
        selected_text = "#080c12" if self.is_cobalt else "#1e1e1e" if is_dark else "#ffffff"
        preset_view.setStyleSheet(
            f"QListView {{ background:{popup_bg}; color:{popup_text}; "
            f"border:1px solid {popup_border}; outline:none; "
            f"selection-background-color:{accent_color}; selection-color:{selected_text}; }}"
        )
        for _key, _ratio, o, d, _expr, label_f in self.presets:
            self.combo_preset.addItem(tr("dlg_fator_item").format(o=o, d=d, f=label_f))
        self.combo_preset.addItem(tr("dlg_fator_personalizado"))
        g_layout.addWidget(self.combo_preset)
        g_layout.addWidget(QLabel(tr("dlg_fator_fator")))
        self.factor_edit = QLineEdit()
        self.factor_edit.setValidator(QDoubleValidator(0.1, 10.0, 6, self.factor_edit))
        g_layout.addWidget(self.factor_edit)
        frac_layout = QHBoxLayout()
        frac_layout.addWidget(QLabel(tr("dlg_fator_origem")))
        self.edit_origem = QLineEdit()
        self.edit_origem.setPlaceholderText("23.976")
        frac_layout.addWidget(self.edit_origem)
        frac_layout.addWidget(QLabel(tr("dlg_fator_destino")))
        self.edit_destino = QLineEdit()
        self.edit_destino.setPlaceholderText("25")
        frac_layout.addWidget(self.edit_destino)
        g_layout.addLayout(frac_layout)
        self.lbl_pct = QLabel("")
        g_layout.addWidget(self.lbl_pct)
        nota = QLabel(tr("dlg_fator_nota_pitch"))
        nota.setWordWrap(True)
        nota.setStyleSheet(
            f"font-size: 11px; color: {'#9aa8ba' if self.is_cobalt else '#beb18f' if is_dark else '#888888'};"
        )
        g_layout.addWidget(nota)
        layout.addWidget(group)
        btn_layout = QHBoxLayout()
        self.btn_cli = QPushButton(tr("dlg_fator_btn_cli"))
        self.btn_cli.setObjectName("btnCli")
        self.btn_cli.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cli.clicked.connect(self._mostrar_cli)
        btn_layout.addWidget(self.btn_cli)
        btn_layout.addStretch()
        btn_cancel = QPushButton(tr("btn_cancelar"))
        btn_cancel.clicked.connect(self.reject)
        btn_ok = QPushButton("OK")
        btn_ok.clicked.connect(self.accept)
        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(btn_ok)
        layout.addLayout(btn_layout)
        self.combo_preset.currentIndexChanged.connect(self._on_combo_changed)
        self.factor_edit.textChanged.connect(self._on_factor_edited)
        self.edit_origem.textChanged.connect(self._on_frac_edited)
        self.edit_destino.textChanged.connect(self._on_frac_edited)
        keys = [k for k, *_ in self.presets]
        if detected_ok and detected_key in keys:
            idx = keys.index(detected_key)
            self.combo_preset.setCurrentIndex(idx)
            self._set_factor_text(float(self.presets[idx][1]))
            self._tempo_expr = self.presets[idx][4]
        else:
            self.combo_preset.setCurrentIndex(self.custom_index)
            self._set_factor_text(float(initial_factor))
            self._tempo_expr = f"{float(initial_factor):.6f}"
        self._atualizar_preview()
        layout.setSizeConstraint(QLayout.SizeConstraint.SetFixedSize)

    def _set_factor_text(self, value: float):
        self._updating = True
        self.factor_edit.setText(f"{value:.6f}")
        self._updating = False

    def _clear_frac_fields(self):
        self._updating = True
        self.edit_origem.clear()
        self.edit_destino.clear()
        self._updating = False

    @staticmethod
    def _fps_para_componente(texto: str):
        t = texto.strip().replace(",", ".")
        if not t:
            return None
        try:
            valor = float(t)
        except ValueError:
            return None
        if valor <= 0:
            return None
        if abs(valor - 24000 / 1001) < 0.001:
            return valor, "(24000/1001)"
        if abs(valor - 30000 / 1001) < 0.001:
            return valor, "(30000/1001)"
        if valor == int(valor):
            return valor, str(int(valor))
        decimais = len(t.split(".")[1].rstrip("0")) if "." in t else 0
        decimais = max(decimais, 1)
        den = 10 ** decimais
        num = int(round(valor * den))
        return valor, f"({num}/{den})"

    def _on_combo_changed(self, index: int):
        if self._updating:
            return
        if index < len(self.presets):
            self._set_factor_text(float(self.presets[index][1]))
            self._tempo_expr = self.presets[index][4]
        else:
            f = self._get_fator()
            self._tempo_expr = f"{f:.6f}" if f else None
        self._clear_frac_fields()
        self._atualizar_preview()

    def _on_factor_edited(self, _text: str):
        if self._updating:
            return
        self._updating = True
        if self.combo_preset.currentIndex() != self.custom_index:
            self.combo_preset.setCurrentIndex(self.custom_index)
        self.edit_origem.clear()
        self.edit_destino.clear()
        self._updating = False
        f = self._get_fator()
        self._tempo_expr = f"{f:.6f}" if f else None
        self._atualizar_preview()

    def _on_frac_edited(self, _text: str):
        if self._updating:
            return
        for edit in (self.edit_origem, self.edit_destino):
            t = edit.text().strip()
            if re.fullmatch(r"\d{4,}", t):
                edit.setText(t[:2] + "." + t[2:])
                return
        comp_o = self._fps_para_componente(self.edit_origem.text())
        comp_d = self._fps_para_componente(self.edit_destino.text())
        if comp_o and comp_d:
            valor_o, str_o = comp_o
            valor_d, str_d = comp_d
            self._updating = True
            if self.combo_preset.currentIndex() != self.custom_index:
                self.combo_preset.setCurrentIndex(self.custom_index)
            self._updating = False
            self._set_factor_text(valor_d / valor_o)
            self._tempo_expr = f"{str_d}/{str_o}"
            self._atualizar_preview()

    def _atualizar_preview(self):
        fator = self._get_fator()
        if fator and fator > 0:
            pct = (fator - 1) * 100
            self.lbl_pct.setText(tr("dlg_fator_velocidade").format(v=f"{pct:+.4f}"))
            if self.audio_dur > 0:
                self.lbl_nova_duracao.setText(
                    tr("dlg_fator_nova_duracao").format(v=format_time(self.audio_dur / fator))
                )
        else:
            self.lbl_pct.setText(tr("dlg_fator_velocidade").format(v="---"))

    def _get_fator(self):
        try:
            return float(self.factor_edit.text().replace(",", "."))
        except ValueError:
            return None

    def get_factor(self) -> str:
        if self._tempo_expr:
            return self._tempo_expr
        f = self._get_fator()
        return f"{f:.6f}" if f else "1.0"

    def _mostrar_cli(self):
        if not self.cli_callback:
            return
        texto = self.cli_callback(self.get_factor())
        te_bg, te_fg, te_border = obter_paleta_linha_comando(self.is_dark)
        prev = QDialog(self)
        prev.setWindowTitle(tr("dlg_cli_titulo"))
        prev.resize(850, 260)
        if not self.is_dark:
            prev.setStyleSheet("QDialog { background-color: #f7f3ea; }")
        lay = QVBoxLayout(prev)
        te = QTextEdit()
        te.setReadOnly(True)
        te.setPlainText(texto)
        te.setStyleSheet(
            f"background-color: {te_bg}; color: {te_fg}; font-family: Consolas, monospace; font-size: 13px; border: 1px solid {te_border};"
        )
        lay.addWidget(te)
        bl = QHBoxLayout()
        btn_close = QPushButton(tr("btn_fechar"))
        btn_close.setFixedWidth(100)
        btn_close.clicked.connect(prev.accept)
        bl.addStretch()
        bl.addWidget(btn_close)
        lay.addLayout(bl)
        prev.exec()

    def accept(self):
        f = self._get_fator()
        if f is None or f <= 0:
            return
        super().accept()


# ====================== GRÁFICO DE RESÍDUOS & ALINHAMENTO ======================
