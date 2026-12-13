"""Textos da revisão SmartSync."""

from utils.translations import get_idioma


_TEXTS = {
    "pt": {
        "status_success": "Sincronizado", "status_inconclusive": "Inconclusivo",
        "status_running": "Analisando…", "status_error": "Erro",
        "checkpoint": "Checkpoint {row}",
        "idle": "Sincronizar automaticamente este bloco",
        "disabled": "Ative este checkpoint para que o SmartSync analise o trecho.",
        "running": "Comparando o áudio original com a dublagem. Clique para cancelar.",
        "cancelled": "Análise cancelada. Nenhum ajuste foi aplicado.",
        "stale": "O projeto mudou durante a análise. Clique no SmartSync para analisar o trecho novamente.",
        "corrected": "A sincronia deste trecho foi corrigida.",
        "confirmed": "Este trecho já está sincronizado.",
        "inconclusive": "O SmartSync não aplicou um ajuste.",
        "error": "Ocorreu um erro ao analisar ou ajustar este trecho.",
        "insufficient": ("O SmartSync encontrou poucos sons em comum entre o áudio original e a dublagem "
                         "para calcular um ajuste confiável."),
        "ambiguous": ("A comparação apontou mais de um ajuste possível. "
                      "O SmartSync não conseguiu escolher um com confiança."),
        "no_improvement": ("O ajuste encontrado melhorou a sincronia em algumas partes, "
                           "mas não o suficiente no trecho como um todo."),
        "internal_break": ("A sincronia parece mudar perto de {time}. "
                           "As partes antes e depois desse ponto podem precisar de ajustes diferentes."),
        "unsafe": "O SmartSync não conseguiu confirmar que o ajuste manteria intacto o áudio dos trechos vizinhos.",
        "unsafe_previous": "O ajuste mudaria o áudio do trecho anterior, perto de {time}.",
        "unsafe_following": "O ajuste mudaria o áudio do trecho seguinte, depois de {time}.",
        "splice": "O ajuste poderia causar um estalo ou uma mudança brusca no áudio na junção dos trechos.",
        "splice_at": "O ajuste poderia causar um estalo ou uma mudança brusca no áudio na junção dos trechos em {time}.",
        "block": "Bloco de {start} a {end}", "before": "Delay anterior {value}",
        "candidate": "Delay estimado {value}", "after": "Novo delay {value}",
        "delta": "Ajuste aplicado {value}", "elapsed": "Tempo de processamento {elapsed} s",
        "preserved": "Mapeamento dos blocos vizinhos preservado.",
        "retry": "Clique novamente para executar o SmartSync.",
    },
    "en": {
        "status_success": "In sync", "status_inconclusive": "Inconclusive",
        "status_running": "Analyzing…", "status_error": "Error",
        "checkpoint": "Checkpoint {row}",
        "idle": "Automatically sync this block",
        "disabled": "Enable this checkpoint so SmartSync can analyze the section.",
        "running": "Comparing the original audio with the dubbed audio. Click to cancel.",
        "cancelled": "Analysis canceled. No adjustment was applied.",
        "stale": "The project changed during analysis. Click SmartSync to analyze the section again.",
        "corrected": "This section's sync has been corrected.",
        "confirmed": "This section is already in sync.",
        "inconclusive": "SmartSync did not apply an adjustment.",
        "error": "An error occurred while analyzing or adjusting this section.",
        "insufficient": ("SmartSync found too few matching sounds in the original and dubbed audio "
                         "to calculate a reliable adjustment."),
        "ambiguous": ("The comparison found more than one possible adjustment. "
                      "SmartSync could not confidently choose one."),
        "no_improvement": ("The proposed adjustment improved sync in some parts, "
                           "but not enough across the whole section."),
        "internal_break": ("The timing seems to change around {time}. "
                           "The parts before and after that point may need different adjustments."),
        "unsafe": "SmartSync could not confirm that the adjustment would preserve the audio in neighboring sections.",
        "unsafe_previous": "The adjustment would change the audio in the previous section around {time}.",
        "unsafe_following": "The adjustment would change the audio in the next section after {time}.",
        "splice": "The adjustment could cause a click or a sudden change in the audio where the sections join.",
        "splice_at": ("The adjustment could cause a click or a sudden change in the audio "
                      "where the sections join at {time}."),
        "block": "Block from {start} to {end}", "before": "Previous delay {value}",
        "candidate": "Estimated delay {value}", "after": "New delay {value}",
        "delta": "Applied adjustment {value}", "elapsed": "Processing time {elapsed} s",
        "preserved": "Neighboring block mapping preserved.", "retry": "Click again to run SmartSync.",
    },
    "es": {
        "status_success": "Sincronizado", "status_inconclusive": "Inconcluso",
        "status_running": "Analizando…", "status_error": "Error",
        "checkpoint": "Punto de control {row}",
        "idle": "Sincronizar automáticamente este bloque",
        "disabled": "Active este punto de control para que SmartSync analice el tramo.",
        "running": "Comparando el audio original con el doblaje. Haga clic para cancelar.",
        "cancelled": "Análisis cancelado. No se aplicó ningún ajuste.",
        "stale": "El proyecto cambió durante el análisis. Haga clic en SmartSync para volver a analizar el tramo.",
        "corrected": "Se corrigió la sincronización de este tramo.",
        "confirmed": "Este tramo ya está sincronizado.",
        "inconclusive": "SmartSync no aplicó ningún ajuste.",
        "error": "Ocurrió un error al analizar o ajustar este tramo.",
        "insufficient": ("SmartSync encontró muy pocos sonidos en común entre el audio original y el doblaje "
                         "para calcular un ajuste fiable."),
        "ambiguous": ("La comparación encontró más de un ajuste posible. "
                      "SmartSync no pudo elegir uno con confianza."),
        "no_improvement": ("El ajuste propuesto mejoró la sincronización en algunas partes, "
                           "pero no lo suficiente en el conjunto del tramo."),
        "internal_break": ("La sincronización parece cambiar cerca de {time}. "
                           "Las partes anteriores y posteriores a ese punto podrían necesitar ajustes distintos."),
        "unsafe": "SmartSync no pudo confirmar que el ajuste mantendría intacto el audio de los tramos vecinos.",
        "unsafe_previous": "El ajuste cambiaría el audio del tramo anterior cerca de {time}.",
        "unsafe_following": "El ajuste cambiaría el audio del tramo siguiente después de {time}.",
        "splice": "El ajuste podría causar un chasquido o un cambio brusco en el audio al unir los tramos.",
        "splice_at": ("El ajuste podría causar un chasquido o un cambio brusco en el audio "
                      "al unir los tramos en {time}."),
        "block": "Bloque de {start} a {end}", "before": "Retraso anterior {value}",
        "candidate": "Retraso estimado {value}", "after": "Nuevo retraso {value}",
        "delta": "Ajuste aplicado {value}", "elapsed": "Tiempo de procesamiento {elapsed} s",
        "preserved": "Mapeo de los bloques vecinos conservado.", "retry": "Haga clic de nuevo para ejecutar SmartSync.",
    },
}


def smart_sync_text(key, **values):
    return _TEXTS.get(get_idioma(), _TEXTS["pt"])[key].format(**values)
