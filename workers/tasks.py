from PySide6.QtCore import QThread, Signal
from concurrent.futures import ThreadPoolExecutor
import json
import time
import subprocess
import os
import re
from pathlib import Path
import numpy as np
from scipy import stats
from utils.core_logic import calculate_sync_offset_detail, ajustar_corte_para_silencio
from utils.translations import tr, get_idioma
from utils.process_control import run_streaming, terminate_process_async
from utils.output_files import commit_output_file, remove_output_file, working_output_path
from utils.temporal_threshold import (
    DEFAULT_NEGATIVE_VARIATION_MS, clamp_negative_variation_seconds,
    clamp_variation_seconds, level_tolerance_seconds,
)


# Textos locais dos workers (pt/en/es) para mensagens novas sem chave no translations.py
_WORKER_TEXTS = {
    "pt": {
        "curto": "Arquivo muito curto para análise de sincronia (duração mínima: 40s).",
        "pontos_insuficientes": "Não foi possível encontrar trechos de áudio confiáveis o suficiente para medir a velocidade.",
    },
    "en": {
        "curto": "File too short for sync analysis (minimum duration: 40s).",
        "pontos_insuficientes": "Could not find enough reliable audio sections to measure the speed.",
    },
    "es": {
        "curto": "Archivo demasiado corto para el análisis de sincronía (duración mínima: 40s).",
        "pontos_insuficientes": "No fue posible encontrar suficientes fragmentos de audio fiables para medir la velocidad.",
    },
}


def _trw(key: str) -> str:
    try:
        lang = get_idioma()
    except Exception:
        lang = "pt"
    lang = lang if lang in _WORKER_TEXTS else "pt"
    return _WORKER_TEXTS.get(lang, _WORKER_TEXTS["pt"]).get(key, _WORKER_TEXTS["pt"][key])


class SyncWorker(QThread):
    progress = Signal(str, int)
    finished = Signal(dict)
    error = Signal(str)

    # CORREÇÃO: margem mínima de áudio restante no último ponto da grade.
    # Impede que o "-ss" caia além do fim do arquivo e extraia 0 amostras.
    MIN_TRECHO = 20.0
    MIN_ANCHOR_DUR = 40.0
    CONFIDENCE_INLIER_TOLERANCE = 0.5
    MIN_PEAK_RATIO = 2.0
    MIN_ENERGY = 0.004
    MIN_VALID_ANCHORS = 5
    ANCHOR_RETRY_SHIFTS = (0.0, -45.0, 45.0)

    def __init__(self, video_path: str, audio_path: str, video_dur: float, audio_dur: float,
                 video_audio_idx: int = 0, target_audio_idx: int = 0):
        super().__init__()
        self.video_path = video_path
        self.audio_path = audio_path
        self.video_dur = video_dur
        self.audio_dur = audio_dur
        self.video_audio_idx = video_audio_idx
        self.target_audio_idx = target_audio_idx
        self._cancelled = False

    def cancel(self):
        self._cancelled = True

    def _is_reliable_measurement(self, peak_ratio: float, energy: float) -> bool:
        """Aceita somente trechos com áudio audível e pico de correlação claro."""
        return peak_ratio >= self.MIN_PEAK_RATIO and energy >= self.MIN_ENERGY

    def _measure_reliable_anchor(self, time_ref: float, expected_offset: float,
                                 slope_estimate: float, ref_duration: float,
                                 target_duration: float, anchor_duration: float):
        """Mede uma âncora e, se o trecho for ruim, tenta vizinhos próximos."""
        max_time = max(0.0, anchor_duration - self.MIN_TRECHO)
        attempted_times = set()
        for attempt, shift in enumerate(self.ANCHOR_RETRY_SHIFTS):
            sample_time = min(max(0.0, time_ref + shift), max_time)
            time_key = round(sample_time, 3)
            if time_key in attempted_times:
                continue
            attempted_times.add(time_key)

            if expected_offset is None:
                start_target = max(0.0, sample_time - 150.0)
            else:
                expected_at_sample = expected_offset + slope_estimate * (sample_time - time_ref)
                start_target = max(0.0, sample_time - expected_at_sample - 90.0)
            start_target = min(
                start_target,
                max(0.0, self.audio_dur - self.MIN_TRECHO),
            )

            try:
                offset, peak_ratio, energy = calculate_sync_offset_detail(
                    self.video_path, self.audio_path, sample_time, start_target,
                    ref_duration, target_duration,
                    self.video_audio_idx, self.target_audio_idx,
                    cancel_check=lambda: self._cancelled,
                )
            except Exception:
                continue

            if self._is_reliable_measurement(peak_ratio, energy):
                return sample_time, offset, peak_ratio, energy, attempt
        return None

    def run(self):
        try:
            anchor_dur = min(self.video_dur, self.audio_dur)
            # CORREÇÃO: duração mínima para uma análise confiável (mensagem clara).
            if anchor_dur < self.MIN_ANCHOR_DUR:
                self.error.emit(_trw("curto"))
                return
            inicio = min(180.0, anchor_dur * 0.10)
            fim = anchor_dur * 0.90
            if fim - inicio < 600.0:
                inicio, fim = 0.0, anchor_dur
            REF_ANCORA, ALVO_ANCORA = 240.0, 540.0
            REF_PONTO, ALVO_PONTO = 120.0, 300.0
            grade_inicio = inicio
            grade_fim = (fim - REF_ANCORA) if (fim - REF_ANCORA) > inicio else fim
            # CORREÇÃO: o último ponto sempre deixa >= MIN_TRECHO de áudio restante.
            grade_fim = min(grade_fim, max(0.0, anchor_dur - self.MIN_TRECHO))
            if grade_fim <= grade_inicio:
                grade_inicio = 0.0
                grade_fim = max(0.0, anchor_dur - self.MIN_TRECHO)
            if grade_fim <= grade_inicio:
                self.error.emit(_trw("curto"))
                return
            n_pontos = 9
            pontos = [grade_inicio + (grade_fim - grade_inicio) * i / (n_pontos - 1)
                      for i in range(n_pontos)]
            offsets, x_times = [], []
            retried_anchor_count = 0
            for i, t_ref in enumerate(pontos):
                if self._cancelled:
                    self.error.emit(tr("op_cancelada_usuario"))
                    return
                self.progress.emit(tr("prog_ponto").format(pct=int(t_ref / anchor_dur * 100)),
                                   10 + int(80 * i / (n_pontos - 1)))
                if len(offsets) >= 2:
                    res_temp = stats.theilslopes(offsets, x_times)
                    slope_est = res_temp[0]
                    # Limit slope to sensible FPS conversion bounds (e.g. max 5%)
                    slope_est = max(-0.06, min(0.06, slope_est))
                    expected_offset = offsets[0] + slope_est * (t_ref - x_times[0])
                elif offsets:
                    slope_est = 0.0
                    expected_offset = offsets[0]
                else:
                    slope_est = 0.0
                    expected_offset = None

                measurement = self._measure_reliable_anchor(
                    t_ref,
                    expected_offset,
                    slope_est,
                    REF_ANCORA if expected_offset is None else REF_PONTO,
                    ALVO_ANCORA if expected_offset is None else ALVO_PONTO,
                    anchor_dur,
                )
                if self._cancelled:
                    self.error.emit(tr("op_cancelada_usuario"))
                    return
                if measurement is None:
                    continue
                sample_time, offset, _peak_ratio, _energy, attempt = measurement
                offsets.append(offset)
                x_times.append(sample_time)
                if attempt > 0:
                    retried_anchor_count += 1

            if len(offsets) < self.MIN_VALID_ANCHORS:
                self.error.emit(_trw("pontos_insuficientes"))
                return
            self.progress.emit(tr("prog_regressao"), 90)
            res = stats.theilslopes(offsets, x_times)
            slope, offset_A, low_slope, high_slope = res
            speed_factor = 1.0 - slope
            speed_factor_ci_low = float(min(1.0 - high_slope, 1.0 - low_slope))
            speed_factor_ci_high = float(max(1.0 - high_slope, 1.0 - low_slope))

            # A diferença de FPS faz os offsets crescerem/caírem ao longo do
            # vídeo. Para validar a confiança, medimos apenas o quanto cada
            # ponto se afasta dessa tendência, e não os offsets brutos.
            residuals = np.asarray([
                offset - (slope * time_point + offset_A)
                for offset, time_point in zip(offsets, x_times)
            ], dtype=float)
            residual_center = float(np.median(residuals))
            centered_residuals = residuals - residual_center
            spread = float(
                np.percentile(centered_residuals, 90)
                - np.percentile(centered_residuals, 10)
            )
            residual_mad = float(np.median(np.abs(centered_residuals)))
            inlier_count = int(np.count_nonzero(
                np.abs(centered_residuals) <= self.CONFIDENCE_INLIER_TOLERANCE
            ))
            self.progress.emit(tr("prog_analise_concluida"), 100)
            self.finished.emit({
                "offset": offset_A,
                "speed_factor": speed_factor,
                "diff_percent": (speed_factor - 1) * 100,
                "effective_video_dur": self.video_dur - max(0, offset_A),
                "spread": spread,
                "residual_mad": residual_mad,
                "anchor_count": len(offsets),
                "inlier_count": inlier_count,
                "requested_anchor_count": n_pontos,
                "retried_anchor_count": retried_anchor_count,
                "speed_factor_ci_low": speed_factor_ci_low,
                "speed_factor_ci_high": speed_factor_ci_high,
            })
        except Exception as e:
            if self._cancelled:
                self.error.emit(tr("op_cancelada_usuario"))
            else:
                self.error.emit(str(e))


