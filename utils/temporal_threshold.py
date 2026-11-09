"""Limites compartilhados da análise temporal."""

DEFAULT_VARIATION_MS = 100
DEFAULT_NEGATIVE_VARIATION_MS = 50
MIN_VARIATION_MS = 60
MIN_NEGATIVE_VARIATION_MS = 50
MAX_VARIATION_MS = 15_000
MAX_LEVEL_TOLERANCE_MS = 150


def clamp_variation_seconds(value: float) -> float:
    """Normaliza o limite configurado para a faixa aceita pelo programa."""
    try:
        milliseconds = round(float(value) * 1000.0)
    except (TypeError, ValueError, OverflowError):
        milliseconds = DEFAULT_VARIATION_MS
    milliseconds = max(MIN_VARIATION_MS, min(MAX_VARIATION_MS, milliseconds))
    return milliseconds / 1000.0


def clamp_negative_variation_seconds(value: float) -> float:
    """Guarda a magnitude do limite negativo, com precisão de um milissegundo."""
    try:
        milliseconds = round(abs(float(value)) * 1000.0)
    except (TypeError, ValueError, OverflowError):
        milliseconds = DEFAULT_NEGATIVE_VARIATION_MS
    milliseconds = max(MIN_NEGATIVE_VARIATION_MS, min(MAX_VARIATION_MS, milliseconds))
    return milliseconds / 1000.0


def level_tolerance_seconds(min_variation_seconds: float,
                            min_negative_variation_seconds: float | None = None) -> float:
    """Mantém o TOL abaixo do salto mínimo, limitado ao comportamento anterior."""
    variation = clamp_variation_seconds(min_variation_seconds)
    if min_negative_variation_seconds is not None:
        variation = min(variation, clamp_negative_variation_seconds(min_negative_variation_seconds))
    return min(MAX_LEVEL_TOLERANCE_MS / 1000.0, variation / 2.0)


def format_variation(value_seconds: float, decimal_separator: str = ".") -> str:
    """Formata o limite em uma unidade curta e legível."""
    seconds = clamp_variation_seconds(value_seconds)
    return _format_variation_seconds(seconds, decimal_separator)


def format_negative_variation(value_seconds: float, decimal_separator: str = ".") -> str:
    return _format_variation_seconds(clamp_negative_variation_seconds(value_seconds), decimal_separator)


def format_variation_limits(positive_seconds: float, negative_seconds: float,
                            decimal_separator: str = ".") -> str:
    return (f"+{format_variation(positive_seconds, decimal_separator)} / "
            f"−{format_negative_variation(negative_seconds, decimal_separator)}")


def _format_variation_seconds(seconds: float, decimal_separator: str) -> str:
    milliseconds = int(round(seconds * 1000.0))
    if milliseconds < 1000:
        return f"{milliseconds}ms"
    if milliseconds % 1000 == 0:
        return f"{milliseconds // 1000}s"
    value = f"{seconds:.3f}".rstrip("0").rstrip(".")
    if decimal_separator != ".":
        value = value.replace(".", decimal_separator)
    return f"{value}s"
