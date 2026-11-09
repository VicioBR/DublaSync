"""Formatação de números exibidos na interface, conforme o idioma do DublaSync."""
import re

from PySide6.QtCore import QLocale

from utils.translations import get_idioma


def format_milliseconds(value: float, decimals: int = 0, always_sign: bool = False) -> str:
    """Número em ms com milhar e decimal locais; a unidade fica a cargo do texto."""
    locale = QLocale({"pt": "pt_BR", "en": "en_US", "es": "es_ES"}.get(get_idioma(), "pt_BR"))
    if decimals == 0:
        rounded = int(round(float(value)))
        text = locale.toString(rounded)
    else:
        rounded = round(float(value), decimals)
        text = locale.toString(rounded, "f", decimals)
    return "+" + text if always_sign and rounded >= 0 else text


def parse_localized_number(text: str) -> float:
    """Aceita milhar do idioma ativo e também decimais simples já digitados."""
    text = text.strip().replace("\u00a0", "").replace("\u202f", "")
    group, decimal = (".", ",") if get_idioma() in {"pt", "es"} else (",", ".")
    grouped = rf"[+-]?\d{{1,3}}(?:\{group}\d{{3}})+(?:\{decimal}\d+)?"
    if re.fullmatch(grouped, text):
        return float(text.replace(group, "").replace(decimal, "."))
    if re.fullmatch(r"[+-]?\d+(?:[.,]\d+)?", text):
        return float(text.replace(",", "."))
    raise ValueError("Número inválido")
