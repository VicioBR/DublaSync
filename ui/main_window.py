import os
import html
import datetime
import tempfile
import re
from base64 import b64encode
from functools import lru_cache
from math import ceil
from PySide6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                               QTabWidget, QPushButton, QProgressBar, QLabel,
                               QTextEdit, QTextBrowser, QSplitter, QSizePolicy,
                               QMenu, QApplication, QTabBar, QFileDialog,
                               QMessageBox, QDialog, QToolButton, QAbstractSpinBox)
from PySide6.QtCore import (
    Qt, QRectF, QSettings, Signal, QObject, QEvent, QIODevice, QSaveFile, QUrl,
    QByteArray, QStandardPaths, QTimer,
)
from PySide6.QtGui import (QAction, QActionGroup, QPalette, QColor, QImage,
                           QPainter, QCursor, QDesktopServices,
                           QFontMetrics, QPixmap, QTextCursor, QTextDocument)
from PySide6.QtSvg import QSvgRenderer
from shiboken6 import isValid
from ui.components import AuxiliaryAudioControl, DragDropCard
from ui.widgets.video_time_edit import TimeStepButton
from ui.batch_sync import BatchSyncTab
from ui.extraction import ExtractionTab
from ui.main_help import MainWindowHelp
from ui.settings import SettingsTab
from ui.dialogs.temporal_analysis_dialogs import TemporalThresholdDialog, SegmentedThresholdDialog
from ui.dialogs.reset_settings import RESET_SETTINGS_GROUPS, ResetSettingsDialog
from utils.mpv_texts import mpv_text
from ui.widgets.batch_project_icons import (
    SYNC_ACTION_COMPACT_ICON_SIZE, SYNC_ACTION_ICON_SIZE, SYNC_ACTION_ICON_SPACING,
    project_action_icon, set_sync_action_icon,
)
from ui.widgets.theme_arrows import draw_theme_arrow, draw_theme_chevron
from ui.widgets.activity_scroll_area import install_activity_scrollbars
from ui.widgets.scroll_animation import scroll_by, scroll_to
from ui.widgets.window_layout import install_half_screen_resize
from ui.widgets.tooltips import set_global_tooltip_style, show_preview_tooltip
from ui.styles import (
    configurar_barra_progresso,
    obter_estilo_botoes_global,
    obter_estilo_abas,
    obter_estilo_btn_analyze,
    obter_estilo_btn_cancel,
    obter_estilo_btn_mux,
    obter_estilo_btn_segmented,
    obter_estilo_btn_temporal,
    obter_estilo_btn_sync_audio,
    obter_estilo_btn_utilitario,
    obter_estilo_pressao_botao,
    obter_paleta_checkbox,
    definir_tema_ativo,
    tema_cobalto_ativo,
    theme_update_scope,
)
from utils.translations import tr, set_idioma, get_idioma, carregar_idioma_salvo, IDIOMAS
from utils.output_directory import (
    OutputDirectoryError,
    configured_output_directory,
    save_output_directory,
    sync_output_directory,
    sync_output_directory_for,
    validate_output_directory,
)
from utils.temporal_threshold import (
    DEFAULT_NEGATIVE_VARIATION_MS, DEFAULT_VARIATION_MS,
    clamp_negative_variation_seconds, clamp_variation_seconds, format_variation_limits,
)
from utils.log_text_update import text_change_span
from utils.segmented_texts import tr as tr_trechos
from utils import segmented_threshold

CHAVE_PIX = "552b40d1-d2ab-49bb-8485-96d5b8931dfc"

_SOCIAL_ICON_WIDTH, _SOCIAL_ICON_HEIGHT = 18, 16
_YOUTUBE_ICON = (
    "<rect y='1.5' width='18' height='13' rx='3.5' fill='#ff0033'/>"
    "<path d='M7 4.9 12.8 8 7 11.1Z' fill='#ffffff'/>"
)
_GITHUB_MARK = (
    "M8 0C3.58 0 0 3.58 0 8c0 3.54 2.29 6.53 5.47 7.59.4.07.55-.17.55-.38"
    " 0-.19-.01-.82-.01-1.49-2.01.37-2.53-.49-2.69-.94-.09-.23-.48-.94-.82-1.13"
    "-.28-.15-.68-.52-.01-.53.63-.01 1.08.58 1.23.82.72 1.21 1.87.87 2.33.66"
    ".07-.52.28-.87.51-1.07-1.78-.2-3.64-.89-3.64-3.95 0-.87.31-1.59.82-2.15"
    "-.08-.2-.36-1.02.08-2.12 0 0 .67-.21 2.2.82a7.65 7.65 0 0 1 2-.27"
    "c.68 0 1.36.09 2 .27 1.53-1.04 2.2-.82 2.2-.82.44 1.1.16 1.92.08 2.12"
    ".51.56.82 1.27.82 2.15 0 3.07-1.87 3.75-3.65 3.95.29.25.54.73.54 1.48"
    " 0 1.07-.01 1.93-.01 2.2 0 .21.15.46.55.38A8.012 8.012 0 0 0 16 8"
    "c0-4.42-3.58-8-8-8z"
)

# O Log de Eventos e o console são saídas técnicas: não exibem emojis ou
# pictogramas, mesmo quando uma mensagem traduzida os contém.
_LOG_ICON_PATTERN = re.compile(
    r"[\U0001F000-\U0001FAFF\U0001FC00-\U0001FFFD"
    r"\u2300-\u23FF\u2600-\u27BF\u2B00-\u2BFF\uFE0E\uFE0F\u200D\u20E3]"
)


def limpar_icones_do_log(message: object) -> str:
    """Remove emojis e seus modificadores de mensagens destinadas ao log."""
    cleaned = _LOG_ICON_PATTERN.sub("", str(message or ""))
    cleaned = re.sub(r"(?m)^[ \t]+", "", cleaned)
    return re.sub(r"[ \t]{2,}", " ", cleaned).strip()


class HandCursorFilter(QObject):
    """Aplica cursores e suprime o hover de botões alternáveis até a saída real."""
    def eventFilter(self, watched, event):
        kind = event.type()
        if kind in (QEvent.Type.Show, QEvent.Type.Polish) and isValid(watched):
            if isinstance(watched, (TimeStepButton, QAbstractSpinBox)):
                watched.setCursor(Qt.CursorShape.ArrowCursor)
            elif isinstance(watched, (QPushButton, QToolButton)):
                watched.setCursor(Qt.CursorShape.PointingHandCursor)
            if isinstance(watched, (QPushButton, QToolButton)) and not watched.property("hoverTrackingInstalled"):
                watched.setProperty("hoverTrackingInstalled", True)
                watched.toggled.connect(self._toggle_hover)
        if isinstance(watched, (QPushButton, QToolButton)) and isValid(watched):
            if watched.property("hoverSuppressed"):
                if kind in (QEvent.Type.Leave, QEvent.Type.Hide):
                    watched.setProperty("hoverSuppressed", False)
                    watched.update()
                elif kind in (QEvent.Type.Enter, QEvent.Type.HoverEnter, QEvent.Type.HoverMove,
                              QEvent.Type.MouseMove, QEvent.Type.MouseButtonPress, QEvent.Type.MouseButtonRelease):
                    watched.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
        return False

    def _toggle_hover(self, checked):
        button = self.sender()
        if not isinstance(button, (QPushButton, QToolButton)) or not isValid(button):
            return
        if checked:
            if button.property("hoverSuppressed"):
                button.setProperty("hoverSuppressed", False)
                # A ativação ocorreu antes de o mouse sair do controle.
                button.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, True)
                button.update()
        elif button.isCheckable() and button.underMouse():
            button.setProperty("hoverSuppressed", True)
            button.setAttribute(Qt.WidgetAttribute.WA_UnderMouse, False)
            button.update()


def install_hand_cursor_filter(app):
    """Um único filtro para toda a vida da aplicação, não um por janela."""
    cursor_filter = getattr(app, "_hand_cursor_filter", None)
    if cursor_filter is None or not isValid(cursor_filter):
        cursor_filter = HandCursorFilter(app)
        app._hand_cursor_filter = cursor_filter
        app.installEventFilter(cursor_filter)
    return cursor_filter


class ContentTabBar(QTabBar):
    """Mantém os rótulos legíveis em todas as abas de conteúdo."""

    def tabSizeHint(self, index: int):
        size = super().tabSizeHint(index)
        # A aba ativa usa negrito. Medir apenas a fonte normal faz o rótulo
        # selecionado avançar sobre as bordas e cortar o primeiro/último caractere.
        selected_font = self.font()
        selected_font.setBold(True)
        selected_text_width = QFontMetrics(selected_font).horizontalAdvance(
            self.tabText(index)
        )
        required_width = selected_text_width + 36
        size.setWidth(max(size.width(), required_width))
        return size

    def minimumTabSizeHint(self, index: int):
        # Sem isto, o QTabBar pode escolher seu mínimo interno e truncar o
        # primeiro e o último caracteres, mesmo com a largura preferida maior.
        return self.tabSizeHint(index)


