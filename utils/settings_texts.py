"""Textos da página integrada de configurações."""

from utils.translations import get_idioma


_TEXTS = {
    "pt": {
        "subtitle": "Personalize o DublaSync em um só lugar.",
        "appearance": "Aparência e idioma", "theme": "Tema", "language": "Idioma",
        "extraction": "Extração", "track_language": "Idioma preferido das trilhas (IETF)",
        "track_language_hint": "Define a tag IETF do botão na aba Extrair, como pt-BR, en-US ou pt-PT. A escolha é salva automaticamente, sem alterar o idioma da interface. Idiomas gerais incluem variantes; opções regionais exigem a região nos metadados. Português (Brasil) usa outras trilhas em português quando não há brasileiras.",
        "light": "Claro", "dark": "Escuro", "cobalt": "Cobalto",
        "output": "Pasta de saída", "source": "Pasta do arquivo de origem",
        "custom": "Pasta personalizada", "no_folder": "Nenhuma pasta personalizada",
        "choose": "Escolher pasta", "open": "Abrir pasta", "analysis": "Análise",
        "temporal": "Variação Temporal", "segmented": "Variação Segmentada",
        "positive": "Positiva", "negative": "Negativa", "defaults": "Padrões",
        "apply_limits": "Aplicar limites", "limits_saved": "Limites salvos para as próximas análises.",
        "limits_hint": "Configure os limites positivos e negativos de cada análise. Passe o mouse sobre os campos para consultar as faixas permitidas.",
        "tools": "Ferramentas", "use_mkv": "Usar MKVToolNix",
        "no_mkv": "Nenhuma pasta do MKVToolNix configurada",
        "ffmpeg_found": "FFmpeg localizado", "ffmpeg_missing": "FFmpeg não localizado",
        "restore": "Restaurar configurações",
        "restore_hint": "Escolha quais opções restaurar na janela de confirmação.",
    },
    "en": {
        "subtitle": "Customize DublaSync in one place.",
        "appearance": "Appearance and language", "theme": "Theme", "language": "Language",
        "extraction": "Extraction", "track_language": "Preferred track language (IETF)",
        "track_language_hint": "Sets the IETF tag for the Extract tab button, such as pt-BR, en-US or pt-PT. Saved automatically without changing the interface language. General languages include variants; regional options require the region in the metadata. Portuguese (Brazil) uses other Portuguese tracks when no Brazilian tracks are found.",
        "light": "Light", "dark": "Dark", "cobalt": "Cobalt",
        "output": "Output folder", "source": "Source file folder",
        "custom": "Custom folder", "no_folder": "No custom folder selected",
        "choose": "Choose folder", "open": "Open folder", "analysis": "Analysis",
        "temporal": "Temporal variation", "segmented": "Segmented variation",
        "positive": "Positive", "negative": "Negative", "defaults": "Defaults",
        "apply_limits": "Apply limits", "limits_saved": "Limits saved for the next analyses.",
        "limits_hint": "Set the positive and negative limits for each analysis. Hover over the fields to see the allowed ranges.",
        "tools": "Tools", "use_mkv": "Use MKVToolNix",
        "no_mkv": "No MKVToolNix folder configured",
        "ffmpeg_found": "FFmpeg found", "ffmpeg_missing": "FFmpeg not found",
        "restore": "Reset settings",
        "restore_hint": "Choose which options to reset in the confirmation window.",
    },
    "es": {
        "subtitle": "Personalice DublaSync en un solo lugar.",
        "appearance": "Apariencia e idioma", "theme": "Tema", "language": "Idioma",
        "extraction": "Extracción", "track_language": "Idioma preferido de las pistas (IETF)",
        "track_language_hint": "Define la etiqueta IETF del botón en Extraer, como pt-BR, en-US o pt-PT. Se guarda automáticamente sin cambiar el idioma de la interfaz. Los idiomas generales incluyen variantes; las opciones regionales requieren la región en los metadatos. Portugués (Brasil) usa otras pistas en portugués cuando no hay brasileñas.",
        "light": "Claro", "dark": "Oscuro", "cobalt": "Cobalto",
        "output": "Carpeta de salida", "source": "Carpeta del archivo de origen",
        "custom": "Carpeta personalizada", "no_folder": "Ninguna carpeta personalizada",
        "choose": "Seleccionar carpeta", "open": "Abrir carpeta", "analysis": "Análisis",
        "temporal": "Variación temporal", "segmented": "Variación por tramos",
        "positive": "Positiva", "negative": "Negativa", "defaults": "Predeterminados",
        "apply_limits": "Aplicar límites", "limits_saved": "Límites guardados para los próximos análisis.",
        "limits_hint": "Configure los límites positivos y negativos de cada análisis. Pase el ratón sobre los campos para consultar los rangos permitidos.",
        "tools": "Herramientas", "use_mkv": "Usar MKVToolNix",
        "no_mkv": "Ninguna carpeta de MKVToolNix configurada",
        "ffmpeg_found": "FFmpeg encontrado", "ffmpeg_missing": "FFmpeg no encontrado",
        "restore": "Restablecer configuración",
        "restore_hint": "Elija qué opciones restablecer en la ventana de confirmación.",
    },
}


def settings_text(key: str) -> str:
    return _TEXTS.get(get_idioma(), _TEXTS["pt"]).get(key, _TEXTS["pt"].get(key, key))
