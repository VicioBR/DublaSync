"""Rolagem dos controles e limites de tamanho para janelas lado a lado."""

import os
import weakref

from PySide6.QtCore import QAbstractNativeEventFilter, QEvent, QObject, QRect, QSize, QTimer, Qt
from PySide6.QtWidgets import QApplication, QFrame, QScrollArea, QSizePolicy, QVBoxLayout, QWidget
from shiboken6 import isValid

from ui.widgets.activity_scroll_area import install_horizontal_activity_scrollbar


def configure_analysis_window(window):
    """Permite alternar entre a análise e a janela principal nos três sistemas."""
    # A inversão do enum PySide pode apagar bits altos, como o botão Fechar.
    flags = window.windowFlags().value
    flags &= ~Qt.WindowType.WindowType_Mask.value
    flags &= ~Qt.WindowType.WindowStaysOnTopHint.value
    flags |= (Qt.WindowType.Window.value | Qt.WindowType.WindowCloseButtonHint.value
              | Qt.WindowType.WindowSystemMenuHint.value)
    window.setWindowFlags(Qt.WindowType(flags))
    window.setWindowModality(Qt.WindowModality.NonModal)


def ensure_analysis_taskbar_entry(window):
    """Libera a ordem das janelas e preserva a entrada na barra do Windows."""
    if not window.isWindow():
        return
    # O pai QWidget continua disponível para callbacks e para o ciclo de vida.
    # Apenas o vínculo entre as janelas nativas é removido em cada exibição.
    handle = window.windowHandle()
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
    # Preserva o pai Qt e permite minimizar a análise pelo grupo do aplicativo.
    if not style & ws_ex_appwindow:
        set_style(handle, gwl_exstyle, style | ws_ex_appwindow)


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
                if (support._native_operation == "resize" and support._tiled_frame is not None
                        and support.window.size() != support._tiled_client_size):
                    # Encerra o encaixe antes do timer: um clique imediato no
                    # título não pode descartar o redimensionamento manual.
                    support._tiled_frame = None
                support._queue_update()
        elif reference is not None:
            self.windows.pop(msg.hWnd, None)
        return False, 0


