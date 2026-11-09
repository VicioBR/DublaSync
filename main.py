import sys
import os
import datetime
import re
import threading
import traceback
from PySide6.QtWidgets import QApplication, QMessageBox, QProxyStyle, QStyle
from PySide6.QtGui import QIcon
from PySide6.QtCore import QSettings
from ui.main_window import MainWindow
from ui.widgets.tooltips import install_global_tooltip_wrapping
from controllers.main_controller import MainController, _criar_icone_mensagem
from utils.app_paths import sync_log_path, write_text_atomic
from utils.app_identity import configure_application_identity


SYNCLOG_FILE = sync_log_path(migrate_legacy=True)
LOG_SEPARATOR = "###############################################"
EMOJI_PATTERN = re.compile(
    "[\U0001F000-\U0001FAFF\U00002700-\U000027BF\U0000FE0F\U0000200D]"
)
_crash_log_lock = threading.Lock()


class TooltipDelayStyle(QProxyStyle):
    """Padroniza ícones de mensagem e o atraso dos tooltips."""

    TOOLTIP_WAKE_UP_DELAY_MS = 1500

    def styleHint(self, hint, option=None, widget=None, return_data=None):
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            return self.TOOLTIP_WAKE_UP_DELAY_MS
        return super().styleHint(hint, option, widget, return_data)

    def pixelMetric(self, metric, option=None, widget=None):
        if metric == QStyle.PixelMetric.PM_MessageBoxIconSize:
            return 32
        return super().pixelMetric(metric, option, widget)

    def standardIcon(self, standard_icon, option=None, widget=None):
        icons = {
            QStyle.StandardPixmap.SP_MessageBoxWarning: "aviso",
            QStyle.StandardPixmap.SP_MessageBoxCritical: "erro",
            QStyle.StandardPixmap.SP_MessageBoxInformation: "info",
            QStyle.StandardPixmap.SP_MessageBoxQuestion: "info",
        }
        if standard_icon in icons:
            return QIcon(_criar_icone_mensagem(icons[standard_icon]))
        return super().standardIcon(standard_icon, option, widget)


def _registrar_falha_inesperada(exc_type, exc_value, exc_traceback) -> None:
    """Registra exceções não tratadas antes que o processo seja encerrado."""
    timestamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    trace = "".join(traceback.format_exception(exc_type, exc_value, exc_traceback)).strip()
    entry = EMOJI_PATTERN.sub("", (
        f"[CRASH] Falha inesperada em {timestamp}\n"
        f"Tipo: {exc_type.__name__}\n"
        f"Mensagem: {exc_value}\n\n"
        f"Traceback:\n{trace}"
    ))
    try:
        with _crash_log_lock:
            try:
                with open(SYNCLOG_FILE, "r", encoding="utf-8") as file:
                    previous_content = file.read().strip()
            except FileNotFoundError:
                previous_content = ""
            content = (
                f"{entry}\n\n{LOG_SEPARATOR}\n\n{previous_content}"
                if previous_content else entry
            )
            write_text_atomic(SYNCLOG_FILE, content)
    except OSError as error:
        try:
            print(f"Não foi possível registrar a falha no SyncLog: {error}", file=sys.stderr)
        except Exception:
            pass


def _instalar_registro_global_de_falhas() -> None:
    """Captura erros da interface e de threads Python no SyncLog.log."""
    original_sys_hook = sys.excepthook
    original_thread_hook = threading.excepthook

    def handle_exception(exc_type, exc_value, exc_traceback):
        if not issubclass(exc_type, KeyboardInterrupt):
            _registrar_falha_inesperada(exc_type, exc_value, exc_traceback)
        original_sys_hook(exc_type, exc_value, exc_traceback)

    def handle_thread_exception(args):
        if not issubclass(args.exc_type, KeyboardInterrupt):
            _registrar_falha_inesperada(
                args.exc_type,
                args.exc_value,
                args.exc_traceback,
            )
        original_thread_hook(args)

    sys.excepthook = handle_exception
    threading.excepthook = handle_thread_exception

def resource_path(relative_path):
    """ Retorna o caminho absoluto para o recurso, funcionando no dev e no PyInstaller """
    try:
        base_path = sys._MEIPASS
    except Exception:
        base_path = os.path.dirname(os.path.abspath(__file__))
    return os.path.join(base_path, relative_path)

def main():
    _instalar_registro_global_de_falhas()
    # Atalhos Windows comuns usam a identidade atribuída pelo próprio Shell.
    # Um AppUserModelID explícito apenas no processo criava outro grupo.
    app = QApplication(sys.argv)
    configure_application_identity(app)
    app.setStyle(TooltipDelayStyle("Fusion"))
    install_global_tooltip_wrapping(app)
    # Ícone com múltiplos tamanhos, incluído também no executável.
    icon_path = resource_path(os.path.join("assets", "DublaSync.ico"))
    app_icon = QIcon(icon_path)
    if app_icon.isNull():
        QMessageBox.warning(
            None,
            "Erro de Ícone",
            f"O ícone da barra superior não pôde ser carregado.\nVerifique se este caminho está correto:\n{icon_path}"
        )
    app.setWindowIcon(app_icon)
    window = MainWindow()
    window.setWindowIcon(app_icon)
    # Aplica o tema salvo pelo usuário (padrão: escuro na primeira execução)
    tema_salvo = QSettings("Vicio", "DublaSync").value("tema", "escuro")
    if tema_salvo == "claro":
        window.aplicar_tema_claro()
    elif tema_salvo == "cobalto":
        window.aplicar_tema_cobalto()
    else:
        window.aplicar_tema_escuro()
    controller = MainController(window)
    window.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
