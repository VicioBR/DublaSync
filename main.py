import sys
import os

# O processo de diagnóstico empacotado precisa entrar antes de carregar Qt,
# criar QApplication ou instalar outro monitor de crash.
if __name__ == "__main__" and sys.argv[1:2] == ["--native-crash-monitor"]:
    from utils.native_crash_monitor import main as native_monitor_main
    sys.exit(native_monitor_main(sys.argv[2:]))

# Validate libmpv in a short-lived process, before creating Qt widgets.
if __name__ == "__main__" and sys.argv[1:2] == ["--validate-libmpv"]:
    from utils.mpv_settings import probe_mpv_client
    try:
        probe_mpv_client(sys.argv[2])
    except Exception:
        sys.exit(1)
    sys.exit(0)

# Isolated Windows D3D11 player: before Qt and the parent crash handlers.
if __name__ == "__main__" and sys.argv[1:2] == ["--mpv-d3d11-host"]:
    from utils.mpv_d3d11_host import main as mpv_host_main
    sys.exit(mpv_host_main(sys.argv[2:]))

import datetime
import re
import threading
import traceback
from PySide6.QtWidgets import QApplication, QMessageBox, QProxyStyle, QPushButton, QStyle, QToolButton
from PySide6.QtGui import QIcon
from PySide6.QtCore import QSettings, Qt
from ui.main_window import MainWindow
from ui.styles import BUTTON_PRESS_OFFSET
from ui.widgets.tooltips import install_global_tooltip_wrapping
from controllers.main_controller import MainController, _criar_icone_mensagem
from utils.app_paths import sync_log_path, write_text_atomic
from utils.app_identity import configure_application_identity
from utils.temporal_diagnostics import install_native_crash_capture, install_qt_message_capture
from utils.crash_journal import record_event
from utils.storage_manager import synclog_guard, retain_log
from utils.mpv_settings import cleanup_managed_installations_on_startup


SYNCLOG_FILE = sync_log_path()
LOG_SEPARATOR = "###############################################"
EMOJI_PATTERN = re.compile(
    "[\U0001F000-\U0001FAFF\U00002700-\U000027BF\U0000FE0F\U0000200D]"
)


class TooltipDelayStyle(QProxyStyle):
    """Padroniza ícones de mensagem, tooltips e botões nativos."""

    TOOLTIP_WAKE_UP_DELAY_MS = 1500

    def styleHint(self, hint, option=None, widget=None, return_data=None):
        if hint == QStyle.StyleHint.SH_ToolTip_WakeUpDelay:
            return self.TOOLTIP_WAKE_UP_DELAY_MS
        return super().styleHint(hint, option, widget, return_data)

    def pixelMetric(self, metric, option=None, widget=None):
        if metric == QStyle.PixelMetric.PM_MessageBoxIconSize:
            return 32
        if (metric == QStyle.PixelMetric.PM_ButtonShiftVertical and isinstance(widget, QToolButton)
                and option is not None and option.state & QStyle.StateFlag.State_Sunken):
            # O QToolButton com borda nativa desenha o conteúdo pela métrica do Qt.
            return BUTTON_PRESS_OFFSET
        return super().pixelMetric(metric, option, widget)

    def drawPrimitive(self, element, option, painter, widget=None):
        if (element == QStyle.PrimitiveElement.PE_IndicatorArrowDown
                and isinstance(widget, (QPushButton, QToolButton))
                and widget.isDown() and widget.menu() is not None
                and not (isinstance(widget, QToolButton) and widget.arrowType() != Qt.ArrowType.NoArrow)):
            # O indicador de menu nativo é desenhado fora do conteúdo do botão.
            painter.save()
            try:
                painter.translate(0, BUTTON_PRESS_OFFSET)
                return super().drawPrimitive(element, option, painter, widget)
            finally:
                painter.restore()
        return super().drawPrimitive(element, option, painter, widget)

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
    record_event("python.unhandled_exception", error_type=exc_type.__name__, error=str(exc_value), traceback=trace)
    entry = EMOJI_PATTERN.sub("", (
        f"[CRASH] Falha inesperada em {timestamp}\n"
        f"Tipo: {exc_type.__name__}\n"
        f"Mensagem: {exc_value}\n\n"
        f"Traceback:\n{trace}"
    ))
    try:
        with synclog_guard(SYNCLOG_FILE):
            sync_log_path(migrate_legacy=True)
            try:
                with open(SYNCLOG_FILE, "r", encoding="utf-8") as file:
                    previous_content = file.read().strip()
            except FileNotFoundError:
                previous_content = ""
            content = (
                f"{entry}\n\n{LOG_SEPARATOR}\n\n{previous_content}"
                if previous_content else entry
            )
            write_text_atomic(SYNCLOG_FILE, retain_log(content))
    except OSError as error:
        try:
            print(f"Não foi possível registrar a falha no SyncLog: {error}", file=sys.stderr)
        except Exception:
            pass


def _instalar_registro_global_de_falhas() -> None:
    """Captura erros da interface e de threads Python no SyncLog.log."""
    install_native_crash_capture(SYNCLOG_FILE)
    install_qt_message_capture()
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
    from utils.shortcut_manager import install_space_fallback
    install_space_fallback(app)
    configure_application_identity(app)
    app.setStyle(TooltipDelayStyle("Fusion"))
    install_global_tooltip_wrapping(app)
    from utils.translations import carregar_idioma_salvo, tr
    carregar_idioma_salvo()
    # Ícone com múltiplos tamanhos, incluído também no executável.
    icon_path = resource_path(os.path.join("assets", "DublaSync.ico"))
    app_icon = QIcon(icon_path)
    if app_icon.isNull():
        QMessageBox.warning(
            None,
            tr("app_icon_error_title"),
            tr("app_icon_error_message").format(path=icon_path)
        )
    app.setWindowIcon(app_icon)
    cleanup_managed_installations_on_startup()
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
    app.aboutToQuit.connect(controller.shutdown_main_media_metadata)
    app.aboutToQuit.connect(lambda: controller.flush_synclog(wait=True))
    window.show()
    window.settings_page.start_storage_maintenance()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
