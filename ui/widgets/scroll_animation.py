"""Interpola os destinos de rolagem escolhidos pelas barras nativas do Qt."""

from shiboken6 import isValid
from PySide6.QtCore import (
    QAbstractAnimation, QEasingCurve, QEvent, QObject, QSignalBlocker, Qt, QTimer, QVariantAnimation, Slot,
)
from PySide6.QtWidgets import QApplication, QAbstractItemView, QAbstractScrollArea, QAbstractSlider, QScrollBar


SCROLL_KEYS = frozenset((Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down,
                         Qt.Key.Key_PageUp, Qt.Key.Key_PageDown, Qt.Key.Key_Home, Qt.Key.Key_End))
SCROLL_INPUT_EVENTS = frozenset((QEvent.Type.Wheel, QEvent.Type.KeyPress, QEvent.Type.Show,
                                QEvent.Type.Hide, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick,
                                QEvent.Type.MouseButtonRelease, QEvent.Type.Timer, QEvent.Type.UngrabMouse))
_ACTION = QAbstractSlider.SliderAction
_POINTER_BUTTONS = Qt.MouseButton.LeftButton | Qt.MouseButton.MiddleButton


class _ScrollbarMotion(QObject):
    def __init__(self, bar):
        super().__init__(bar)
        self.bar = bar
        self.animation = QVariantAnimation(self)
        self.animation.setDuration(150)
        self.animation.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.animation.valueChanged.connect(self._animate_value)
        self.input_timer = QTimer(self)
        self.input_timer.setSingleShot(True)
        self.allow_slider_move = False
        self.pointer_pressed = False
        self.writing_value = False
        bar.actionTriggered.connect(self._native_action)
        bar.valueChanged.connect(self._value_changed)
        bar.sliderPressed.connect(self.cancel)
        bar.rangeChanged.connect(self._range_changed)

    def arm(self, *, allow_slider_move=False):
        self.allow_slider_move = allow_slider_move
        self.input_timer.start(0)

    @Slot()
    def cancel(self):
        self.input_timer.stop()
        self.animation.stop()

    @Slot(int, int)
    def _range_changed(self, minimum, maximum):
        self.input_timer.stop()
        if minimum == maximum or not minimum <= self.bar.value() <= maximum:
            self.cancel()
        elif self.animation.state() == QAbstractAnimation.State.Running:
            self.move_to(self.animation.endValue())

    @Slot(int)
    def _value_changed(self, _value):
        if not self.writing_value:
            self.cancel()

    @Slot(object)
    def _animate_value(self, value):
        self.writing_value = True
        try:
            self.bar.setValue(round(value))
        finally:
            self.writing_value = False

    def move_to(self, target):
        bar = self.bar
        target = max(bar.minimum(), min(bar.maximum(), target))
        if self.animation.state() == QAbstractAnimation.State.Running and self.animation.endValue() == target:
            return
        self.animation.stop()
        if target != bar.value():
            activity = getattr(bar, "_activity_controller", None)
            if activity is not None:
                activity.reveal()
            with QSignalBlocker(self.animation):
                self.animation.setStartValue(float(bar.value()))
                self.animation.setEndValue(float(target))
                self.animation.setCurrentTime(0)
            self.animation.start()

    def move_by(self, amount):
        base = (self.animation.endValue() if self.animation.state() == QAbstractAnimation.State.Running
                else self.bar.value())
        self.move_to(base + amount)

    def wheel(self, event):
        bar = self.bar
        horizontal = bar.orientation() == Qt.Orientation.Horizontal
        sign = -1 if bar.invertedControls() else 1
        angle = event.angleDelta()
        if angle.isNull():
            pixels = event.pixelDelta()
            delta = (pixels.x() or pixels.y()) if horizontal else pixels.y()
            if delta:
                self.move_by(sign * delta)
                event.accept()
                return True
        elif self.animation.state() == QAbstractAnimation.State.Running:
            delta = (angle.x() or angle.y()) if horizontal else angle.y()
            page = bar.pageStep()
            page_scroll = event.modifiers() & (Qt.KeyboardModifier.ControlModifier | Qt.KeyboardModifier.ShiftModifier)
            step = page if page_scroll else QApplication.wheelScrollLines() * bar.singleStep()
            amount = max(-page, min(page, round(sign * delta * step / 120)))
            # Perto de um limite, o Qt recortaria o passo contra o valor ainda
            # visível. Durante a animação a roda deve contar a partir do destino.
            if not bar.minimum() <= bar.value() + amount <= bar.maximum():
                self.move_by(amount)
                event.accept()
                return True
        self.arm(allow_slider_move=True)
        return False

    @Slot(int)
    def _native_action(self, action):
        bar = self.bar
        if not self.input_timer.isActive() or bar.isSliderDown():
            self.cancel()
            return
        self.input_timer.stop()
        action = _ACTION(action)
        steps = {_ACTION.SliderSingleStepAdd: bar.singleStep(), _ACTION.SliderSingleStepSub: -bar.singleStep(),
                 _ACTION.SliderPageStepAdd: bar.pageStep(), _ACTION.SliderPageStepSub: -bar.pageStep()}
        if action in steps:
            amount = steps[action]
        elif action == _ACTION.SliderMove and self.allow_slider_move:
            amount = bar.sliderPosition() - bar.value()
        elif action not in (_ACTION.SliderToMinimum, _ACTION.SliderToMaximum):
            self.cancel()
            return
        # actionTriggered ocorre antes de o Qt publicar sliderPosition como valor.
        bar.setSliderPosition(bar.value())
        if action == _ACTION.SliderToMinimum:
            self.move_to(bar.minimum())
        elif action == _ACTION.SliderToMaximum:
            self.move_to(bar.maximum())
        else:
            self.move_by(amount)


