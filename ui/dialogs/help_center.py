"""Central de Ajuda local, compartilhada pela aba e pelo diálogo contextual."""

from dataclasses import dataclass, replace
from functools import lru_cache
from html import escape
from pathlib import Path
from string import Template

from PySide6.QtCore import QEvent, QPoint, QPointF, QRectF, QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import (
    QColor, QFont, QIcon, QImage, QImageReader, QPainter, QPalette, QPen,
    QPixmap, QTextCursor, QTextDocument, QTextFormat,
)
from PySide6.QtWidgets import (
    QApplication, QDialog, QFrame, QHBoxLayout, QLabel, QLineEdit, QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QTextBrowser, QTreeWidget, QTreeWidgetItem, QVBoxLayout, QWidget,
)
from shiboken6 import isValid

from ui.widgets.batch_project_icons import project_action_icon
from ui.widgets.preview_controls import _make_icon
from ui.widgets.theme_arrows import draw_theme_chevron
from utils.app_identity import APP_NAME
from utils.help_center_texts import help_locale, help_text
from utils.help_manual import HelpManual, ManualError, image_link, manual_directory, topic_link
from utils.translations import get_idioma


_PREVIEW_ICONS = frozenset({"play", "wave_height", "insert_break", "move_audio", "undo", "fullscreen"})
_LIGHT = dict(surface="#ffffff", panel="#f5f8fa", button="#ffffff", border="#dfe7ed",
              text="#294353", title="#142f41", muted="#506575", accent="#125681",
              selected="#dceef9", hover="#ebf1f5", scrollbar="#a8bbc8",
              primary="#125681", on_primary="#ffffff", warning="#fff7e5", warning_text="#573e21")
_DARK = dict(surface="#1e1e1e", panel="#252526", button="#2d2d2d", border="#454036",
             text="#e7d9b8", title="#f3e7c8", muted="#bfb498", accent="#e0ba71",
             selected="#463921", hover="#37332a", scrollbar="#847657",
             primary="#c9a968", on_primary="#1e1e1e", warning="#3d3021", warning_text="#f3d394")
_COBALT = dict(surface="#080c12", panel="#101826", button="#182233", border="#2a3b52",
               text="#c5d3e4", title="#e4effb", muted="#9aa8ba", accent="#6de39b",
               selected="#18352d", hover="#1b2b3d", scrollbar="#596f87",
               primary="#22c55e", on_primary="#080c12", warning="#372e21", warning_text="#f3d394")
_APPEARANCES = {_DARK["surface"]: _DARK, _COBALT["surface"]: _COBALT}
_STYLES = Template("""
QFrame#helpCenter, QFrame#helpHeader, QFrame#helpReading, QFrame#helpReadingFooter {
    background: $surface; }
QFrame#helpHeader, QFrame#helpReadingHeader { border-bottom: 1px solid $border; }
QFrame#helpReadingFooter { border-top: 1px solid $border; }
QLabel#helpTitle { color: $title; font-size: 21px; font-weight: 700; }
QLabel#helpAppName { color: $muted; font-size: 12px; }
QLabel#helpChapters { color: $text; font-size: 15px; font-weight: 700; }
QLabel#helpLocation, QLabel#helpNextTitle { color: $muted; }
QLabel#helpNotice { color: $warning_text; background: $warning; padding: 7px 28px; }
QLineEdit#helpSearch { background: $panel; color: $text; border: 1px solid $border;
    border-radius: 8px; padding: 0 10px 0 4px; selection-background-color: $selected;
    selection-color: $title; }
QLineEdit#helpSearch:focus { border-color: $accent; background: $surface; }
QFrame#helpSidebar, QTreeWidget#helpTree { background: $panel; }
QTreeWidget#helpTree { color: $text; border: none; }
QTreeWidget#helpTree::item { height: 30px; border-radius: 5px; }
QTreeWidget#helpTree::item:hover:!selected { background: $hover; }
QTreeWidget#helpTree::item:selected { background: $selected; color: $accent; }
QSplitter#helpSplitter::handle:horizontal { width: 5px; background: $border; }
QSplitter#helpSplitter::handle:horizontal:hover { background: $scrollbar; }
QTextBrowser#helpReader { background: $surface; color: $text; border: none;
    selection-background-color: $selected; selection-color: $title; }
QPushButton { background: $button; color: $accent; border: 1px solid $border;
    border-radius: 7px; padding: 0 10px; font-weight: 600; }
QPushButton:hover { background: $hover; border-color: $scrollbar; }
QPushButton:focus { border-color: $accent; }
QPushButton:pressed { background: $selected; }
QPushButton:disabled { color: $muted; background: $panel; border-color: $border; }
QPushButton#helpNext:enabled { color: $on_primary; background: $primary; border-color: $primary; }
QPushButton#helpNext:hover:enabled, QPushButton#helpNext:focus:enabled { border-color: $title; }
QScrollBar:vertical { width: 10px; border: none; margin: 3px 2px; background: transparent; }
QScrollBar:horizontal { height: 10px; border: none; margin: 2px 3px; background: transparent; }
QScrollBar::handle { background: $scrollbar; min-height: 26px; min-width: 26px; border-radius: 3px; }
QScrollBar::handle:hover { background: $accent; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; border: none; background: transparent; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }
""")


