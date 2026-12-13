"""
Módulo de estilos CSS (QSS) para a interface do DublaSync.
Fornece estilos visuais de botões, abas e elementos interativos com
efeitos de hover destacados para os temas Escuro, Claro e Cobalto.
"""

from contextlib import contextmanager
from contextvars import ContextVar

from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QProgressBar


PROGRESS_BAR_HEIGHT = 15
PROGRESS_BAR_FONT_SIZE = 10
BUTTON_PRESS_OFFSET = 1


def audio_move_color(is_dark: bool) -> str:
    """Laranja compartilhado pelos picos deslocados e seus valores na tabela."""
    return "#F97316" if is_dark else "#C2410C"


def configurar_barra_progresso(progress_bar: QProgressBar) -> None:
    """Padroniza a altura e mantém a porcentagem legível dentro da barra."""
    progress_bar.setFixedHeight(PROGRESS_BAR_HEIGHT)
    font = progress_bar.font()
    font.setPixelSize(PROGRESS_BAR_FONT_SIZE)
    font.setBold(True)
    progress_bar.setFont(font)
    progress_bar.setAlignment(Qt.AlignmentFlag.AlignCenter)


CHECKBOX_PALETTES = {
    "cobalto": {
        "border": "#8c4b8068",
        "border_qss": "rgba(75, 128, 104, 0.55)",
        "background": "#101826",
        "check": "#22c55e",
        "disabled": "#64748b",
        "menu_outline": "#080c12",
    },
    "escuro": {
        "border": "#8cc9a968",
        "border_qss": "rgba(201, 169, 104, 0.55)",
        "background": "#252526",
        "check": "#c9a968",
        "disabled": "#817967",
        "menu_outline": "#1e1e1e",
    },
    "claro": {
        "border": "#8c007acc",
        # Neutro quente: mantém contraste no fundo bege sem introduzir azul.
        "border_qss": "rgba(100, 88, 72, 0.62)",
        "background": "#fffdf8",
        "check": "#007acc",
        "disabled": "#a39483",
        "menu_outline": "#ffffff",
    },
}


# Fonte única das paletas dos botões de ação. Manter os valores aqui evita que
# uma correção visual em um tema altere acidentalmente outro tema ou outra aba.
ACTION_PALETTES = {
    "claro": {
        "analyze": ("#007acc", "#0098ff", "#38bdf8", "#005999", "#004c80", "#ffffff"),
        "confirm": ("#2b8a3e", "#37b24d", "#69db7c", "#237032", "#2b8a3e", "#ffffff"),
        "cancel": ("#d32f2f", "#ef5350", "#ff8a80", "#c62828", "#d32f2f", "#ffffff"),
        "mux": ("#6d28d9", "#8b5cf6", "#c4b5fd", "#5b21b6", "#6d28d9", "#ffffff"),
        "temporal": ("#0d9488", "#14b8a6", "#5eead4", "#0f766e", "#0d9488", "#ffffff"),
        "segmented": ("#ad4a00", "#b45300", "#f0a44d", "#8f3900", "#ad4a00", "#ffffff"),
        "sync_audio": ("#ea3680", "#f43f5e", "#fda4af", "#be123c", "#ea3680", "#ffffff"),
        "disabled": ("#eee5d8", "#a39483", "#e1d5c5"),
        "sync_audio_disabled": ("#d88ba8", "#ffffff", "#e1d5c5"),
    },
    "escuro": {
        "analyze": ("#80652e", "#98793a", "#c9a968", "#604a22", "#8f743f", "#f3e7c8"),
        "confirm": ("#45664d", "#54795c", "#9ebc93", "#344d3b", "#45664d", "#ffffff"),
        "cancel": ("#783d35", "#914a40", "#d98776", "#5c2f29", "#783d35", "#ffffff"),
        "mux": ("#4e5f8a", "#6073a3", "#9baed8", "#39476b", "#7186b5", "#ffffff"),
        "temporal": ("#585e61", "#6a7175", "#b9c0c4", "#454a4d", "#585e61", "#ffffff"),
        "segmented": ("#295f61", "#327779", "#79b8b0", "#204b4d", "#3d8588", "#ffffff"),
        "sync_audio": ("#86552d", "#a26836", "#d8a060", "#653e20", "#b67a42", "#ffffff"),
        "disabled": ("#2b2b2d", "#666666", "#383838"),
        "sync_audio_disabled": ("#2b2b2d", "#666666", "#383838"),
    },
    "cobalto": {
        "analyze": ("#2b8a3e", "#37b24d", "#69db7c", "#237032", "#2b8a3e", "#ffffff"),
        "confirm": ("#2b8a3e", "#37b24d", "#69db7c", "#237032", "#2b8a3e", "#ffffff"),
        "cancel": ("#d32f2f", "#ef5350", "#ff8a80", "#c62828", "#d32f2f", "#ffffff"),
        "mux": ("#6d28d9", "#8b5cf6", "#c4b5fd", "#5b21b6", "#6d28d9", "#ffffff"),
        "temporal": ("#007acc", "#0098ff", "#38bdf8", "#005999", "#004c80", "#ffffff"),
        "segmented": ("#b45300", "#c05200", "#fbbf72", "#8f3900", "#b45300", "#ffffff"),
        "sync_audio": ("#ea3680", "#f43f5e", "#fda4af", "#be123c", "#ea3680", "#ffffff"),
        "disabled": ("#101826", "#64748b", "#202a3b"),
        "sync_audio_disabled": ("#101826", "#64748b", "#202a3b"),
    },
}