def _motion(bar):
    motion = getattr(bar, "_scroll_motion", None)
    if motion is None:
        motion = _ScrollbarMotion(bar)
        bar._scroll_motion = motion
    return motion


def scroll_by(bar, amount):
    _motion(bar).move_by(amount)


def scroll_to(bar, target):
    _motion(bar).move_to(target)


def use_pixel_scrolling(widget):
    if isinstance(widget, QAbstractItemView):
        pixel = QAbstractItemView.ScrollMode.ScrollPerPixel
        if widget.horizontalScrollMode() != pixel:
            widget.setHorizontalScrollMode(pixel)
        if widget.verticalScrollMode() != pixel:
            widget.setVerticalScrollMode(pixel)


def _scroll_item_view(view, event):
    if (view.state() == QAbstractItemView.State.EditingState
            or event.modifiers() & (Qt.KeyboardModifier.AltModifier | Qt.KeyboardModifier.MetaModifier)):
        return False
    bars = [(bar, bar.value()) for bar in (view.horizontalScrollBar(), view.verticalScrollBar())
            if bar.maximum() > bar.minimum()]
    if not bars:
        return False
    # A seleção continua com o Qt. O scrollTo interno já calcula onde mostrar
    # a célula nova. Recupere a posição visível antes da próxima pintura.
    view.event(event)
    targets = [(bar, start, bar.value()) for bar, start in bars if isValid(bar)]
    for bar, start, target in targets:
        if start != target:
            bar.setValue(start)
            scroll_to(bar, target)
    return True


def prepare_scroll_input(widget, event):
    """Marca a entrada até o Qt decidir o destino, sem alterar sua interpretação."""
    kind = event.type()
    if kind == QEvent.Type.Show:
        use_pixel_scrolling(widget)
    elif kind == QEvent.Type.KeyPress and event.key() in SCROLL_KEYS:
        if isinstance(widget, QScrollBar):
            _motion(widget).arm()
        elif isinstance(widget, QAbstractItemView):
            return _scroll_item_view(widget, event)
        elif isinstance(widget, QAbstractScrollArea):
            for bar in (widget.horizontalScrollBar(), widget.verticalScrollBar()):
                if bar.maximum() > bar.minimum():
                    _motion(bar).arm()
    elif isinstance(widget, QScrollBar):
        motion = getattr(widget, "_scroll_motion", None)
        if kind == QEvent.Type.Wheel:
            return _motion(widget).wheel(event)
        elif kind in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonDblClick) and event.button() & _POINTER_BUTTONS:
            motion = _motion(widget)
            motion.pointer_pressed = True
            motion.arm(allow_slider_move=True)
        elif motion is not None:
            if kind == QEvent.Type.Timer and motion.pointer_pressed:
                motion.arm()
            elif kind in (QEvent.Type.MouseButtonRelease, QEvent.Type.UngrabMouse, QEvent.Type.Hide):
                motion.pointer_pressed = False
                motion.input_timer.stop()
                if kind == QEvent.Type.Hide:
                    motion.cancel()
    return False