class _ManualDocument(QTextDocument):
    def loadResource(self, resource_type, url):
        return self.parent().loadResource(resource_type, url)


class _ManualBrowser(QTextBrowser):
    image_unavailable = Signal()
    _ORIGINAL_IMAGE_WIDTH = QTextFormat.Property.UserProperty.value

    def __init__(self):
        super().__init__()
        self.manual = None
        self.missing_images = set()
        self.setDocument(_ManualDocument(self))

    def fit_images_to_viewport(self):
        document = self.document()
        available = max(32, self.viewport().width() - 2 * document.documentMargin() - 4)
        changes = []
        block = document.begin()
        while block.isValid():
            fragments = block.begin()
            while not fragments.atEnd():
                fragment = fragments.fragment()
                image = fragment.charFormat().toImageFormat()
                old_width = image.width()
                if image.isValid():
                    make_link = image_link(image.name()) is not None and not image.isAnchor()
                    if make_link:
                        image.setAnchor(True)
                        image.setAnchorHref(image.name())
                    natural = image.property(self._ORIGINAL_IMAGE_WIDTH) or old_width
                    width = min(natural, available)
                    if old_width and width != old_width:
                        image.setProperty(self._ORIGINAL_IMAGE_WIDTH, natural)
                        image.setWidth(width)
                        if image.height():
                            image.setHeight(image.height() * width / old_width)
                    if make_link or width != old_width:
                        changes.append((fragment.position(), fragment.length(), image))
                fragments += 1
            block = block.next()
        cursor = QTextCursor(document)
        for position, length, image in changes:
            cursor.setPosition(position)
            cursor.setPosition(position + length, QTextCursor.MoveMode.KeepAnchor)
            cursor.setCharFormat(image)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.fit_images_to_viewport()

    def loadResource(self, resource_type, url):
        identifier = image_link(url.toString(QUrl.ComponentFormattingOption.FullyEncoded))
        if (resource_type != QTextDocument.ResourceType.ImageResource.value
                or identifier is None or self.manual is None):
            return None
        if identifier not in self.missing_images:
            try:
                source = QImageReader(str(self.manual.image(identifier)), b"png")
                source.setAutoDetectImageFormat(False)
                image = source.read()
                if not image.isNull():
                    return image
            except ManualError:
                pass
            self.missing_images.add(identifier)
            self.image_unavailable.emit()
        placeholder = QImage(18, 18, QImage.Format.Format_ARGB32)
        placeholder.fill(QColor("#dfe7ed"))
        return placeholder


