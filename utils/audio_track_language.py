"""Idioma da faixa a partir dos metadados, sem inferência pelo nome do arquivo."""

import re

from PySide6.QtCore import QLocale


def audio_track_language(stream: dict) -> str | None:
    """Normaliza códigos ISO equivalentes, como por/pt e ger/deu/de."""
    tags = {
        str(key).casefold(): value
        for key, value in (stream.get("tags") or {}).items()
    }
    for key in ("language_ietf", "language-ietf", "language"):
        code = str(tags.get(key) or "").strip().lower().replace("_", "-")
        if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", code):
            continue
        language = QLocale.codeToLanguage(code.split("-", 1)[0])
        if language != QLocale.Language.AnyLanguage:
            return QLocale.languageToCode(language) or None
    return None