_theme_in_progress = ContextVar("theme_in_progress", default=None)


@contextmanager
def theme_update_scope(theme_name: str):
    """Seleciona temporariamente uma paleta, sem alterar o tema ativo do processo."""
    token = _theme_in_progress.set(theme_name)
    try:
        yield
    finally:
        _theme_in_progress.reset(token)


def definir_tema_ativo(theme_name: str) -> None:
    """Registra o tema aplicado apenas na QApplication deste processo."""
    app = QApplication.instance()
    if app is not None:
        app.setProperty("_dublasync_active_theme", theme_name)


def tema_ativo() -> str:
    """Resolve a paleta em construção ou o tema ativo, não a preferência externa."""
    tema = _theme_in_progress.get()
    if tema is not None:
        return tema
    app = QApplication.instance()
    if app is not None:
        tema = app.property("_dublasync_active_theme")
        if tema is not None:
            return tema
    # Antes da primeira aplicação (ou em widgets isolados), usa a preferência.
    # Após aplicar um tema, nenhuma repintura consulta a configuração compartilhada.
    tema = QSettings("Vicio", "DublaSync").value("tema", "escuro")
    return str(tema).strip().lower()


def tema_cobalto_ativo() -> bool:
    return tema_ativo() == "cobalto"


def obter_paleta_linha_comando(is_dark: bool) -> tuple[str, str, str]:
    """Fundo, texto e borda compartilhados pelas prévias de comandos."""
    if is_dark and tema_cobalto_ativo():
        return "#101826", "#9aa8ba", "#202a3b"
    if is_dark:
        return "#1e1e1e", "#e7d9b8", "#665a43"
    return "#fffdf8", "#443b32", "#e5d9c7"


def obter_paleta_checkbox(is_dark: bool) -> dict[str, str]:
    theme = "cobalto" if is_dark and tema_cobalto_ativo() else "escuro" if is_dark else "claro"
    return CHECKBOX_PALETTES[theme]


def configurar_cor_slider_preview(slider) -> None:
    """Mantém o puxador na cor da barra enquanto o ajuste está no mínimo."""
    def atualizar_cor(value):
        at_minimum = value <= slider.minimum()
        if slider.property("previewAtMinimum") == at_minimum:
            return
        slider.setProperty("previewAtMinimum", at_minimum)
        slider.style().unpolish(slider)
        slider.style().polish(slider)
        slider.update()

    slider.valueChanged.connect(atualizar_cor)
    atualizar_cor(slider.value())


