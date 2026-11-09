"""Objetos de dados compartilhados pelos controladores."""

from dataclasses import dataclass


@dataclass(frozen=True)
class SpeedCorrectionResult:
    """Resultado comum após corrigir a velocidade e medir o offset final."""

    corrected_audio_path: str
    final_offset: float
    analysis: dict
    selected_filter: str
    tempo_str: str
