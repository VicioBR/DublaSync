"""Dicas nativas do Qt e dicas embutidas na tela cheia do MPV."""

import re
from time import monotonic
from weakref import WeakKeyDictionary

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, QSettings, Qt, QTimer, Slot
from PySide6.QtGui import QHelpEvent, QPalette, QTextLayout, QTextOption, QWindow, Qt as GuiQt
from PySide6.QtWidgets import QAbstractItemView, QApplication, QLabel, QToolTip, QWidget
from shiboken6 import isValid


TOOLTIPS_ENABLED_KEY = "show_tooltips"


def tooltips_enabled():
    return QSettings("Vicio", "DublaSync").value(TOOLTIPS_ENABLED_KEY, True, type=bool)


def set_tooltips_enabled(enabled):
    QSettings("Vicio", "DublaSync").setValue(TOOLTIPS_ENABLED_KEY, enabled)
    refresh_tooltip_preference()


def refresh_tooltip_preference():
    app = QApplication.instance()
    install_global_tooltip_wrapping(app)
    app._tooltip_wrap_filter.set_enabled(tooltips_enabled())


def is_mpv_fullscreen_widget(widget):
    """A janela embutida só é necessária na tela cheia do MPV."""
    if not isinstance(widget, QWidget) or not isValid(widget):
        return False
    window = widget.window()
    return (bool(window.property("mpvFullscreenTooltips"))
            and window.isFullScreen() and window.isVisible())


def set_mpv_tooltip_window(window, enabled):
    """Marca a janela que contém a prévia, inclusive quando ela é embutida."""
    window.setProperty("mpvFullscreenTooltips", bool(enabled))
    app = QApplication.instance()
    tooltip_filter = getattr(app, "_tooltip_wrap_filter", None)
    if tooltip_filter is not None and not enabled:
        tooltip_filter._hide_preview_tooltip(window)


def _with_contextual_help(text, widget, pos):
    if not text:
        return text
    from ui.dialogs.analysis_help import contextual_help_hint

    hint = contextual_help_hint(widget, pos)
    if not hint or hint in text:
        return text
    return text + ("<br>" if GuiQt.mightBeRichText(text) else "\n") + hint


def show_preview_tooltip(pos, text, widget, rect=QRect(), msec_display_time=-1):
    """Preserva a dica nativa fora da tela cheia com MPV."""
    app = QApplication.instance()
    install_global_tooltip_wrapping(app)
    tooltip_filter = app._tooltip_wrap_filter
    if not tooltip_filter.enabled:
        return
    text = _with_contextual_help(text, widget, pos)
    if widget is tooltip_filter._dispatching and not rect.isEmpty():
        tooltip_filter._source_rect = QRect(rect)
    if is_mpv_fullscreen_widget(widget):
        tooltip_filter._show_preview_tooltip(pos, text, widget, msec_display_time)
    else:
        QToolTip.showText(pos, text, widget, rect, msec_display_time)


def _break_long_words(text, font, width):
    """Permite quebrar caminhos longos sem remover caracteres do texto."""
    def wrap(match):
        word = match.group()
        layout = QTextLayout(word, font)
        option = QTextOption()
        option.setWrapMode(QTextOption.WrapMode.WrapAnywhere)
        layout.setTextOption(option)
        encoded = word.encode("utf-16-le")
        parts = []
        layout.beginLayout()
        while True:
            line = layout.createLine()
            if not line.isValid():
                break
            line.setLineWidth(width)
            start = line.textStart() * 2
            end = start + line.textLength() * 2
            parts.append(encoded[start:end].decode("utf-16-le"))
        layout.endLayout()
        return "\u200b".join(parts)

    return re.sub(r"[^\s\u200b]+", wrap, text)


def _tooltip_width(tooltip, maximum_width):
    """Usa a largura natural antes de quebrar as frases no limite da dica."""
    # O sizeHint com wordWrap já ativo pode escolher uma caixa estreita mesmo
    # quando a frase inteira cabe. Meça primeiro, incluindo bordas e padding.
    tooltip.setWordWrap(False)
    width = min(maximum_width, max(1, tooltip.sizeHint().width() + 1))
    tooltip.setWordWrap(True)
    return width


