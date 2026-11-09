"""Preferência persistente e seleção por idioma dos metadados da extração."""

import re

from PySide6.QtCore import QLocale, QSettings

from utils.translations import tr


PREFERRED_LANGUAGE_KEY = "extract_preferred_language"
DEFAULT_LANGUAGE = "pt-br"
_NAME_KEYS = {
    "pt-br": "portuguese_brazil", "pt-pt": "portuguese_portugal",
    "en": "english", "es": "spanish", "fr": "french", "de": "german",
    "it": "italian", "ja": "japanese", "ko": "korean", "hu": "hungarian", "ru": "russian",
    "zh": "chinese", "ar": "arabic", "hi": "hindi", "pl": "polish",
    "nl": "dutch", "tr": "turkish",
    "en-us": "english_us", "en-gb": "english_uk", "es-419": "spanish_latam",
    "cmn": "chinese_mandarin", "yue": "chinese_cantonese",
    "sv": "swedish", "da": "danish", "fi": "finnish", "el": "greek",
    "cs": "czech", "ro": "romanian", "uk": "ukrainian", "vi": "vietnamese",
    "id": "indonesian", "th": "thai",
}


def normalize_language(value: str) -> str:
    code = str(value or "").strip().replace("_", "-").casefold()
    if code in {"português", "portugues", "portuguese"}:
        return "pt"
    if not re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})*", code):
        return ""
    base, *suffix = code.split("-")
    # Formas extlang e primárias equivalentes no IETF BCP 47.
    if base in {"zh", "chi", "zho"} and suffix and suffix[0] in {"cmn", "yue"}:
        base = suffix.pop(0)
    if base in {"cmn", "yue"}:
        return "-".join((base, *suffix))
    language = QLocale.codeToLanguage(base)
    if language == QLocale.Language.AnyLanguage:
        return ""
    return "-".join((QLocale.languageToCode(language), *suffix))


def ietf_language_tag(code: str) -> str:
    """Apresenta idioma, escrita e região como pt-BR, en-US ou cmn-Hans-CN."""
    normalized = normalize_language(code)
    base, *suffix = normalized.split("-")
    return "-".join((base, *(
        part.title() if len(part) == 4 and part.isalpha()
        else part.upper() if len(part) == 2 and part.isalpha() else part
        for part in suffix
    )))


def language_name(code: str) -> str:
    normalized = normalize_language(code)
    if normalized == "pt":
        return tr("language_portuguese")
    if normalized in _NAME_KEYS:
        return tr("language_" + _NAME_KEYS[normalized])
    language = QLocale.codeToLanguage(normalized.split("-", 1)[0])
    # QLocale(language) pode voltar ao idioma do sistema quando não há locale.
    # languageToString consulta o nome do idioma sem essa substituição.
    return QLocale.languageToString(language)


def available_languages() -> list[tuple[str, str]]:
    """Lista curta de idiomas principais com códigos ISO/BCP 47 do MKVToolNix."""
    return sorted(((code, language_name(code)) for code in _NAME_KEYS), key=lambda item: item[1].casefold())


def configured_language(settings: QSettings | None = None) -> str:
    settings = settings if settings is not None else QSettings("Vicio", "DublaSync")
    code = normalize_language(settings.value(PREFERRED_LANGUAGE_KEY, DEFAULT_LANGUAGE))
    if code in _NAME_KEYS:
        return code
    return DEFAULT_LANGUAGE


def save_language(code: str, settings: QSettings | None = None) -> None:
    normalized = normalize_language(code)
    if normalized not in _NAME_KEYS:
        raise ValueError(code)
    settings = settings if settings is not None else QSettings("Vicio", "DublaSync")
    settings.setValue(PREFERRED_LANGUAGE_KEY, normalized)
    settings.sync()


def track_language(entry) -> str:
    return normalize_language(entry.language_ietf) or normalize_language(entry.language)


def _matches_language(code: str, target: str) -> bool:
    if not code:
        return False
    base, *suffix = code.split("-")
    target_base, *target_suffix = target.split("-")
    if target == "zh" and base in {"cmn", "yue"}:
        return True
    return base == target_base and all(part in suffix for part in target_suffix)


def preferred_track_indexes(entries: list, preferred: str) -> set[int]:
    """Preserva o fallback brasileiro por arquivo; idiomas gerais aceitam variantes."""
    codes = [track_language(entry) for entry in entries]
    brazilian_sources = {
        entry.source_path for entry, code in zip(entries, codes)
        if entry.kind in {"audio", "subtitle"} and _matches_language(code, "pt-br")
    }
    selected = set()
    for index, (entry, code) in enumerate(zip(entries, codes)):
        if entry.kind not in {"audio", "subtitle"}:
            continue
        target = "pt" if preferred == "pt-br" and entry.source_path not in brazilian_sources else preferred
        if _matches_language(code, target):
            selected.add(index)
    return selected
