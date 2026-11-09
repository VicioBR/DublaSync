"""Textos compartilhados do histórico de checkpoints."""

from utils.translations import get_idioma


_TEXTS = {
    "pt": {
        "undo_button": "Desfazer", "redo_button": "Refazer",
        "undo": "Desfazer ajuste", "redo": "Refazer ajuste",
        "invalid": "Os ajustes de revisão são inválidos.",
        "invalid_points": "Corrija os valores ou tempos inválidos da tabela.",
    },
    "en": {
        "undo_button": "Undo", "redo_button": "Redo",
        "undo": "Undo edit", "redo": "Redo edit",
        "invalid": "The review edits are invalid.",
        "invalid_points": "Fix invalid values or times in the table.",
    },
    "es": {
        "undo_button": "Deshacer", "redo_button": "Rehacer",
        "undo": "Deshacer ajuste", "redo": "Rehacer ajuste",
        "invalid": "Los ajustes de revisión no son válidos.",
        "invalid_points": "Corrija los valores o tiempos inválidos de la tabla.",
    },
}


def review_text(key, **values):
    return _TEXTS.get(get_idioma(), _TEXTS["pt"])[key].format(**values)