class _FullscreenTooltip(QLabel):
    """Dica que participa da mesma composição da janela e não recebe foco."""

    def __init__(self, window):
        super().__init__(window)
        self.setObjectName("mpvFullscreenTooltip")
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.setForegroundRole(QPalette.ColorRole.ToolTipText)
        self.setBackgroundRole(QPalette.ColorRole.ToolTipBase)
        self.setAutoFillBackground(True)
        self.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignTop)
        self.setWordWrap(True)
        self.setMargin(2)
        self._source = None
        self._anchor = QPoint()
        self._raw_text = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def set_source(self, widget):
        if widget is not self._source:
            if self._source is not None and isValid(self._source):
                self._source.destroyed.disconnect(self._source_destroyed)
            self._source = widget
            widget.destroyed.connect(self._source_destroyed)

    @Slot()
    def _source_destroyed(self):
        self._source = None
        self.hide()

    def hideEvent(self, event):
        self._timer.stop()
        super().hideEvent(event)

    def reflow(self, maximum_width):
        window = self.parentWidget()
        bounds = window.rect().adjusted(8, 8, -8, -8)
        if bounds.isEmpty():
            bounds = window.rect()
        maximum_width = min(maximum_width, max(1, bounds.width()))
        self.setMaximumWidth(maximum_width)
        self.setText(self._raw_text)
        if (self.minimumSizeHint().width() > maximum_width
                and not GuiQt.mightBeRichText(self._raw_text)):
            margins = self.contentsMargins()
            text_width = max(1, maximum_width - margins.left() - margins.right()
                             - 2 * self.margin() - max(0, self.indent()) - 2)
            self.setText(_break_long_words(self._raw_text, self.font(), text_width))
        width = _tooltip_width(self, maximum_width)
        height = min(max(1, bounds.height()), max(1, self.heightForWidth(width) + 1))
        self.resize(width, height)
        anchor = window.mapFromGlobal(self._anchor)
        x = anchor.x() + 2
        y = anchor.y() + 16
        if y + height > bounds.bottom() + 1:
            y = anchor.y() - height - 8
        self.move(
            max(bounds.left(), min(x, bounds.right() - width + 1)),
            max(bounds.top(), min(y, bounds.bottom() - height + 1)),
        )


