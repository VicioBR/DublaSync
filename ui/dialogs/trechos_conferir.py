"""Conferência visual de trechos no reprodutor de vídeo padrão do sistema."""
from functools import partial
import shutil
import tempfile

from PySide6.QtCore import QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (QButtonGroup, QDialog, QFrame, QHBoxLayout, QLabel, QMessageBox,
                               QProgressBar, QPushButton, QRadioButton, QScrollArea,
                               QVBoxLayout, QWidget)

from ui.styles import configurar_barra_progresso, obter_estilo_btn_confirmar, tema_cobalto_ativo
from utils import sincronia_trechos as st
from utils.number_format import format_milliseconds
from utils.segmented_texts import tr
from workers.trechos_worker import TrechosClipesWorker
from utils.qt_worker_lifecycle import retire_worker

_LETRAS = "ABCDEFGHIJ"


def _rotulo(s: float) -> str:
    if abs(s) < 0.0005:
        return tr("conf_igual")
    return tr("conf_cedo" if s > 0 else "conf_tarde").format(v=format_milliseconds(abs(s) * 1000))


class _Clipe(QFrame):
    """Uma alternativa de sincronia, aberta no reprodutor padrão do sistema."""

    def __init__(self, letra: str, desl: float, caminho: str, grupo: QButtonGroup,
                 message_cb=None, is_dark: bool = True):
        super().__init__()
        self.desl = desl
        self.caminho = caminho
        self.message_cb = message_cb
        self.setObjectName("trechoClip")
        layout = QHBoxLayout(self)
        layout.addWidget(QLabel(f"<b>{letra} - {_rotulo(desl)}</b>"), 1)
        self.abrir = QPushButton(tr("conf_abrir"))
        self.abrir.clicked.connect(self._abrir)
        layout.addWidget(self.abrir)
        self.marca = QRadioButton("  " + tr("conf_marcar"))
        grupo.addButton(self.marca)
        layout.addWidget(self.marca)
        self.set_theme(is_dark)

    def set_theme(self, is_dark: bool):
        cobalt = is_dark and tema_cobalto_ativo()
        background = "#101826" if cobalt else "#252526" if is_dark else "#fffdf8"
        border = "#202a3b" if cobalt else "#665a43" if is_dark else "#e5d9c7"
        self.setStyleSheet(
            f"QFrame#trechoClip{{background:{background};border:1px solid {border};"
            "border-radius:6px;}")

    def _abrir(self):
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(self.caminho)):
            if self.message_cb is not None:
                self.message_cb("erro", tr("popup_erro"), tr("conf_abrir_erro"))
            else:
                QMessageBox.warning(self, tr("popup_erro"), tr("conf_abrir_erro"))


