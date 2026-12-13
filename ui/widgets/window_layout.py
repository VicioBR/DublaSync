"""Rolagem dos controles, abertura centralizada e limites de tamanho das janelas."""

import os
import weakref

from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, QRect, QSize, QTimer, Qt
from PySide6.QtGui import QWindow, QScreen
from PySide6.QtWidgets import QApplication, QFrame, QScrollArea, QSizePolicy, QVBoxLayout, QWidget
from shiboken6 import isValid

from ui.widgets.activity_scroll_area import install_horizontal_activity_scrollbar
from utils.app_identity import analysis_window_title


def _valid_window_handle(window):
    handle = window.windowHandle()
    return handle if isinstance(handle, QWindow) and isValid(handle) else None


def _apply_native_analysis_title(window, handle):
    """Mantém a ordem do título no Windows sem trocar a identidade global do Qt."""
    title = window.property("analysisMediaTitle")
    if not title or QApplication.platformName() != "windows":
        return
    import ctypes

    set_text = ctypes.WinDLL("user32", use_last_error=True).SetWindowTextW
    set_text.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
    set_text.restype = ctypes.c_int
    set_text(handle, title)


def set_analysis_window_title(window, label, reference_path=None):
    """Atualiza o título Qt e, se existente, a barra nativa da análise."""
    title = analysis_window_title(label, reference_path)
    window.setProperty("analysisMediaTitle", title if title != label else "")
    window.setWindowTitle(title)
    # QPA acrescenta applicationDisplayName no fim. Não alteramos esse nome
    # global nem forçamos a criação de HWND para uma janela ainda oculta.
    if (QApplication.platformName() == "windows" and window.isWindow()
            and window.testAttribute(Qt.WidgetAttribute.WA_WState_Created)
            and _valid_window_handle(window) is not None):
        _apply_native_analysis_title(window, int(window.winId()))


def analysis_reference_window(window):
    """Recupera a janela de referência sem exigir parentesco visual Qt."""
    reference = getattr(window, "_analysis_reference", None)
    parent = reference() if reference is not None else window.parentWidget()
    return parent.window() if parent is not None and isValid(parent) else None


def configure_analysis_window(window):
    """Cria uma janela independente e conserva a referência lógica ao host."""
    # A inversão do enum PySide pode apagar bits altos, como o botão Fechar.
    flags = window.windowFlags().value
    flags &= ~Qt.WindowType.WindowType_Mask.value
    flags &= ~Qt.WindowType.WindowStaysOnTopHint.value
    flags |= (Qt.WindowType.Window.value | Qt.WindowType.WindowCloseButtonHint.value
              | Qt.WindowType.WindowSystemMenuHint.value)
    parent = window.parentWidget()
    if parent is not None:
        # Um QWidget pai permite ao Qt reconstruir o owner nativo na restauração,
        # mesmo se o HWND tiver sido desvinculado na exibição anterior.
        # Desvincula antes de criar/exibir a janela; não altera diálogos embutidos.
        window._analysis_reference = weakref.ref(parent)
        window.setParent(None, Qt.WindowType(flags))
        # Fechar a principal apenas a oculta; sua destruição efetiva ainda
        # encerra a vida útil da análise, como no parentesco anterior.
        parent.destroyed.connect(window.deleteLater)
    else:
        window.setWindowFlags(Qt.WindowType(flags))
    window.setWindowModality(Qt.WindowModality.NonModal)
    # A análise visível/minimizada conta como janela principal independente.
    window.setAttribute(Qt.WidgetAttribute.WA_QuitOnClose, True)


def ensure_analysis_taskbar_entry(window):
    """Libera a ordem das janelas e preserva a entrada na barra do Windows."""
    if not window.isWindow():
        return
    # A referência lógica não é um pai QWidget. Mantém também a proteção
    # nativa para a entrada própria na barra de tarefas.
    handle = _valid_window_handle(window)
    if handle is not None:
        handle.setTransientParent(None)
    if QApplication.platformName() != "windows":
        return
    import ctypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    get_style = user32.GetWindowLongW
    get_style.argtypes = [ctypes.c_void_p, ctypes.c_int]
    get_style.restype = ctypes.c_long
    set_style = user32.SetWindowLongW
    set_style.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
    set_style.restype = ctypes.c_long
    set_owner = (user32.SetWindowLongPtrW if ctypes.sizeof(ctypes.c_void_p) == 8
                 else user32.SetWindowLongW)
    set_owner.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_ssize_t]
    set_owner.restype = ctypes.c_ssize_t
    gwlp_hwndparent = -8
    gwl_exstyle = -20
    ws_ex_appwindow = 0x00040000
    handle = int(window.winId())
    # O Qt pode manter o owner do Windows mesmo após limpar transientParent.
    set_owner(handle, gwlp_hwndparent, 0)
    style = get_style(handle, gwl_exstyle)
    # Permite minimizar a análise pelo grupo do aplicativo.
    if not style & ws_ex_appwindow:
        set_style(handle, gwl_exstyle, style | ws_ex_appwindow)
    _apply_native_analysis_title(window, handle)


