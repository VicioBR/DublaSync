"""Textos para salvar e abrir projetos de sincronização."""

from utils.translations import get_idioma


_TEXT = {
    "pt": {
        "close_title": "Confirmar fechamento",
        "close_question": "Deseja realmente fechar a janela de análise?",
        "close_save_question": "Deseja salvar as alterações antes de sair?",
        "close_unsaved": "As alterações não salvas serão perdidas ao fechar a janela.",
        "too_large": "O projeto excede o limite de 64 MiB.",
        "button": "Salvar Projeto", "export": "Exportar", "import": "Importar",
        "open": "Importar projeto de sincronização", "save": "Exportar projeto de sincronização",
        "name": "Projeto de sincronização.json",
        "reference": "Localizar mídia de referência - {name}", "dubbing": "Localizar dublagem - {name}",
        "invalid": "O arquivo não é um projeto de sincronização válido do DublaSync.",
        "replace": "Importar este projeto substituirá a revisão ou as mídias atualmente carregadas. Deseja continuar?",
        "different_media": "O arquivo selecionado é diferente da mídia salva no projeto: {name}",
        "locate_subtitle": "Localizar legenda externa - {name}",
        "different_subtitle": "A legenda selecionada ou o par IDX/SUB difere do que foi salvo no projeto: {name}",
        "missing_track": "A faixa de áudio salva não foi encontrada em {name}.",
        "source_destination": "Escolha um destino diferente dos arquivos de mídia do projeto.",
        "saved": "Projeto exportado.",
    },
    "en": {
        "close_title": "Confirm close",
        "close_question": "Are you sure you want to close the analysis window?",
        "close_save_question": "Do you want to save your changes before closing?",
        "close_unsaved": "Unsaved changes will be lost when you close the window.",
        "too_large": "The project exceeds the 64 MiB limit.",
        "button": "Save Project", "export": "Export", "import": "Import",
        "open": "Import sync project", "save": "Export sync project",
        "name": "Sync project.json",
        "reference": "Locate reference media - {name}", "dubbing": "Locate dubbing - {name}",
        "invalid": "This file is not a valid DublaSync sync project.",
        "replace": "Importing this project will replace the current review or loaded media. Continue?",
        "different_media": "The selected file differs from the media saved in the project: {name}",
        "locate_subtitle": "Locate external subtitle - {name}",
        "different_subtitle": "The selected subtitle or IDX/SUB pair differs from the one saved in the project: {name}",
        "missing_track": "The saved audio track was not found in {name}.",
        "source_destination": "Choose a destination different from the project's media files.",
        "saved": "Project exported.",
    },
    "es": {
        "close_title": "Confirmar cierre",
        "close_question": "¿Realmente desea cerrar la ventana de análisis?",
        "close_save_question": "¿Desea guardar los cambios antes de salir?",
        "close_unsaved": "Los cambios no guardados se perderán al cerrar la ventana.",
        "too_large": "El proyecto supera el límite de 64 MiB.",
        "button": "Guardar proyecto", "export": "Exportar", "import": "Importar",
        "open": "Importar proyecto de sincronización", "save": "Exportar proyecto de sincronización",
        "name": "Proyecto de sincronización.json",
        "reference": "Localizar medio de referencia - {name}", "dubbing": "Localizar doblaje - {name}",
        "invalid": "El archivo no es un proyecto de sincronización válido de DublaSync.",
        "replace": "Importar este proyecto reemplazará la revisión o los medios cargados. ¿Desea continuar?",
        "different_media": "El archivo seleccionado es distinto del medio guardado en el proyecto: {name}",
        "locate_subtitle": "Localizar subtítulo externo - {name}",
        "different_subtitle": "El subtítulo seleccionado o el par IDX/SUB difiere del guardado en el proyecto: {name}",
        "missing_track": "No se encontró la pista de audio guardada en {name}.",
        "source_destination": "Elija un destino diferente de los archivos de medios del proyecto.",
        "saved": "Proyecto exportado.",
    },
}


def analysis_project_text(key):
    return _TEXT.get(get_idioma(), _TEXT["pt"]).get(key, key)