def obter_estilo_sliders_preview(is_dark: bool) -> str:
    """Puxadores circulares nas duas revisões, inclusive no layout compacto."""
    palette = obter_paleta_checkbox(is_dark)
    accent, disabled = palette["check"], palette["disabled"]
    hover = QColor(accent).lighter(115).name()
    pressed = QColor(accent).darker(115).name()
    track = "#334155" if is_dark and tema_cobalto_ativo() else "#665a43" if is_dark else "#e0d3c0"
    selectors = ("QSlider#videoTimeline", "QSlider#previewVolume", "QSlider#previewWaveGain")

    def rule(suffix, declarations):
        return ", ".join(selector + suffix for selector in selectors) + " {" + declarations + "}"

    style = ""
    for orientation, dimension, filled, empty, margin in (
        ("horizontal", "height", "sub-page", "add-page", "-5px 0"),
        ("vertical", "width", "add-page", "sub-page", "0 -5px"),
    ):
        style += rule(f":{orientation}", f"min-{dimension}:16px;")
        style += rule(f"::groove:{orientation}",
                      f"{dimension}:4px; background:{track}; border:none; border-radius:2px;")
        style += rule(f"::{filled}:{orientation}",
                      f"background:{accent}; border:none; border-radius:2px;")
        style += rule(f"::{empty}:{orientation}",
                      f"background:{track}; border:none; border-radius:2px;")
        style += rule(f"::handle:{orientation}",
                      f"width:12px; height:12px; margin:{margin}; "
                      f"background:{accent}; border:1px solid {accent}; border-radius:7px;")
        style += rule(f"::handle:{orientation}:enabled:hover",
                      f"background:{hover}; border-color:{hover};")
        style += rule(f"::handle:{orientation}:enabled:pressed",
                      f"background:{pressed}; border-color:{pressed};")
        style += rule(f"::handle:{orientation}:disabled",
                      f"background:{disabled}; border-color:{disabled};")
        style += rule(f"::{filled}:{orientation}:disabled", f"background:{track};")
        for state in ("", ":enabled:hover", ":enabled:pressed"):
            inactive_handles = ", ".join(
                f'{selector}[previewAtMinimum="true"]::handle:{orientation}{state}'
                for selector in selectors[1:]
            )
            style += (inactive_handles
                      + f" {{background:{track}; border-color:{track};}}")
    return style


def obter_paleta_destaque_correcao(is_dark: bool) -> dict[str, str]:
    """Destaque compartilhado pelas duas revisões de sincronia."""
    if is_dark and tema_cobalto_ativo():
        return {"background": "#122d2c", "foreground": "#22c55e"}
    if is_dark:
        return {"background": "#3b3427", "foreground": "#c9a968"}
    return {"background": "#e7f2fa", "foreground": "#005999"}


def _action_palette(action: str, is_dark: bool):
    theme = "cobalto" if is_dark and tema_cobalto_ativo() else "escuro" if is_dark else "claro"
    colors = ACTION_PALETTES[theme]
    return colors[action], colors["sync_audio_disabled" if action == "sync_audio" else "disabled"]


def obter_cores_icone_acao(action: str, is_dark: bool) -> tuple[str, str]:
    """Reutiliza exatamente a paleta dos textos dos botões principais."""
    normal, disabled = _action_palette(action, is_dark)
    return normal[-1], disabled[1]


def obter_estilo_pressao_botao(*seletores: str, padding_vertical: int = 0) -> str:
    """Desloca o conteúdo sem alterar a altura disponível nem o contorno."""
    pressionados = ", ".join(f"{seletor}:pressed" for seletor in seletores)
    return (
        f"{pressionados} {{padding-top:{padding_vertical + BUTTON_PRESS_OFFSET}px; "
        f"padding-bottom:{padding_vertical - BUTTON_PRESS_OFFSET}px;}}"
    )


