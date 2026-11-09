"""Helpers compartilhados para traduções com texto de fallback."""

from utils.translations import tr


def tr_or_fallback(chave: str, fallback: str) -> str:
    """Retorna a tradução da chave ou o texto de fallback quando ela não existe."""
    texto = tr(chave)
    return texto if texto != chave else fallback