class HorizontalControlsScrollArea(QScrollArea):
    """Acompanha a largura da janela e a altura das linhas de botões."""

    def __init__(self, controls_layout, parent=None):
        super().__init__(parent)
        self._responsive_controls = controls_layout if hasattr(controls_layout, "reflow") else None
        self.setObjectName("horizontalControlsScroll")
        self.viewport().setObjectName("horizontalControlsViewport")
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        content = QWidget()
        content.setObjectName("horizontalControlsContent")
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        content.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        if self._responsive_controls is not None:
            controls_layout.setParent(content)
            content.setLayout(controls_layout.qt_layout)
        else:
            content.setLayout(controls_layout)
        self.setWidget(content)
        self._height_timer = QTimer(self)
        self._height_timer.setSingleShot(True)
        self._height_timer.timeout.connect(self._fit_height)
        content.installEventFilter(self)
        self.viewport().installEventFilter(self)
        self.horizontalScrollBar().rangeChanged.connect(self._queue_height)
        self._scroll_activity = install_horizontal_activity_scrollbar(self)
        self._fit_height()

    def _queue_height(self, *args):
        self._height_timer.start(0)

    def _fit_height(self):
        self._height_timer.stop()
        if self._responsive_controls is not None:
            self._responsive_controls.reflow(self.viewport().width())
        layout = self.widget().layout()
        layout.activate()
        height = layout.minimumSize().height() + self.frameWidth() * 2
        if layout.hasHeightForWidth():
            height = max(height, layout.totalHeightForWidth(self.viewport().width()) + self.frameWidth() * 2)
        bar = self.horizontalScrollBar()
        if (self.horizontalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and bar.maximum() > bar.minimum()):
            height += bar.sizeHint().height()
        height = max(1, height)
        if self.minimumHeight() != height or self.maximumHeight() != height:
            self.setFixedHeight(height)
        # Conclui também o layout do contêiner: ao mudar de uma para várias
        # linhas, o rodapé deve continuar encostado na borda inferior.
        parent = self.parentWidget()
        if parent is not None and parent.layout() is not None:
            parent.layout().activate()

    def eventFilter(self, watched, event):
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.Resize,
                            QEvent.Type.Show, QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._queue_height()
        return super().eventFilter(watched, event)