class _ManualImageDialog(QDialog):
    """Fecha a figura ao clicar na imagem ou voltar à Central de Ajuda."""

    def __init__(self, parent):
        super().__init__(parent, Qt.WindowType.Window | Qt.WindowType.WindowCloseButtonHint)
        self.setObjectName("helpFigure")
        self.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
        self.picture = QLabel()
        self.picture.setCursor(Qt.CursorShape.PointingHandCursor)

    def showEvent(self, event):
        super().showEvent(event)
        QApplication.instance().installEventFilter(self)

    def hideEvent(self, event):
        app = QApplication.instance()
        if app is not None and isValid(app):
            app.removeEventFilter(self)
        super().hideEvent(event)

    def eventFilter(self, watched, event):
        if (watched is self.picture and event.type() == QEvent.Type.MouseButtonRelease
                and event.button() == Qt.MouseButton.LeftButton):
            self.close()
            return True
        if event.type() == QEvent.Type.MouseButtonPress and isinstance(watched, QWidget) and isValid(watched):
            help_center = self.parentWidget()
            if (watched.window() is help_center.window()
                    and (watched is help_center or help_center.isAncestorOf(watched))):
                self.close()
        return False


@dataclass(frozen=True)
class _Visit:
    topic_id: str = ""
    anchor: str = ""
    scroll: int | None = None
    query: str = ""


def _label(text, name):
    label = QLabel(text)
    label.setObjectName(name)
    label.setTextFormat(Qt.TextFormat.PlainText)
    return label


def _button(text, name, description=None, *, width=0):
    button = QPushButton(text)
    button.setObjectName(name)
    button.setAutoDefault(False)
    button.setMinimumHeight(34)
    if width:
        button.setMinimumWidth(width)
    if description:
        button.setAccessibleName(description)
        button.setToolTip(description)
    return button


