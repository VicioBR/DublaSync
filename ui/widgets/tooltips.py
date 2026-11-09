"""Dicas nativas do Qt e dicas embutidas na tela cheia do MPV."""

import re

from PySide6.QtCore import QEvent, QObject, QPoint, QRect, Qt, QTimer, Slot
from PySide6.QtGui import QPalette, QTextLayout, QTextOption, Qt as GuiQt
from PySide6.QtWidgets import QApplication, QLabel, QToolTip, QWidget
from shiboken6 import isValid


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


def show_preview_tooltip(pos, text, widget, rect=QRect(), msec_display_time=-1):
    """Preserva a dica nativa fora da tela cheia com MPV."""
    if is_mpv_fullscreen_widget(widget):
        app = QApplication.instance()
        install_global_tooltip_wrapping(app)
        app._tooltip_wrap_filter._show_preview_tooltip(
            pos, text, widget, rect, msec_display_time)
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
        self._source_rect = QRect()
        self._anchor = QPoint()
        self._raw_text = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.timeout.connect(self.hide)
        self.hide()

    def set_source(self, widget, rect):
        if widget is not self._source:
            if self._source is not None and isValid(self._source):
                self._source.destroyed.disconnect(self._source_destroyed)
            self._source = widget
            widget.destroyed.connect(self._source_destroyed)
        self._source_rect = QRect(rect) if not rect.isNull() else widget.rect()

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

    def __init__(self, parent):
        super().__init__(parent)
        self._updating = False
        self._theme_style = None
        self._preview_tooltip = None

    def eventFilter(self, watched, event):
        self._filter_preview_lifecycle(watched, event)
        if (event.type() == QEvent.Type.ToolTip
                and is_mpv_fullscreen_widget(watched)
                and not watched.property("customPreviewTooltip")
                and watched.toolTip()):
            self._show_preview_tooltip(event.globalPos(), watched.toolTip(), watched,
                                       QRect(), watched.toolTipDuration())
            event.accept()
            return True
        if (not self._updating
                and event.type() in (QEvent.Type.Polish, QEvent.Type.Show, QEvent.Type.Resize,
                                     QEvent.Type.Paint, QEvent.Type.FontChange,
                                     QEvent.Type.StyleChange)
                and isinstance(watched, QLabel)
                and watched.windowType() == Qt.WindowType.ToolTip
                and watched.text()):
            self._updating = True
            try:
                self._apply_theme(watched)
                self._wrap_tooltip(watched)
            finally:
                self._updating = False
        return super().eventFilter(watched, event)

    def _show_preview_tooltip(self, pos, text, widget, rect, msec_display_time):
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
        tooltip.set_source(widget, rect)
        tooltip._anchor = QPoint(pos)
        tooltip._raw_text = text
        self._apply_preview_theme(tooltip)
        tooltip.reflow(self.MAX_WIDTH)
        if QToolTip.isVisible():
            QToolTip.hideText()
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
        elif event_type == QEvent.Type.MouseMove:
            position = source.mapFromGlobal(event.globalPosition().toPoint())
            if not tooltip._source_rect.contains(position):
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
    # A animação fotografa a dica antes de aplicar o tema e a largura final.
    # Exiba somente a dica pronta, sem a janela intermediária de fade/rolagem.
    app.setEffectEnabled(Qt.UIEffect.UI_FadeTooltip, False)
    app.setEffectEnabled(Qt.UIEffect.UI_AnimateTooltip, False)
    if not hasattr(app, "_tooltip_wrap_filter"):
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