def obter_estilo_botoes_global(is_dark: bool, *, padding_vertical: int = 6) -> str:
    if is_dark and tema_cobalto_ativo():
        btn_bg, btn_text, btn_border = "#182233", "#9aa8ba", "#334155"
        hover_bg, hover_border, hover_text = "#122d2c", "#22c55e", "#ffffff"
        pressed_bg, pressed_border = "#0f3c2b", "#16a34a"
        disabled_bg, disabled_text, disabled_border = "#101826", "#64748b", "#202a3b"
        link_text, link_hover, link_pressed = "#9aa8ba", "#22c55e", "#16a34a"
    else:
        btn_bg = "#2d2d30" if is_dark else "#f1e9db"
        btn_text = "#e7d9b8" if is_dark else "#443b32"
        btn_border = "#665a43" if is_dark else "#e0d3c0"
        hover_bg = "#5a482a" if is_dark else "#007acc"
        hover_border = "#c9a968" if is_dark else "#005999"
        hover_text = "#e7d9b8" if is_dark else "#ffffff"
        pressed_bg = "#40341f" if is_dark else "#004c80"
        pressed_border = "#8f743f" if is_dark else "#007acc"
        disabled_bg = "#222224" if is_dark else "#eee5d8"
        disabled_text = "#666666" if is_dark else "#a39483"
        disabled_border = "#333333" if is_dark else "#e1d5c5"
        link_text = "#beb18f" if is_dark else "#786b5c"
        link_hover = "#e7d9b8" if is_dark else "#443b32"
        link_pressed = "#a89772" if is_dark else "#665848"

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: {btn_text};
            border: 1px solid {btn_border};
            border-radius: 5px;
            padding: {padding_vertical}px 14px;
            font-size: 13px;
        }}
        QPushButton:hover,
        QPushButton#previewLoop:checked:enabled,
        QPushButton#previewMoveAudio:checked:enabled,
        QPushButton#previewPauseMagnet:checked:enabled {{
            background-color: {hover_bg};
            border: 1px solid {hover_border};
            color: {hover_text};
        }}
        QPushButton:pressed,
        QPushButton#previewLoop:checked:enabled:pressed,
        QPushButton#previewMoveAudio:checked:enabled:pressed,
        QPushButton#previewPauseMagnet:checked:enabled:pressed {{
            background-color: {pressed_bg};
            border: 1px solid {pressed_border};
            color: {hover_text};
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 1px solid {disabled_border};
        }}
        /* Botão tipo link plano no diálogo de fator. */
        QPushButton#btnCli {{
            background-color: transparent;
            border: none;
            color: {link_text};
            text-decoration: underline;
            padding: 1px 2px;
        }}
        QPushButton#btnCli:hover {{
            background-color: transparent;
            border: none;
            color: {link_hover};
        }}
        QPushButton#btnCli:pressed {{
            background-color: transparent;
            border: none;
            color: {link_pressed};
        }}
        {obter_estilo_pressao_botao("QPushButton", padding_vertical=padding_vertical)}
        {obter_estilo_pressao_botao("QPushButton#btnCli", padding_vertical=1)}
    """


def obter_estilo_btn_utilitario(is_dark: bool) -> str:
    """Estilo compacto usado pelos atalhos de utilidade, como o SyncLog."""
    cobalt = is_dark and tema_cobalto_ativo()
    text_color = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
    disabled_text = "#64748b" if cobalt else "#666666" if is_dark else "#a39483"
    light_theme_hover = ""
    if not is_dark:
        light_theme_hover = """
            QPushButton:hover,
            QPushButton:pressed { color: #ffffff; }
        """
    return f"""
        QPushButton {{ color: {text_color}; }}
        QPushButton:hover {{ color: {text_color}; }}
        QPushButton:pressed {{ color: {text_color}; }}
        QPushButton:disabled {{ color: {disabled_text}; }}
        {light_theme_hover}
    """


def obter_estilo_abas(is_dark: bool) -> str:
    if is_dark and tema_cobalto_ativo():
        tab_pane_bg, tab_border, tab_bg = "#080c12", "#202a3b", "#101826"
        tab_separator = "#17202c"
        tab_text, tab_hover_bg, tab_hover_text = "#9aa8ba", "#122d2c", "#ffffff"
        tab_accent = "#22c55e"
    else:
        tab_pane_bg = "#1e1e1e" if is_dark else "#f7f3ea"
        tab_border = "#665a43" if is_dark else "#e5d9c7"
        tab_separator = "#3e392f" if is_dark else "#e9e1d6"
        tab_bg = "#252526" if is_dark else "#f1e9db"
        tab_text = "#beb18f" if is_dark else "#786b5c"
        tab_hover_bg = "#3b3427" if is_dark else "#faf4e9"
        tab_hover_text = "#e7d9b8" if is_dark else "#005999"
        tab_accent = "#c9a968" if is_dark else "#007acc"

    return f"""
        QTabWidget::pane {{
            border: 1px solid {tab_border};
            border-top-color: {tab_separator};
            background-color: {tab_pane_bg};
            top: -1px;
        }}
        QTabBar::tab {{
            background-color: {tab_bg};
            color: {tab_text};
            border: 1px solid {tab_border};
            border-top: 1px solid {tab_border};
            border-bottom-color: {tab_pane_bg};
            border-top-left-radius: 6px;
            border-top-right-radius: 6px;
            margin-right: 2px;
            padding: 8px 12px;
            font-size: 13px;
        }}
        QTabBar::tab:hover {{
            background-color: {tab_hover_bg};
            color: {tab_hover_text};
        }}
        QTabBar::tab:selected {{
            background-color: {tab_pane_bg};
            color: {tab_accent};
            font-weight: bold;
            border-top: 2px solid {tab_accent};
            border-bottom-color: {tab_pane_bg};
        }}
    """


def obter_estilo_btn_analyze(is_dark: bool, enabled: bool = True) -> str:
    action, disabled = _action_palette("analyze", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, btn_text = action
    disabled_bg, disabled_text, disabled_border = disabled

    if not enabled:
        return f"""
            QPushButton {{
                background-color: {disabled_bg};
                color: {disabled_text};
                border: 2px solid {disabled_border};
                border-radius: 6px;
                font-weight: bold;
                font-size: 15px;
            }}
            QPushButton:hover {{
                background-color: {disabled_bg};
                color: {disabled_text};
                border: 2px solid {disabled_border};
            }}
        """

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: {btn_text};
            font-weight: bold;
            font-size: 15px;
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: {btn_text};
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: {btn_text};
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 2px solid {disabled_border};
        }}
    """


def obter_estilo_btn_confirmar(is_dark: bool, font_size: int | None = 15) -> str:
    action, disabled = _action_palette("confirm", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, _ = action
    disabled_bg, disabled_text, _ = disabled
    font_size_rule = f"font-size: {font_size}px;" if font_size is not None else ""

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: #ffffff;
            font-weight: bold;
            {font_size_rule}
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: #ffffff;
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: #ffffff;
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 2px solid transparent;
        }}
    """


def obter_estilo_btn_cancel(is_dark: bool = True, font_size: int | None = 15) -> str:
    action, _ = _action_palette("cancel", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, _ = action
    font_size_rule = f"font-size: {font_size}px;" if font_size is not None else ""

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: #ffffff;
            font-weight: bold;
            {font_size_rule}
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: #ffffff;
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: #ffffff;
        }}
    """