class AnalysisHorizontalScrollArea(QScrollArea):
    """Rolagem horizontal com largura estável e rodapé independente na janela."""

    def __init__(self, workspace, footer, table, parent=None):
        super().__init__(parent)
        self.workspace = workspace
        self.footer = footer
        self.table = table
        self._workspace_content = None
        self.setObjectName("checkpointHorizontalScroll")
        self.viewport().setObjectName("checkpointHorizontalViewport")
        self.viewport().setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        self.setFrameShape(QFrame.Shape.NoFrame)
        self.setWidgetResizable(True)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        content = QWidget()
        content.setObjectName("checkpointHorizontalContent")
        content.setAttribute(Qt.WidgetAttribute.WA_StyledBackground, True)
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.setSpacing(parent.layout().spacing())
        content_layout.addWidget(workspace, 1)
        self.setWidget(content)
        for area in (workspace, footer, table):
            area.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        # Reserva o espaço da barra vertical mesmo quando não há rolagem.
        # A ActivityScrollArea oculta seu indicador; a largura do player não
        # pode encolher e voltar a crescer a cada mudança de altura da janela.
        workspace.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOn)
        self._width_timer = QTimer(self)
        self._width_timer.setSingleShot(True)
        self._width_timer.timeout.connect(self._fit_width)
        for widget in (workspace, workspace.viewport(), footer, footer.viewport(), footer.widget(),
                       content, self.viewport(), table, table.viewport(),
                       table.horizontalHeader().viewport()):
            widget.installEventFilter(self)
        workspace.verticalScrollBar().rangeChanged.connect(self._queue_width)
        table.horizontalHeader().sectionResized.connect(self._queue_width)
        table.horizontalHeader().geometriesChanged.connect(self._queue_width)
        self._scroll_activity = install_horizontal_activity_scrollbar(self)
        self._fit_width()
        footer._queue_height()

    def _queue_width(self, *args):
        self._width_timer.start(0)

    def _fit_width(self):
        self._width_timer.stop()
        header = self.table.horizontalHeader()
        table_width = header.length() + self.table.frameWidth() * 2
        if not self.table.verticalHeader().isHidden():
            table_width += self.table.verticalHeader().width()
        if self.table.minimumWidth() != table_width:
            self.table.setMinimumWidth(table_width)
        workspace_content = self.workspace.widget()
        if workspace_content is not self._workspace_content:
            if self._workspace_content is not None and isValid(self._workspace_content):
                self._workspace_content.removeEventFilter(self)
            self._workspace_content = workspace_content
            workspace_content.installEventFilter(self)
        if workspace_content.layout() is not None:
            workspace_content.layout().activate()
        width = max(workspace_content.minimumWidth(), workspace_content.minimumSizeHint().width())
        width += self.workspace.frameWidth() * 2
        bar = self.workspace.verticalScrollBar()
        if (self.workspace.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOn
                or bar.maximum() > bar.minimum()):
            width += bar.sizeHint().width()
        if self.widget().minimumWidth() != width:
            self.widget().setMinimumWidth(width)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.Wheel
                and watched is not self.horizontalScrollBar()
                and not event.modifiers() & Qt.KeyboardModifier.ControlModifier
                and (event.angleDelta().x() or event.pixelDelta().x()
                     or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                     and (event.angleDelta().y() or event.pixelDelta().y()))
                and self.horizontalScrollBar().maximum() > 0):
            QApplication.sendEvent(self.horizontalScrollBar(), event)
            return True
        if event.type() in (QEvent.Type.LayoutRequest, QEvent.Type.Resize,
                            QEvent.Type.Show, QEvent.Type.FontChange, QEvent.Type.StyleChange):
            self._queue_width()
        return super().eventFilter(watched, event)


def unify_analysis_horizontal_scroll(dialog):
    layout = dialog.layout()
    # O conteúdo já tem suas próprias margens e a área rolável reserva a
    # largura da barra vertical. Não adicionar outra faixa vazia à direita.
    margins = layout.contentsMargins()
    margins.setRight(0)
    layout.setContentsMargins(margins)
    index = layout.indexOf(dialog.workspace_scroll)
    layout.removeWidget(dialog.workspace_scroll)
    layout.removeWidget(dialog.footer_scroll)
    dialog.horizontal_workspace = AnalysisHorizontalScrollArea(
        dialog.workspace_scroll, dialog.footer_scroll, dialog.table, dialog)
    layout.insertWidget(index, dialog.horizontal_workspace, 1)
    layout.insertWidget(index + 1, dialog.footer_scroll)
    status = getattr(dialog, "lbl_operation_status", None)
    if status is not None:
        layout.removeWidget(status)
        layout.insertWidget(layout.indexOf(dialog.footer_scroll), status)


class _NativeWindowMoveFilter(QAbstractNativeEventFilter):
    """Acompanha o início e o fim do arraste da barra de título no Windows."""

    def __init__(self):
        super().__init__()
        self.windows = {}

    def nativeEventFilter(self, event_type, message):
        if event_type != b"windows_generic_MSG":
            return False, 0
        import ctypes
        from ctypes import wintypes

        msg = ctypes.cast(int(message), ctypes.POINTER(wintypes.MSG)).contents
        # WM_NCLBUTTONDOWN / WM_SYSCOMMAND / início, fim, movimento e tamanho.
        if msg.message not in (0x00A1, 0x0112, 0x0231, 0x0232, 0x0216, 0x0214):
            return False, 0
        reference = self.windows.get(msg.hWnd)
        support = _HalfScreenResizeSupport._live_support(reference)
        if support is not None:
            if msg.message == 0x00A1:
                # O Qt nem sempre encaminha WM_MOVING. O clique na barra
                # (HTCAPTION) identifica o movimento antes do loop nativo.
                hit = int(msg.wParam)
                support._pending_native_operation = (
                    "move" if hit == 2 else "resize" if 10 <= hit <= 17 else None)
                return False, 0
            if msg.message == 0x0112:
                command = int(msg.wParam) & 0xFFF0
                support._pending_native_operation = {
                    0xF010: "move", 0xF000: "resize",  # SC_MOVE / SC_SIZE
                }.get(command)
                return False, 0
            if msg.message in (0x0216, 0x0214):
                support._native_operation = "move" if msg.message == 0x0216 else "resize"
                return False, 0
            support._native_interaction = msg.message == 0x0231
            support._nonclient_interaction = False
            if support._native_interaction:
                support._native_operation = support._pending_native_operation
                support._pending_native_operation = None
                support._timer.stop()
            else:
                support._queue_update()
        elif reference is not None:
            self.windows.pop(msg.hWnd, None)
        return False, 0