class _HalfScreenResizeSupport(QObject):
    """Preserva o encaixe e limita o tamanho sem impedir o movimento livre."""

    def __init__(self, window, preferred_size):
        super().__init__(window)
        self.window = window
        self.preferred_size = QSize(preferred_size)
        self._screen = None
        self._handle = None
        self._frame_width = 16 if os.name == "nt" else 0
        self._frame_height = 40 if os.name == "nt" else 0
        self._main_support = self
        parent = window.parentWidget()
        while parent is not None:
            support = getattr(parent, "_half_screen_resize_support", None)
            if support is not None:
                self._main_support = support._main_support
                break
            parent = parent.parentWidget()
        self._analysis_windows = []
        self._active_analysis = None
        self._minimized_analysis = None
        self._main_on_left = True
        self._restoring_pair = False
        self._normal_size = QSize(window.size())
        self._tiled_frame = None
        self._tiled_client_size = None
        self._adjusting_geometry = False
        self._native_interaction = False
        self._native_operation = None
        self._pending_native_operation = None
        self._nonclient_interaction = False
        self._native_id = None
        if self._main_support is not self:
            self._main_support._analysis_windows.append(weakref.ref(self))
        self._restore_timer = QTimer(self)
        self._restore_timer.setSingleShot(True)
        self._restore_timer.timeout.connect(self._restore_side_by_side)
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self._update_geometry)
        window.installEventFilter(self)
        self.update_minimum_size()

    @staticmethod
    def _live_support(reference):
        support = reference() if reference is not None else None
        return support if support is not None and isValid(support) and isValid(support.window) else None

    def _analysis_for_restore(self):
        main = self._main_support
        if self is not main:
            return self if self.window.isVisible() or self.window.isMinimized() else None
        references = [main._minimized_analysis, main._active_analysis,
                      *reversed(main._analysis_windows)]
        for reference in references:
            support = self._live_support(reference)
            if support is not None and (support.window.isVisible() or support.window.isMinimized()):
                return support
        return None

    def _remember_pair(self):
        main = self._main_support
        analysis = self._analysis_for_restore()
        if analysis is not None and main._tiled_frame is not None and analysis._tiled_frame is not None:
            main._minimized_analysis = weakref.ref(analysis)
            main_rect = main.window.frameGeometry()
            analysis_rect = analysis.window.frameGeometry()
            if not main_rect.intersects(analysis_rect):
                main._main_on_left = main_rect.center().x() <= analysis_rect.center().x()

    @staticmethod
    def _fit_window(support, target, screen=None):
        window = support.window
        # O tamanho normal deve sobreviver ao encaixe que ocupa toda a altura.
        if support._tiled_frame is None and not (window.isMinimized() or window.isMaximized()
                                                or window.isFullScreen()):
            support._normal_size = QSize(window.size())
        support._tiled_frame = QRect(target)
        if screen is not None and window.screen() is not screen:
            window.setScreen(screen)
        if window.isMinimized() or window.isMaximized() or window.isFullScreen() or not window.isVisible():
            window.showNormal()
        support.update_minimum_size()
        handle = window.windowHandle()
        margins = handle.frameMargins()
        window.resize(target.width() - margins.left() - margins.right(),
                      target.height() - margins.top() - margins.bottom())
        # Registra também a posição no QWidget, impedindo o posicionamento padrão do QDialog.
        window.move(target.topLeft())
        handle.setFramePosition(target.topLeft())
        support._tiled_client_size = QSize(window.size())

    def _restore_side_by_side(self, opening=False):
        if (self.window.isMinimized() and not opening) or not self.window.isVisible():
            return
        main = self._main_support
        analysis = self._analysis_for_restore()
        if analysis is None or main._restoring_pair:
            return
        screen = main.window.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        left_width = available.width() // 2
        left = QRect(available.x(), available.y(), left_width, available.height())
        right = QRect(available.x() + left_width, available.y(),
                      available.width() - left_width, available.height())
        main._restoring_pair = True
        try:
            self._fit_window(main, left if main._main_on_left else right, screen)
            analysis_target = right if main._main_on_left else left
            self._fit_window(analysis, analysis_target, screen)
            main._active_analysis = weakref.ref(analysis)
            main._minimized_analysis = None
        finally:
            main._restoring_pair = False
        return analysis_target

    def _queue_update(self, *args):
        self._timer.start(0)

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
                or self._main_support._restoring_pair or self._adjusting_geometry):
            return
        frame = window.frameGeometry()
        screen = window.screen()
        if screen is None:
            return
        available = screen.availableGeometry()
        native_operation = self._native_operation
        self._native_operation = None
        tiled = self._tiled_frame
        if tiled is not None and frame == tiled and available.contains(frame):
            return
        restore_size = None
        main = self._main_support
        # A principal é referência apenas ao sair do encaixe. No modo solto,
        # clicar ou arrastar pelo título preserva o tamanho manual da análise.
        if tiled is not None:
            if (frame.topLeft() != tiled.topLeft()
                    and (native_operation == "move"
                         or native_operation is None and window.size() == self._tiled_client_size)):
                # O Windows pode redimensionar a janela ao soltá-la do encaixe.
                # No arraste do título, a referência continua sendo o tamanho
                # normal da principal; pelas bordas, respeita o novo tamanho.
                restore_size = self._main_support._normal_size
            self._tiled_frame = None
        if (restore_size is not None and self is not main and main._tiled_frame is None
                and not (main.window.isMinimized() or main.window.isMaximized()
                         or main.window.isFullScreen())):
            # Usa as dimensões atuais sem depender do timer que registra o
            # último redimensionamento da janela principal em modo normal.
            restore_size = main.window.size()
        if not window.property("analysisScrollbars"):
            if restore_size is None:
                self._normal_size = QSize(window.size())
            return
        frame_width = max(0, frame.width() - window.width())
        frame_height = max(0, frame.height() - window.height())
        size = restore_size if restore_size is not None else window.size()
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
            self._normal_size = QSize(window.size())
        finally:
            self._adjusting_geometry = False

    def update_minimum_size(self):
        window = self.window
        if not window.isWindow() or self._native_interaction or self._nonclient_interaction:
            return
        handle = window.windowHandle()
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
            if self._handle is not None:
                self._handle.screenChanged.disconnect(self._queue_update)
            self._handle = handle
            if handle is not None:
                handle.screenChanged.connect(self._queue_update)
        screen = window.screen()
        if screen is not self._screen:
            if self._screen is not None:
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
        height = max(1, min(self.preferred_size.height(), available.height() - self._frame_height))
        minimum = QSize(width, height)
        if window.minimumSize() != minimum:
            window.setMinimumSize(minimum)

    def eventFilter(self, watched, event):
        main = self._main_support
        if (event.type() == QEvent.Type.NonClientAreaMouseButtonPress
                and event.button() == Qt.MouseButton.LeftButton):
            self._nonclient_interaction = True
        elif event.type() in (QEvent.Type.NonClientAreaMouseButtonRelease,
                              QEvent.Type.WindowDeactivate, QEvent.Type.Hide):
            self._nonclient_interaction = False
            if not self._native_interaction:
                self._queue_update()
        if event.type() in (QEvent.Type.Show, QEvent.Type.WindowActivate) and self is not main:
            main._active_analysis = weakref.ref(self)
        if event.type() == QEvent.Type.WindowStateChange and not main._restoring_pair:
            if self.window.isMinimized():
                self._remember_pair()
            elif event.oldState() & Qt.WindowState.WindowMinimized:
                analysis = self._analysis_for_restore()
                if (main._tiled_frame is not None and analysis is not None
                        and analysis._tiled_frame is not None):
                    self._restore_timer.start(0)
        if event.type() in (QEvent.Type.Show, QEvent.Type.WinIdChange,
                            QEvent.Type.ScreenChangeInternal, QEvent.Type.WindowStateChange,
                            QEvent.Type.Move, QEvent.Type.Resize):
            if (not self._adjusting_geometry and not main._restoring_pair
                    and not self._native_interaction):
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


def place_analysis_side_by_side(window):
    """Abre a principal à esquerda e a análise à direita, na mesma tela."""
    parent = window.parentWidget()
    if not window.isWindow() or parent is None:
        return False
    main_window = parent.window()
    if main_window is window:
        return False
    main = install_half_screen_resize(main_window)
    analysis = install_half_screen_resize(window)
    if analysis._main_support is not main:
        analysis._main_support = main
        main._analysis_windows.append(weakref.ref(analysis))
    main._main_on_left = True
    main._active_analysis = weakref.ref(analysis)
    target = analysis._restore_side_by_side(opening=True)
    if target is None:
        return False
    # A preparação da prévia deve conservar a posição escolhida acima.
    if hasattr(window, "_initial_window_position"):
        window._initial_window_position = target.topLeft()
        window._initial_position_is_client = False
    return True
