"""Ícones vetoriais dos cards e botões, tingidos com a cor do texto do tema.
Os símbolos sync_* são desenhos próprios das barras de ações principais.

Source: https://github.com/lucide-icons/lucide/tree/main/icons
Icons: folder-open, folder-output, save, file-down, film, mic, circle-help.

ISC License
Copyright (c) 2026 Lucide Icons and Contributors

Permission to use, copy, modify, and/or distribute this software for any
purpose with or without fee is hereby granted, provided that the above
copyright notice and this permission notice appear in all copies.
THE SOFTWARE IS PROVIDED "AS IS" AND THE AUTHOR DISCLAIMS ALL WARRANTIES
WITH REGARD TO THIS SOFTWARE INCLUDING ALL IMPLIED WARRANTIES OF
MERCHANTABILITY AND FITNESS. IN NO EVENT SHALL THE AUTHOR BE LIABLE FOR
ANY SPECIAL, DIRECT, INDIRECT, OR CONSEQUENTIAL DAMAGES OR ANY DAMAGES
WHATSOEVER RESULTING FROM LOSS OF USE, DATA OR PROFITS, WHETHER IN AN
ACTION OF CONTRACT, NEGLIGENCE OR OTHER TORTIOUS ACTION, ARISING OUT OF
OR IN CONNECTION WITH THE USE OR PERFORMANCE OF THIS SOFTWARE.
"""

from functools import lru_cache

from PySide6.QtCore import QByteArray, QRectF, QSize, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer
from PySide6.QtWidgets import QPushButton

from ui.styles import obter_cores_icone_acao


SYNC_ACTION_ICON_SIZE = 20
SYNC_ACTION_COMPACT_ICON_SIZE = 24
SYNC_ACTION_ICON_SPACING = 4


_PATHS = {
    # Símbolos da barra principal, conforme o esboço aprovado.
    "sync_analyze": (
        '<circle cx="10" cy="10" r="7.2" />'
        '<path d="m15.3 15.3 6 6M4.8 10h2.6l1.4-2.9 2.3 5.8 1.5-2.9h2.4" />'
    ),
    "sync_mux": (
        '<rect x="2.2" y="4.2" width="19.6" height="15.6" rx="1.5" />'
        '<path d="M6.8 4.2v15.6M17.2 4.2v15.6M2.2 9.4h4.6M2.2 14.6h4.6M17.2 9.4h4.6M17.2 14.6h4.6" />'
        '<path d="M9.6 8.5 15.2 12 9.6 15.5Z" fill="currentColor" stroke="none" />'
    ),
    "sync_sync_audio": (
        # As pontas são tangenciais e ficam fora da área da nota musical.
        '<g id="sync-arrows">'
        '<path d="M2.6 10A9.6 9.6 0 0 1 20.3 6.7M21.4 14A9.6 9.6 0 0 1 3.7 17.3" />'
        '<path d="M21.8 3.7 22.1 8.7 18.3 7.9Z M2.2 20.3 1.9 15.3 5.7 16.1Z" '
        'fill="currentColor" stroke="none" />'
        '</g>'
        '<g id="sync-note" fill="currentColor" stroke="none">'
        '<path d="M9.9 9.1 16 7.8V14.6H14.4V10.6L11.5 11.2V16.1H9.9Z" />'
        '<ellipse cx="9.3" cy="16" rx="2" ry="1.4" />'
        '<ellipse cx="13.8" cy="14.6" rx="2.2" ry="1.4" />'
        '</g>'
    ),
    "sync_temporal": (
        '<circle cx="12" cy="12" r="9.5" /><path d="M12 6.5v5.5l3.6 2.1" />'
    ),
    "sync_segmented": (
        '<path d="M3 3v18h18M9 7.5h7M13 12.5h7M7 17.5h7" />'
    ),
    "sync_extract": (
        '<path d="M3 4.2h18M3 9h9M3 13.8h9M3 18.6h9M17.4 9v12M14 17.6l3.4 3.4 3.4-3.4" />'
    ),
    "sync_cancel": (
        '<circle cx="12" cy="12" r="9.5" /><path d="m8.2 8.2 7.6 7.6M15.8 8.2l-7.6 7.6" />'
    ),
    "film": (
        '<rect width="18" height="18" x="3" y="3" rx="2" />'
        '<path d="M7 3v18" /><path d="M3 7.5h4" /><path d="M3 12h18" />'
        '<path d="M3 16.5h4" /><path d="M17 3v18" />'
        '<path d="M17 7.5h4" /><path d="M17 16.5h4" />'
    ),
    "audio-waveform": (
        '<path d="M3 10v4M7.5 5v14M12 2v20M16.5 7v10M21 10v4" />'
    ),
    "mic": (
        '<path d="M12 19v3" /><path d="M19 10v2a7 7 0 0 1-14 0v-2" />'
        '<rect x="9" y="2" width="6" height="13" rx="3" />'
    ),
    "circle-help": (
        '<circle cx="12" cy="12" r="10" />'
        '<path d="M9.1 9a3 3 0 0 1 5.8 1c0 2-3 3-3 4M12 17h.01" />'
    ),
    "open": (
        '<path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2" />'
    ),
    "folder-output": (
        '<path d="M2 7.5V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H20a2 2 0 0 1 2 2v10a2 2 0 0 1-2 2H4a2 2 0 0 1-2-1.5" />'
        '<path d="M2 13h10" /><path d="m5 10-3 3 3 3" />'
    ),
    "save": (
        '<path d="M15.2 3a2 2 0 0 1 1.4.6l3.8 3.8a2 2 0 0 1 .6 1.4V19a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2z" />'
        '<path d="M17 21v-7a1 1 0 0 0-1-1H8a1 1 0 0 0-1 1v7" />'
        '<path d="M7 3v4a1 1 0 0 0 1 1h7" />'
    ),
    "report": (
        '<path d="M6 22a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h8a2.4 2.4 0 0 1 1.704.706l3.588 3.588A2.4 2.4 0 0 1 20 8v12a2 2 0 0 1-2 2z" />'
        '<path d="M14 2v5a1 1 0 0 0 1 1h5" />'
        '<path d="M12 18v-6" /><path d="m9 15 3 3 3-3" />'
    ),
}