class _HalfScreenResizeSupport(QObject):
    """Limita o tamanho sem impedir o movimento livre da janela."""

    def __init__(self, window, preferred_size):
        super().__init__(window)
        self.window = window
        self.preferred_size = QSize(preferred_size)
        self._screen = None
        self._handle = None
        self._frame_width = 16 if os.name == "nt" else 0
        self._frame_height = 40 if os.name == "nt" else 0
        self._adjusting_geometry = False
        self._native_interaction = False
        self._native_operation = None
        self._pending_native_operation = None
        self._nonclient_interaction = False
        self._native_id = None
        self._saved_maximized_size = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._update_geometry)
        window.installEventFilter(self)
        self.update_minimum_size()

    @staticmethod
    def _live_support(reference):
        support = reference() if reference is not None else None
        return support if support is not None and isValid(support) and isValid(support.window) else None

    def _queue_update(self, *args):
        self._timer.start(0)

    def maximize_saved_layout(self):
        self._saved_maximized_size = self.window.size()
        self.window.setWindowState(Qt.WindowState.WindowMaximized)

    def _fit_restored_saved_layout(self):
        window = self.window
        if window.isMaximized() or window.isMinimized() or window.isFullScreen():
            return
        size, self._saved_maximized_size = self._saved_maximized_size, None
        screen = window.screen()
        if size is not None and screen is not None and not screen.availableGeometry().contains(window.frameGeometry()):
            place_analysis_centered(window, size)

    def _update_geometry(self):
        # A movimentação nativa mantém seu próprio retângulo. Redimensionar ou
        # reposicionar aqui durante o arraste faz o sistema reaplicar o anterior.
        if self._native_interaction:
            return
        # Nem todo gerenciador de janelas entrega o evento da barra de título.
        # Mesmo sem esse evento, uma pausa com o botão pressionado não encerra o arraste.
        if QApplication.mouseButtons() & Qt.MouseButton.LeftButton:
            self._timer.start(150)
            return
        self._nonclient_interaction = False
        self.update_minimum_size()
        window = self.window
        if (not window.isWindow() or not window.isVisible() or window.isMinimized()
                or window.isMaximized() or window.isFullScreen()
                or self._adjusting_geometry):
            return
        frame = window.frameGeometry()
        screen = window.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        self._native_operation = None
        if not window.property("analysisScrollbars"):
            return
        frame_width = max(0, frame.width() - window.width())
        frame_height = max(0, frame.height() - window.height())
        size = window.size()
        # Reduz as duas dimensões juntas, preservando a proporção no modo solto.
        scale = min(1., max(1, available.width() - frame_width) / max(1, size.width()),
                    max(1, available.height() - frame_height) / max(1, size.height()))
        fitted_size = QSize(max(1, int(size.width() * scale)),
                           max(1, int(size.height() * scale)))
        self._adjusting_geometry = True
        try:
            if window.size() != fitted_size:
                window.resize(fitted_size)
            # Como na principal, a posição solta pertence ao gerenciador de
            # janelas. Exigir que toda a análise caiba na área útil faz uma
            # janela com altura total voltar ao topo após o arraste do título.
        finally:
            self._adjusting_geometry = False

    def update_minimum_size(self):
        window = self.window
        if not window.isWindow() or self._native_interaction or self._nonclient_interaction:
            return
        handle = _valid_window_handle(window)
        if handle is not None and QApplication.platformName() == "windows":
            app = QApplication.instance()
            native_filter = getattr(app, "_analysis_window_move_filter", None)
            if native_filter is None:
                native_filter = app._analysis_window_move_filter = _NativeWindowMoveFilter()
                app.installNativeEventFilter(native_filter)
            native_id = int(window.winId())
            if self._native_id != native_id:
                native_filter.windows.pop(self._native_id, None)
                self._native_id = native_id
                native_filter.windows[native_id] = weakref.ref(self)
        if handle is not self._handle:
            if isinstance(self._handle, QWindow) and isValid(self._handle):
                self._handle.screenChanged.disconnect(self._queue_update)
            self._handle = handle
            if handle is not None:
                handle.screenChanged.connect(self._queue_update)
        screen = window.screen()
        if not isinstance(screen, QScreen) or not isValid(screen):
            screen = None
        if screen is not self._screen:
            if isinstance(self._screen, QScreen) and isValid(self._screen):
                self._screen.availableGeometryChanged.disconnect(self._queue_update)
            self._screen = screen
            if screen is not None:
                screen.availableGeometryChanged.connect(self._queue_update)
        if screen is None:
            return
        available = screen.availableGeometry()
        frame = window.frameGeometry()
        self._frame_width = max(self._frame_width, frame.width() - window.width())
        self._frame_height = max(self._frame_height, frame.height() - window.height())
        width = max(1, min(self.preferred_size.width(), available.width() // 2 - self._frame_width))
        height_limit = (analysis_opening_frame(available).height()
                        if window.property("analysisScrollbars") else available.height())
        height = max(1, min(self.preferred_size.height(), height_limit - self._frame_height))
        minimum = QSize(width, height)
        if window.minimumSize() != minimum:
            window.setMinimumSize(minimum)

    def eventFilter(self, watched, event):
        if (event.type() == QEvent.Type.WindowStateChange and self._saved_maximized_size is not None
                and not (self.window.windowState() & (Qt.WindowState.WindowMaximized
                         | Qt.WindowState.WindowMinimized | Qt.WindowState.WindowFullScreen))):
            # No Windows, o tamanho restaurado pode chegar após a mudança de estado.
            QTimer.singleShot(0, self, self._fit_restored_saved_layout)
        if (event.type() == QEvent.Type.NonClientAreaMouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton):
            self._nonclient_interaction = True
        elif event.type() in (QEvent.Type.NonClientAreaMouseButtonRelease,
                              QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            self._nonclient_interaction = False
            if not self._native_interaction:
                self._queue_update()
        if event.type() in (QEvent.Type.Show, QEvent.Type.WinIdChange,
                            QEvent.Type.ScreenChangeInternal, QEvent.Type.WindowStateChange,
                            QEvent.Type.Move, QEvent.Type.Resize):
            if not self._adjusting_geometry and not self._native_interaction:
                # Também nos demais sistemas, aguarda o movimento se estabilizar
                # antes de fazer o ajuste final de tamanho e posição.
                self._timer.start(150 if event.type() in (QEvent.Type.Move, QEvent.Type.Resize) else 0)
        return super().eventFilter(watched, event)


def install_half_screen_resize(window, preferred_width=700, preferred_height=400):
    support = getattr(window, "_half_screen_resize_support", None)
    if support is None:
        support = _HalfScreenResizeSupport(window, QSize(preferred_width, preferred_height))
        window._half_screen_resize_support = support
    return support


def analysis_opening_frame(available):
    """Retângulo externo inicial: 62% da largura e 90% da altura útil."""
    width = max(1, available.width() * 62 // 100)
    height = max(1, available.height() * 90 // 100)
    return QRect(available.x() + (available.width() - width) // 2,
                 available.y() + (available.height() - height) // 2,
                 width, height)


def place_analysis_centered(window, size=None):
    """Dimensiona somente a análise no monitor da principal, incluindo a moldura."""
    if not window.isWindow():
        return False
    main_window = analysis_reference_window(window)
    screen = main_window.screen() if main_window is not None else window.screen()
    if screen is None:
        return False
    if window.screen() is not screen:
        window.setScreen(screen)
    support = install_half_screen_resize(window)
    support.update_minimum_size()
    available = screen.availableGeometry()
    target = analysis_opening_frame(available)
    handle = _valid_window_handle(window)
    if handle is not None:
        margins = handle.frameMargins()
        frame_width = margins.left() + margins.right()
        frame_height = margins.top() + margins.bottom()
    else:
        # Sem uma referência nativa válida, usa as últimas margens conhecidas.
        frame_width = support._frame_width
        frame_height = support._frame_height
    if size is None:
        size = QSize(max(1, target.width() - frame_width), max(1, target.height() - frame_height))
    else:
        scale = min(1., max(1, available.width() - frame_width) / size.width(),
                    max(1, available.height() - frame_height) / size.height())
        size = QSize(max(1, int(size.width() * scale)), max(1, int(size.height() * scale)))
    window.resize(size)
    frame_size = window.size() + QSize(frame_width, frame_height)
    position = QRect(available.x() + (available.width() - frame_size.width()) // 2,
                     available.y() + (available.height() - frame_size.height()) // 2,
                     frame_size.width(), frame_size.height()).topLeft()
    window.move(position)
    if handle is not None:
        handle.setFramePosition(position)
    return True