def obter_estilo_btn_mux(is_dark: bool) -> str:
    action, disabled = _action_palette("mux", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, btn_text = action
    disabled_bg, disabled_text, _ = disabled

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: {btn_text};
            font-weight: bold;
            font-size: 15px;
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: {btn_text};
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: {btn_text};
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 2px solid transparent;
        }}
    """


def obter_estilo_btn_temporal(is_dark: bool) -> str:
    action, disabled = _action_palette("temporal", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, _ = action
    disabled_bg, disabled_text, _ = disabled

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: #ffffff;
            font-weight: bold;
            font-size: 15px;
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: #ffffff;
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: #ffffff;
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 2px solid transparent;
        }}
    """


def obter_estilo_btn_segmented(is_dark: bool) -> str:
    action, disabled = _action_palette("segmented", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, btn_text = action
    disabled_bg, disabled_text, _ = disabled

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: {btn_text};
            font-weight: bold;
            font-size: 15px;
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: {btn_text};
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: {btn_text};
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 2px solid transparent;
        }}
    """


def obter_estilo_btn_sync_audio(is_dark: bool) -> str:
    action, disabled = _action_palette("sync_audio", is_dark)
    btn_bg, btn_hover_bg, btn_hover_border, btn_pressed_bg, btn_pressed_border, _ = action
    disabled_bg, disabled_text, _ = disabled

    return f"""
        QPushButton {{
            background-color: {btn_bg};
            color: #ffffff;
            font-weight: bold;
            font-size: 15px;
            border: 2px solid transparent;
            border-radius: 6px;
        }}
        QPushButton:hover {{
            background-color: {btn_hover_bg};
            border: 2px solid {btn_hover_border};
            color: #ffffff;
        }}
        QPushButton:pressed {{
            background-color: {btn_pressed_bg};
            border: 2px solid {btn_pressed_border};
            color: #ffffff;
        }}
        QPushButton:disabled {{
            background-color: {disabled_bg};
            color: {disabled_text};
            border: 2px solid transparent;
        }}
    """
