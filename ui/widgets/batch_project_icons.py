"""Ícones Lucide dos cards e botões, tingidos com a cor do texto do tema.

Source: https://github.com/lucide-icons/lucide/tree/main/icons
Icons: folder-open, save, file-down, film, mic.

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

from PySide6.QtCore import QByteArray, QRectF, Qt
from PySide6.QtGui import QIcon, QPainter, QPixmap
from PySide6.QtSvg import QSvgRenderer


_PATHS = {
    "film": (
        '<rect width="18" height="18" x="3" y="3" rx="2" />'
        '<path d="M7 3v18" /><path d="M3 7.5h4" /><path d="M3 12h18" />'
        '<path d="M3 16.5h4" /><path d="M17 3v18" />'
        '<path d="M17 7.5h4" /><path d="M17 16.5h4" />'
    ),
    "mic": (
        '<path d="M12 19v3" /><path d="M19 10v2a7 7 0 0 1-14 0v-2" />'
        '<rect x="9" y="2" width="6" height="13" rx="3" />'
    ),
    "open": (
        '<path d="m6 14 1.5-2.9A2 2 0 0 1 9.24 10H20a2 2 0 0 1 1.94 2.5l-1.54 6a2 2 0 0 1-1.95 1.5H4a2 2 0 0 1-2-2V5a2 2 0 0 1 2-2h3.9a2 2 0 0 1 1.69.9l.81 1.2a2 2 0 0 0 1.67.9H18a2 2 0 0 1 2 2v2" />'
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
    icon = QIcon()
    for mode, tint in (
        (QIcon.Mode.Normal, color), (QIcon.Mode.Active, color),
        (QIcon.Mode.Disabled, disabled_color),
    ):
        svg = (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" '
            f'fill="none" stroke="{tint}" stroke-width="{stroke_width}" '
            'stroke-linecap="round" stroke-linejoin="round">'
            + _PATHS[action] + '</svg>'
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
