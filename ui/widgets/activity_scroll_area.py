"""Barra de rolagem original com visibilidade temporária durante a navegação."""

from weakref import ref

from shiboken6 import isValid
from PySide6.QtCore import QEvent, QObject, Qt, QTimer, Slot
from PySide6.QtGui import QCursor
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QAbstractScrollArea, QAbstractSlider,
    QAbstractSpinBox, QComboBox, QGraphicsOpacityEffect, QLineEdit,
    QScrollArea, QScrollBar, QWidget,
)

from ui.widgets.scroll_animation import SCROLL_INPUT_EVENTS, prepare_scroll_input, scroll_by, use_pixel_scrolling


def _pointer_over_bar(bar):
    return (bar.isVisible()
            and bar.rect().contains(bar.mapFromGlobal(QCursor.pos())))


class _ScrollbarActivity(QObject):
    """Oculta a pintura da barra, preservando seu estilo e sua geometria."""

    def __init__(self, area, bar):
        super().__init__(bar)
        self.area = area
        self.bar = bar
        self.opacity = QGraphicsOpacityEffect(bar)
        bar.setGraphicsEffect(self.opacity)
        self.timer = QTimer(self)
        self.timer.setSingleShot(True)
        self.timer.setInterval(ActivityScrollArea.HIDE_DELAY_MS)
        self.timer.timeout.connect(self.hide_after_activity)
        bar.rangeChanged.connect(self.sync_range)
        bar.sliderPressed.connect(self.timer.stop)
        bar.sliderReleased.connect(self.timer.start)
        self.hide()

    def _is_live(self):
        return all(isValid(obj) for obj in (self, self.area, self.bar, self.opacity, self.timer))

    def set_visible(self, visible):
        if not self._is_live():
            return
        self.opacity.setOpacity(1.0 if visible else 0.0)
        self.bar.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not visible)

    def hide(self):
        if not self._is_live():
            return
        self.timer.stop()
        self.set_visible(False)

    @Slot()
    @Slot(int, int)
    def sync_range(self, *args):
        if not self._is_live():
            return
        bar = self.bar
        if bar.maximum() <= bar.minimum():
            self.hide()

    @Slot()
    @Slot(int)
    @Slot(int, int)
    def reveal(self, *args):
        if not self._is_live():
            return
        self.sync_range()
        policy = (self.area.horizontalScrollBarPolicy()
                  if self.bar.orientation() == Qt.Orientation.Horizontal
                  else self.area.verticalScrollBarPolicy())
        if (self.area.isVisible()
                and policy != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and self.bar.maximum() > self.bar.minimum()):
            self.set_visible(True)
            self.timer.start()

    @Slot()
    def hide_after_activity(self):
        if not self._is_live():
            return
        if self.bar.isSliderDown() or self.bar.underMouse() or _pointer_over_bar(self.bar):
            self.timer.start()
        else:
            self.hide()


class _HorizontalScrollbarActivity(_ScrollbarActivity):
    """Aplica à tabela o mesmo ocultamento da barra vertical."""

    def __init__(self, area, bar):
        super().__init__(area, bar)
        area.installEventFilter(self)
        area.viewport().installEventFilter(self)
        # Quando a barra está transparente, seu contêiner recebe o mouse.
        # Observe essa região para permitir que ela volte a aparecer.
        self._bar_container = bar.parentWidget()
        self._bar_container.setMouseTracking(True)
        self._bar_container.installEventFilter(self)
        area.setMouseTracking(True)
        bar.installEventFilter(self)
        bar.valueChanged.connect(self.reveal)
        bar.rangeChanged.connect(self.reveal)

    def eventFilter(self, watched, event):
        if not self._is_live() or not isValid(watched):
            return False
        kind = event.type()
        if watched is self.area:
            if kind == QEvent.Type.Hide:
                self.hide()
            elif kind == QEvent.Type.Show:
                self.reveal()
        if watched in (self.bar, self._bar_container):
            if kind in (QEvent.Type.Show, QEvent.Type.Enter, QEvent.Type.MouseMove):
                self.reveal()
        elif watched is self.area and kind == QEvent.Type.MouseMove:
            position = self.bar.mapFromGlobal(event.globalPosition().toPoint())
            if self.bar.rect().contains(position):
                self.reveal()
        if kind == QEvent.Type.Wheel and not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            horizontal = (event.angleDelta().x() or event.pixelDelta().x()
                          or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                          and (event.angleDelta().y() or event.pixelDelta().y()))
            if watched is self.bar or horizontal:
                self.reveal()
                if watched is self.area.viewport():
                    QApplication.sendEvent(self.bar, event)
                    return True
        return False