class DialogoConferir(QDialog):
    """fonte: video, dub, dub_idx, inicio_dub, inicio_ref, nivel. pontos: [{"t", "dur", "x"}].
    Depois de exec(): escolha = deslocamento escolhido (s > 0 mais cedo, < 0 mais tarde,
    0 = deixar como está) ou None se fechou sem escolher."""

    def __init__(self, parent, fonte: dict, pontos: list, faixa: str,
                 message_cb=None, technical_log_cb=None):
        super().__init__(parent)
        self.fonte, self.pontos = fonte, pontos
        self.message_cb = message_cb
        self.technical_log_cb = technical_log_cb
        self.is_dark = parent.is_dark
        self.escolha = None
        self._ponto = 0
        self._clipes = []
        self._worker = None
        self._pasta = tempfile.mkdtemp(prefix="dublasync_conferir_")
        self.setWindowTitle(tr("conf_titulo").format(faixa=faixa))
        lay = QVBoxLayout(self)
        self.instrucao = QLabel()
        self.instrucao.setWordWrap(True)
        lay.addWidget(self.instrucao)
        self.prog_lbl = QLabel("")
        self.prog = QProgressBar()
        configurar_barra_progresso(self.prog)
        lay.addWidget(self.prog_lbl); lay.addWidget(self.prog)

        self.lista = QWidget()
        self.vl = QVBoxLayout(self.lista)
        self.vl.addStretch()
        self.rolagem = QScrollArea()
        self.rolagem.setWidget(self.lista); self.rolagem.setWidgetResizable(True)
        self.rolagem.setFrameShape(QFrame.Shape.NoFrame)
        lay.addWidget(self.rolagem, 1)
        self.grupo = QButtonGroup(self)
        self.grupo.buttonToggled.connect(lambda *_: self._atualizar_botoes())

        bot = QHBoxLayout()
        self.btn_outros = QPushButton(tr("conf_outros"))
        self.btn_pedaco = QPushButton(tr("conf_outro_pedaco"))
        self.btn_deixar = QPushButton(tr("conf_deixar"))
        self.btn_usar = QPushButton(tr("conf_usar"))
        self.btn_outros.clicked.connect(self._outros_valores)
        self.btn_pedaco.clicked.connect(self._outro_pedaco)
        self.btn_deixar.clicked.connect(self._deixar)
        self.btn_usar.clicked.connect(self._usar)
        for b in (self.btn_outros, self.btn_pedaco, self.btn_deixar, self.btn_usar):
            bot.addWidget(b)
        lay.addLayout(bot)
        self.resize(740, 420)
        self._closed = False
        self.set_theme(self.is_dark)
        self._novo_pedaco()

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self.btn_usar.setStyleSheet(obter_estilo_btn_confirmar(is_dark, font_size=None))
        for clip in self._clipes:
            clip.set_theme(is_dark)

    # ---------------- vídeos ----------------
    def _ponto_atual(self) -> dict:
        return self.pontos[self._ponto]

    def _novo_pedaco(self):
        p = self._ponto_atual()
        texto = tr("conf_instrucao").format(a=st._tempo(p["t"]), b=st._tempo(p["t"] + p["dur"]))
        self.instrucao.setText(texto)
        self._limpar_clipes()
        self._gerar([0.0, p["x"], -p["x"]])

    def _gerar(self, deslocamentos: list):
        p = self._ponto_atual()
        self._pendentes = deslocamentos
        self._worker = TrechosClipesWorker(self.fonte, p["t"], p["dur"], deslocamentos, self._pasta)
        self._worker.progress.connect(self._on_prog)
        self._worker.finished.connect(self._on_clipes)
        self._worker.error.connect(self._on_erro)
        if self.technical_log_cb is not None:
            self._worker.diagnostic.connect(self.technical_log_cb)
        self._ocupado(True)
        self._worker.start()

    def _on_prog(self, txt: str, pct: float):
        if self._closed:
            return
        self.prog_lbl.setText(f"{txt}    {int(pct)}%")
        self.prog.setValue(int(pct))

    def _on_clipes(self, caminhos: list):
        if self._closed:
            return
        self._soltar_worker()
        for desl, caminho in zip(self._pendentes, caminhos):
            c = _Clipe(_LETRAS[len(self._clipes) % len(_LETRAS)], desl, caminho,
                       self.grupo, self.message_cb, self.is_dark)
            self._clipes.append(c)
            self.vl.insertWidget(self.vl.count() - 1, c)
        self._ocupado(False)

    def _on_erro(self, erro: str):
        if self._closed:
            return
        self._soltar_worker()
        self._ocupado(False)
        if erro != tr("op_cancelada_usuario"):
            message = tr("conf_erro").format(erro=erro)
            if self.message_cb is not None:
                self.message_cb("erro", tr("popup_erro"), message)
            else:
                QMessageBox.critical(self, tr("popup_erro"), message)

    def _soltar_worker(self):
        if self._worker is not None:
            retire_worker(self._worker)
        self._worker = None

    def _limpar_clipes(self):
        for c in self._clipes:
            self.grupo.removeButton(c.marca)
            c.setParent(None)
            c.deleteLater()
        self._clipes = []

    # ---------------- botões ----------------
    def _ocupado(self, sim: bool):
        self.prog_lbl.setVisible(sim)
        self.prog.setVisible(sim)
        if sim:
            self.prog.setValue(0)
            self.prog_lbl.setText(tr("conf_gerando"))
        self._atualizar_botoes(sim)

    def _atualizar_botoes(self, ocupado: bool = None):
        ocupado = self._worker is not None if ocupado is None else ocupado
        self.btn_outros.setEnabled(not ocupado and bool(self._clipes))
        self.btn_pedaco.setEnabled(not ocupado and len(self.pontos) > 1)
        self.btn_deixar.setEnabled(not ocupado)
        self.btn_usar.setEnabled(not ocupado and self.grupo.checkedButton() is not None)

    def _outros_valores(self):
        """Nenhum ficou bom: um valor menor e um maior, nas duas direções."""
        x = self._ponto_atual()["x"]
        ja = {round(c.desl, 3) for c in self._clipes}
        novos = []
        for v in (x / 2, x * 2):
            v = round(min(max(v, 0.04), 0.8), 2)
            for d in (v, -v):
                if round(d, 3) not in ja and d not in novos:
                    novos.append(d)
        if novos:
            self._gerar(novos)

    def _outro_pedaco(self):
        self._ponto = (self._ponto + 1) % len(self.pontos)
        self._novo_pedaco()

    def _deixar(self):
        self.escolha = 0.0
        self.accept()

    def _usar(self):
        marcado = self.grupo.checkedButton()
        for c in self._clipes:
            if c.marca is marcado:
                self.escolha = c.desl
                self.accept()
                return

    def done(self, r):
        self._closed = True
        if self._worker is not None:
            retire_worker(self._worker, cancel=True,
                          on_finished=partial(shutil.rmtree, self._pasta, ignore_errors=True))
            self._worker = None
        else:
            shutil.rmtree(self._pasta, ignore_errors=True)
        self._limpar_clipes()
        super().done(r)