def _toolbar_icon(symbol, colors):
    icon = QIcon()
    for mode, color in ((QIcon.Mode.Normal, colors["accent"]), (QIcon.Mode.Disabled, colors["muted"])):
        for scale in (1, 2, 3):
            pixmap = QPixmap(18 * scale, 18 * scale)
            pixmap.setDevicePixelRatio(scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            with QPainter(pixmap) as painter:
                if symbol == "search":
                    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
                    pen = QPen(QColor(color), 1.4)
                    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
                    painter.setPen(pen)
                    painter.drawEllipse(QPointF(7.5, 7.5), 4.5, 4.5)
                    painter.drawLine(QPointF(11, 11), QPointF(15, 15))
                else:
                    draw_theme_chevron(painter, symbol, color, QRectF(0, 0, 18, 18))
            icon.addPixmap(pixmap, mode)
    return icon


def _marked_text(text, matches):
    parts = []
    offset = 0
    for start, end in matches:
        parts.append(escape(text[offset:start]))
        parts.append(f'<span style="background-color:#fff0b3; color:#172f42">{escape(text[start:end])}</span>')
        offset = end
    parts.append(escape(text[offset:]))
    return "".join(parts)


def _help_icon():
    asset = Path(__file__).resolve().parents[2] / "assets" / "DublaSync.png"
    return QIcon(str(asset)) if asset.is_file() else QApplication.windowIcon()


@lru_cache(maxsize=2)
def _installed_manual(root, locale):
    return HelpManual(root, locale=locale)


class HelpCenterWidget(QFrame):
    """Apresenta o manual com controles e histórico próprios de cada instância."""

    DEFAULT_TOPIC = "introduction"
    FONT_MIN = 10
    FONT_MAX = 18

    def __init__(self, parent=None, *, manual_root=None, locale="pt-BR"):
        super().__init__(parent)
        self.setObjectName("helpCenter")
        self._locale = help_locale(locale)
        self._manual_root = manual_root
        self._colors = None
        self._set_appearance(QApplication.palette())
        self._topics = {}
        self._items = {}
        self._history = []
        self._history_index = -1
        self._font_size = 12
        self._manual = None
        self._stylesheet = ""
        self._stylesheet_unavailable = False
        self._current_images = frozenset()
        self._show_search_warning = False
        self._search_timer = QTimer(self)
        self._search_timer.setSingleShot(True)
        self._search_timer.setInterval(160)
        self._search_timer.timeout.connect(self._apply_query)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(0)
        layout.addWidget(self._build_header())
        self.splitter = QSplitter(Qt.Orientation.Horizontal)
        self.splitter.setObjectName("helpSplitter")
        self.splitter.setChildrenCollapsible(False)
        self.splitter.addWidget(self._build_sidebar())
        self.splitter.addWidget(self._build_reading_pane())
        self.splitter.setStretchFactor(1, 1)
        self.splitter.setSizes([268, 932])
        layout.addWidget(self.splitter, 1)
        self._retranslate()
        self._load_manual()
        QApplication.instance().paletteChanged.connect(self._set_appearance)
        self.reader.setFocus(Qt.FocusReason.OtherFocusReason)

    def _text(self, key, **values):
        return help_text(self._locale, key, **values)

    def set_locale(self, locale):
        current = self.current_topic_id
        resolved = help_locale(locale)
        if resolved == self._locale and self._manual is not None:
            return
        self._locale = resolved
        self._retranslate()
        self._load_manual()
        if current:
            self.open_topic(current)

    def _retranslate(self):
        title = self._text("title")
        self.title_label.setText(title)
        self.chapters_label.setText(self._text("chapters"))
        search = self._text("search")
        self.search.setAccessibleName(search)
        self.search.setPlaceholderText(search)
        self.tree.setAccessibleName(self._text("contents"))
        self.reader.setAccessibleName(self._text("reader"))
        self.previous_button.setText(self._text("previous"))
        self.next_button.setText(self._text("next"))
        for button, key in ((self.smaller_button, "smaller"), (self.larger_button, "larger"),
                            (self.back_button, "back"), (self.forward_button, "forward")):
            label = self._text(key)
            button.setToolTip(label)
            button.setAccessibleName(label)

    def _load_manual(self):
        self._topics = {}
        self._items.clear()
        self._history.clear()
        self._history_index = -1
        self._stylesheet = ""
        self._stylesheet_unavailable = False
        self._current_images = frozenset()
        self._show_search_warning = False
        self._search_timer.stop()
        with QSignalBlocker(self.tree), QSignalBlocker(self.search):
            self.tree.clear()
            self.search.clear()
        try:
            if self._manual_root is None:
                self._manual = _installed_manual(manual_directory(), self._locale)
            else:
                self._manual = HelpManual(self._manual_root, locale=self._locale)
        except ManualError:
            self._manual = self.reader.manual = None
            title = self._text("no_manual_title")
            self.location.setText(title)
            self._render_content(f"<h1>{title}</h1><p>{self._text('no_manual')}</p>")
            self.search.setEnabled(False)
            self._update_notice()
            self._update_buttons()
            return
        self.reader.manual = self._manual
        self.reader.missing_images.clear()
        self.search.setEnabled(True)
        self._topics = self._manual.topics
        try:
            self._stylesheet = self._manual.stylesheet()
        except ManualError:
            self._stylesheet_unavailable = True
        for topic in self._manual.chapters:
            self._add_topic(topic, self.tree)
        self.open_topic(self.DEFAULT_TOPIC if self.DEFAULT_TOPIC in self._topics else next(iter(self._topics)))

    def _set_appearance(self, application_palette):
        window = application_palette.color(QPalette.ColorRole.Window).name()
        colors = _APPEARANCES.get(window, _LIGHT)
        if colors is self._colors:
            return
        self._colors = colors
        palette = QPalette(QColor(colors["button"]), QColor(colors["surface"]))
        for role, color in (
            (QPalette.ColorRole.Base, colors["surface"]),
            (QPalette.ColorRole.WindowText, colors["text"]), (QPalette.ColorRole.Text, colors["text"]),
            (QPalette.ColorRole.ButtonText, colors["accent"]), (QPalette.ColorRole.Link, colors["accent"]),
            (QPalette.ColorRole.Highlight, colors["selected"]), (QPalette.ColorRole.HighlightedText, colors["title"]),
            (QPalette.ColorRole.ToolTipBase, colors["panel"]), (QPalette.ColorRole.ToolTipText, colors["text"]),
        ):
            palette.setColor(role, QColor(color))
        position = self.reader.verticalScrollBar().value() if hasattr(self, "reader") else 0
        self.setPalette(palette)
        self.setStyleSheet(_STYLES.substitute(colors))
        if hasattr(self, "reader"):
            self.search_icon.setIcon(_toolbar_icon("search", colors))
            self.back_button.setIcon(_toolbar_icon("left", colors))
            self.forward_button.setIcon(_toolbar_icon("right", colors))
            for identifier, item in self._items.items():
                self._set_topic_icon(item, self._topics[identifier].icon)
            self._render_content(self._rendered_body)
            self.reader.verticalScrollBar().setValue(position)

    def _build_header(self):
        header = QFrame()
        header.setObjectName("helpHeader")
        header.setMinimumHeight(75)
        row = QHBoxLayout(header)
        row.setContentsMargins(24, 0, 26, 0)
        row.setSpacing(12)
        logo = QLabel()
        logo.setPixmap(_help_icon().pixmap(QSize(34, 34), self.devicePixelRatioF()))
        row.addWidget(logo)
        headings = QVBoxLayout()
        headings.setSpacing(0)
        self.title_label = _label("", "helpTitle")
        headings.addWidget(self.title_label)
        headings.addWidget(_label(APP_NAME, "helpAppName"))
        row.addLayout(headings)
        row.setAlignment(headings, Qt.AlignmentFlag.AlignVCenter)
        row.addStretch()
        self.search = QLineEdit()
        self.search.setObjectName("helpSearch")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(185)
        self.search.setMaximumWidth(340)
        self.search.setMinimumHeight(37)
        self.search_icon = self.search.addAction(
            _toolbar_icon("search", self._colors), QLineEdit.ActionPosition.LeadingPosition)
        self.search.textChanged.connect(self._queue_query)
        self.search.returnPressed.connect(self._apply_query)
        row.addWidget(self.search, 2)
        self.smaller_button = _button("A-", "helpSmaller", width=42)
        self.larger_button = _button("A+", "helpLarger", width=42)
        self.smaller_button.clicked.connect(lambda: self._change_font(-1))
        self.larger_button.clicked.connect(lambda: self._change_font(1))
        row.addWidget(self.smaller_button)
        row.addWidget(self.larger_button)
        return header

    def _build_sidebar(self):
        sidebar = QFrame()
        sidebar.setObjectName("helpSidebar")
        sidebar.setMinimumWidth(190)
        column = QVBoxLayout(sidebar)
        column.setContentsMargins(16, 20, 14, 16)
        column.setSpacing(12)
        self.chapters_label = _label("", "helpChapters")
        column.addWidget(self.chapters_label)
        self.tree = QTreeWidget()
        self.tree.setObjectName("helpTree")
        self.tree.setHeaderHidden(True)
        self.tree.setIndentation(16)
        self.tree.setIconSize(QSize(18, 18))
        self.tree.setUniformRowHeights(True)
        self.tree.currentItemChanged.connect(self._select_tree_topic)
        self.tree.itemClicked.connect(self._select_search_chapter)
        column.addWidget(self.tree, 1)
        return sidebar

    def _add_topic(self, topic, parent):
        item = QTreeWidgetItem(parent, [topic.title])
        item.setData(0, Qt.ItemDataRole.UserRole, topic.identifier)
        self._set_topic_icon(item, topic.icon)
        self._items[topic.identifier] = item
        for child in topic.children:
            self._add_topic(child, item)

    def _set_topic_icon(self, item, icon):
        accent, muted = self._colors["accent"], self._colors["muted"]
        if icon in {"open", "report", "film", "mic", "circle-help", "audio-waveform",
                    "sync_temporal", "sync_segmented"}:
            stroke = 2.2 if icon.startswith("sync_") else 2
            item.setIcon(0, project_action_icon(icon, accent, muted, size=16, stroke_width=stroke))
        elif icon in _PREVIEW_ICONS:
            item.setIcon(0, _make_icon(icon, accent, muted))

    def _build_reading_pane(self):
        panel = QFrame()
        panel.setObjectName("helpReading")
        column = QVBoxLayout(panel)
        column.setContentsMargins(0, 0, 0, 0)
        column.setSpacing(0)
        header = QFrame()
        header.setObjectName("helpReadingHeader")
        header.setMinimumHeight(59)
        toolbar = QHBoxLayout(header)
        toolbar.setContentsMargins(28, 0, 28, 0)
        toolbar.setSpacing(8)
        self.back_button = _button("", "helpBack", width=37)
        self.forward_button = _button("", "helpForward", width=37)
        self.back_button.setIcon(_toolbar_icon("left", self._colors))
        self.forward_button.setIcon(_toolbar_icon("right", self._colors))
        self.back_button.clicked.connect(lambda: self._step_history(-1))
        self.forward_button.clicked.connect(lambda: self._step_history(1))
        toolbar.addWidget(self.back_button)
        toolbar.addWidget(self.forward_button)
        toolbar.addSpacing(8)
        self.location = _label("", "helpLocation")
        self.location.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(self.location, 1)
        column.addWidget(header)

        self.notice = _label("", "helpNotice")
        self.notice.setWordWrap(True)
        self.notice.hide()
        column.addWidget(self.notice)

        self.reader = _ManualBrowser()
        self.reader.setObjectName("helpReader")
        self.reader.setViewportMargins(38, 16, 38, 12)
        self.reader.setOpenLinks(False)
        self.reader.setOpenExternalLinks(False)
        self.reader.anchorClicked.connect(self._follow_link)
        self.reader.image_unavailable.connect(self._update_notice, Qt.ConnectionType.QueuedConnection)
        column.addWidget(self.reader, 1)

        footer = QFrame()
        footer.setObjectName("helpReadingFooter")
        footer.setMinimumHeight(62)
        row = QHBoxLayout(footer)
        row.setContentsMargins(28, 0, 28, 0)
        self.previous_button = _button("", "helpPrevious", width=95)
        self.next_button = _button("", "helpNext", width=95)
        self.previous_button.clicked.connect(lambda: self._step_topic(-1))
        self.next_button.clicked.connect(lambda: self._step_topic(1))
        row.addWidget(self.previous_button)
        self.next_title = _label("", "helpNextTitle")
        self.next_title.setAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.next_title.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        row.addWidget(self.next_title, 1)
        row.addWidget(self.next_button)
        column.addWidget(footer)
        return panel

    @property
    def current_topic_id(self) -> str:
        return self._history[self._history_index].topic_id if self._history else ""

    def open_introduction(self, engine: str) -> bool:
        destination = self._manual.introductions.get(engine) if self._manual else None
        return self.open_topic(destination or self.DEFAULT_TOPIC)

    def open_topic(self, topic_id: str, *, anchor: str = "") -> bool:
        """Abre um identificador conhecido, mantendo o histórico da janela."""
        if topic_id not in self._topics:
            return False
        if anchor:
            try:
                if anchor not in self._manual.page(self._topics[topic_id]).anchors:
                    return False
            except ManualError:
                pass
        anchor = anchor or self._topics[topic_id].anchor
        if self._history:
            current = self._history[self._history_index]
            if current.topic_id == topic_id and current.anchor == anchor:
                self._search_timer.stop()
                with QSignalBlocker(self.search):
                    self.search.clear()
                self._scroll_to(current if not anchor else replace(current, scroll=None))
                return True
        self._push_visit(_Visit(topic_id, anchor))
        return True

    def _push_visit(self, visit):
        if self._history:
            self._save_scroll()
        self._history[self._history_index + 1:] = [visit]
        self._history_index += 1
        self._display_visit()

    def _select_tree_topic(self, item, _previous):
        if item is not None:
            self.open_topic(item.data(0, Qt.ItemDataRole.UserRole))

    def _select_search_chapter(self, item, _column):
        if self.search.text():
            self.open_topic(item.data(0, Qt.ItemDataRole.UserRole))

    def _follow_link(self, url):
        encoded = url.toString(QUrl.ComponentFormattingOption.FullyEncoded)
        image = image_link(encoded)
        if image in self._current_images:
            self._show_image(url, image)
            return
        target = topic_link(encoded)
        if target:
            identifier, anchor = target
            self.open_topic(identifier or self.current_topic_id, anchor=anchor)

    def _show_image(self, url, identifier):
        image = self.reader.loadResource(QTextDocument.ResourceType.ImageResource.value, url)
        if not isinstance(image, QImage) or identifier in self.reader.missing_images:
            return
        preview = _ManualImageDialog(self)
        preview.setWindowTitle(self._text("image_view"))
        pixmap = QPixmap.fromImage(image)
        pixmap.setDevicePixelRatio(preview.devicePixelRatioF())
        preview.picture.setPixmap(pixmap)
        area = QScrollArea()
        area.setAlignment(Qt.AlignmentFlag.AlignCenter)
        area.setWidget(preview.picture)
        layout = QVBoxLayout(preview)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(area)
        screen = self.screen().availableGeometry()
        size = pixmap.deviceIndependentSize().toSize()
        preview.resize(min(size.width() + 24, round(screen.width() * .92)),
                       min(size.height() + 24, round(screen.height() * .86)))
        preview.show()

    def _queue_query(self, text):
        if text.strip():
            self._search_timer.start()
        else:
            self._apply_query()

    def _apply_query(self):
        self._search_timer.stop()
        if not self._history:
            return
        query = self.search.text().strip()
        visit = self._history[self._history_index]
        if query == visit.query:
            return
        if not query:
            self._history.pop(self._history_index)
            self._history_index -= 1
        elif visit.query:
            self._history[self._history_index:] = [_Visit(query=query)]
        else:
            self._push_visit(_Visit(query=query))
            return
        self._display_visit()

    def _save_scroll(self):
        visit = self._history[self._history_index]
        self._history[self._history_index] = replace(visit, scroll=self.reader.verticalScrollBar().value())

    def _step_history(self, step):
        target = self._history_index + step
        if 0 <= target < len(self._history):
            self._save_scroll()
            self._history_index = target
            self._display_visit()

    def _step_topic(self, step):
        order = tuple(self._topics)
        if not self.current_topic_id:
            return
        target = order.index(self.current_topic_id) + step
        if 0 <= target < len(order):
            self.open_topic(order[target])

    def _display_visit(self):
        visit = self._history[self._history_index]
        self._search_timer.stop()
        if self.search.text().strip() != visit.query:
            with QSignalBlocker(self.search):
                self.search.setText(visit.query)
        if visit.query:
            self.location.setText(self._text("search_location"))
        else:
            item = self._items[visit.topic_id]
            if item.childCount():
                item.setExpanded(True)
            lineage = [item.text(0)]
            ancestor = item.parent()
            while ancestor is not None:
                ancestor.setExpanded(True)
                lineage.append(ancestor.text(0))
                ancestor = ancestor.parent()
            with QSignalBlocker(self.tree):
                self.tree.setCurrentItem(item)
            self.location.setText("  /  ".join(reversed(lineage)))
        self._render_visit()
        self._scroll_to(visit)
        self._update_buttons()

    def _scroll_to(self, visit):
        if visit.scroll is None and visit.anchor:
            self.reader.scrollToAnchor(visit.anchor)
        else:
            self.reader.verticalScrollBar().setValue(visit.scroll or 0)

    def _render_visit(self):
        visit = self._history[self._history_index]
        self._current_images = frozenset()
        self._show_search_warning = False
        if visit.query:
            body = self._render_results(visit.query)
        else:
            try:
                page = self._manual.page(self._topics[visit.topic_id])
            except ManualError:
                body = f"<h1>{self._text('no_chapter_title')}</h1><p>{self._text('no_chapter')}</p>"
            else:
                body = page.html
                self._current_images = page.images
        self._render_content(body)
        self._update_notice()

    def _render_results(self, query):
        results = self._manual.search(query)
        self._show_search_warning = self._manual.search_has_unavailable_pages
        count = len(results)
        summary = self._text("no_results" if not count else "one_result" if count == 1 else "many_results",
                             count=count, query=escape(query))
        html = [f"<h1>{self._text('search_results')}</h1><p>{summary}</p>"]
        for result in results:
            title = _marked_text(result.topic.title, result.title_matches)
            snippet = _marked_text(result.snippet, result.snippet_matches)
            html.append(f'<h2><a href="help:{result.topic.identifier}">{title}</a></h2>')
            if result.chapter != result.topic.title:
                html.append(f'<p class="result-chapter">{escape(result.chapter)}</p>')
            html.append(f"<p>{snippet}</p>")
        return "".join(html)

    def _update_notice(self):
        messages = []
        if self._stylesheet_unavailable:
            messages.append(self._text("no_style"))
        if self._current_images & self.reader.missing_images:
            messages.append(self._text("no_image"))
        if self._show_search_warning:
            messages.append(self._text("incomplete_search"))
        self.notice.setText(" ".join(messages))
        self.notice.setVisible(bool(messages))

    def _render_content(self, body):
        self._rendered_body = body
        size = self._font_size
        colors = self._colors
        font = QFont(self.font())
        font.setPointSize(size)
        document = self.reader.document()
        document.setDefaultFont(font)
        document.setDefaultStyleSheet(f"""
            {self._stylesheet}
            body {{ color: {colors["text"]}; font-size: {size}pt; }}
            h1 {{ color: {colors["title"]}; font-size: {size + 15}pt; }}
            h2 {{ color: {colors["title"]}; font-size: {size + 3}pt; }}
            a {{ color: {colors["accent"]}; }}
            td.topic-index {{ background-color: {colors["panel"]}; }}
            p.result-chapter, p.figure-caption {{ color: {colors["muted"]}; }}
        """)
        self.reader.setHtml(body)
        self.reader.fit_images_to_viewport()

    def _change_font(self, step):
        bar = self.reader.verticalScrollBar()
        origin = self.reader.cursorForPosition(QPoint(1, 1))
        position = origin.position()
        offset = self.reader.cursorRect(origin).top()
        was_scrolled = bar.value() > 0
        self._font_size = max(self.FONT_MIN, min(self.FONT_MAX, self._font_size + step))
        self._render_visit()
        if was_scrolled:
            cursor = QTextCursor(self.reader.document())
            cursor.setPosition(position)
            bar.setValue(bar.value() + self.reader.cursorRect(cursor).top() - offset)
        self._update_buttons()

    def _update_buttons(self):
        order = tuple(self._topics)
        index = order.index(self.current_topic_id) if self.current_topic_id else -1
        has_next = 0 <= index < len(order) - 1
        self.previous_button.setEnabled(index > 0)
        self.next_button.setEnabled(has_next)
        self.next_title.setText(self._topics[order[index + 1]].title if has_next else "")
        self.back_button.setEnabled(self._history_index > 0)
        self.forward_button.setEnabled(self._history_index < len(self._history) - 1)
        self.smaller_button.setEnabled(bool(self._history) and self._font_size > self.FONT_MIN)
        self.larger_button.setEnabled(bool(self._history) and self._font_size < self.FONT_MAX)


class HelpCenterDialog(QDialog):
    """Mantém a apresentação não modal da ajuda contextual das análises."""

    def __init__(self, parent=None, *, manual_root=None, locale="pt-BR"):
        flags = Qt.WindowType.Window | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint
        super().__init__(parent, flags)
        self.setWindowModality(Qt.WindowModality.NonModal)
        self.setMinimumSize(740, 530)
        self.resize(1200, 780)
        self.setWindowIcon(_help_icon())
        self.setWindowTitle(f"{help_text(locale, 'title')} - {APP_NAME}")
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.content = HelpCenterWidget(self, manual_root=manual_root, locale=locale)
        layout.addWidget(self.content)
        self.content.reader.setFocus(Qt.FocusReason.OtherFocusReason)

    @property
    def current_topic_id(self):
        return self.content.current_topic_id

    def set_locale(self, locale):
        self.content.set_locale(locale)
        self.setWindowTitle(f"{help_text(locale, 'title')} - {APP_NAME}")

    def open_introduction(self, engine):
        return self.content.open_introduction(engine)

    def open_topic(self, topic_id, *, anchor=""):
        return self.content.open_topic(topic_id, anchor=anchor)


def open_analysis_help(engine: str, topic: str = "") -> HelpCenterDialog:
    """Abre a janela compartilhada sem tirar o foco de uma edição em curso."""
    app = QApplication.instance()
    locale = get_idioma()
    dialog = getattr(app, "_analysis_help_center", None)
    if dialog is None or not isValid(dialog):
        dialog = HelpCenterDialog(locale=locale)
        dialog.setAttribute(Qt.WidgetAttribute.WA_ShowWithoutActivating)
        app._analysis_help_center = dialog
    else:
        dialog.set_locale(locale)
    if not topic or not dialog.open_topic(topic):
        dialog.open_introduction(engine)
    if dialog.isMinimized():
        dialog.setWindowState(dialog.windowState() & ~Qt.WindowState.WindowMinimized)
    dialog.show()
    dialog.raise_()
    return dialog