class TooltipWrapFilter(QObject):
    MAX_WIDTH = 360
    REENTRY_DELAY_MS = 2000

    def __init__(self, parent):
        super().__init__(parent)
        self._updating = False
        self._theme_style = None
        self._preview_tooltip = None
        self._native_tooltip = None
        self._dispatching = None
        self._source_rect = QRect()
        self._active_target = None
        self._blocked_target = None
        self._dismissed = WeakKeyDictionary()
        self._last_move = monotonic()
        self._pending = None
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self._show_pending)
        self.enabled = tooltips_enabled()

    def set_enabled(self, enabled):
        self.enabled = enabled
        if not enabled:
            self._cancel_pending()
            self._active_target = self._blocked_target = None
            self._dismissed.clear()
            self._hide_preview_tooltip()
            self._hide_native_tooltip()

    def _cancel_pending(self):
        self._timer.stop()
        self._pending = None

    def _show_pending(self):
        widget, pos, global_pos = self._pending
        self._pending = None
        if isValid(widget) and widget.isVisible():
            self._dispatch_tooltip(widget, QHelpEvent(QEvent.Type.ToolTip, pos, global_pos))

    def _target_rect(self, widget, pos):
        view = widget.parentWidget()
        if isinstance(view, QAbstractItemView) and view.viewport() is widget:
            index = view.indexAt(pos)
            if index.isValid():
                return view.visualRect(index)
        return widget.rect()

    def _dispatch_tooltip(self, widget, event):
        self._dispatching = widget
        self._source_rect = self._target_rect(widget, event.pos())
        try:
            custom = widget.property("customPreviewTooltip")
            original = widget.toolTip()
            text = _with_contextual_help(original, widget, event.globalPos()) if original and not custom else original
            if text and not custom and (text != original or is_mpv_fullscreen_widget(widget)):
                if is_mpv_fullscreen_widget(widget):
                    self._show_preview_tooltip(event.globalPos(), text, widget, widget.toolTipDuration())
                else:
                    QToolTip.showText(event.globalPos(), text, widget, self._source_rect, widget.toolTipDuration())
                event.accept()
            else:
                QApplication.sendEvent(widget, event)
            if QToolTip.isVisible() or (
                    self._preview_tooltip is not None and isValid(self._preview_tooltip)
                    and self._preview_tooltip.isVisible()):
                self._active_target = widget, self._source_rect
        finally:
            self._dispatching = None

    def _pointer_moved(self, global_pos):
        self._last_move = monotonic()
        self._cancel_pending()
        if self._active_target is not None:
            widget, rect = self._active_target
            overlay = self._preview_tooltip
            if isValid(widget) and (QToolTip.isVisible() or (
                    overlay is not None and isValid(overlay) and overlay.isVisible())):
                areas = self._dismissed.setdefault(widget, [])
                if rect not in areas:
                    areas.append(rect)
                self._blocked_target = self._active_target
            self._active_target = None
        if self._blocked_target is not None:
            widget, rect = self._blocked_target
            if not isValid(widget) or not rect.contains(widget.mapFromGlobal(global_pos)):
                self._blocked_target = None
        self._hide_native_tooltip()
        self._hide_preview_tooltip()

    def _hide_native_tooltip(self):
        tooltip = self._native_tooltip
        if tooltip is not None and isValid(tooltip) and tooltip.isVisible():
            # O hideText do Qt programa o fechamento com atraso.
            tooltip.close()

    def eventFilter(self, watched, event):
        if not isinstance(watched, QObject) or not isValid(watched):
            return False
        event_type = event.type()
        if (event_type in (QEvent.Type.MouseMove, QEvent.Type.HoverMove)
                and isinstance(watched, (QWidget, QWindow))):
            self._pointer_moved(event.globalPosition().toPoint())
        else:
            if event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.KeyPress,
                              QEvent.Type.Wheel, QEvent.Type.WindowDeactivate):
                self._cancel_pending()
            if event_type in (QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.Close):
                if self._blocked_target is not None and watched is self._blocked_target[0]:
                    self._blocked_target = None
                if self._pending is not None and watched is self._pending[0]:
                    self._cancel_pending()
            self._filter_preview_lifecycle(watched, event)
        if event_type == QEvent.Type.ToolTip and isinstance(watched, QWidget):
            if not self.enabled:
                event.ignore()
                return True
            if self._dispatching is not None:
                return False
            if self._blocked_target is not None:
                widget, rect = self._blocked_target
                if isValid(widget) and rect.contains(widget.mapFromGlobal(event.globalPos())):
                    return True
            if any(rect.contains(event.pos()) for rect in self._dismissed.get(watched, ())):
                remaining = self.REENTRY_DELAY_MS - int((monotonic() - self._last_move) * 1000)
                if remaining > 0:
                    self._pending = watched, event.pos(), event.globalPos()
                    self._timer.start(remaining)
                    return True
            self._dispatch_tooltip(watched, event)
            return True
        if (not self._updating
                and event_type in (QEvent.Type.Polish, QEvent.Type.Show, QEvent.Type.Resize,
                                     QEvent.Type.Paint, QEvent.Type.FontChange,
                                     QEvent.Type.StyleChange)
                and isinstance(watched, QLabel)
                and watched.windowType() == Qt.WindowType.ToolTip
                and watched.text()):
            self._native_tooltip = watched
            self._updating = True
            try:
                self._apply_theme(watched)
                self._wrap_tooltip(watched)
            finally:
                self._updating = False
        return False

    def _show_preview_tooltip(self, pos, text, widget, msec_display_time):
        window = widget.window()
        if not text:
            self._hide_preview_tooltip(window)
            return
        tooltip = self._preview_tooltip
        if tooltip is None or not isValid(tooltip) or tooltip.parentWidget() is not window:
            if tooltip is not None and isValid(tooltip):
                tooltip.hide()
                tooltip.deleteLater()
            tooltip = self._preview_tooltip = _FullscreenTooltip(window)
        tooltip.set_source(widget)
        tooltip._anchor = QPoint(pos)
        tooltip._raw_text = text
        self._apply_preview_theme(tooltip)
        tooltip.reflow(self.MAX_WIDTH)
        self._hide_native_tooltip()
        tooltip.show()
        tooltip.raise_()
        if msec_display_time < 0:
            msec_display_time = widget.toolTipDuration()
        if msec_display_time <= 0:
            msec_display_time = 10000 + 40 * max(0, len(text) - 100)
        tooltip._timer.start(msec_display_time)

    def _apply_preview_theme(self, tooltip):
        tooltip.setFont(QToolTip.font())
        tooltip.setPalette(QToolTip.palette())
        if self._theme_style is not None:
            style = self._theme_style.replace("QToolTip", "QLabel#mpvFullscreenTooltip")
            if tooltip.styleSheet() != style:
                tooltip.setStyleSheet(style)

    def _hide_preview_tooltip(self, window=None):
        tooltip = self._preview_tooltip
        if (tooltip is not None and isValid(tooltip)
                and (window is None or tooltip.parentWidget() is window)):
            tooltip.hide()

    def _filter_preview_lifecycle(self, watched, event):
        tooltip = self._preview_tooltip
        if tooltip is None or not isValid(tooltip) or not tooltip.isVisible():
            return
        source = tooltip._source
        window = tooltip.parentWidget()
        if source is None or not isValid(source) or not is_mpv_fullscreen_widget(source):
            tooltip.hide()
            return
        event_type = event.type()
        if event_type in (QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease,
                          QEvent.Type.MouseButtonDblClick, QEvent.Type.Wheel,
                          QEvent.Type.KeyPress):
            tooltip.hide()
        elif watched is window and event_type in (
                QEvent.Type.Resize, QEvent.Type.Move, QEvent.Type.WindowStateChange,
                QEvent.Type.WindowDeactivate, QEvent.Type.Hide, QEvent.Type.Close):
            tooltip.hide()
        elif watched is source and event_type in (
                QEvent.Type.Leave, QEvent.Type.Hide, QEvent.Type.Close,
                QEvent.Type.Resize, QEvent.Type.Move):
            tooltip.hide()

    def _apply_theme(self, tooltip):
        # O estilo local da origem pode alcançar a dica, inclusive quando a
        # célula tem fundo transparente. O estilo da própria dica prevalece.
        if self._theme_style is not None and tooltip.styleSheet() != self._theme_style:
            tooltip.setStyleSheet(self._theme_style)

    def _wrap_tooltip(self, tooltip):
        available = tooltip.screen().availableGeometry()
        maximum_width = min(self.MAX_WIDTH, max(1, available.width() - 16))
        if not tooltip.wordWrap():
            tooltip.setWordWrap(True)
        tooltip.setMaximumWidth(maximum_width)

        # O QLabel quebra frases entre palavras; nomes sem espaços também
        # precisam de pontos de quebra para não serem cortados pela largura.
        if (tooltip.minimumSizeHint().width() > maximum_width
                and not GuiQt.mightBeRichText(tooltip.text())):
            margins = tooltip.contentsMargins()
            text_width = max(1, maximum_width - margins.left() - margins.right()
                             - 2 * tooltip.margin() - max(0, tooltip.indent()) - 2)
            tooltip.setText(_break_long_words(tooltip.text(), tooltip.font(), text_width))

        width = _tooltip_width(tooltip, maximum_width)
        tooltip.resize(width, tooltip.heightForWidth(width) + 1)
        # A nova altura também deve caber quando a dica abre junto à borda.
        tooltip.move(
            max(available.left(), min(tooltip.x(), available.right() - width + 1)),
            max(available.top(), min(tooltip.y(), available.bottom() - tooltip.height() + 1)),
        )


def install_global_tooltip_wrapping(app):
    """Um único filtro cobre widgets, ações, células e showText explícito."""
    if not hasattr(app, "_tooltip_wrap_filter"):
        # A animação fotografa a dica antes de aplicar o tema e a largura final.
        app.setEffectEnabled(Qt.UIEffect.UI_FadeTooltip, False)
        app.setEffectEnabled(Qt.UIEffect.UI_AnimateTooltip, False)
        app._tooltip_wrap_filter = TooltipWrapFilter(app)
        app.installEventFilter(app._tooltip_wrap_filter)


def set_global_tooltip_style(app, style):
    """Protege as cores das dicas e atualiza as já abertas ao trocar o tema."""
    install_global_tooltip_wrapping(app)
    tooltip_filter = app._tooltip_wrap_filter
    tooltip_filter._theme_style = style
    tooltip = tooltip_filter._preview_tooltip
    if tooltip is not None and isValid(tooltip):
        tooltip_filter._apply_preview_theme(tooltip)
        tooltip.reflow(tooltip_filter.MAX_WIDTH)
    for widget in app.topLevelWidgets():
        if isinstance(widget, QLabel) and widget.windowType() == Qt.WindowType.ToolTip:
            tooltip_filter._apply_theme(widget)