class TemporalSyncWorker(QThread):
    """Motor de análise temporal por NÍVEIS CONFIRMADOS.
    Detecta quebras de sincronia no meio do vídeo sem contaminar a medição.
    Refina a posição entre os níveis usando a comparação dos áudios, com
    apoio de tela preta e pausas de legenda quando os níveis são validados.
    Depois de localizada, a posição é preservada para revisão e aplicação.
    """
    progress = Signal(str, int)
    finished = Signal(dict)
    error = Signal(str)
    MIN_LISTA = 0.100
    SEARCH_NARROW = 5.0
    SEARCH_WIDE = 60.0
    REF_LEN = 30.0
    LEVEL_TOL = 0.150
    RATIO_JOIN = 2.5
    RATIO_WIDE = 6.0
    ENERGY_MIN = 0.010
    INLIER_MS = 0.300
    # Refinamento da transição
    REFINE_GAP_MIN = 45.0
    REFINE_REF_LEN = 10.0
    REFINE_SEARCH = 4.0
    REFINE_TOL = 0.350
    REFINE_RATIO = 2.0
    REFINE_ENERGY = 0.004
    REFINE_MAX_ITER = 14
    # Uma transição refinada só é segura quando o áudio imediatamente antes e
    # depois dela confirma, de forma independente, os dois níveis envolvidos.
    # Sem essa validação, um trecho intermediário ambíguo pode ser condensado
    # em um salto único e deslocar as quebras seguintes.
    REFINE_VALIDATION_PADDING = 2.0
    REFINE_VALIDATION_TOL = 0.150
    # Tentativas locais usadas somente para recuperar âncoras que falharam na
    # grade principal. A distância é menor que o passo normal (60 s), para não
    # alterar a cobertura global nem misturar regiões cronológicas distantes.
    ANCHOR_RETRY_OFFSETS = (-24.0, -12.0, 12.0, 24.0)
    # Dois pontos consecutivos ainda podem ser uma coincidência de
    # correlação. Um nível só pode criar uma quebra automática depois de três
    # confirmações, evitando o padrão "salta e volta" de falsos positivos.
    MIN_LEVEL_ANCHORS = 3
    # Usado somente quando a busca binária encontra uma região ambígua. A
    # varredura ordenada evita aceitar como transição o meio de um trecho sem
    # correlação confiável.
    REFINE_SCAN_STEP = 12.0
    REFINE_SCAN_FINE_STEP = 1.0
    REFINE_SCAN_MAX_PROBES = 80
    # CORREÇÃO: margem mínima de áudio restante nos pontos de medição.
    MIN_TRECHO = 20.0

    def __init__(self, video_path, audio_path, video_dur, audio_dur,
                 video_audio_idx=0, target_audio_idx=0,
                 min_variation=MIN_LISTA,
                 min_negative_variation=DEFAULT_NEGATIVE_VARIATION_MS / 1000.0):
        super().__init__()
        self.video_path = video_path
        self.audio_path = audio_path
        self.video_dur = video_dur
        self.audio_dur = audio_dur
        self.video_audio_idx = video_audio_idx
        self.target_audio_idx = target_audio_idx
        self.min_variation = clamp_variation_seconds(min_variation)
        self.min_negative_variation = clamp_negative_variation_seconds(min_negative_variation)
        self.level_tolerance = level_tolerance_seconds(self.min_variation, self.min_negative_variation)
        self._cancelled = False
        self._anchor_retry_attempts = 0
        self._anchor_retry_recovered = 0
        self._chapter_boundaries_cache = None
        self._reference_subtitle_intervals_cache = None

    def cancel(self):
        self._cancelled = True

    def _level_change_has_anchor_support(self, previous_count, new_count,
                                         is_first_boundary):
        """Decide se uma mudança de nível tem confirmações suficientes.

        O nível novo sempre precisa persistir em três âncoras. Isso elimina
        oscilações curtas como o padrão ``A -> B -> A``. Na primeira fronteira
        da análise, porém, o nível inicial pode ter apenas uma âncora: uma
        quebra muito cedo não deixa tempo para coletar três amostras antes
        dela, embora o nível posterior possa estar amplamente confirmado.
        """
        if new_count < self.MIN_LEVEL_ANCHORS:
            return False
        return (
            previous_count >= self.MIN_LEVEL_ANCHORS
            or (is_first_boundary and previous_count >= 1)
        )

    def _measure(self, t, center, search):
        st = max(0.0, t - center - search)
        return calculate_sync_offset_detail(
            self.video_path, self.audio_path, t, st,
            self.REF_LEN, self.REF_LEN + 2 * search,
            self.video_audio_idx, self.target_audio_idx,
            cancel_check=lambda: self._cancelled)

    def _measure_short(self, t, center):
        st = max(0.0, t - center - self.REFINE_SEARCH)
        return calculate_sync_offset_detail(
            self.video_path, self.audio_path, t, st,
            self.REFINE_REF_LEN, self.REFINE_REF_LEN + 2 * self.REFINE_SEARCH,
            self.video_audio_idx, self.target_audio_idx,
            cancel_check=lambda: self._cancelled)

    def _retry_nearby_level(self, t, level):
        """Procura uma âncora confiável perto de uma medição anormal.

        A tentativa só é aceita quando a janela curta tem energia e qualidade
        suficientes e confirma o mesmo nível de offset esperado. Assim ela
        recupera fala próxima de um silêncio ou música sem introduzir níveis
        artificiais na análise.
        """
        try:
            latest_start = min(float(self.video_dur), float(self.audio_dur)) - self.REFINE_REF_LEN
        except (TypeError, ValueError):
            return None
        best = None
        best_score = None
        tolerance = self.level_tolerance
        for delta in self.ANCHOR_RETRY_OFFSETS:
            if self._cancelled:
                return None
            probe_t = float(t) + delta
            if probe_t < 0.0 or probe_t > latest_start:
                continue
            self._anchor_retry_attempts += 1
            try:
                off, ratio, energy = self._measure_short(probe_t, level)
            except Exception:
                continue
            if (
                ratio < self.RATIO_JOIN
                or energy < self.ENERGY_MIN
                or abs(off - level) > tolerance
            ):
                continue
            score = float(ratio) * (1.0 + float(energy))
            if best_score is None or score > best_score:
                best = (probe_t, off, ratio, energy)
                best_score = score
        if best is not None:
            self._anchor_retry_recovered += 1
        return best

    def _refine_valid(self, medicao, nivel):
        off, ratio, energy = medicao
        if ratio < self.REFINE_RATIO:
            return False
        if energy < self.REFINE_ENERGY:
            return False
        return abs(off - nivel) <= self.REFINE_TOL

    def _refine_score(self, medicao, nivel):
        off, ratio, energy = medicao
        erro = abs(off - nivel) + 0.05
        return (ratio + energy * 10.0) / erro

    def _classify_refine_point(self, t, old_level, new_level):
        try:
            # As duas correlações usam janelas temporárias independentes.
            # Executá-las juntas evita esperar duas decodificações seguidas,
            # mantendo os mesmos resultados e critérios de classificação.
            with ThreadPoolExecutor(max_workers=2) as pool:
                old_future = pool.submit(self._measure_short, t, old_level)
                new_future = pool.submit(self._measure_short, t, new_level)
                old_res = old_future.result()
                new_res = new_future.result()
        except Exception:
            return None
        old_ok = self._refine_valid(old_res, old_level)
        new_ok = self._refine_valid(new_res, new_level)
        if old_ok and new_ok:
            score_old = self._refine_score(old_res, old_level)
            score_new = self._refine_score(new_res, new_level)
            return "new" if score_new >= score_old else "old"
        if new_ok:
            return "new"
        if old_ok:
            return "old"
        return None

    def _scan_transition_time(self, left_t, right_t, old_level, new_level):
        """Localiza a primeira passagem confirmada de ``old`` para ``new``.

        É um plano de contingência para trechos de silêncio, fade ou baixa
        energia, nos quais a busca binária deixa de ser monotônica. A busca
        grossa segue o vídeo em ordem cronológica; depois, uma busca de um
        segundo delimita o intervalo final entre a última medição antiga e a
        primeira medição nova.
        """
        left = float(left_t)
        right = float(right_t)
        if right - left <= self.REFINE_SCAN_FINE_STEP:
            return None

        last_old = left
        first_new = None
        probe = left + self.REFINE_SCAN_STEP
        probes = 0
        while probe < right and probes < self.REFINE_SCAN_MAX_PROBES:
            if self._cancelled:
                return None
            cls = self._classify_refine_point(probe, old_level, new_level)
            if cls == "old":
                last_old = probe
            elif cls == "new":
                first_new = probe
                break
            probe += self.REFINE_SCAN_STEP
            probes += 1

        if first_new is None or first_new <= last_old:
            return None

        probe = last_old + self.REFINE_SCAN_FINE_STEP
        while probe < first_new:
            if self._cancelled:
                return None
            cls = self._classify_refine_point(probe, old_level, new_level)
            if cls == "old":
                last_old = probe
            elif cls == "new":
                first_new = probe
                break
            probe += self.REFINE_SCAN_FINE_STEP

        if first_new <= last_old:
            return None
        return (last_old + first_new) / 2.0

    def _refine_transition_time(self, left_t, right_t, old_level, new_level, fallback_time):
        """Tenta descobrir onde a transição realmente ocorre dentro do intervalo
        entre o último ponto bom do nível antigo e o primeiro ponto bom do nível novo."""
        if right_t - left_t <= self.REFINE_GAP_MIN:
            return fallback_time
        if abs(new_level - old_level) < 0.250:
            return fallback_time
        lo = float(left_t)
        hi = float(right_t)
        moves = 0
        for _ in range(self.REFINE_MAX_ITER):
            if self._cancelled:
                return fallback_time
            if hi - lo <= 2.0:
                break
            mid = (lo + hi) / 2.0
            cls = self._classify_refine_point(mid, old_level, new_level)
            if cls == "new":
                hi = mid
                moves += 1
            elif cls == "old":
                lo = mid
                moves += 1
            else:
                # Se o ponto ficou ambíguo, tenta pequenas sondagens ao redor.
                found = False
                for delta in (2.0, -2.0, 4.0, -4.0, 6.0, -6.0):
                    tt = mid + delta
                    if tt <= lo or tt >= hi:
                        continue
                    cls2 = self._classify_refine_point(tt, old_level, new_level)
                    if cls2 == "new":
                        hi = tt
                        moves += 1
                        found = True
                        break
                    elif cls2 == "old":
                        lo = tt
                        moves += 1
                        found = True
                        break
                if not found:
                    scanned_time = self._scan_transition_time(
                        left_t, right_t, old_level, new_level
                    )
                    if scanned_time is not None:
                        return scanned_time
                    return fallback_time
        return (lo + hi) / 2.0

    def _measurement_matches_level(self, t, level):
        """Confirma um nível por uma medição longa, independente do refinamento."""
        try:
            off, ratio, energy = self._measure(t, level, self.SEARCH_NARROW)
        except Exception:
            return False
        tolerance = max(self.REFINE_VALIDATION_TOL, self.level_tolerance * 2.0)
        return (
            ratio >= self.RATIO_JOIN
            and energy >= self.ENERGY_MIN
            and abs(off - level) <= tolerance
        )

    def _refined_transition_is_locally_valid(
        self, transition_time, left_t, right_t, old_level, new_level
    ):
        """Valida que a quebra refinada separa os níveis que ela declara.

        A correlação de 10 s usada no refinamento é útil para localizar uma
        emenda, mas pode escolher um nível distante em trechos repetidos ou
        ambíguos. As duas medições de 30 s abaixo impedem que isso transforme
        níveis intermediários não confirmados em um único salto automático.
        """
        if right_t - left_t <= self.REFINE_GAP_MIN \
                or abs(new_level - old_level) < 0.250:
            return True
        before_t = float(transition_time) - self.REF_LEN - self.REFINE_VALIDATION_PADDING
        after_t = float(transition_time) + self.REFINE_VALIDATION_PADDING
        if before_t < float(left_t) or after_t + self.REF_LEN > float(right_t):
            return False
        return (
            self._measurement_matches_level(before_t, old_level)
            and self._measurement_matches_level(after_t, new_level)
        )

    def _chapter_boundaries(self):
        """Lê uma vez os capítulos do vídeo-guia; capítulos não criam quebras."""
        if self._chapter_boundaries_cache is not None:
            return self._chapter_boundaries_cache
        self._chapter_boundaries_cache = []
        try:
            result = subprocess.run(
                ["ffprobe", "-v", "error", "-show_chapters", "-of", "json", self.video_path],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=20,
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
            if result.returncode == 0:
                chapters = json.loads(result.stdout).get("chapters", [])
                times = set()
                for chapter in chapters:
                    try:
                        chapter_time = float(chapter["start_time"])
                    except (KeyError, TypeError, ValueError):
                        continue
                    if 0.0 < chapter_time < self.video_dur - 1.0:
                        times.add(chapter_time)
                self._chapter_boundaries_cache = sorted(times)
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            pass
        return self._chapter_boundaries_cache

    def _reference_subtitle_intervals(self):
        """Lê os tempos de legendas do guia e de arquivos associados a ele."""
        if self._reference_subtitle_intervals_cache is not None:
            return self._reference_subtitle_intervals_cache
        self._reference_subtitle_intervals_cache = []
        reference = Path(self.video_path)
        sources = [reference]
        try:
            stem = reference.stem.casefold()
            for candidate in reference.parent.iterdir():
                name = candidate.stem.casefold()
                suffix_tokens = re.split(r"[._-]+", name[len(stem):].lstrip("._-"))
                associated_name = name == stem or name.startswith(
                    (stem + ".", stem + "_", stem + "-")
                )
                if (
                    candidate.is_file()
                    and candidate.suffix.lower() in {".srt", ".vtt", ".ass", ".ssa"}
                    and associated_name
                    and not {"sync", "synced", "sincronizado", "sincronizada"}.intersection(suffix_tokens)
                ):
                    sources.append(candidate)
        except OSError:
            pass

        intervals = []
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        for source in sources:
            if self._cancelled:
                break
            try:
                streams_result = subprocess.run(
                    ["ffprobe", "-v", "error", "-show_streams", "-of", "json", str(source)],
                    capture_output=True, text=True, encoding="utf-8", errors="replace",
                    timeout=20, creationflags=flags,
                )
                if streams_result.returncode != 0:
                    continue
                streams = json.loads(streams_result.stdout).get("streams", [])
                text_streams = {
                    int(stream["index"])
                    for stream in streams
                    if stream.get("codec_type") == "subtitle"
                    and stream.get("codec_name") in {"subrip", "ass", "ssa", "webvtt", "mov_text", "text"}
                    and not stream.get("disposition", {}).get("forced")
                }
                bitmap_streams = {
                    int(stream["index"])
                    for stream in streams
                    if stream.get("codec_type") == "subtitle"
                    and stream.get("codec_name") in {"hdmv_pgs_subtitle", "dvd_subtitle", "dvb_subtitle"}
                    and not stream.get("disposition", {}).get("forced")
                }
                if not text_streams and not bitmap_streams:
                    continue
                by_stream = {index: [] for index in text_streams | bitmap_streams}
                if text_streams:
                    packets_result = subprocess.run(
                        ["ffprobe", "-v", "error", "-select_streams", "s",
                         "-show_packets", "-show_entries", "packet=stream_index,pts_time,duration_time",
                         "-of", "json", str(source)],
                        capture_output=True, text=True, encoding="utf-8", errors="replace",
                        timeout=60 if source == reference else 20, creationflags=flags,
                    )
                    if packets_result.returncode == 0:
                        for packet in json.loads(packets_result.stdout).get("packets", []):
                            try:
                                index = int(packet["stream_index"])
                                start = float(packet["pts_time"])
                                duration = float(packet["duration_time"])
                            except (KeyError, TypeError, ValueError):
                                continue
                            if index in text_streams and 0.0 < duration <= 60.0:
                                by_stream[index].append((start, start + duration))

                # PGS/DVD não trazem duração no pacote. O quadro com retângulos
                # abre a legenda; um quadro vazio ou o próximo a encerra.
                for index in bitmap_streams:
                    if self._cancelled:
                        break
                    try:
                        frames_result = subprocess.run(
                            ["ffprobe", "-v", "error", "-select_streams", str(index),
                             "-show_frames", "-show_entries", "frame=pts_time,num_rects",
                             "-of", "json", str(source)],
                            capture_output=True, text=True, encoding="utf-8", errors="replace",
                            timeout=60, creationflags=flags,
                        )
                    except (OSError, subprocess.TimeoutExpired):
                        continue
                    if frames_result.returncode != 0:
                        continue
                    active_start = None
                    for frame in json.loads(frames_result.stdout).get("frames", []):
                        try:
                            frame_time = float(frame["pts_time"])
                            visible = int(frame["num_rects"]) > 0
                        except (KeyError, TypeError, ValueError):
                            continue
                        if active_start is not None and 0.0 < frame_time - active_start <= 60.0:
                            by_stream[index].append((active_start, frame_time))
                        active_start = frame_time if visible else None
                # Faixas com poucas falas (por exemplo, legendas de placas)
                # não descrevem as pausas dos diálogos com segurança.
                for cues in by_stream.values():
                    if len(cues) >= 8:
                        intervals.extend(cues)
            except (OSError, ValueError, TypeError, subprocess.TimeoutExpired):
                continue

        merged = []
        for start, end in sorted(intervals):
            if merged and start <= merged[-1][1] + 0.05:
                merged[-1] = (merged[-1][0], max(merged[-1][1], end))
            else:
                merged.append((start, end))
        self._reference_subtitle_intervals_cache = merged
        return merged

    def _reference_subtitle_gaps(self, left_t, right_t):
        """Devolve apenas pausas delimitadas por falas legendadas dos dois lados."""
        intervals = self._reference_subtitle_intervals()
        return [
            (previous[1], following[0])
            for previous, following in zip(intervals, intervals[1:])
            if following[0] - previous[1] >= 2.0
            and previous[1] <= right_t and following[0] >= left_t
        ]

    def _subtitle_support_at(self, time_t):
        """Uma pausa curta ajuda a desempatar fades, sem deslocar o corte."""
        for gap_start, gap_end in self._reference_subtitle_gaps(time_t, time_t):
            if gap_start + 0.25 <= time_t <= gap_end - 0.25 and gap_end - gap_start <= 60.0:
                return min(3.0, time_t - gap_start, gap_end - time_t)
        return 0.0

    def _dark_intervals(self, left_t, right_t):
        """Procura fades pretos apenas entre os níveis de áudio confirmados."""
        start = max(0.0, float(left_t) - 6.0)
        end = min(float(self.video_dur), float(right_t) + 6.0)
        if end - start < 0.2 or self._cancelled:
            return []
        cmd = [
            "ffmpeg", "-hide_banner", "-nostats", "-v", "info",
            "-ss", f"{start:.3f}", "-t", f"{end - start:.3f}",
            "-i", self.video_path, "-map", "0:v:0",
            "-vf", "scale=320:-2,blackdetect=d=0.20:pic_th=0.95",
            "-an", "-f", "null", "-",
        ]
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(30.0, min(120.0, (end - start) / 4.0)),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except (OSError, subprocess.TimeoutExpired):
            return []
        if result.returncode != 0:
            return []
        intervals = []
        for match in re.finditer(
            r"black_start:([0-9.]+)\s+black_end:([0-9.]+)", result.stderr
        ):
            dark_start = start + float(match.group(1))
            dark_end = start + float(match.group(2))
            if 0.2 <= dark_end - dark_start <= 12.0:
                intervals.append((dark_start, dark_end))
        return intervals

    def _marker_level_matches(self, t, level, tolerance):
        """Confirma o nível próximo ao fade sem exigir fala dentro do silêncio."""
        if t < 0.0 or t + self.REF_LEN > min(self.video_dur, self.audio_dur) - 1.0:
            return False
        try:
            offset, ratio, energy = self._measure(t, level, self.SEARCH_NARROW)
        except Exception:
            return False
        return (
            ratio >= self.RATIO_JOIN
            and energy >= self.REFINE_ENERGY
            and abs(offset - level) <= tolerance
        )

    def _find_dark_transition(self, raw):
        """Localiza a quebra no fade somente com os dois níveis validados."""
        chapters = self._chapter_boundaries()
        candidates = []
        level_tolerance = min(
            max(self.REFINE_VALIDATION_TOL, self.level_tolerance * 2.0),
            max(0.015, abs(raw["jump"]) * 0.4),
        )
        for dark_start, dark_end in self._dark_intervals(raw["left_t"], raw["right_t"]):
            nearby = [
                chapter for chapter in chapters
                if dark_start - 1.0 <= chapter <= dark_end + 1.0
            ]
            chapter = min(
                nearby,
                key=lambda value: min(abs(value - dark_start), abs(value - dark_end)),
                default=None,
            )
            marker_time = chapter if chapter is not None else (dark_start + dark_end) / 2.0
            if not raw["left_t"] - 1.0 <= marker_time <= raw["right_t"] + 1.0:
                continue
            base = raw["old_level"] if raw["jump"] > 0 else raw["new_level"]
            audio_cut = marker_time - base
            snapped = self._snap_cut_to_silence(audio_cut, radius=1.5, max_move=1.5)
            silence_found = abs(snapped - audio_cut) >= 0.01
            if not silence_found:
                # Um corte já no centro do silêncio pode não precisar mover-se.
                # Sonda 200 ms ao lado para distinguir esse caso de ausência de pausa.
                probe = audio_cut + 0.2
                probe_snapped = self._snap_cut_to_silence(probe, radius=1.5, max_move=1.5)
                silence_found = abs(probe_snapped - probe) >= 0.01
                if silence_found:
                    snapped = probe_snapped
            video_cut = snapped + base
            if (
                not silence_found
                or not dark_start - 0.1 <= video_cut <= dark_end + 0.1
            ):
                continue
            if self._cancelled:
                return None
            old_level_matches = self._marker_level_matches(
                dark_start - 35.0, raw["old_level"], level_tolerance
            )
            if not old_level_matches:
                continue
            if not self._marker_level_matches(
                dark_end + 10.0, raw["new_level"], level_tolerance
            ):
                continue
            candidate = (
                chapter is not None, video_cut, dark_start, dark_end,
                self._subtitle_support_at(video_cut),
            )
            candidates.append(candidate)
        if not candidates:
            return None
        with_chapter = [item for item in candidates if item[0]]
        pool = with_chapter or candidates
        if len(pool) == 1:
            return (*pool[0][:4], False, False)
        # A legenda só desempata fades sustentados; não cria outro ponto.
        ranked = sorted(pool, key=lambda item: item[4], reverse=True)
        if ranked[0][4] > 0.0 and ranked[0][4] - ranked[1][4] >= 0.5:
            return (*ranked[0][:4], False, True)
        return None

    def _find_subtitle_transition(self, raw):
        """Usa uma pausa legendada apenas se os dois níveis de áudio a confirmam."""
        chapters = self._chapter_boundaries()
        possible = []
        for gap_start, gap_end in self._reference_subtitle_gaps(raw["left_t"], raw["right_t"]):
            gap_duration = gap_end - gap_start
            if gap_duration > 60.0:
                continue
            nearby = [
                chapter for chapter in chapters
                if gap_start + 0.5 <= chapter <= gap_end - 0.5
            ]
            if nearby:
                marker_time = min(nearby, key=lambda value: abs(value - raw["time"]))
            elif gap_duration <= 12.0:
                marker_time = (gap_start + gap_end) / 2.0
            else:
                continue
            if not raw["left_t"] - 1.0 <= marker_time <= raw["right_t"] + 1.0:
                continue
            possible.append((bool(nearby), marker_time, gap_start, gap_end))
        if not possible or len(possible) > 8:
            return None

        with_chapter = [item for item in possible if item[0]]
        pool = with_chapter or possible
        candidates = []
        level_tolerance = min(
            max(self.REFINE_VALIDATION_TOL, self.level_tolerance * 2.0),
            max(0.015, abs(raw["jump"]) * 0.4),
        )
        for _, marker_time, gap_start, gap_end in pool:
            if self._cancelled:
                return None
            base = raw["old_level"] if raw["jump"] > 0 else raw["new_level"]
            audio_cut = marker_time - base
            snapped = self._snap_cut_to_silence(audio_cut, radius=1.5, max_move=1.5)
            if abs(snapped - audio_cut) < 0.01:
                # O marcador pode já estar no silêncio; testa um ponto vizinho.
                probe = audio_cut + 0.2
                probe_snapped = self._snap_cut_to_silence(probe, radius=1.5, max_move=1.5)
                if abs(probe_snapped - probe) < 0.01:
                    continue
                snapped = probe_snapped
            video_cut = snapped + base
            if not gap_start + 0.25 <= video_cut <= gap_end - 0.25:
                continue
            # Uma pausa sem legenda pode existir longe da emenda. Exige que
            # trechos curtos próximos ainda mostrem os níveis em lados opostos.
            if self._classify_refine_point(
                marker_time - 15.0, raw["old_level"], raw["new_level"]
            ) != "old":
                continue
            if self._classify_refine_point(
                marker_time + 5.0, raw["old_level"], raw["new_level"]
            ) != "new":
                continue
            if not self._marker_level_matches(
                marker_time - 35.0, raw["old_level"], level_tolerance
            ):
                continue
            if not self._marker_level_matches(
                marker_time + 10.0, raw["new_level"], level_tolerance
            ):
                continue
            candidates.append((video_cut, gap_start, gap_end))
        return candidates[0] if len(candidates) == 1 else None

    def _snap_cut_to_silence(self, cut, radius=4.0, max_move=4.0):
        """Procura um trecho de silêncio perto do ponto de corte no áudio dublado.
        Se encontrar, move o corte para esse trecho. Caso contrário, mantém o corte."""
        return ajustar_corte_para_silencio(
            self.audio_path,
            self.audio_dur,
            self.target_audio_idx,
            cut,
            radius,
            max_move,
            cancel_check=lambda: self._cancelled,
        )

    def run(self):
        try:
            anchor_dur = min(self.video_dur, self.audio_dur)
            if anchor_dur < 240.0:
                self.finished.emit({
                    "ok": False,
                    "reason": "curto",
                    "anchors": [],
                    "min_variation": self.min_variation,
                    "min_negative_variation": self.min_negative_variation,
                    "level_tolerance": self.level_tolerance,
                })
                return
            inicio = min(180.0, anchor_dur * 0.10)
            fim = anchor_dur * 0.90
            if fim - inicio < 600.0:
                inicio, fim = 0.0, anchor_dur
            max_anc = 40
            passo_min = 60.0
            # CORREÇÃO: margem de segurança para o último ponto nunca cair
            # além do fim do arquivo (evita extração vazia).
            limite = max(inicio + 10.0, min(fim, anchor_dur - 10.0) - self.REF_LEN)
            janela = max(1.0, limite - inicio)
            passo = max(passo_min, janela / max_anc)
            n = min(max_anc, max(8, int(janela // passo) + 1))
            pontos = [inicio + (limite - inicio) * i / (n - 1) for i in range(n)] if n > 1 else [inicio]
            levels = []
            assigned = []
            measured = []
            cur = -1
            pending = None
            for i, t in enumerate(pontos):
                if self._cancelled:
                    self.error.emit(tr("op_cancelada_usuario"))
                    return
                self.progress.emit(tr("temporal_progress"), int(5 + 90 * (i + 1) / len(pontos)))
                off_show = None
                if cur < 0:
                    st0 = max(0.0, t - 150.0)
                    off, ratio, energy = calculate_sync_offset_detail(
                        self.video_path, self.audio_path, t, st0, 120.0, 420.0,
                        self.video_audio_idx, self.target_audio_idx,
                        cancel_check=lambda: self._cancelled)
                    off_show = off
                    if ratio >= self.RATIO_JOIN and energy >= self.ENERGY_MIN:
                        levels.append({"value": off, "count": 1, "confirmed": False})
                        cur = 0
                        assigned.append(0)
                    else:
                        assigned.append(-1)
                    measured.append({"t": t, "offset": off})
                    continue
                off, ratio, energy = self._measure(t, levels[cur]["value"], self.SEARCH_NARROW)
                off_show = off
                if ratio >= self.RATIO_JOIN and energy >= self.ENERGY_MIN \
                        and abs(off - levels[cur]["value"]) <= self.level_tolerance:
                    levels[cur]["count"] += 1
                    if levels[cur]["count"] >= 2:
                        levels[cur]["confirmed"] = True
                    assigned.append(cur)
                    pending = None
                    measured.append({"t": t, "offset": off})
                    continue
                if pending is None:
                    recovered = self._retry_nearby_level(t, levels[cur]["value"])
                    if recovered is not None:
                        retry_t, off, ratio, energy = recovered
                        levels[cur]["count"] += 1
                        if levels[cur]["count"] >= 2:
                            levels[cur]["confirmed"] = True
                        assigned.append(cur)
                        measured.append({"t": retry_t, "offset": off, "retried": True})
                        continue
                hit = None
                for L in range(len(levels)):
                    if L == cur or not levels[L]["confirmed"]:
                        continue
                    offL, rL, eL = self._measure(t, levels[L]["value"], self.SEARCH_NARROW)
                    if rL >= self.RATIO_JOIN and eL >= self.ENERGY_MIN \
                            and abs(offL - levels[L]["value"]) <= self.level_tolerance:
                        hit = L
                        off = offL
                        off_show = off
                        break
                if hit is not None:
                    levels[hit]["count"] += 1
                    assigned.append(hit)
                    cur = hit
                    pending = None
                    measured.append({"t": t, "offset": off})
                    continue
                if pending is not None:
                    offp, rp, ep = self._measure(t, pending["value"], self.SEARCH_NARROW)
                    if rp >= self.RATIO_JOIN and ep >= self.ENERGY_MIN \
                            and abs(offp - pending["value"]) <= self.level_tolerance:
                        levels.append({"value": (pending["value"] + offp) / 2.0, "count": 2, "confirmed": True})
                        newL = len(levels) - 1
                        assigned[pending["idx"]] = newL
                        measured[pending["idx"]]["offset"] = pending["value"]
                        assigned.append(newL)
                        cur = newL
                        off_show = offp
                        pending = None
                        measured.append({"t": t, "offset": offp})
                        continue
                    recovered = self._retry_nearby_level(t, pending["value"])
                    if recovered is not None:
                        retry_t, offp, rp, ep = recovered
                        levels.append({"value": (pending["value"] + offp) / 2.0, "count": 2, "confirmed": True})
                        newL = len(levels) - 1
                        assigned[pending["idx"]] = newL
                        measured[pending["idx"]]["offset"] = pending["value"]
                        assigned.append(newL)
                        cur = newL
                        off_show = offp
                        pending = None
                        measured.append({"t": retry_t, "offset": offp, "retried": True})
                        continue
                    pending = None
                offw, rw, ew = self._measure(t, levels[cur]["value"], self.SEARCH_WIDE)
                off_show = offw
                if rw >= self.RATIO_WIDE and ew >= self.ENERGY_MIN:
                    pending = {"value": offw, "idx": i}
                assigned.append(-1)
                measured.append({"t": t, "offset": off_show})
            for L in range(len(levels)):
                vals = [measured[i]["offset"] for i in range(len(assigned)) if assigned[i] == L]
                if vals:
                    levels[L]["value"] = float(np.median(vals))
            raw_transitions = []
            transient_changes_ignored = 0
            prevL, prevT = None, None
            level_change_count = 0
            for i in range(len(assigned)):
                L = assigned[i]
                if L < 0:
                    continue
                if prevL is not None and L != prevL:
                    is_first_boundary = level_change_count == 0
                    level_change_count += 1
                    if not self._level_change_has_anchor_support(
                        levels[prevL]["count"],
                        levels[L]["count"],
                        is_first_boundary,
                    ):
                        transient_changes_ignored += 1
                        prevL, prevT = L, measured[i]["t"]
                        continue
                    jump = levels[L]["value"] - levels[prevL]["value"]
                    # A subtração pode representar −50 ms como −49,99999999999999 ms.
                    negative_limit = -self.min_negative_variation + 1e-9
                    if jump >= self.min_variation or jump <= negative_limit:
                        raw_transitions.append({
                            "time": (prevT + measured[i]["t"]) / 2.0,
                            "jump": float(jump),
                            "left_t": float(prevT),
                            "right_t": float(measured[i]["t"]),
                            "old_level": float(levels[prevL]["value"]),
                            "new_level": float(levels[L]["value"]),
                        })
                prevL, prevT = L, measured[i]["t"]
            transitions_refined = []
            rejected_transitions = []
            for idx, raw in enumerate(raw_transitions):
                if self._cancelled:
                    self.error.emit(tr("op_cancelada_usuario"))
                    return
                self.progress.emit(
                    tr("temporal_progress"),
                    int(95 + 3 * (idx + 1) / len(raw_transitions)),
                )
                t_refined = self._refine_transition_time(
                    raw["left_t"],
                    raw["right_t"],
                    raw["old_level"],
                    raw["new_level"],
                    raw["time"]
                )
                locally_valid = self._refined_transition_is_locally_valid(
                    t_refined,
                    raw["left_t"],
                    raw["right_t"],
                    raw["old_level"],
                    raw["new_level"],
                )
                # Em intervalos curtos ou saltos pequenos, o refinamento devolve
                # o ponto médio sem procurar a emenda; o fade pode ser mais preciso.
                used_midpoint = (
                    raw["right_t"] - raw["left_t"] <= self.REFINE_GAP_MIN
                    or abs(raw["jump"]) < 0.250
                )
                if not locally_valid or used_midpoint:
                    marker = self._find_dark_transition(raw)
                    if marker is not None:
                        _, marker_time, dark_start, dark_end, estimated, subtitle_assisted = marker
                        transitions_refined.append({
                            "time": float(marker_time),
                            "jump": raw["jump"],
                            "left_t": raw["left_t"],
                            "right_t": raw["right_t"],
                            "dark_interval": (dark_start, dark_end),
                            "estimated": estimated,
                            "subtitle_support": "fade_tiebreak" if subtitle_assisted else None,
                        })
                        continue
                    subtitle_marker = self._find_subtitle_transition(raw)
                    if subtitle_marker is not None:
                        marker_time, gap_start, gap_end = subtitle_marker
                        transitions_refined.append({
                            "time": float(marker_time),
                            "jump": raw["jump"],
                            "left_t": raw["left_t"],
                            "right_t": raw["right_t"],
                            "subtitle_interval": (gap_start, gap_end),
                            "subtitle_support": "pause",
                            # Sem fade, mantém a indicação de revisão manual.
                            "estimated": True,
                        })
                        continue
                if not locally_valid:
                    rejected_transitions.append({
                        "time": float(raw["time"]),
                        "refined_time": float(t_refined),
                        "jump": raw["jump"],
                        "reason": "local_validation",
                    })
                    # O refinamento não foi confiável, mas os níveis anterior
                    # e posterior foram confirmados. Mantém a quebra no ponto
                    # médio da grade como estimativa manual, em vez de ocultar
                    # uma mudança real de sincronia.
                    transitions_refined.append({
                        "time": float(raw["time"]),
                        "jump": raw["jump"],
                        "left_t": raw["left_t"],
                        "right_t": raw["right_t"],
                        "estimated": True,
                    })
                    continue
                transitions_refined.append({
                    "time": float(t_refined),
                    "jump": raw["jump"],
                    "left_t": raw["left_t"],
                    "right_t": raw["right_t"],
                    "estimated": False,
                })
            first_level = next((assigned[i] for i in range(len(assigned)) if assigned[i] >= 0), None)
            first_offset = levels[first_level]["value"] if first_level is not None else 0.0
            cuts, cuts_ok = [], True
            cum, s_prev = first_offset, 0.0
            for trn in transitions_refined:
                off_after = cum + trn["jump"]
                base = cum if trn["jump"] > 0 else off_after
                # Converte a régua do vídeo para a dublagem sem mover a quebra.
                s_candidate = trn["time"] - base
                # Uma posição inválida impede a aplicação; não escolhe outra.
                if s_candidate <= s_prev + 0.5 or s_candidate >= self.audio_dur - 0.5:
                    cuts_ok = False
                    break
                cuts.append(float(s_candidate))
                cum = off_after
                s_prev = s_candidate
            transitions = [
                {
                    "time": trn["time"],
                    "jump": trn["jump"],
                    "estimated": bool(trn.get("estimated", False)),
                    # Diagnóstico para o log; não interfere na escolha do corte.
                    "subtitle_support": trn.get("subtitle_support"),
                }
                for trn in transitions_refined
            ]
            assigned_idx = [i for i in range(len(assigned)) if assigned[i] >= 0]
            coverage = len(assigned_idx) / max(1, len(assigned))
            residuals = [abs(measured[i]["offset"] - levels[assigned[i]]["value"]) * 1000.0 for i in assigned_idx]
            res_ms = float(np.median(residuals)) if residuals else 999.0
            res_q = max(0.0, 1.0 - (res_ms / 1000.0) / 0.150)
            score = round(100 * (0.5 * coverage + 0.5 * res_q), 1)
            if score >= 80 and len(assigned_idx) >= 8:
                confidence = tr("conf_alta")
            elif score >= 60 and len(assigned_idx) >= 6:
                confidence = tr("conf_media")
            else:
                confidence = tr("conf_baixa")
            largest = max([abs(t["jump"]) for t in transitions], default=0.0)
            vals_levels = [lv["value"] for lv in levels]
            amplitude = (max(vals_levels) - min(vals_levels)) if vals_levels else 0.0
            relation = "curtos" if largest < 5 else ("medios" if largest < 20 else "longos")
            anchors = []
            for i in range(len(assigned)):
                a = {"t": measured[i]["t"], "offset": measured[i]["offset"], "good": assigned[i] >= 0}
                if assigned[i] >= 0:
                    a["inlier"] = bool(abs(measured[i]["offset"] - levels[assigned[i]]["value"]) <= self.INLIER_MS)
                anchors.append(a)
            goods = [a for a in anchors if a["good"]]
            xs = [a["t"] for a in goods]
            ys = [a["offset"] for a in goods]
            if len(goods) >= 2:
                res = stats.theilslopes(ys, xs)
                slope, intercept = float(res[0]), float(res[1])
            else:
                slope, intercept = 0.0, first_offset
            self.progress.emit(tr("prog_analise_concluida"), 100)
            self.finished.emit({
                "ok": True,
                "anchors": anchors,
                "total": len(anchors),
                "good": len(goods),
                "found": len(transitions) > 0,
                "scale": 1.0 - slope,
                "slope": slope,
                "intercept": intercept,
                "residual_ms": res_ms,
                "inliers": sum(1 for a in anchors if a.get("inlier")),
                "score": score,
                "confidence": confidence,
                "coverage": coverage,
                "relation": relation,
                "largest_jump": largest,
                "amplitude": amplitude,
                "transitions": transitions,
                "rejected_transitions": rejected_transitions,
                "anchor_retry_attempts": self._anchor_retry_attempts,
                "anchor_retry_recovered": self._anchor_retry_recovered,
                "transient_changes_ignored": transient_changes_ignored,
                "cuts": cuts,
                "cuts_ok": cuts_ok,
                "first_offset": first_offset,
                "min_variation": self.min_variation,
                "min_negative_variation": self.min_negative_variation,
                "level_tolerance": self.level_tolerance,
            })
        except Exception as e:
            if self._cancelled:
                self.error.emit(tr("op_cancelada_usuario"))
            else:
                self.error.emit(str(e))


class FFmpegWorker(QThread):
    progress = Signal(str, float)
    finished = Signal(str)
    error = Signal(str)

    def __init__(self, cmd: list, target_duration: float, output_path: str, stage_text: str = ""):
        super().__init__()
        self.cmd = cmd
        self.target_duration = target_duration
        self.output_path = output_path
        self.stage_text = stage_text
        self._is_cancelled = False
        self.process = None

    def cancel(self):
        self._is_cancelled = True
        if self.process:
            terminate_process_async(self.process)

    def _working_output_path(self) -> Path:
        return working_output_path(self.output_path)

    def _working_command(self, working_output: Path) -> list:
        command = list(self.cmd)
        final = os.path.normcase(os.path.abspath(str(self.output_path)))
        for index in range(len(command) - 1, -1, -1):
            candidate = command[index]
            if not isinstance(candidate, (str, os.PathLike)):
                continue
            if os.path.normcase(os.path.abspath(str(candidate))) == final:
                command[index] = str(working_output)
                return command
        raise RuntimeError(tr("ffmpeg_expected_output_missing"))

    def run(self):
        working_output = None
        try:
            working_output = self._working_output_path()
            command = self._working_command(working_output)
            start_time = time.time()

            def on_line(line):
                if 'out_time_us=' in line:
                    us_str = line.strip().split('=')[1]
                    if us_str.lstrip('-').isdigit():
                        percent = max(0.0, min(100.0, ((int(us_str) / 1000000.0) / max(self.target_duration, 0.001)) * 100))
                        elapsed = time.time() - start_time
                        remaining = (elapsed / (percent / 100) - elapsed) if percent > 0 else 0
                        rem_m, rem_s = divmod(int(remaining), 60)
                        rem_h, rem_m = divmod(rem_m, 60)
                        faltam_texto = tr("prog_faltam").format(tempo=f"{rem_h:02d}:{rem_m:02d}:{rem_s:02d}")
                        msg = f"{self.stage_text}    {faltam_texto}" if self.stage_text else faltam_texto
                        self.progress.emit(msg, percent)
            result = run_streaming(
                command, on_line, cancel_check=lambda: self._is_cancelled,
                on_started=lambda process: setattr(self, "process", process),
            )
            if self._is_cancelled:
                self.error.emit(tr("op_cancelada_usuario"))
            elif result.returncode != 0:
                if result.returncode in (-28, 4294967268):
                    self.error.emit(tr("falha_espaco"))
                else:
                    self.error.emit(tr("falha_ffmpeg_codigo").format(code=result.returncode))
            else:
                commit_output_file(working_output, self.output_path,
                                   "O FFmpeg não produziu um arquivo de saída válido.")
                self.finished.emit(self.output_path)
        except InterruptedError:
            self.error.emit(tr("op_cancelada_usuario"))
        except Exception as e:
            self.error.emit(str(e))
        finally:
            self.process = None
            remove_output_file(working_output)