def install_horizontal_activity_scrollbar(area):
    """Habilita a barra horizontal por atividade apenas na tabela solicitada."""
    bar = area.horizontalScrollBar()
    controller = getattr(bar, "_activity_controller", None)
    if controller is None:
        controller = _HorizontalScrollbarActivity(area, bar)
        bar._activity_controller = controller
    return controller


class _ApplicationScrollbarActivity(QObject):
    """Encaminha a roda para a área de rolagem sob o mouse."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._installing = set()

    @staticmethod
    def existing_controller(area):
        if not isValid(area) or isinstance(area, ActivityScrollArea):
            return None
        # Não consulte os filhos C++ na transição Hide: podem estar sendo
        # destruídos. O controlador conhecido pertence à própria barra.
        reference = getattr(area, "_vertical_activity_controller", None)
        controller = reference() if reference is not None else None
        return controller if controller is not None and isValid(controller) else None

    def controller(self, area):
        # Show e interação são os pontos de instalação. Não aloque efeitos
        # gráficos durante Polish/Hide nem durante uma instalação reentrante.
        if not isValid(area) or not area.isVisible() or id(area) in self._installing:
            return None
        bar = area.verticalScrollBar()
        viewport = area.viewport()
        if bar is None or viewport is None or not isValid(bar) or not isValid(viewport):
            return None
        controller = self.existing_controller(area)
        if controller is not None and controller.bar is bar and controller._is_live():
            return controller
        if isinstance(area, ActivityScrollArea) and getattr(area, "_activity_tracking_ready", False):
            return None
        self._installing.add(id(area))
        try:
            saved_policy = getattr(area, "_hidden_vertical_scroll_policy", None)
            if saved_policy is not None:
                area.setVerticalScrollBarPolicy(saved_policy)
                del area._hidden_vertical_scroll_policy
            area.setMouseTracking(True)
            viewport.setMouseTracking(True)
            bar_container = bar.parentWidget()
            if bar_container is not None and isValid(bar_container):
                bar_container.setMouseTracking(True)
            # ActivityScrollArea já possui o efeito próprio; mantenha apenas
            # o mouse tracking usado para revelar seu indicador.
            if isinstance(area, ActivityScrollArea):
                area._activity_tracking_ready = True
                return None
            controller = _ScrollbarActivity(area, bar)
            bar._activity_controller = controller
            area._vertical_activity_controller = ref(controller)
            return controller
        finally:
            self._installing.discard(id(area))

    def navigation_area(self, widget):
        while isinstance(widget, QWidget) and isValid(widget):
            if isinstance(widget, QAbstractScrollArea):
                return widget
            if isinstance(widget, QScrollBar):
                if widget.orientation() != Qt.Orientation.Vertical:
                    return None
            elif (isinstance(widget, (QAbstractSlider, QAbstractSpinBox, QComboBox, QLineEdit))
                    or widget.property("checkpointLocalWheel")):
                return None
            widget = widget.parentWidget()
        return None

    @staticmethod
    def wheel_area(widget, orientation):
        if not isinstance(widget, QWidget) or not isValid(widget):
            return None
        window = widget.window()
        while isinstance(widget, QWidget) and isValid(widget) and widget.window() is window:
            if isinstance(widget, QAbstractScrollArea):
                if orientation == Qt.Orientation.Horizontal:
                    bar, policy = widget.horizontalScrollBar(), widget.horizontalScrollBarPolicy()
                else:
                    bar, policy = widget.verticalScrollBar(), widget.verticalScrollBarPolicy()
                if (policy != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                        and bar.maximum() > bar.minimum()):
                    return widget
                # Tabelas sem barra própria e áreas sem conteúdo excedente
                # deixam a roda rolar o conteúdo da área externa.
            elif isinstance(widget, QScrollBar):
                if widget.orientation() != orientation:
                    return None
            elif (isinstance(widget, (QAbstractSlider, QAbstractSpinBox, QComboBox))
                    or widget.property("checkpointLocalWheel")):
                return None
            widget = widget.parentWidget()
        return None

    @staticmethod
    def hover_area(widget):
        while isinstance(widget, QWidget) and isValid(widget):
            if isinstance(widget, QAbstractScrollArea):
                return widget
            widget = widget.parentWidget()
        return None

    def eventFilter(self, watched, event):
        kind = event.type()
        activity_events = (QEvent.Type.Show, QEvent.Type.Hide, QEvent.Type.Enter,
                           QEvent.Type.MouseMove, QEvent.Type.Wheel, QEvent.Type.KeyPress)
        if kind not in activity_events and not (kind in SCROLL_INPUT_EVENTS and isinstance(watched, QScrollBar)):
            return False
        if not isValid(watched):
            return False
        if kind in SCROLL_INPUT_EVENTS and prepare_scroll_input(watched, event):
            return True
        if kind not in activity_events:
            return False
        if isinstance(watched, QAbstractScrollArea):
            if kind == QEvent.Type.Show:
                self.controller(watched)
            elif kind == QEvent.Type.Hide:
                controller = self.existing_controller(watched)
                if controller is not None:
                    controller.hide()
        if kind in (QEvent.Type.Enter, QEvent.Type.MouseMove) and isinstance(watched, QWidget):
            area = self.hover_area(watched)
            if area is not None:
                bar = area.verticalScrollBar()
                position = event.globalPosition().toPoint()
                if bar.isVisible() and bar.rect().contains(bar.mapFromGlobal(position)):
                    if isinstance(area, ActivityScrollArea):
                        area._reveal_indicator()
                    else:
                        controller = self.controller(area)
                        if controller is not None:
                            controller.reveal()
        if kind == QEvent.Type.Wheel and not event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            vertical = event.angleDelta().y() or event.pixelDelta().y()
            horizontal = (event.angleDelta().x() or event.pixelDelta().x()
                          or vertical and event.modifiers() & Qt.KeyboardModifier.ShiftModifier)
            direction = Qt.Orientation.Horizontal if horizontal else Qt.Orientation.Vertical
            area = self.wheel_area(watched, direction) if horizontal or vertical else None
            if area is not None:
                if horizontal:
                    bar = area.horizontalScrollBar()
                    controller = getattr(bar, "_activity_controller", None)
                    if controller is not None:
                        controller.reveal()
                elif isinstance(area, ActivityScrollArea):
                    bar = area.verticalScrollBar()
                    area._reveal_indicator()
                else:
                    bar = area.verticalScrollBar()
                    controller = self.controller(area)
                    if controller is not None:
                        controller.reveal()
                # O evento já encaminhado à barra segue pelo tratamento Qt.
                # Isso evita reenviá-lo e rolar duas vezes ou entrar em recursão.
                if not isinstance(watched, QScrollBar):
                    QApplication.sendEvent(bar, event)
                    return True
        if (kind == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down, Qt.Key.Key_PageUp, Qt.Key.Key_PageDown,
                                    Qt.Key.Key_Home, Qt.Key.Key_End)
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            area = self.navigation_area(watched)
            if isinstance(area, ActivityScrollArea):
                area._reveal_indicator()
            elif area is not None:
                controller = self.controller(area)
                if controller is not None:
                    controller.reveal()
        return False


class _ValueWheelGuard(QObject):
    """Impede que a roda altere seletores e campos numéricos por acidente."""

    def eventFilter(self, watched, event):
        if (event.type() != QEvent.Type.Wheel or not isinstance(watched, QWidget)
                or not isValid(watched)):
            return False
        control = watched
        while isinstance(control, QWidget):
            if isinstance(control, (QComboBox, QAbstractSpinBox)):
                break
            # A lista aberta de um seletor conserva sua própria rolagem.
            if isinstance(control, QAbstractScrollArea):
                return False
            control = control.parentWidget()
        if control is None:
            return False

        parent = control.parentWidget()
        while parent is not None:
            if isinstance(parent, QAbstractScrollArea):
                horizontal = (event.angleDelta().x() or event.pixelDelta().x()
                              or event.modifiers() & Qt.KeyboardModifier.ShiftModifier
                              and (event.angleDelta().y() or event.pixelDelta().y()))
                bar = (parent.horizontalScrollBar()
                       if horizontal
                       else parent.verticalScrollBar())
                if bar.maximum() > bar.minimum():
                    QApplication.sendEvent(parent.viewport(), event)
                    return True
            parent = parent.parentWidget()
        event.accept()
        return True


def install_activity_scrollbars(app=None):
    """Compartilha a navegação e o auto-ocultamento das barras verticais."""
    app = app or QApplication.instance()
    if app is None:
        return None
    manager = getattr(app, "_scrollbar_activity_filter", None)
    if manager is None:
        manager = _ApplicationScrollbarActivity(app)
        app._scrollbar_activity_filter = manager
        app.installEventFilter(manager)
        wheel_guard = _ValueWheelGuard(app)
        app._value_wheel_guard = wheel_guard
        app.installEventFilter(wheel_guard)
        for widget in app.allWidgets():
            if isinstance(widget, QAbstractScrollArea) and isValid(widget) and widget.isVisible():
                use_pixel_scrolling(widget)
                manager.controller(widget)
    return manager


class ActivityScrollArea(QScrollArea):
    HIDE_DELAY_MS = 1500
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        # Mantém a própria barra do QScrollArea e o estilo global da aplicação,
        # incluindo largura, cores, bordas e botões de seta. Só sua visibilidade
        # muda; o Qt continua cuidando da geometria e do espaço lateral.
        bar = self.verticalScrollBar()
        self._bar_opacity = QGraphicsOpacityEffect(bar)
        bar.setGraphicsEffect(self._bar_opacity)
        self._set_indicator_visible(False)
        self._hide_timer = QTimer(self)
        self._hide_timer.setSingleShot(True)
        self._hide_timer.setInterval(self.HIDE_DELAY_MS)
        self._hide_timer.timeout.connect(self._hide_indicator)
        bar.rangeChanged.connect(self._sync_indicator)
        bar.sliderPressed.connect(self._hide_timer.stop)
        bar.sliderReleased.connect(self._hide_timer.start)

    def _set_indicator_visible(self, visible):
        self._bar_opacity.setOpacity(1.0 if visible else 0.0)
        self.verticalScrollBar().setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, not visible)

    @Slot()
    @Slot(int, int)
    def _sync_indicator(self, *args):
        bar = self.verticalScrollBar()
        if bar.maximum() <= bar.minimum():
            self._hide_timer.stop()
            self._set_indicator_visible(False)

    def _reveal_indicator(self):
        self._sync_indicator()
        bar = self.verticalScrollBar()
        if (self.isVisible()
                and self.verticalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and bar.maximum() > bar.minimum()):
            self._set_indicator_visible(True)
            self._hide_timer.start()

    @Slot()
    def _hide_indicator(self):
        bar = self.verticalScrollBar()
        if bar.isSliderDown() or bar.underMouse() or _pointer_over_bar(bar):
            self._hide_timer.start()
        else:
            self._set_indicator_visible(False)

    def showEvent(self, event):
        super().showEvent(event)
        install_activity_scrollbars()
        QApplication.instance().installEventFilter(self)
        self._sync_indicator()

    def hideEvent(self, event):
        app = QApplication.instance()
        if app is not None and isValid(app):
            app.removeEventFilter(self)
        timer = getattr(self, "_hide_timer", None)
        if timer is not None and isValid(timer):
            timer.stop()
        effect = getattr(self, "_bar_opacity", None)
        if effect is not None and isValid(effect):
            bar = self.verticalScrollBar()
            if bar is not None and isValid(bar):
                self._set_indicator_visible(False)
        super().hideEvent(event)

    def wheelEvent(self, event):
        if ((event.angleDelta().y() or event.pixelDelta().y())
                and not event.modifiers() & (Qt.KeyboardModifier.ControlModifier
                                             | Qt.KeyboardModifier.ShiftModifier)):
            self._reveal_indicator()
            QApplication.sendEvent(self.verticalScrollBar(), event)
        else:
            super().wheelEvent(event)

    def eventFilter(self, watched, event):
        if not isinstance(watched, QObject) or not isValid(watched) or not isValid(self):
            return False
        # QScrollArea tem seu próprio filtro para o viewport e o conteúdo.
        # Objetos externos chegam somente pelo nosso filtro global.
        local = watched is self or watched is self.viewport() or watched is self.widget()
        if (event.type() != QEvent.Type.KeyPress or not isinstance(watched, QWidget)
                or watched.window() is not self.window()):
            return super().eventFilter(watched, event) if local else False
        if (event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)
                and event.modifiers() == Qt.KeyboardModifier.NoModifier):
            for origin in (watched, QApplication.focusWidget()):
                focus = origin
                while focus is not None and focus is not self.window():
                    if isinstance(focus, (QLineEdit, QAbstractSpinBox, QComboBox,
                                          QAbstractItemView, QAbstractSlider)):
                        if isinstance(focus, QAbstractItemView):
                            self._reveal_indicator()
                        # Edição, seleção de linhas e controles mantêm suas teclas.
                        # Uma tecla ignorada pelo campo não deve rolar a página
                        # ao se propagar até a área de rolagem.
                        if watched is self or watched is self.viewport():
                            return True
                        return super().eventFilter(watched, event) if local else False
                    focus = focus.parentWidget()
            bar = self.verticalScrollBar()
            if bar.maximum() > bar.minimum():
                direction = -1 if event.key() == Qt.Key.Key_Up else 1
                scroll_by(bar, direction * bar.singleStep())
                self._reveal_indicator()
                return True
        return super().eventFilter(watched, event) if local else False