class AboutTextBrowser(QTextBrowser):
    """Mantém o cursor de seleção no texto e a mãozinha nos links."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._social_icons = set()
        self._social_icon_scale = None

    def loadResource(self, resource_type, url):
        if resource_type == QTextDocument.ResourceType.ImageResource.value and url.scheme() == "about-icon":
            self._social_icons.add(url)
            return self._render_social_icon(url, self.devicePixelRatioF())
        return super().loadResource(resource_type, url)

    @staticmethod
    def _render_social_icon(url, scale):
        svg = QSvgRenderer(QByteArray.fromBase64(url.path().encode("ascii")))
        icon = QPixmap(ceil(_SOCIAL_ICON_WIDTH * scale), ceil(_SOCIAL_ICON_HEIGHT * scale))
        icon.fill(Qt.GlobalColor.transparent)
        painter = QPainter(icon)
        svg.render(painter, QRectF(icon.rect()))
        painter.end()
        icon.setDevicePixelRatio(scale)
        return icon

    def paintEvent(self, event):
        # O documento guarda as imagens carregadas, inclusive após trocar de monitor.
        scale = self.devicePixelRatioF()
        if scale != self._social_icon_scale:
            self._social_icon_scale = scale
            for url in self._social_icons:
                self.document().addResource(QTextDocument.ResourceType.ImageResource, url,
                                            self._render_social_icon(url, scale))
        super().paintEvent(event)

    def mouseMoveEvent(self, event):
        super().mouseMoveEvent(event)
        over_link = (not event.buttons() & Qt.MouseButton.LeftButton
                     and self.anchorAt(event.position().toPoint()))
        self.viewport().setCursor(
            Qt.CursorShape.PointingHandCursor if over_link else Qt.CursorShape.IBeamCursor
        )


def _criar_seta_scrollbar(direcao: str, cor: str, nome_arquivo: str) -> str:
    caminho = os.path.join(tempfile.gettempdir(), nome_arquivo).replace(os.sep, '/')
    if os.path.exists(caminho):
        return caminho
    img = QImage(10, 10, QImage.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    painter = QPainter(img)
    draw_theme_arrow(painter, direcao, cor, QRectF(0, 0, 10, 10))
    painter.end()
    img.save(caminho, "PNG")
    return caminho


def _criar_seta_campo(direcao: str, cor: str, nome_arquivo: str) -> str:
    caminho = os.path.join(tempfile.gettempdir(), nome_arquivo).replace(os.sep, '/')
    if os.path.exists(caminho):
        return caminho
    img = QImage(10, 10, QImage.Format_ARGB32)
    img.fill(QColor(0, 0, 0, 0))
    painter = QPainter(img)
    draw_theme_chevron(painter, direcao, cor, QRectF(0, 0, 10, 10))
    painter.end()
    img.save(caminho, "PNG")
    return caminho


def _criar_icone_check(cor: str, nome_arquivo: str, cor_borda: str = None) -> str:
    caminho = os.path.join(tempfile.gettempdir(), nome_arquivo).replace(os.sep, '/')
    if os.path.exists(caminho):
        return caminho

    cor_check = html.escape(cor, quote=True)
    elementos = []
    if cor_borda:
        elementos.append(
            '<path d="M 2 7 L 5 11 L 12 3" fill="none" '
            f'stroke="{html.escape(cor_borda, quote=True)}" stroke-width="4" '
            'stroke-linecap="round" stroke-linejoin="round"/>'
        )
    elementos.append(
        '<path d="M 2 7 L 5 11 L 12 3" fill="none" '
        f'stroke="{cor_check}" stroke-width="2" '
        'stroke-linecap="round" stroke-linejoin="round"/>'
    )
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<svg xmlns="http://www.w3.org/2000/svg" width="14" height="14" '
        'viewBox="0 0 14 14">'
        f'{"".join(elementos)}'
        '</svg>'
    ).encode("utf-8")
    arquivo = QSaveFile(caminho)
    if not arquivo.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(f"Não foi possível criar o ícone vetorial: {caminho}")
    if arquivo.write(svg) != len(svg) or not arquivo.commit():
        arquivo.cancelWriting()
        raise OSError(f"Não foi possível salvar o ícone vetorial: {caminho}")
    return caminho


def _criar_icone_radio(cor_anel: str, nome_arquivo: str,
                       cor_centro: str = None) -> str:
    """Cria o indicador circular compartilhado pelos botões de opção."""
    caminho = os.path.join(tempfile.gettempdir(), nome_arquivo).replace(os.sep, '/')
    if os.path.exists(caminho):
        return caminho
    anel = html.escape(cor_anel, quote=True)
    centro = (f'<circle cx="10" cy="10" r="4" fill="{html.escape(cor_centro, quote=True)}"/>'
              if cor_centro else "")
    svg = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20" '
        'viewBox="0 0 20 20">'
        f'<circle cx="10" cy="10" r="8.3" fill="none" stroke="{anel}" '
        'stroke-width="1.8"/>'
        f'{centro}</svg>'
    ).encode("utf-8")
    arquivo = QSaveFile(caminho)
    if not arquivo.open(QIODevice.OpenModeFlag.WriteOnly):
        raise OSError(f"Não foi possível criar o indicador circular: {caminho}")
    if arquivo.write(svg) != len(svg) or not arquivo.commit():
        arquivo.cancelWriting()
        raise OSError(f"Não foi possível salvar o indicador circular: {caminho}")
    return caminho


@lru_cache(maxsize=3)
def _theme_qss(theme_name: str):
    """Gera os estilos e recursos estáticos uma vez por tema completo."""
    is_dark = theme_name != "claro"
    cobalt = theme_name == "cobalto"
    with theme_update_scope(theme_name):
        bg_color = "#080c12" if cobalt else "#1e1e1e" if is_dark else "#f7f3ea"
        text_color = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        btn_border = "#202a3b" if cobalt else "#665a43" if is_dark else "#e5d9c7"
        accent_color = "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc"
        accent_text_color = "#080c12" if cobalt else "#1e1e1e" if is_dark else "#ffffff"

        menu_bg = "#101826" if cobalt else "#2d2d30" if is_dark else "#f7f3e8"
        theme_suffix = "cobalto" if cobalt else "escuro" if is_dark else "claro"
        checkbox_palette = obter_paleta_checkbox(is_dark)
        check_color = checkbox_palette["check"]
        img_menu_check = _criar_icone_check(
            check_color,
            f"ds_check_menu_v3_{theme_suffix}.svg",
            cor_borda=checkbox_palette["menu_outline"],
        )
        radio_unchecked_color = (
            "#8190a4" if cobalt else "#9a9a9a" if is_dark else "#8a8177"
        )
        radio_disabled_color = (
            "#526071" if cobalt else "#626262" if is_dark else "#b3a79a"
        )
        radio_unchecked = _criar_icone_radio(
            radio_unchecked_color, f"ds_radio_unchecked_v1_{theme_suffix}.svg")
        radio_checked = _criar_icone_radio(
            accent_color, f"ds_radio_checked_v1_{theme_suffix}.svg", accent_color)
        radio_hover = _criar_icone_radio(
            accent_color, f"ds_radio_hover_v1_{theme_suffix}.svg")
        extract_unchecked_highlight = _criar_icone_radio(
            accent_text_color, f"ds_extract_radio_unchecked_highlight_v1_{theme_suffix}.svg")
        extract_checked_highlight = _criar_icone_radio(
            accent_text_color, f"ds_extract_radio_checked_highlight_v1_{theme_suffix}.svg",
            accent_text_color)
        radio_disabled = _criar_icone_radio(
            radio_disabled_color, f"ds_radio_disabled_v1_{theme_suffix}.svg")
        radio_disabled_checked = _criar_icone_radio(
            radio_disabled_color, f"ds_radio_disabled_checked_v1_{theme_suffix}.svg",
            radio_disabled_color)
        radio_css = f"""
            QRadioButton {{ spacing: 10px; }}
            QRadioButton::indicator {{
                width: 20px;
                height: 20px;
                border: none;
                background: transparent;
                image: url("{radio_unchecked}");
            }}
            QRadioButton::indicator:unchecked:hover {{ image: url("{radio_hover}"); }}
            QRadioButton::indicator:checked {{ image: url("{radio_checked}"); }}
            QRadioButton::indicator:disabled {{ image: url("{radio_disabled}"); }}
            QRadioButton::indicator:checked:disabled {{ image: url("{radio_disabled_checked}"); }}
        """
        checkbox_css = f"""
            QCheckBox {{ spacing: 10px; }}
            QCheckBox::indicator,
            QTableView::indicator,
            QListView::indicator,
            QTreeView::indicator {{
                width: 20px;
                height: 20px;
                background: transparent;
                border: none;
                image: url("{radio_unchecked}");
            }}
            QCheckBox::indicator:unchecked:hover,
            QTableView::indicator:unchecked:hover,
            QListView::indicator:unchecked:hover,
            QTreeView::indicator:unchecked:hover {{ image: url("{radio_hover}"); }}
            QCheckBox::indicator:checked,
            QTableView::indicator:checked,
            QListView::indicator:checked,
            QTreeView::indicator:checked {{
                image: url("{radio_checked}");
            }}
            QCheckBox::indicator:indeterminate,
            QTableView::indicator:indeterminate,
            QListView::indicator:indeterminate,
            QTreeView::indicator:indeterminate {{
                image: url("{radio_hover}");
            }}
            QCheckBox::indicator:disabled,
            QTableView::indicator:disabled,
            QListView::indicator:disabled,
            QTreeView::indicator:disabled {{
                image: url("{radio_disabled}");
            }}
            QCheckBox::indicator:checked:disabled,
            QTableView::indicator:checked:disabled,
            QListView::indicator:checked:disabled,
            QTreeView::indicator:checked:disabled {{ image: url("{radio_disabled_checked}"); }}
            QTreeWidget#extractContentsTree::indicator,
            QListWidget#batchRemovalFiles::indicator {{
                width: 14px;
                height: 14px;
            }}
            QTreeWidget#extractContentsTree::indicator:unchecked:selected {{
                image: url("{extract_unchecked_highlight}");
            }}
            QTreeWidget#extractContentsTree::indicator:checked:selected {{
                image: url("{extract_checked_highlight}");
            }}
        """
        css_menu = f"""
            QMenu {{ background-color: {menu_bg}; color: {text_color}; border: 1px solid {btn_border}; padding: 4px; }}
            QMenu::item {{ padding: 6px 28px 6px 8px; border-radius: 4px; color: {text_color}; }}
            QMenu::item:selected {{ background-color: {accent_color}; color: {accent_text_color}; }}
            QMenu::separator {{ height: 1px; background: {btn_border}; margin: 4px 8px; }}
            QMenu::indicator {{
                width: 14px;
                height: 14px;
                margin-left: 4px;
                background-color: transparent;
                border: 1px solid transparent;
            }}
            QMenu::indicator:checked {{
                background-color: transparent;
                border: 1px solid transparent;
                image: url("{img_menu_check}");
            }}
        """
        sufixo = "cobalto" if cobalt else "escuro" if is_dark else "claro"
        cor_seta = "#9aa8ba" if cobalt else "#beb18f" if is_dark else "#786b5c"
        setas = {d: _criar_seta_scrollbar(d, cor_seta, f"ds_seta_{d}_{sufixo}.png") for d in ["up", "down", "left", "right"]}
        setas_campos = {d: _criar_seta_campo(d, text_color, f"ds_chevron_{d}_{sufixo}.png")
                        for d in ("up", "down")}
        sb_track = "#080c12" if cobalt else "#252526" if is_dark else "#f7f3ea"
        sb_handle = "#334155" if cobalt else "#5a5a5a" if is_dark else "#cdbda9"
        sb_hover = "#22c55e" if cobalt else "#787878" if is_dark else "#b9a486"

        # Mantém a geometria dos controles Qt e integra as setas ao trilho.
        scroll_css = f"""
            QAbstractScrollArea::corner {{ background: {sb_track}; }}
            QScrollBar:vertical {{ background: {sb_track}; border: 1px solid {sb_track}; width: 14px; margin: 14px 0; }}
            QScrollBar::handle:vertical {{ background: {sb_handle}; border-radius: 6px; min-height: 25px; }}
            QScrollBar::handle:vertical:hover {{ background: {sb_hover}; }}
            QScrollBar::sub-line:vertical {{ background: {sb_track}; border: 1px solid {sb_track}; height: 14px; subcontrol-position: top; subcontrol-origin: margin; }}
            QScrollBar::add-line:vertical {{ background: {sb_track}; border: 1px solid {sb_track}; height: 14px; subcontrol-position: bottom; subcontrol-origin: margin; }}
            QScrollBar::up-arrow:vertical {{ image: url("{setas['up']}"); }}
            QScrollBar::down-arrow:vertical {{ image: url("{setas['down']}"); }}
            QScrollBar:horizontal {{ background: {sb_track}; border: 1px solid {sb_track}; height: 14px; margin: 0 14px; }}
            QScrollBar::handle:horizontal {{ background: {sb_handle}; border-radius: 6px; min-width: 25px; }}
            QScrollBar::handle:horizontal:hover {{ background: {sb_hover}; }}
            QScrollBar::sub-line:horizontal {{ background: {sb_track}; border: 1px solid {sb_track}; width: 14px; subcontrol-position: left; subcontrol-origin: margin; }}
            QScrollBar::add-line:horizontal {{ background: {sb_track}; border: 1px solid {sb_track}; width: 14px; subcontrol-position: right; subcontrol-origin: margin; }}
            QScrollBar::left-arrow:horizontal {{ image: url("{setas['left']}"); }}
            QScrollBar::right-arrow:horizontal {{ image: url("{setas['right']}"); }}
        """

        spin_pressed_bg = QColor(bg_color).darker(118).name()
        spin_css = f"""
            QSpinBox, QDoubleSpinBox, QDateTimeEdit {{
                background: {bg_color};
                color: {text_color};
                border: 1px solid {btn_border};
                border-radius: 4px;
                padding: 5px;
                min-height: 20px;
            }}
            QSpinBox:focus, QDoubleSpinBox:focus, QDateTimeEdit:focus {{
                border-color: {accent_color};
            }}
            QAbstractSpinBox::up-button {{
                background: {bg_color};
                border-left: 1px solid {btn_border};
                border-bottom: 1px solid {btn_border};
                border-top-right-radius: 4px;
                width: 24px;
            }}
            QAbstractSpinBox::down-button {{
                background: {bg_color};
                border-left: 1px solid {btn_border};
                border-top: 1px solid {btn_border};
                border-bottom-right-radius: 4px;
                width: 24px;
            }}
            QAbstractSpinBox::up-button:pressed, QAbstractSpinBox::down-button:pressed {{
                background: {spin_pressed_bg};
            }}
            QAbstractSpinBox::up-arrow {{ image: url("{setas_campos['up']}"); width: 10px; height: 10px; }}
            QAbstractSpinBox::down-arrow {{ image: url("{setas_campos['down']}"); width: 10px; height: 10px; }}
            QAbstractSpinBox::up-arrow:pressed, QAbstractSpinBox::down-arrow:pressed {{
                position: relative;
                top: 1px;
            }}
        """
        combo_css = f"""
            QComboBox {{
                background: {bg_color};
                color: {text_color};
                border: 1px solid {btn_border};
                border-radius: 4px;
                padding: 5px;
                min-height: 20px;
            }}
            QComboBox:focus {{ border-color: {accent_color}; }}
            QComboBox::drop-down {{
                subcontrol-origin: padding;
                subcontrol-position: top right;
                width: 24px;
                background: {bg_color};
                border: none;
                border-left: 1px solid {btn_border};
                border-top-right-radius: 4px;
                border-bottom-right-radius: 4px;
            }}
            QComboBox::down-arrow {{
                image: url("{setas_campos['down']}");
                width: 10px;
                height: 10px;
            }}
        """

        btn_global_css = obter_estilo_botoes_global(is_dark)
        tabs_css = obter_estilo_abas(is_dark)
        tooltip_css = f"""
            QToolTip {{
                background-color: {menu_bg};
                color: {text_color};
                border: 1px solid {btn_border};
                padding: 1px 2px;
            }}
        """
        dialog_css = """
            QDialog, QMessageBox {
                background-color: #101826;
                color: #9aa8ba;
            }
            QMessageBox QLabel, QMessageBox QCheckBox {
                color: #9aa8ba;
                background: transparent;
            }
        """ if cobalt else ""

        # As análises são janelas independentes e já não herdam o QSS da
        # principal. As setas dos spinboxes precisam do tema na aplicação.
        # Mantém o QSS local da principal e não globaliza os combos.
        inherited_analysis_css = combo_css + css_menu + checkbox_css + radio_css
        return (css_menu, scroll_css + obter_estilo_pressao_botao("QPushButton", "QToolButton") + spin_css,
                spin_css + inherited_analysis_css
                + btn_global_css + tabs_css + tooltip_css + dialog_css, tooltip_css,
                inherited_analysis_css)


def analysis_inherited_theme_qss(theme_name: str) -> str:
    """Restore common control styles locally on independent analysis windows."""
    return _theme_qss(theme_name)[4]


class ResultLabel(QLabel):
    MENSAGENS_MARCA_DAGUA = (
        "Aguardando arquivos...", "Waiting for files...", "Esperando archivos...",
        "Arquivos carregados. Pronto para análise.", "Files loaded. Ready for analysis.",
        "Archivos cargados. Listo para análisis.",
    )

    def __init__(self, text: str = "", parent=None):
        super().__init__(text, parent)
        self.is_dark = True
        self._aplicar_estilo(text)

    def set_theme(self, is_dark: bool):
        self.is_dark = is_dark
        self._aplicar_estilo(self.text())

    def setText(self, text: str):
        self._aplicar_estilo(text)
        super().setText(text)

    def _aplicar_estilo(self, text: str):
        # Mantém o painel central visível contra o fundo da tela, no mesmo
        # tom dos cartões de arquivo.
        cobalt = self.is_dark and tema_cobalto_ativo()
        bg_color = "#101826" if cobalt else "#222223" if self.is_dark else "#fffdf8"
        text_color_normal = "#9aa8ba" if cobalt else "#e7d9b8" if self.is_dark else "#443b32"
        text_color_watermark = (
            "rgba(100, 116, 139, 128)" if cobalt
            else "rgba(113, 101, 77, 128)" if self.is_dark
            else "rgba(212, 198, 179, 128)"
        )
        if text in self.MENSAGENS_MARCA_DAGUA:
            self.setAlignment(Qt.AlignCenter)
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Expanding)
            self.setTextInteractionFlags(Qt.TextInteractionFlag.NoTextInteraction)
            self.setStyleSheet(f"""
                background-color: {bg_color}; padding: 18px;
                font-size: 26px; font-weight: bold;
                color: {text_color_watermark};
            """)
        else:
            self.setAlignment(Qt.AlignLeft | Qt.AlignTop)
            self.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Preferred)
            self.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse |
                Qt.TextInteractionFlag.TextSelectableByKeyboard
            )
            self.setStyleSheet(f"""
                background-color: {bg_color}; border-radius: 8px; padding: 15px;
                font-size: 14px; font-family: Consolas, monospace; color: {text_color_normal};
            """)


class OperationStatusLabel(QLabel):
    """Rótulo de progresso com cor consistente para todas as etapas."""

    def __init__(self, text: str = "", parent=None):
        super().__init__(parent)
        self.is_dark = True
        self.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.setText(text)

    def set_theme(self, is_dark: bool) -> None:
        self.is_dark = is_dark
        self._aplicar_estilo(self.text())

    def setText(self, text: str) -> None:
        super().setText(text)
        self._aplicar_estilo(text)
        # O texto de espera não acrescenta informação; a barra vazia já
        # comunica o estado ocioso. As etapas reais continuam visíveis.
        self.setVisible(text != tr("status_operacao"))

    def _aplicar_estilo(self, text: str) -> None:
        cobalt = self.is_dark and tema_cobalto_ativo()
        color = "#9aa8ba" if cobalt else "#beb18f" if self.is_dark else "#625d56"
        self.setStyleSheet(f"color: {color};")


class MainWindow(QMainWindow):
    idioma_changed = Signal(str)
    event_log_changed = Signal(str)
    theme_changed = Signal(bool)
    LOG_SEPARATOR = "###############################################"

    def __init__(self):
        super().__init__()
        self._sync_action_watched = {}
        self._sync_action_update_pending = False
        carregar_idioma_salvo()
        self.setWindowTitle("DublaSync")
        self.resize(900, 750)
        self.setMinimumSize(700, 400)
        self.is_dark = True
        self.theme_name = "escuro"
        self._applied_theme = None
        self._info_page_keys = {}
        self._info_html_cache = {}
        # A sensibilidade escolhida continua disponível nas próximas execuções,
        # até que o usuário a altere ou restaure as configurações.
        settings = QSettings("Vicio", "DublaSync")
        try:
            saved_variation = float(settings.value(
                "segmented_min_variation_seconds",
                DEFAULT_VARIATION_MS / 1000.0,
            ))
        except (TypeError, ValueError):
            saved_variation = DEFAULT_VARIATION_MS / 1000.0
        saved_unit = str(settings.value("segmented_variation_unit", "ms") or "ms")
        self._temporal_min_variation_seconds = clamp_variation_seconds(saved_variation)
        self._temporal_variation_unit = saved_unit if saved_unit in {"ms", "s"} else "ms"
        self._temporal_min_negative_variation_seconds = clamp_negative_variation_seconds(settings.value(
            "segmented_min_negative_variation_seconds", DEFAULT_NEGATIVE_VARIATION_MS / 1000.0))
        saved_negative_unit = str(settings.value("segmented_negative_variation_unit", "ms") or "ms")
        self._temporal_negative_variation_unit = saved_negative_unit if saved_negative_unit in {"ms", "s"} else "ms"

        self._segmented_min_variation_seconds = segmented_threshold.clamp_variation_seconds(settings.value(
            "breaks_min_variation_seconds", segmented_threshold.DEFAULT_VARIATION_MS / 1000.0))
        self._segmented_min_negative_variation_seconds = segmented_threshold.clamp_negative_variation_seconds(settings.value(
            "breaks_min_negative_variation_seconds", segmented_threshold.DEFAULT_NEGATIVE_VARIATION_MS / 1000.0))
        saved_unit = str(settings.value("breaks_variation_unit", "ms") or "ms")
        self._segmented_variation_unit = saved_unit if saved_unit in {"ms", "s"} else "ms"
        saved_negative_unit = str(settings.value("breaks_negative_variation_unit", "ms") or "ms")
        self._segmented_negative_variation_unit = saved_negative_unit if saved_negative_unit in {"ms", "s"} else "ms"

        # Cursor interativo para todos os botões da aplicação
        app_inst = QApplication.instance()
        if app_inst:
            self._cursor_filter = install_hand_cursor_filter(app_inst)
            install_activity_scrollbars(app_inst)

        central_widget = QWidget()
        self.setCentralWidget(central_widget)
        main_layout = QVBoxLayout(central_widget)

        header = QHBoxLayout()
        self.title_label = QLabel("DublaSync")
        self.title_label.setStyleSheet("font-size: 24px; font-weight: bold; color: #007acc;")
        self.version_label = QLabel(tr("version_lbl"))
        self.version_label.setStyleSheet("color: #666; font-size: 12px;")
        self.btn_config = QPushButton(tr("btn_config"), self)
        self.btn_config.hide()
        header.addWidget(self.title_label)
        header.addWidget(self.version_label)
        header.addStretch()
        main_layout.addLayout(header)

        self._setup_theme_menu()

        self.tabs = QTabWidget()
        self.tabs.setTabBar(ContentTabBar(self.tabs))
        self.tabs.tabBar().setDrawBase(False)
        self.tabs.tabBar().setCursor(Qt.CursorShape.ArrowCursor)
        # Durante um arraste externo, a barra precisa receber os eventos para
        # poder trocar de aba antes de o arquivo ser solto no destino final.
        self.tabs.tabBar().setAcceptDrops(True)
        self.tab_sync, self.tab_batch, self.tab_extract, self.tab_lipsync, self.tab_log = (
            QWidget(), BatchSyncTab(self.is_dark), ExtractionTab(self.is_dark), QWidget(), QWidget()
        )
        self.tab_config, self.tab_about = QWidget(), QWidget()
        self.tab_help = QWidget()
        self.help_center = None
        help_layout = QVBoxLayout(self.tab_help)
        help_layout.setContentsMargins(0, 0, 0, 0)
        self.tabs.addTab(self.tab_sync, tr("tab_sync"))
        self.tabs.addTab(self.tab_batch, tr("tab_batch"))
        self.tabs.addTab(self.tab_extract, tr("tab_extract"))
        self.tabs.addTab(self.tab_lipsync, tr("tab_lipsync"))
        self.tabs.addTab(self.tab_log, tr("tab_log"))
        self._config_tab_index = self.tabs.addTab(self.tab_config, tr("btn_config"))
        self.tabs.addTab(self.tab_about, tr("tab_about"))
        help_icon = project_action_icon("circle-help", "#e7d9b8", "#e7d9b8", size=16)
        self.tabs.addTab(self.tab_help, help_icon, tr("tab_help"))
        self.tabs.currentChanged.connect(self._atualizar_aba_ativa)
        self.tabs.tabBar().installEventFilter(self)
        main_layout.addWidget(self.tabs)

        self._setup_sync_tab()
        self._setup_lipsync_tab()
        self._setup_log_tab()
        self._setup_about_tab()
        settings_layout = QVBoxLayout(self.tab_config)
        settings_layout.setContentsMargins(0, 0, 0, 0)
        self.settings_page = SettingsTab(self, self.tab_config)
        self.settings_page.close_ready.connect(self.close)
        settings_layout.addWidget(self.settings_page)
        self.tab_batch.open_output_folder_requested.connect(
            self._abrir_pasta_saida_lote
        )
        self.contextual_help = MainWindowHelp(self)
        install_half_screen_resize(self)

    def _setup_theme_menu(self):
        menu = QMenu(self)
        self.menu_tema = menu.addMenu(tr("menu_tema"))
        self.action_claro = QAction(tr("menu_tema_claro"), self, checkable=True)
        self.action_escuro = QAction(tr("menu_tema_escuro"), self, checkable=True)
        self.action_cobalto = QAction(tr("menu_tema_cobalto"), self, checkable=True)
        self._grupo_tema = QActionGroup(self, exclusive=True)
        self._grupo_tema.addAction(self.action_claro)
        self._grupo_tema.addAction(self.action_escuro)
        self._grupo_tema.addAction(self.action_cobalto)
        self.action_claro.triggered.connect(self.aplicar_tema_claro)
        self.action_escuro.triggered.connect(self.aplicar_tema_escuro)
        self.action_cobalto.triggered.connect(self.aplicar_tema_cobalto)
        self.menu_tema.addAction(self.action_claro)
        self.menu_tema.addAction(self.action_escuro)
        self.menu_tema.addAction(self.action_cobalto)

        self.menu_idioma = menu.addMenu(tr("menu_idioma"))
        self._grupo_idioma = QActionGroup(self, exclusive=True)
        self._actions_idioma = {}
        for codigo, nome in IDIOMAS.items():
            action = QAction(nome, self, checkable=True)
            self._grupo_idioma.addAction(action)
            action.triggered.connect(lambda checked, c=codigo: self.aplicar_idioma(c))
            self.menu_idioma.addAction(action)
            self._actions_idioma[codigo] = action

        self.menu_pasta_saida = menu.addMenu(tr("menu_output_folder"))
        # QMenu não mostra os tooltips de suas ações por padrão.
        self.menu_pasta_saida.setToolTipsVisible(True)
        self.menu_pasta_saida.aboutToShow.connect(self._atualizar_menu_pasta_saida)
        self.action_pasta_origem = QAction(
            tr("output_folder_use_source"), self, checkable=True
        )
        self.action_pasta_personalizada = QAction(
            tr("output_folder_choose_custom"), self, checkable=True
        )
        self._grupo_pasta_saida = QActionGroup(self, exclusive=True)
        self._grupo_pasta_saida.addAction(self.action_pasta_origem)
        self._grupo_pasta_saida.addAction(self.action_pasta_personalizada)
        self.action_pasta_origem.triggered.connect(self._usar_pasta_de_origem)
        self.action_pasta_personalizada.triggered.connect(
            self._escolher_pasta_saida
        )
        self.menu_pasta_saida.addAction(self.action_pasta_origem)
        self.menu_pasta_saida.addAction(self.action_pasta_personalizada)
        self.menu_pasta_saida.addSeparator()
        self.action_abrir_pasta_saida = QAction(
            tr("output_folder_open"), self
        )
        self.action_abrir_pasta_saida.triggered.connect(
            self._abrir_pasta_saida
        )
        self.menu_pasta_saida.addAction(self.action_abrir_pasta_saida)
        self._atualizar_menu_pasta_saida()

        self.action_player_video = QAction(mpv_text("menu"), self)
        self.action_player_video.triggered.connect(self._configurar_player_video)
        menu.addAction(self.action_player_video)

        menu.addSeparator()
        self.menu_variacao_minima = menu.addMenu(tr("variation_minimum_menu"))
        self.menu_variacao_minima.setToolTipsVisible(True)
        self.action_limite_analise_temporal = QAction(self)
        self.action_limite_analise_temporal.triggered.connect(
            self._configurar_limite_analise_temporal
        )
        self.menu_variacao_minima.addAction(self.action_limite_analise_temporal)
        self._atualizar_acao_limite_analise_temporal()
        self.action_limite_analise_segmentada = QAction(self)
        self.action_limite_analise_segmentada.triggered.connect(self._configurar_limite_analise_segmentada)
        self.menu_variacao_minima.addAction(self.action_limite_analise_segmentada)
        self._atualizar_acao_limite_analise_segmentada()
        self.action_analise_completa = QAction(
            tr("complete_analysis_option"), self, checkable=True
        )
        self.action_analise_completa.setToolTip(tr("complete_analysis_tip"))
        self.action_analise_completa.setChecked(
            QSettings("Vicio", "DublaSync").value("complete_analysis", False, type=bool)
        )
        self.action_analise_completa.toggled.connect(self._salvar_analise_completa)
        menu.setToolTipsVisible(True)
        menu.addAction(self.action_analise_completa)
        menu.addSeparator()
        self.action_redefinir_configuracoes = QAction(
            tr("reset_settings_action"), self
        )
        self.action_redefinir_configuracoes.triggered.connect(
            self._confirmar_redefinicao_configuracoes
        )

        tema_salvo = QSettings("Vicio", "DublaSync").value("tema", "escuro")
        self.action_escuro.setChecked(tema_salvo == "escuro")
        self.action_claro.setChecked(tema_salvo == "claro")
        self.action_cobalto.setChecked(tema_salvo == "cobalto")

        idioma_atual = get_idioma()
        for c, a in self._actions_idioma.items():
            a.setChecked(c == idioma_atual)

        self.menu_config = menu
        self.btn_config.setMenu(menu)

    def _configurar_player_video(self):
        self.tabs.setCurrentWidget(self.tab_config)
        self.settings_page.player.backend.setFocus()

    def _salvar_analise_completa(self, enabled: bool) -> None:
        QSettings("Vicio", "DublaSync").setValue("complete_analysis", enabled)

    def analise_completa_habilitada(self) -> bool:
        return self.action_analise_completa.isChecked()

    @staticmethod
    def _limpar_configuracoes_selecionadas(
        settings: QSettings, selected: set[str],
    ) -> None:
        """Remove apenas os grupos marcados, preservando os demais e o FFmpeg."""
        for option in selected:
            for key in RESET_SETTINGS_GROUPS.get(option, ()):
                settings.remove(key)
        settings.sync()

    def _confirmar_redefinicao_configuracoes(self):
        dialog = ResetSettingsDialog(self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        self._redefinir_configuracoes_selecionadas(dialog.selected_options())

    def _redefinir_configuracoes_selecionadas(self, selected: set[str]) -> None:
        if not selected:
            return
        settings = QSettings("Vicio", "DublaSync")
        self._limpar_configuracoes_selecionadas(settings, selected)

        # Atualiza somente as opções escolhidas na sessão atual.
        if "preferences" in selected:
            self.action_analise_completa.setChecked(False)
        if "analysis" in selected:
            self._temporal_min_variation_seconds = DEFAULT_VARIATION_MS / 1000.0
            self._temporal_variation_unit = "ms"
            self._temporal_min_negative_variation_seconds = DEFAULT_NEGATIVE_VARIATION_MS / 1000.0
            self._temporal_negative_variation_unit = "ms"
            self._atualizar_acao_limite_analise_temporal()
        if "segmented_analysis" in selected:
            self._segmented_min_variation_seconds = segmented_threshold.DEFAULT_VARIATION_MS / 1000.0
            self._segmented_variation_unit = "ms"
            self._segmented_min_negative_variation_seconds = segmented_threshold.DEFAULT_NEGATIVE_VARIATION_MS / 1000.0
            self._segmented_negative_variation_unit = "ms"
            self._atualizar_acao_limite_analise_segmentada()
        if "theme" in selected:
            self.aplicar_tema_escuro()
        if "output_folder" in selected:
            self._atualizar_menu_pasta_saida()
        controller = getattr(self, "controller", None)
        if "mkvtoolnix" in selected and controller is not None:
            action = getattr(controller, "action_mkvtoolnix", None)
            if action is not None:
                was_blocked = action.blockSignals(True)
                action.setChecked(False)
                action.blockSignals(was_blocked)
        if "language" in selected:
            carregar_idioma_salvo()
            for codigo, action in self._actions_idioma.items():
                action.setChecked(codigo == get_idioma())
            self.retraduzir()
            self.idioma_changed.emit(get_idioma())
        if "logs" in selected:
            try:
                if controller is not None:
                    controller.limpar_logs()
                else:
                    self.set_event_log_content("")
                    self.console_text.clear()
            except OSError as error:
                message = QMessageBox(self)
                if controller is not None:
                    controller._estilizar_msgbox(message, "erro")
                else:
                    message.setIcon(QMessageBox.Icon.Critical)
                message.setWindowTitle(tr("reset_settings_title"))
                message.setText(tr("reset_settings_logs_error").format(erro=error))
                message.addButton(tr("btn_fechar"), QMessageBox.ButtonRole.AcceptRole)
                message.exec()
        self.settings_page.refresh_after_reset(selected)

    def _atualizar_menu_pasta_saida(self):
        caminho = configured_output_directory()
        usa_personalizada = bool(caminho)
        self.action_pasta_personalizada.setChecked(usa_personalizada)
        self.action_pasta_origem.setChecked(not usa_personalizada)
        # O caminho permanece acessível sem ocupar uma linha inteira do menu.
        self.action_pasta_personalizada.setToolTip(
            caminho if usa_personalizada else ""
        )
        if usa_personalizada:
            self.action_pasta_origem.setToolTip("")
        else:
            controller = getattr(self, "controller", None)
            dubbed_path = getattr(controller, "dubbed_path", None)
            guide_path = getattr(controller, "guide_path", None)
            audio_folder = (
                str(sync_output_directory(os.path.dirname(os.path.abspath(dubbed_path)), create=False))
                if dubbed_path else ""
            )
            video_folder = (
                str(sync_output_directory(os.path.dirname(os.path.abspath(guide_path)), create=False))
                if guide_path else ""
            )
            if audio_folder and video_folder and audio_folder != video_folder:
                tooltip = "\n".join((
                    tr("output_folder_tooltip_audio").format(path=audio_folder),
                    tr("output_folder_tooltip_video").format(path=video_folder),
                ))
            else:
                tooltip = audio_folder or video_folder
            self.action_pasta_origem.setToolTip(tooltip)
        self.action_abrir_pasta_saida.setEnabled(usa_personalizada)
        if hasattr(self, "settings_page"):
            self.settings_page.refresh_output()

    def _usar_pasta_de_origem(self):
        save_output_directory("")
        self._atualizar_menu_pasta_saida()

    def _escolher_pasta_saida(self):
        caminho_atual = configured_output_directory()
        caminho = QFileDialog.getExistingDirectory(
            self,
            tr("output_folder_dialog_title"),
            self._diretorio_inicial_pasta_saida(caminho_atual),
        )
        if not caminho:
            self._atualizar_menu_pasta_saida()
            return
        try:
            caminho_validado = validate_output_directory(caminho)
        except OutputDirectoryError as exc:
            QMessageBox.critical(
                self, tr("output_folder_error_title"), str(exc)
            )
            self._atualizar_menu_pasta_saida()
            return
        save_output_directory(str(caminho_validado))
        self._atualizar_menu_pasta_saida()

    @staticmethod
    def _diretorio_inicial_pasta_saida(caminho_salvo: str) -> str:
        """Define onde o seletor de pasta deve começar."""
        if caminho_salvo and os.path.isdir(caminho_salvo):
            return caminho_salvo
        desktop = QStandardPaths.writableLocation(
            QStandardPaths.StandardLocation.DesktopLocation
        )
        return desktop if desktop and os.path.isdir(desktop) else os.path.expanduser("~")

    def _abrir_pasta_saida(self):
        caminho = configured_output_directory()
        if not caminho:
            return
        try:
            caminho_validado = sync_output_directory_for("")
        except OutputDirectoryError as exc:
            QMessageBox.critical(
                self, tr("output_folder_error_title"), str(exc)
            )
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(caminho_validado))):
            QMessageBox.warning(
                self,
                tr("output_folder_error_title"),
                tr("output_folder_open_error").format(path=caminho_validado),
            )

    def _abrir_pasta_saida_lote(self, output_path: str):
        caminho = os.path.dirname(os.path.abspath(output_path))
        try:
            caminho_validado = validate_output_directory(caminho)
        except OutputDirectoryError as exc:
            QMessageBox.critical(
                self, tr("output_folder_error_title"), str(exc)
            )
            return
        if not QDesktopServices.openUrl(QUrl.fromLocalFile(str(caminho_validado))):
            QMessageBox.warning(
                self,
                tr("output_folder_error_title"),
                tr("output_folder_open_error").format(path=caminho_validado),
            )

    def limite_variacao_temporal_segundos(self) -> float:
        return clamp_variation_seconds(
            self._temporal_min_variation_seconds
        )

    def _atualizar_acao_limite_analise_temporal(self) -> None:
        separator = "," if get_idioma() in {"pt", "es"} else "."
        formatted = format_variation_limits(
            self._temporal_min_variation_seconds,
            self._temporal_min_negative_variation_seconds,
            separator,
        )
        self.action_limite_analise_temporal.setText(
            tr("temporal_limit_menu").format(valor=formatted)
        )

    def limite_variacao_negativa_temporal_segundos(self) -> float:
        return clamp_negative_variation_seconds(self._temporal_min_negative_variation_seconds)

    def _configurar_limite_analise_temporal(self) -> None:
        dialog = TemporalThresholdDialog(
            self._temporal_min_variation_seconds,
            self._temporal_variation_unit,
            self,
            self.is_dark,
            current_negative_seconds=self._temporal_min_negative_variation_seconds,
            current_negative_unit=self._temporal_negative_variation_unit,
        )
        if not dialog.exec():
            return
        self._salvar_limite_analise_temporal(dialog)

    def _salvar_limite_analise_temporal(self, dialog) -> None:
        self._temporal_min_variation_seconds = dialog.value_seconds()
        self._temporal_variation_unit = dialog.selected_unit()
        self._temporal_min_negative_variation_seconds = dialog.negative_value_seconds()
        self._temporal_negative_variation_unit = dialog.selected_negative_unit()
        settings = QSettings("Vicio", "DublaSync")
        settings.setValue(
            "segmented_min_variation_seconds",
            self._temporal_min_variation_seconds,
        )
        settings.setValue("segmented_variation_unit", self._temporal_variation_unit)
        settings.setValue("segmented_min_negative_variation_seconds", self._temporal_min_negative_variation_seconds)
        settings.setValue("segmented_negative_variation_unit", self._temporal_negative_variation_unit)
        settings.sync()
        self._atualizar_acao_limite_analise_temporal()

    def _atualizar_acao_limite_analise_segmentada(self) -> None:
        separator = "," if get_idioma() in {"pt", "es"} else "."
        formatted = segmented_threshold.format_variation_limits(
            self._segmented_min_variation_seconds,
            self._segmented_min_negative_variation_seconds,
            separator,
        )
        self.action_limite_analise_segmentada.setText(tr("segmented_limit_menu").format(valor=formatted))

    def _configurar_limite_analise_segmentada(self) -> None:
        dialog = SegmentedThresholdDialog(
            self._segmented_min_variation_seconds,
            self._segmented_variation_unit,
            self,
            self.is_dark,
            current_negative_seconds=self._segmented_min_negative_variation_seconds,
            current_negative_unit=self._segmented_negative_variation_unit,
        )
        if not dialog.exec():
            return
        self._salvar_limite_analise_segmentada(dialog)

    def _salvar_limite_analise_segmentada(self, dialog) -> None:
        self._segmented_min_variation_seconds = dialog.value_seconds()
        self._segmented_variation_unit = dialog.selected_unit()
        self._segmented_min_negative_variation_seconds = dialog.negative_value_seconds()
        self._segmented_negative_variation_unit = dialog.selected_negative_unit()
        settings = QSettings("Vicio", "DublaSync")
        settings.setValue("breaks_min_variation_seconds", self._segmented_min_variation_seconds)
        settings.setValue("breaks_variation_unit", self._segmented_variation_unit)
        settings.setValue("breaks_min_negative_variation_seconds", self._segmented_min_negative_variation_seconds)
        settings.setValue("breaks_negative_variation_unit", self._segmented_negative_variation_unit)
        settings.sync()
        self._atualizar_acao_limite_analise_segmentada()

    def eventFilter(self, watched, event):
        if (watched in self._sync_action_watched and
                event.type() in (QEvent.Type.Show, QEvent.Type.Hide,
                                 QEvent.Type.StyleChange, QEvent.Type.FontChange)):
            self._schedule_sync_action_labels()
        if hasattr(self, "lipsync_text") and watched in (self.lipsync_text, self.lipsync_text.viewport()):
            if event.type() == QEvent.Type.MouseButtonPress:
                self.lipsync_text.setFocus()
        if (
            event.type() == QEvent.Type.KeyPress
            and event.modifiers() == Qt.KeyboardModifier.NoModifier
            and event.key() in (
                Qt.Key.Key_Up,
                Qt.Key.Key_Down,
                Qt.Key.Key_PageUp,
                Qt.Key.Key_PageDown,
                Qt.Key.Key_Home,
                Qt.Key.Key_End,
            )
        ):
            if hasattr(self, "tab_lipsync") and self.tabs.currentWidget() == self.tab_lipsync:
                if (
                    watched in (self.tabs.tabBar(), self.tab_lipsync)
                    or (hasattr(self, "lipsync_text") and (
                        watched in (self.lipsync_text, self.lipsync_text.viewport())
                        or self.lipsync_text.isAncestorOf(watched)
                    ))
                ):
                    if self._rolar_lipsync_teclado(event.key()):
                        return True
        if watched is self.tabs.tabBar():
            if event.type() in (QEvent.Type.DragEnter, QEvent.Type.DragMove):
                has_local_file = any(
                    url.isLocalFile() for url in event.mimeData().urls()
                )
                tab_index = watched.tabAt(event.position().toPoint())
                if (
                    has_local_file
                    and tab_index >= 0
                ):
                    # A aba é aberta ainda durante o arraste. Ao levar o
                    # cursor para o conteúdo dela, seus próprios alvos de
                    # soltura (cards ou tabela de extração) recebem o arquivo.
                    self.tabs.setCurrentIndex(tab_index)
                    event.acceptProposedAction()
                    return True
        return super().eventFilter(watched, event)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        if hasattr(self, "sync_action_layout"):
            self._schedule_sync_action_labels()

    def watch_sync_action_button(self, button: QPushButton, action: str):
        set_sync_action_icon(button, action, self.is_dark)
        button.installEventFilter(self)
        self._sync_action_watched[button] = action
        self._schedule_sync_action_labels()

    def _schedule_sync_action_labels(self):
        if self._sync_action_update_pending:
            return
        self._sync_action_update_pending = True
        QTimer.singleShot(0, self, self._update_sync_action_labels)

    def _update_sync_action_labels(self):
        self._sync_action_update_pending = False
        if not hasattr(self, "sync_action_layout"):
            return
        labels = {
            self.btn_analyze: (tr("btn_analisar"), tr("tooltip_analisar")),
            self.btn_cancel: (tr("btn_cancelar"), ""),
        }
        ctrl = getattr(self, "controller", None)
        if ctrl is not None:
            for attr, full, tooltip in (
                ("btn_mux", tr("btn_sincronizar_video"), tr("tooltip_sincronizar_mkv")),
                ("btn_sync_audio", ctrl._sync_audio_button_text(), tr("tooltip_sincronizar_audio")),
                ("btn_temporal", tr("btn_analise_temporal"), tr("tooltip_analise_temporal")),
                ("btn_segmented", tr_trechos("segmentada_btn"), tr_trechos("segmentada_info")),
            ):
                if hasattr(ctrl, attr):
                    labels[getattr(ctrl, attr)] = (full, tooltip)
        widths = {}
        for button, (full, _) in labels.items():
            if "_sync_action_padding" not in button.styleSheet():
                button.setStyleSheet(
                    button.styleSheet() + "\n/* _sync_action_padding */\n"
                    "QPushButton { padding-left: 0px; padding-right: 0px; }")
            button.ensurePolished()
            widths[button] = (button.fontMetrics().horizontalAdvance(full)
                              + SYNC_ACTION_ICON_SIZE + SYNC_ACTION_ICON_SPACING + 4)
            # Com ou sem texto, a barra pode encolher até acomodar os ícones.
            button.setMinimumWidth(40)

        layout = self.sync_action_layout
        visible = [button for button in labels if not button.isHidden()]
        compact = False
        equal_fits = True
        extra = 0
        if visible:
            spacing = max(0, layout.spacing()) * (len(visible) - 1)
            margins = (self.tab_sync.layout().contentsMargins(),
                       self.sync_bottom_layout.contentsMargins(), layout.contentsMargins())
            # Use a largura da aba mesmo durante o redimensionamento do layout.
            width = self.tab_sync.width() - sum(m.left() + m.right() for m in margins) - spacing
            needed = sum(widths[button] for button in visible)
            # Deixe uma folga de 6 px de cada lado do conteúdo.
            compact = width < needed + 12 * len(visible)
            equal_fits = compact or all(widths[button] <= width // len(visible) for button in visible)
            # Com os nomes completos, reserve mais espaço aos rótulos longos.
            extra = max(0, width - needed) // len(visible)

        icon_size = SYNC_ACTION_COMPACT_ICON_SIZE if compact else SYNC_ACTION_ICON_SIZE
        for button, (full, tooltip) in labels.items():
            target = "" if compact else full
            if button.text() != target:
                button.setText(target)
            button.setAccessibleName(full)
            button.setToolTip("\n".join(filter(None, (full, tooltip))) if compact else tooltip)
            action = self._sync_action_watched.get(button)
            if action is not None and button.iconSize().width() != icon_size:
                set_sync_action_icon(button, action, self.is_dark, size=icon_size)
            stretch = 1 if equal_fits or button not in visible else widths[button] + extra
            index = layout.indexOf(button)
            if index >= 0 and layout.stretch(index) != stretch:
                layout.setStretch(index, stretch)

    def _atualizar_aba_ativa(self, tab_index: int):
        if hasattr(self, "tab_lipsync") and self.tabs.widget(tab_index) == self.tab_lipsync:
            if hasattr(self, "lipsync_text"):
                self._atualizar_pagina_informativa(self.tab_lipsync)
                self.lipsync_text.setFocus()
        elif tab_index == self._config_tab_index and hasattr(self, "settings_page"):
            self.settings_page.scroll.setFocus()
        elif hasattr(self, "about_text") and self.tabs.widget(tab_index) == self.tab_about:
            self._atualizar_pagina_informativa(self.tab_about)
            self.about_text.setFocus()
            self.about_text.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        elif self.tabs.widget(tab_index) == self.tab_help:
            if self.help_center is None:
                from ui.dialogs.help_center import HelpCenterWidget

                self.help_center = HelpCenterWidget(self.tab_help, locale=get_idioma())
                self.tab_help.layout().addWidget(self.help_center)
            self.help_center.reader.setFocus()

    def closeEvent(self, event):
        # O download embutido recebe o mesmo cancelamento do diálogo original.
        if hasattr(self, "settings_page") and not self.settings_page.prepare_close():
            event.ignore()
            return
        controller = getattr(self, "controller", None)
        if controller is not None and not controller.prepare_close():
            event.ignore()
            return
        super().closeEvent(event)

    def aplicar_idioma(self, codigo: str):
        set_idioma(codigo)
        for c, a in self._actions_idioma.items():
            a.setChecked(c == codigo)
        self.retraduzir()
        self.idioma_changed.emit(codigo)

    def retraduzir(self):
        self.btn_config.setText(tr("btn_config"))
        self.version_label.setText(tr("version_lbl"))
        for i, key in enumerate(["tab_sync", "tab_batch", "tab_extract", "tab_lipsync", "tab_log"]):
            self.tabs.setTabText(i, tr(key))
        self.tabs.setTabText(self._config_tab_index, tr("btn_config"))
        self.tabs.setTabText(self.tabs.indexOf(self.tab_about), tr("tab_about"))
        self.tabs.setTabText(self.tabs.indexOf(self.tab_help), tr("tab_help"))
        if self.help_center is not None:
            self.help_center.set_locale(get_idioma())
        self.menu_tema.setTitle(tr("menu_tema"))
        self.menu_idioma.setTitle(tr("menu_idioma"))
        self.menu_pasta_saida.setTitle(tr("menu_output_folder"))
        self.action_player_video.setText(mpv_text("menu"))
        self.action_pasta_origem.setText(tr("output_folder_use_source"))
        self.action_pasta_personalizada.setText(tr("output_folder_choose_custom"))
        self.action_abrir_pasta_saida.setText(tr("output_folder_open"))
        self._atualizar_menu_pasta_saida()
        self._atualizar_acao_limite_analise_temporal()
        self.menu_variacao_minima.setTitle(tr("variation_minimum_menu"))
        self._atualizar_acao_limite_analise_segmentada()
        self.action_analise_completa.setText(tr("complete_analysis_option"))
        self.action_analise_completa.setToolTip(tr("complete_analysis_tip"))
        self.action_redefinir_configuracoes.setText(
            tr("reset_settings_action")
        )
        self.action_claro.setText(tr("menu_tema_claro"))
        self.action_escuro.setText(tr("menu_tema_escuro"))
        self.action_cobalto.setText(tr("menu_tema_cobalto"))
        self.btn_analyze.setText(tr("btn_analisar"))
        self.btn_analyze.setToolTip(tr("tooltip_analisar"))
        self.btn_cancel.setText(tr("btn_cancelar"))
        self._schedule_sync_action_labels()
        if hasattr(self, "btn_open_synclog"):
            self.btn_open_synclog.setText(tr("btn_abrir_historico_salvo"))
            self.btn_open_synclog.setToolTip(tr("tooltip_abrir_historico_salvo"))
        if hasattr(self, "btn_open_synclog_folder"):
            self.btn_open_synclog_folder.setText(tr("btn_abrir_pasta_synclog"))
            self.btn_open_synclog_folder.setToolTip(
                tr("tooltip_abrir_pasta_synclog")
            )
        self.tab_batch.retranslate()
        self.tab_extract.retranslate()
        self.card_guide.set_texts(tr("card_guia"), tr("card_hint"))
        self.card_dubbed.set_texts(tr("card_dublado"), tr("card_hint"))
        self.auxiliary_audio.retranslate()
        aguardando = ("Aguardando arquivos...", "Waiting for files...", "Esperando archivos...")
        prontos = ("Arquivos carregados. Pronto para análise.", "Files loaded. Ready for analysis.",
                   "Archivos cargados. Listo para análisis.")
        if self.result_label.text() in aguardando:
            self.result_label.setText(tr("status_aguardando"))
        elif self.result_label.text() in prontos:
            self.result_label.setText(tr("status_pronto"))
        is_dark = getattr(self.result_label, 'is_dark', True)
        self.atualizar_estilos_css(is_dark)

    def _aplicar_paleta(self, theme_name: str):
        app = QApplication.instance()
        palette = QPalette()
        is_dark = theme_name != "claro"
        if theme_name == "cobalto":
            palette.setColor(QPalette.Window, QColor("#080c12"))
            palette.setColor(QPalette.WindowText, QColor("#9aa8ba"))
            palette.setColor(QPalette.Base, QColor("#101826"))
            palette.setColor(QPalette.AlternateBase, QColor("#182233"))
            palette.setColor(QPalette.ToolTipBase, QColor("#101826"))
            palette.setColor(QPalette.ToolTipText, QColor("#9aa8ba"))
            palette.setColor(QPalette.Text, QColor("#9aa8ba"))
            palette.setColor(QPalette.Button, QColor("#182233"))
            palette.setColor(QPalette.ButtonText, QColor("#9aa8ba"))
        elif is_dark:
            palette.setColor(QPalette.Window, QColor(30, 30, 30))
            palette.setColor(QPalette.WindowText, QColor("#e7d9b8"))
            palette.setColor(QPalette.Base, QColor(37, 37, 38))
            palette.setColor(QPalette.AlternateBase, QColor(45, 45, 45))
            palette.setColor(QPalette.ToolTipBase, QColor("#2d2d30"))
            palette.setColor(QPalette.ToolTipText, QColor("#e7d9b8"))
            palette.setColor(QPalette.Text, QColor("#e7d9b8"))
            palette.setColor(QPalette.Button, QColor(45, 45, 45))
            palette.setColor(QPalette.ButtonText, QColor("#e7d9b8"))
        else:
            palette.setColor(QPalette.Window, QColor("#f7f3ea"))
            palette.setColor(QPalette.WindowText, QColor("#443b32"))
            palette.setColor(QPalette.Base, QColor("#fffdf8"))
            palette.setColor(QPalette.AlternateBase, QColor("#f1e9db"))
            palette.setColor(QPalette.ToolTipBase, QColor("#fffdf8"))
            palette.setColor(QPalette.ToolTipText, QColor("#443b32"))
            palette.setColor(QPalette.Text, QColor("#443b32"))
            palette.setColor(QPalette.Button, QColor("#f1e9db"))
            palette.setColor(QPalette.ButtonText, QColor("#443b32"))
        palette.setColor(QPalette.BrightText, Qt.red)
        accent = QColor("#22c55e") if theme_name == "cobalto" else QColor("#c9a968") if is_dark else QColor(0, 122, 204)
        palette.setColor(QPalette.Link, accent)
        palette.setColor(QPalette.Highlight, accent)
        palette.setColor(
            QPalette.HighlightedText,
            QColor("#080c12")
            if theme_name == "cobalto"
            else Qt.white
            if not is_dark
            else QColor("#1e1e1e"),
        )
        if app.palette() != palette:
            app.setPalette(palette)

    def _aplicar_tema(self, theme_name: str):
        """Persiste a preferência e aplica o tema apenas nesta instância."""
        # Antes dos sinais, repinturas e retorno antecipado, fixa o estado local.
        definir_tema_ativo(theme_name)
        self.is_dark = theme_name != "claro"
        self.theme_name = theme_name
        getattr(self, "action_" + theme_name).setChecked(True)
        settings = QSettings("Vicio", "DublaSync")
        if settings.value("tema") != theme_name:
            settings.setValue("tema", theme_name)
        if self._applied_theme == theme_name:
            return
        updates_enabled = self.updatesEnabled()
        if updates_enabled:
            self.setUpdatesEnabled(False)
        try:
            with theme_update_scope(theme_name):
                self._aplicar_paleta(theme_name)
                self.atualizar_estilos_css(self.is_dark)
            self._applied_theme = theme_name
        finally:
            if updates_enabled:
                self.setUpdatesEnabled(True)

    def aplicar_tema_escuro(self):
        self._aplicar_tema("escuro")

    def aplicar_tema_claro(self):
        self._aplicar_tema("claro")

    def aplicar_tema_cobalto(self):
        self._aplicar_tema("cobalto")

    def _atualizar_pagina_informativa(self, page):
        """Só reconstrói o documento quando a aba for exibida e o tema/idioma mudar."""
        if page not in (self.tab_lipsync, self.tab_about):
            return
        cobalt = self.is_dark and tema_cobalto_ativo()
        theme = "cobalto" if cobalt else "escuro" if self.is_dark else "claro"
        name = "lipsync" if page is self.tab_lipsync else "about"
        key = (name, theme, get_idioma())
        if self._info_page_keys.get(name) == key:
            return
        dark = self.is_dark
        bg = "#080c12" if cobalt else "#1e1e1e" if dark else "#f7f3ea"
        text = "#9aa8ba" if cobalt else "#e7d9b8" if dark else "#443b32"
        accent = "#22c55e" if cobalt else "#c9a968" if dark else "#007acc"
        browser = self.lipsync_text if name == "lipsync" else self.about_text
        browser.setStyleSheet(f"background-color: {bg}; color: {text};")
        if key not in self._info_html_cache:
            if name == "lipsync":
                header = "#182233" if cobalt else "#333333" if dark else "#f1e9db"
                border = "#202a3b" if cobalt else "#665a43" if dark else "#e5d9c7"
                content = self._gerar_html_lipsync(text, header, border, accent)
            else:
                selected = "#080c12" if cobalt else "#1e1e1e" if dark else "#ffffff"
                content = self._gerar_html_sobre(text, accent, selected)
            self._info_html_cache[key] = content
        browser.setHtml(self._info_html_cache[key])
        self._info_page_keys[name] = key

    def _gerar_html_lipsync(self, text_color: str, table_header: str, table_border: str, accent_color: str) -> str:
        td_style = f"border: 1px solid {table_border}; color: {text_color};"
        return (
            f"<div style='font-family: Segoe UI, Arial, sans-serif; font-size: 14px; color: {text_color}; padding: 15px;'>"
            f"<p style='margin-top: 0;'>{tr('lipsync_intro')}</p>"
            f"<h3 style='color: {accent_color}; margin-top: 20px;'>{tr('lipsync_h1')}</h3>"
            f"<p>{tr('lipsync_p1')}</p><ul><li>{tr('lipsync_li1')}</li><li>{tr('lipsync_li2')}</li></ul>"
            f"<p>{tr('lipsync_p2')}</p>"
            f"<table width='650' cellspacing='0' cellpadding='8' style='margin: 15px 0 25px 0; border-collapse: collapse;'>"
            f"<tr style='background-color: {table_header}; text-align: left; font-weight: bold;'>"
            f"<td width='180' style='{td_style}'>{tr('col_diferenca')}</td><td style='{td_style}'>{tr('col_percepcao')}</td></tr>"
            f"{''.join(f'<tr><td style=\"{td_style}\">{d}</td><td style=\"{td_style}\">{tr(p)}</td></tr>' for d, p in [('🟢 0-20 ms','perc_1'),('🟢 20-45 ms','perc_2'),('🟡 45-90 ms','perc_3'),('🟠 90-125 ms','perc_4'),('🔴 125-185 ms','perc_5'),('🔴 Acima de 185 ms','perc_6')])}"
            f"</table>"
            f"<h3 style='color: {accent_color};'>{tr('lipsync_h2')}</h3><p>{tr('lipsync_p3')}</p>"
            f"<table width='650' cellspacing='0' cellpadding='8' style='margin-top: 15px; border-collapse: collapse;'>"
            f"<tr style='background-color: {table_header}; text-align: left; font-weight: bold;'>"
            f"<td width='180' style='{td_style}'>{tr('col_diferenca')}</td><td style='{td_style}'>{tr('col_qualidade')}</td></tr>"
            f"{''.join(f'<tr><td style=\"{td_style}\">{d}</td><td style=\"{td_style}\">{tr(q)}</td></tr>' for d, q in [('🟢 0-20 ms','qual_1'),('🟢 20-40 ms','qual_2'),('🟡 40-60 ms','qual_3'),('🟠 60-100 ms','qual_4'),('🔴 Acima de 100 ms','qual_5')])}"
            f"</table></div>"
        )

    def _gerar_html_sobre(self, text_color: str, accent_color: str, accent_text_color: str) -> str:
        ui_dir = os.path.dirname(os.path.abspath(__file__))
        urso_img = os.path.join(ui_dir, "urso.png").replace(os.sep, '/')
        qr_img = os.path.join(ui_dir, "qrcode_pix.png").replace(os.sep, '/')
        social_links = (
            ("sobre_canal", "https://www.youtube.com/@TutoriaisOnline/videos", _YOUTUBE_ICON),
            ("sobre_github", "https://github.com/VicioBR/DublaSync",
             f"<path transform='translate(1 0)' d='{_GITHUB_MARK}' fill='{text_color}'/>"),
        )
        social_rows = []
        for label, url, icon in social_links:
            svg = (
                f"<svg xmlns='http://www.w3.org/2000/svg' "
                f"viewBox='0 0 {_SOCIAL_ICON_WIDTH} {_SOCIAL_ICON_HEIGHT}'>{icon}</svg>"
            )
            encoded_icon = b64encode(svg.encode("ascii")).decode("ascii")
            social_rows.append(
                f"<p style='font-size: 12px; margin: 4px 0;'>"
                f"<a href='{url}' style='color: {accent_color}; text-decoration: none; font-weight: bold;'>"
                f"<img src='about-icon:{encoded_icon}' width='{_SOCIAL_ICON_WIDTH}' "
                f"height='{_SOCIAL_ICON_HEIGHT}' style='vertical-align: middle;'>"
                f"&nbsp;&nbsp;{tr(label)}</a></p>"
            )
        return (
            f"<div style='font-family: Segoe UI, Arial, sans-serif; font-size: 14px; color: {text_color};'>"
            f"<p style='margin-top: 0;'>{tr('sobre_p1')}</p><p>{tr('sobre_p2')}</p><p>{tr('sobre_p3')}</p><p>{tr('sobre_p4')}</p>"
            f"<h3 style='color: {accent_color}; margin-top: 0;'>{tr('sobre_mendigagem')}</h3>"
            f"<table cellspacing='0' cellpadding='4' border='0'><tr>"
            f"<td width='150' valign='middle'><img src='{urso_img}' width='140'></td>"
            f"<td valign='middle'><p style='margin: 0;'>{tr('sobre_doacao_p1')}</p><p style='margin-top: 10px;'>{tr('sobre_doacao_p2')}</p></td></tr>"
            f"<tr><td colspan='2' align='center'><img src='{qr_img}' width='170'></td></tr>"
            f"<tr><td colspan='2' align='center'><a href='copiar_pix' style='color: {accent_text_color}; background-color: {accent_color}; text-decoration: none; font-weight: bold;'>{tr('sobre_btn_pix')}</a></td></tr>"
            f"<tr><td colspan='2' align='center'><p>{tr('sobre_obrigado')}</p></td></tr></table><br>"
            f"<p style='font-size: 12px; margin: 5px 0 0;'>{tr('sobre_dev')} {tr('sobre_criado')}</p>"
            f"{''.join(social_rows)}</div>"
        )

    # ====================== CONSOLE (TERMINAL) ======================
    def _aplicar_estilo_console(self):
        # Estilo SIMPLES (sem regras de QScrollBar) para evitar "Could not parse stylesheet".
        # A barra de rolagem do console usa o estilo compartilhado da janela.
        is_dark = getattr(self, "console_is_dark", True)
        cobalt = is_dark and tema_cobalto_ativo()
        bg = "#101826" if cobalt else "#222223" if is_dark else "#fffdf8"
        tc = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        self.console_text.setStyleSheet(
            f"background-color: {bg}; color: {tc}; border-radius: 8px; padding: 10px; "
            f"font-family: Consolas, monospace; font-size: 13px;"
        )

    def console_start(self):
        self.console_is_dark = getattr(self.result_label, "is_dark", True)
        self._aplicar_estilo_console()
        self.console_text.clear()
        self.result_label.hide()
        self.console_text.show()

    def console_end(self):
        self.console_text.hide()
        self.result_label.show()

    def console_line(self, kind: str, text: str):
        is_dark = getattr(self, "console_is_dark", True)
        cobalt = is_dark and tema_cobalto_ativo()
        base = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        ts_cor = "#64748b" if cobalt else "#9f947d" if is_dark else "#8a7a68"
        cores = {
            "step": "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc",
            "progress": base,
            "ok": "#22c55e" if cobalt else "#2ecc71" if is_dark else "#27ae60",
            "warn": "#f1c40f" if is_dark else "#b8860b",
            "error": "#e74c3c" if is_dark else "#c0392b",
        }
        ts = datetime.datetime.now().strftime("%H:%M:%S")
        esc = html.escape(limpar_icones_do_log(text))
        linha = (f"<span style='color: {ts_cor};'>[{ts}]</span> "
                 f"<span style='color: {cores.get(kind, base)};'>{esc}</span>")
        self.console_text.append(linha)
        sb = self.console_text.verticalScrollBar()
        sb.setValue(sb.maximum())

    def atualizar_estilos_css(self, is_dark: bool):
        self.is_dark = is_dark
        cobalt = is_dark and tema_cobalto_ativo()
        effective_theme = "cobalto" if cobalt else "escuro" if is_dark else "claro"
        if self._applied_theme != effective_theme:
            self._applied_theme = None
        bg_color = "#080c12" if cobalt else "#1e1e1e" if is_dark else "#f7f3ea"
        text_color = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        accent_color = "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc"
        self.tabs.setTabIcon(self.tabs.indexOf(self.tab_help), project_action_icon(
            "circle-help", text_color, text_color, size=16,
        ))

        self.title_label.setStyleSheet(
            f"font-size: 24px; font-weight: bold; color: {accent_color};"
        )
        self.version_label.setStyleSheet(
            f"color: {'#9aa8ba' if cobalt else '#beb18f' if is_dark else '#666'}; font-size: 12px;"
        )

        css_menu, app_css, window_css, tooltip_css, _ = _theme_qss(effective_theme)
        # Estilos globais primeiro: evita repolir os filhos depois dos estilos locais.
        app_inst = QApplication.instance()
        if app_inst:
            if app_inst.styleSheet() != app_css:
                app_inst.setStyleSheet(app_css)
            set_global_tooltip_style(app_inst, tooltip_css)
        if self.styleSheet() != window_css:
            self.setStyleSheet(window_css)

        if self.menu_config.styleSheet() != css_menu:
            self.menu_config.setStyleSheet(css_menu)
        for submenu in self.menu_config.findChildren(QMenu):
            if submenu.styleSheet() != css_menu:
                submenu.setStyleSheet(css_menu)

        # Estilos SIMPLES dos widgets de texto (sem regras de QScrollBar aqui)
        self.log_text.setStyleSheet(f"font-family: Consolas; font-size: 13px; background-color: {bg_color}; color: {text_color};")
        if hasattr(self, "btn_open_synclog"):
            synclog_button_style = obter_estilo_btn_utilitario(is_dark)
            self.btn_open_synclog.setStyleSheet(synclog_button_style)
            if hasattr(self, "btn_open_synclog_folder"):
                self.btn_open_synclog_folder.setStyleSheet(synclog_button_style)
            controller = getattr(self, "controller", None)
            for button_name in ("btn_cmd", "btn_output_folder"):
                button = getattr(controller, button_name, None)
                if button is not None:
                    button.setStyleSheet(synclog_button_style)
        if hasattr(self, "synclog_status_label"):
            footer_color = "#9aa8ba" if cobalt else "#beb18f" if is_dark else "#786b5c"
            self.synclog_status_label.setStyleSheet(
                f"font-size: 11px; color: {footer_color}; padding: 2px 0;"
            )

        if hasattr(self, 'result_label') and hasattr(self.result_label, 'set_theme'):
            self.result_label.set_theme(is_dark)
        panel = getattr(getattr(self, "controller", None), "_segmented_panel", None)
        if panel is not None:
            panel.set_theme(is_dark)

        if hasattr(self, 'card_guide') and hasattr(self.card_guide, 'set_theme'):
            self.card_guide.set_theme(is_dark)
            self.card_dubbed.set_theme(is_dark)

        self._atualizar_pagina_informativa(self.tabs.currentWidget())

        if hasattr(self, "console_text"):
            self.console_is_dark = is_dark
            self._aplicar_estilo_console()

        progress_palette = self.progress_bar.palette()
        progress_palette.setColor(
            QPalette.ColorRole.Text,
            QColor("#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#007acc"),
        )
        progress_palette.setColor(
            QPalette.ColorRole.HighlightedText,
            QColor("#080c12" if cobalt else "#1e1e1e" if is_dark else "#ffffff"),
        )
        self.progress_bar.setPalette(progress_palette)

        self.progress_lbl.set_theme(is_dark)

        # Atualiza todos os botões, inclusive os ocultos. Eles podem reaparecer
        # depois da análise e precisam conservar o tema escolhido nesse intervalo.
        self._atualizar_estilos_botoes_acao(is_dark)
        if hasattr(self, "tab_batch"):
            self.tab_batch.set_theme(is_dark)
        if hasattr(self, "tab_extract"):
            self.tab_extract.set_theme(is_dark)
        self.theme_changed.emit(is_dark)

    def _atualizar_estilos_botoes_acao(self, is_dark: bool) -> None:
        """Reaplica o tema aos botões visíveis e ocultos da aba principal."""
        if hasattr(self, "btn_analyze"):
            self.btn_analyze.setStyleSheet(
                obter_estilo_btn_analyze(
                    is_dark, enabled=self.btn_analyze.isEnabled()
                )
            )
        if hasattr(self, "btn_cancel"):
            self.btn_cancel.setStyleSheet(obter_estilo_btn_cancel(is_dark))

        ctrl = getattr(self, "controller", None)
        if ctrl:
            if hasattr(ctrl, "btn_mux"):
                ctrl.btn_mux.setStyleSheet(obter_estilo_btn_mux(is_dark))
            if hasattr(ctrl, "btn_sync_audio"):
                ctrl.btn_sync_audio.setStyleSheet(obter_estilo_btn_sync_audio(is_dark))
            if hasattr(ctrl, "btn_temporal"):
                ctrl.btn_temporal.setStyleSheet(obter_estilo_btn_temporal(is_dark))
            if hasattr(ctrl, "btn_segmented"):
                ctrl.btn_segmented.setStyleSheet(obter_estilo_btn_segmented(is_dark))

        for button, action in self._sync_action_watched.items():
            set_sync_action_icon(button, action, is_dark, size=button.iconSize().width())

    def _handle_about_link(self, link):
        if link.toString() == "copiar_pix":
            QApplication.clipboard().setText(CHAVE_PIX)
            show_preview_tooltip(QCursor.pos(), tr("sobre_tooltip_pix"), self.about_text)
        elif link.scheme() in ("http", "https", "ftp"):
            QDesktopServices.openUrl(link)

    def _setup_sync_tab(self):
        layout = QVBoxLayout(self.tab_sync)
        splitter = QSplitter(Qt.Vertical)

        top_widget = QWidget()
        cards_layout = QHBoxLayout(top_widget)
        cards_layout.setSpacing(12)
        self.card_guide = DragDropCard(tr("card_guia"), "", allow_multiple=True, file_filter_key="filtro_midia",
                                      icon_name="film", show_clear_tip=True)
        self.card_dubbed = DragDropCard(tr("card_dublado"), "", allow_multiple=True, icon_name="mic",
                                       show_clear_tip=True)
        self.auxiliary_audio = AuxiliaryAudioControl(self.card_dubbed)
        self.card_dubbed.layout().addWidget(self.auxiliary_audio)
        self.auxiliary_audio.retranslate()
        cards_layout.addWidget(self.card_guide)
        cards_layout.addWidget(self.card_dubbed)

        bottom_widget = QWidget()
        bottom_layout = QVBoxLayout(bottom_widget)
        self.sync_bottom_layout = bottom_layout

        self.result_label = ResultLabel(tr("status_aguardando"))
        self.result_label.setWordWrap(True)

        # ── CONSOLE (TERMINAL) - ocupa o lugar do relatório durante os processos ──
        self.console_text = QTextEdit()
        self.console_text.setReadOnly(True)
        self.console_text.setVisible(False)
        self.console_is_dark = True
        self.console_text.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.console_text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)

        self.progress_lbl = OperationStatusLabel(tr("status_operacao"))
        self.progress_bar = QProgressBar()
        configurar_barra_progresso(self.progress_bar)
        self.progress_bar.setValue(0)

        btn_layout = QHBoxLayout()
        self.sync_action_layout = btn_layout
        self.btn_analyze = QPushButton(tr("btn_analisar"))
        self.btn_analyze.setMinimumHeight(40)
        self.btn_analyze.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_analyze.setToolTip(tr("tooltip_analisar"))
        self.btn_analyze.setEnabled(False)
        self.btn_analyze.setStyleSheet(obter_estilo_btn_analyze(self.is_dark, enabled=False))
        self.btn_cancel = QPushButton(tr("btn_cancelar"))
        self.btn_cancel.setMinimumHeight(40)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.hide()
        btn_layout.addWidget(self.btn_analyze)
        btn_layout.addWidget(self.btn_cancel)
        self.watch_sync_action_button(self.btn_analyze, "analyze")
        self.watch_sync_action_button(self.btn_cancel, "cancel")

        bottom_layout.addWidget(self.result_label)
        bottom_layout.addWidget(self.console_text)
        bottom_layout.addWidget(self.progress_lbl)
        bottom_layout.addWidget(self.progress_bar)
        bottom_layout.addLayout(btn_layout)

        splitter.addWidget(top_widget)
        splitter.addWidget(bottom_widget)
        splitter.setSizes([150, 600])
        layout.addWidget(splitter)

    def _setup_lipsync_tab(self):
        layout = QVBoxLayout(self.tab_lipsync)
        self.lipsync_text = QTextEdit()
        self.lipsync_text.setReadOnly(True)
        self.lipsync_text.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.lipsync_text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.lipsync_text.installEventFilter(self)
        self.lipsync_text.viewport().installEventFilter(self)
        layout.addWidget(self.lipsync_text)

    def _rolar_lipsync_teclado(self, key: int) -> bool:
        if not hasattr(self, "lipsync_text"):
            return False
        bar = self.lipsync_text.verticalScrollBar()
        if bar.maximum() <= bar.minimum():
            return False
        step = bar.singleStep() or 20
        if key == Qt.Key.Key_Up:
            scroll_by(bar, -step)
        elif key == Qt.Key.Key_Down:
            scroll_by(bar, step)
        elif key == Qt.Key.Key_PageUp:
            scroll_by(bar, -bar.pageStep())
        elif key == Qt.Key.Key_PageDown:
            scroll_by(bar, bar.pageStep())
        elif key == Qt.Key.Key_Home:
            scroll_to(bar, bar.minimum())
        elif key == Qt.Key.Key_End:
            scroll_to(bar, bar.maximum())
        else:
            return False
        controller = getattr(bar, "_activity_controller", None)
        if controller is not None:
            controller.reveal()
        return True

    def _setup_log_tab(self):
        layout = QVBoxLayout(self.tab_log)
        self.btn_open_synclog_folder = QPushButton(tr("btn_abrir_pasta_synclog"))
        self.btn_open_synclog_folder.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_synclog_folder.setToolTip(tr("tooltip_abrir_pasta_synclog"))
        self.btn_open_synclog_folder.setEnabled(False)
        self.btn_open_synclog_folder.clicked.connect(self._open_synclog_folder)

        self.btn_open_synclog = QPushButton(tr("btn_abrir_historico_salvo"))
        self.btn_open_synclog.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_open_synclog.setToolTip(tr("tooltip_abrir_historico_salvo"))
        self.btn_open_synclog.setEnabled(False)
        self.btn_open_synclog.clicked.connect(self._open_synclog)

        self.log_text = QTextEdit()
        self.log_text.setReadOnly(True)
        self.log_text.setUndoRedoEnabled(False)
        self.log_text.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.log_text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self._log_groups = []
        self._formatted_log_groups = {}
        self._formatted_log_language = None
        self._active_log_group_key = None
        layout.addWidget(self.log_text)

        self.synclog_status_label = QLabel(tr("synclog_status_sem_historico"))
        self.synclog_status_label.setWordWrap(True)
        log_footer = QHBoxLayout()
        log_footer.setContentsMargins(0, 0, 0, 0)
        log_footer.addWidget(self.synclog_status_label)
        log_footer.addStretch()
        log_footer.addWidget(self.btn_open_synclog_folder)
        log_footer.addWidget(self.btn_open_synclog)
        layout.addLayout(log_footer)

    def set_synclog_status(self, path: str, has_history: bool, error: str = "") -> None:
        """Atualiza o rodapé e habilita a abertura apenas para um histórico salvo."""
        self._synclog_path = os.path.abspath(path) if path else ""
        available = bool(has_history and self._synclog_path and os.path.isfile(self._synclog_path))
        folder = os.path.dirname(self._synclog_path) if self._synclog_path else ""
        self.btn_open_synclog_folder.setEnabled(bool(folder and os.path.isdir(folder)))
        self.btn_open_synclog.setEnabled(available)
        if error:
            text = tr("log_synclog_erro").format(erro=error)
        else:
            text = tr("synclog_status_salvo") if available else tr("synclog_status_sem_historico")
        self.synclog_status_label.setText(text)

    def _open_synclog(self) -> None:
        controller = getattr(self, "controller", None)
        if controller is not None:
            controller.flush_synclog()
        path = getattr(self, "_synclog_path", "")
        if path and os.path.isfile(path):
            QDesktopServices.openUrl(QUrl.fromLocalFile(path))

    def _open_synclog_folder(self) -> None:
        path = getattr(self, "_synclog_path", "")
        folder = os.path.dirname(path) if path else ""
        if folder and os.path.isdir(folder):
            QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _setup_about_tab(self):
        layout = QVBoxLayout(self.tab_about)
        self.about_text = AboutTextBrowser()
        self.about_text.setReadOnly(True)
        self.about_text.setOpenLinks(False)
        self.about_text.setOpenExternalLinks(False)
        self.about_text.viewport().setCursor(Qt.CursorShape.IBeamCursor)
        self.about_text.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.about_text.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.about_text.anchorClicked.connect(self._handle_about_link)
        layout.addWidget(self.about_text)

    def log_message(self, message: str):
        group = self._get_active_log_group()
        group["messages"].append(self._new_log_entry(message))
        self._render_event_log(group)

    def prepend_log(self, message: str):
        self.log_diagnostic_top(message)

    def log_diagnostic_top(self, message: str):
        group = self._get_active_log_group()
        group["messages"].insert(0, self._new_log_entry(message))
        self._render_event_log(group)

    def start_log_group(self, file_path: str) -> None:
        """Move o bloco do arquivo atual para o topo do Log de Eventos."""
        key = os.path.normcase(os.path.abspath(file_path)) if file_path else ""
        for index, group in enumerate(self._log_groups):
            if group["key"] == key:
                self._log_groups.insert(0, self._log_groups.pop(index))
                break
        else:
            self._log_groups.insert(
                0,
                {
                    "key": key,
                    "source_path": file_path,
                    "output_path": None,
                    "started_at": datetime.datetime.now().strftime("%d/%m/%Y %H:%M:%S"),
                    "messages": [],
                    "technical_messages": [],
                },
            )
        self._active_log_group_key = key
        self._render_event_log()

    def set_active_log_output(self, output_path: str) -> None:
        """Registra no cabeçalho o arquivo gerado pela operação atual."""
        group = self._get_active_log_group()
        group["output_path"] = output_path
        self._render_event_log(group)

    def log_technical_message(self, message: str) -> None:
        """Acrescenta detalhes reproduzíveis sem poluir as etapas principais."""
        group = self._get_active_log_group()
        group.setdefault("technical_messages", []).append(self._new_log_entry(message))
        self._render_event_log(group)

    def replace_active_log_content(self, content: str) -> None:
        """Atualiza todo o conteúdo do bloco do arquivo atualmente ativo."""
        group = self._get_active_log_group()
        group["messages"] = [self._new_log_entry(content)] if content.strip() else []
        self._render_event_log(group)

    def replace_active_log_fragment(self, old: str, new: str) -> bool:
        """Substitui um diagnóstico já exibido sem alterar os demais blocos."""
        group = self._get_active_log_group()
        for entry in group["messages"]:
            if isinstance(entry, dict) and old in entry["text"]:
                entry["text"] = entry["text"].replace(old, new, 1)
                self._render_event_log(group)
                return True
        return False

    def set_event_log_content(self, content: str) -> None:
        """Carrega o conteúdo persistido quando a janela é inicializada."""
        normalized = limpar_icones_do_log(content)
        self._log_groups = (
            [{"key": "__persisted__", "messages": [{"text": normalized, "timestamp": None}]}]
            if normalized else []
        )
        self._active_log_group_key = None
        self._formatted_log_groups.clear()
        self._render_event_log()

    def _get_active_log_group(self) -> dict:
        for group in self._log_groups:
            if group["key"] == self._active_log_group_key:
                return group
        group = {"key": "__general__", "messages": [], "technical_messages": []}
        self._log_groups.append(group)
        self._active_log_group_key = group["key"]
        return group

    def _render_event_log(self, dirty_group: dict | None = None) -> None:
        # Reformat only changed groups; the language affects every heading.
        language = get_idioma()
        if self._formatted_log_language != language:
            self._formatted_log_groups.clear()
            self._formatted_log_language = language
        if dirty_group is not None:
            self._formatted_log_groups.pop(dirty_group["key"], None)
        blocks = []
        for group in self._log_groups:
            key = group["key"]
            if key not in self._formatted_log_groups:
                self._formatted_log_groups[key] = self._format_log_group(group)
            blocks.append(self._formatted_log_groups[key])
        content = f"\n\n{self.LOG_SEPARATOR}\n\n".join(block for block in blocks if block)
        previous = self.log_text.toPlainText()
        if previous != content:
            # Qt normalizes paragraph separators and NBSP in toPlainText().
            # For those uncommon inputs, retain the original full-update behavior.
            if any(char in content or char in previous for char in ("\r", "\u2028", "\u2029", "\u00a0")):
                self.log_text.setPlainText(content)
            else:
                start, end, replacement = text_change_span(previous, content)
                cursor = QTextCursor(self.log_text.document())
                cursor.setPosition(start)
                cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                if replacement:
                    cursor.insertText(replacement)
                else:
                    cursor.removeSelectedText()
        scrollbar = self.log_text.verticalScrollBar()
        if scrollbar:
            scrollbar.setValue(0)
        self.event_log_changed.emit(content)

    def _format_log_group(self, group: dict) -> str:
        messages = "\n".join(
            self._format_log_entry(message)
            for message in group["messages"]
            if message
        ).strip()
        source_path = group.get("source_path")
        if not source_path:
            return messages

        lines = [
            tr("log_group_file").format(value0=os.path.basename(source_path)),
            tr("log_group_source").format(value0=os.path.basename(source_path)),
            tr("log_group_started").format(value0=group.get('started_at', '')),
        ]
        output_path = group.get("output_path")
        if output_path:
            lines.append(tr("log_group_output").format(value0=os.path.basename(output_path)))
        if messages:
            lines.extend(["", messages])

        technical_messages = group.get("technical_messages", [])
        if technical_messages:
            technical_time = group.get("started_at", "")[-8:]
            lines.extend([
                "",
                tr("log_group_technical"),
                tr("log_group_source_full").format(value0=technical_time, value1=source_path),
            ])
            if output_path:
                lines.append(tr("log_group_output_full").format(value0=technical_time, value1=output_path))
            lines.extend(self._format_log_entry(message) for message in technical_messages)
        return "\n".join(lines).strip()

    @staticmethod
    def _new_log_entry(message: str) -> dict:
        return {
            "text": limpar_icones_do_log(message),
            "timestamp": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }

    @staticmethod
    def _format_log_entry(entry: object) -> str:
        if isinstance(entry, str):
            return entry
        timestamp = entry.get("timestamp")
        text = entry.get("text", "")
        if not timestamp:
            return text
        return "\n".join(
            f"[{timestamp}] {line}" if line else ""
            for line in text.splitlines()
        )
