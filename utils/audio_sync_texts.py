"""Textos localizados usados pela sincronização de áudio."""

from utils.translations import get_idioma
_AUDIO_SYNC_TEXTS = {
    "pt": {
        "btn": "Sincronizar Áudio",
        "btn_ajustar_fps": "Ajustar FPS",
        "titulo": "Sincronizar Áudio",
        "arquivo": "Arquivo dublado: ",
        "offset_lbl": "Ajuste de sincronização (ms): ",
        "offset_nota": (
            "Valores positivos atrasam o áudio, adicionando silêncio ao início.\n"
            "Valores negativos adiantam o áudio, removendo o início.\n\n"
            "Uma análise anterior foi encontrada. O ajuste de sincronização foi "
            "preenchido automaticamente, mas você pode alterá-lo antes de prosseguir."
        ),
        "offset_nota_sem_analise": (
            "Valores positivos atrasam o áudio, adicionando silêncio ao início.\n"
            "Valores negativos adiantam o áudio, removendo o início."
        ),
        "offset_placeholder": "1.000 ou -1.000",
        "offset_invalido": "Valor inválido. Digite um número em milissegundos.",
        "recode_titulo": "Recodificação necessária",
        "recode_msg": (
            "O áudio precisa ser recodificado para aplicar o offset.\n\n"
            "Arquivo: {arquivo}\n"
            "Codec de entrada: {entrada}\n"
            "Codec de saída: {saida}\n"
            "Extensão de saída: {ext}\n\n"
            "Deseja prosseguir?"
        ),
        "btn_prosseguir": "Prosseguir",
        "inicio": "Iniciando sincronização de áudio com offset {v} ms...",
        "concluido": "Áudio sincronizado com sucesso: {arquivo}",
        "concluido_sem_recode": "[ÁUDIO] Processo concluído SEM recodificação (stream copy).",
        "concluido_com_recode": "[ÁUDIO] Processo concluído COM recodificação (codec: {codec}).",
        "synclog_titulo": "[SINCRONIZAÇÃO DE ÁUDIO]",
        "synclog_origem": "Arquivo de origem:",
        "synclog_saida": "Arquivo gerado:",
        "synclog_offset": "Offset aplicado:",
        "synclog_status": "Status:",
        "synclog_props": "Propriedades:",
        "status_sem_recode": "SEM recodificação (stream copy)",
        "status_com_recode": "COM recodificação (codec: {codec})",
        "sem_arquivo": "Nenhum arquivo dublado carregado.",
        "sem_analise": "Execute primeiro a análise para liberar o botão Sincronizar Áudio.",
        "obtendo_ext": "Determinando extensão de saída...",
        "falha_props": "Não foi possível ler as propriedades de áudio do arquivo dublado.",
    },
    "en": {
        "btn": "Sync Audio",
        "btn_ajustar_fps": "Adjust FPS",
        "titulo": "Sync Audio",
        "arquivo": "Dubbed file: ",
        "offset_lbl": "Sync adjustment (ms): ",
        "offset_nota": (
            "Positive values delay the audio by adding silence at the beginning.\n"
            "Negative values advance the audio by removing the beginning.\n\n"
            "A previous analysis was found. The sync adjustment was filled in "
            "automatically, but you can change it before proceeding."
        ),
        "offset_nota_sem_analise": (
            "Positive values delay the audio by adding silence at the beginning.\n"
            "Negative values advance the audio by removing the beginning."
        ),
        "offset_placeholder": "1,000 or -1,000",
        "offset_invalido": "Invalid value. Enter a number in milliseconds.",
        "recode_titulo": "Re-encoding required",
        "recode_msg": (
            "The audio must be re-encoded to apply the offset.\n\n"
            "File: {arquivo}\n"
            "Input codec: {entrada}\n"
            "Output codec: {saida}\n"
            "Output extension: {ext}\n\n"
            "Do you want to proceed?"
        ),
        "btn_prosseguir": "Proceed",
        "inicio": "Starting audio sync with offset {v} ms...",
        "concluido": "Audio synced successfully: {arquivo}",
        "concluido_sem_recode": "[AUDIO] Process completed WITHOUT re-encoding (stream copy).",
        "concluido_com_recode": "[AUDIO] Process completed WITH re-encoding (codec: {codec}).",
        "synclog_titulo": "[AUDIO SYNCHRONIZATION]",
        "synclog_origem": "Source file:",
        "synclog_saida": "Output file:",
        "synclog_offset": "Applied offset:",
        "synclog_status": "Status:",
        "synclog_props": "Properties:",
        "status_sem_recode": "WITHOUT re-encoding (stream copy)",
        "status_com_recode": "WITH re-encoding (codec: {codec})",
        "sem_arquivo": "No dubbed file loaded.",
        "sem_analise": "Run the analysis first to enable the Sync Audio button.",
        "obtendo_ext": "Determining output extension...",
        "falha_props": "Could not read audio properties from the dubbed file.",
    },
    "es": {
        "btn": "Sincronizar Audio",
        "btn_ajustar_fps": "Ajustar FPS",
        "titulo": "Sincronizar Audio",
        "arquivo": "Archivo doblado: ",
        "offset_lbl": "Ajuste de sincronización (ms): ",
        "offset_nota": (
            "Los valores positivos retrasan el audio, añadiendo silencio al inicio.\n"
            "Los valores negativos adelantan el audio, eliminando el inicio.\n\n"
            "Se encontró un análisis anterior. El ajuste de sincronización se "
            "rellenó automáticamente, pero puede modificarlo antes de continuar."
        ),
        "offset_nota_sem_analise": (
            "Los valores positivos retrasan el audio, añadiendo silencio al inicio.\n"
            "Los valores negativos adelantan el audio, eliminando el inicio."
        ),
        "offset_placeholder": "1000 o -1000",
        "offset_invalido": "Valor inválido. Escriba un número en milisegundos.",
        "recode_titulo": "Recodificación necessária",
        "recode_msg": (
            "El audio debe recodificarse para aplicar el offset.\n\n"
            "Archivo: {arquivo}\n"
            "Códec de entrada: {entrada}\n"
            "Códec de salida: {saida}\n"
            "Extensión de salida: {ext}\n\n"
            "¿Desea continuar?"
        ),
        "btn_prosseguir": "Continuar",
        "inicio": "Iniciando sincronización de audio con offset {v} ms...",
        "concluido": "Audio sincronizado con éxito: {arquivo}",
        "concluido_sem_recode": "[AUDIO] Proceso completado SIN recodificación (stream copy).",
        "concluido_com_recode": "[AUDIO] Proceso completado CON recodificación (codec: {codec}).",
        "synclog_titulo": "[SINCRONIZACIÓN DE AUDIO]",
        "synclog_origem": "Archivo de origen:",
        "synclog_saida": "Archivo generado:",
        "synclog_offset": "Offset aplicado:",
        "synclog_status": "Estado:",
        "synclog_props": "Propiedades:",
        "status_sem_recode": "SIN recodificación (stream copy)",
        "status_com_recode": "CON recodificación (codec: {codec})",
        "sem_arquivo": "No hay archivo doblado cargado.",
        "sem_analise": "Ejecute primero el análisis para habilitar el botón Sincronizar Audio.",
        "obtendo_ext": "Determinando extensión de salida...",
        "falha_props": "No fue posible leer las propiedades de audio del archivo doblado.",
    },
}


def _as_tr(key: str, fallback: str = "") -> str:
    try:
        lang = get_idioma()
    except Exception:
        lang = "pt"
    lang = lang if lang in _AUDIO_SYNC_TEXTS else "pt"
    return _AUDIO_SYNC_TEXTS.get(lang, _AUDIO_SYNC_TEXTS["pt"]).get(key, fallback)
