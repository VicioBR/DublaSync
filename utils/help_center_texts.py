"""Textos da ajuda, independentes dos catálogos das análises."""

_TEXT = {
    "pt-BR": {
        "title": "Central de Ajuda",
        "search": "Pesquisar no manual",
        "smaller": "Diminuir tamanho do texto",
        "larger": "Aumentar tamanho do texto",
        "chapters": "Capítulos",
        "contents": "Capítulos do manual",
        "reader": "Leitura do manual",
        "image_view": "Ilustração em tamanho original",
        "back": "Voltar",
        "forward": "Avançar",
        "previous": "Anterior",
        "next": "Próximo",
        "search_location": "Pesquisa",
        "search_results": "Resultados da pesquisa",
        "no_results": "Nenhum resultado para <b>{query}</b>.",
        "one_result": "1 resultado para <b>{query}</b>.",
        "many_results": "{count} resultados para <b>{query}</b>.",
        "no_manual_title": "Manual indisponível",
        "no_manual": "Confira se a pasta manual está instalada junto ao DublaSync e contém um manifesto válido.",
        "no_chapter_title": "Capítulo indisponível",
        "no_chapter": "O arquivo desta seção do manual está ausente ou inválido. Você pode consultar os demais capítulos.",
        "no_style": "O arquivo de estilos do manual está ausente ou inválido.",
        "no_image": "Há imagens indisponíveis neste capítulo.",
        "incomplete_search": "Alguns capítulos estão indisponíveis para pesquisa.",
        "hint": "Pressione F1 para obter ajuda.",
        "shortcut_hint": "Pressione {key} para obter ajuda.",
    },
    "en": {
        "title": "Help Center",
        "search": "Search the manual",
        "smaller": "Decrease text size",
        "larger": "Increase text size",
        "chapters": "Chapters",
        "contents": "Manual chapters",
        "reader": "Manual reading pane",
        "image_view": "Full-size illustration",
        "back": "Back",
        "forward": "Forward",
        "previous": "Previous",
        "next": "Next",
        "search_location": "Search",
        "search_results": "Search results",
        "no_results": "No results for <b>{query}</b>.",
        "one_result": "1 result for <b>{query}</b>.",
        "many_results": "{count} results for <b>{query}</b>.",
        "no_manual_title": "Manual unavailable",
        "no_manual": "Check that the manual folder is installed alongside DublaSync and contains a valid manifest.",
        "no_chapter_title": "Chapter unavailable",
        "no_chapter": "This section's file is missing or invalid. You can still read the other chapters.",
        "no_style": "The manual stylesheet is missing or invalid.",
        "no_image": "Some images in this chapter are unavailable.",
        "incomplete_search": "Some chapters are unavailable for search.",
        "hint": "Press F1 for help.",
        "shortcut_hint": "Press {key} for help.",
    },
}


def help_locale(locale: str) -> str:
    return "pt-BR" if locale.replace("_", "-").casefold() in {"pt", "pt-br"} else "en"


def help_text(locale: str, message: str, **values) -> str:
    return _TEXT[help_locale(locale)][message].format(**values)