def project_action_icon(
    action: str, color: str, disabled_color: str, *, size: int = 14, stroke_width: float = 2,
) -> QIcon:
    return QIcon(_cached_project_icon(action, color, disabled_color, size, stroke_width))


def sync_action_icon(action: str, is_dark: bool, *, size: int = SYNC_ACTION_ICON_SIZE) -> QIcon:
    """Ícone principal com cores do tema e contraste no estado desabilitado."""
    palette_action = "analyze" if action == "extract" else action
    color, disabled = obter_cores_icone_acao(palette_action, is_dark)
    if action == "extract" and not is_dark:
        disabled = "#6b6053"
    return project_action_icon(
        "sync_" + action, color, disabled, size=size, stroke_width=2.2,
    )


def set_sync_action_icon(
    button: QPushButton, action: str, is_dark: bool, *, size: int = SYNC_ACTION_ICON_SIZE,
) -> None:
    button.setIconSize(QSize(size, size))
    icon = sync_action_icon(action, is_dark, size=size)
    if button.icon().cacheKey() != icon.cacheKey():
        button.setIcon(icon)


@lru_cache(maxsize=96)
def _cached_project_icon(action, color, disabled_color, size, stroke_width):
    """Cache limitado dos ícones vetoriais já rasterizados por tema e geometria."""
    icon = QIcon()
    for mode, tint in (
        (QIcon.Mode.Normal, color), (QIcon.Mode.Active, color),
        (QIcon.Mode.Disabled, disabled_color),
    ):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
            f'fill="none" stroke="{tint}" stroke-width="{stroke_width}" '
            'stroke-linecap="round" stroke-linejoin="round">'
            + _PATHS[action].replace("currentColor", tint) + '</svg>'
        )
        renderer = QSvgRenderer(QByteArray(svg.encode("utf-8")))
        for scale in (1, 2, 3):
            pixmap = QPixmap(size * scale, size * scale)
            pixmap.setDevicePixelRatio(scale)
            pixmap.fill(Qt.GlobalColor.transparent)
            painter = QPainter(pixmap)
            try:
                renderer.render(painter, QRectF(0, 0, size, size))
            finally:
                painter.end()
            icon.addPixmap(pixmap, mode)
    return icon
