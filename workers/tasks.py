from PySide6.QtCore import QThread, Signal
from itertools import islice
import json
import math
import time
import subprocess
import os
import re
from pathlib import Path
import numpy as np
from scipy import stats
from utils.core_logic import (calculate_sync_offset_detail, get_file_info,
                              MIN_AMOSTRAS_CORRELACAO)
from utils.translations import tr, get_idioma
from utils.process_control import run_streaming, terminate_process_async
from utils.output_files import commit_output_file, remove_output_file, validate_media_output, working_output_path
from utils.export_errors import export_disk_full
from utils.crash_journal import diagnostic_worker, record_event
from utils.temporal_read_cache import TemporalReadProfile
from utils.subtitle_evidence import SubtitleEvidence, SubtitleSources, SubtitleSource
from utils.temporal_alignment import (
    BLOCK_SECONDS, distributed_support, correlation_window_available, temporal_cut_is_valid,
)
from utils.temporal_investigation import Observation, TemporalInvestigation, confirmed_blocks, diagnose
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


def _verify_auxiliary_anchor(worker, time_ref, expected, cancel, profile=None, time_scale=1.):
    """Mede A/C na vizinhança sugerida e exige apoio acústico na sobreposição."""
    start_target = max(0., time_ref - expected - 2.)
    reference_length = min(24., worker.video_dur - time_ref)
    target_length = min(reference_length + 4., worker.audio_dur - start_target)
    if min(reference_length, target_length) < 8.:
        return None
    support = []
    try:
        offset, ratio, energy = calculate_sync_offset_detail(
            worker.video_path, worker.audio_path, time_ref, start_target,
            reference_length, target_length, worker.video_audio_idx, worker.target_audio_idx,
            cancel, extraction_profile=profile, reference_time_scale=time_scale,
            alignment_evidence_cb=lambda _, windows: support.extend(windows))
    except InterruptedError:
        raise
    except (RuntimeError, ValueError, OSError):
        return None
    if len(support) >= 2 and abs(offset - expected) <= .15:
        return offset, ratio, energy, support
    return None


class SyncWorker(QThread):
    progress = Signal(str, int)
    finished = Signal(dict)
    error = Signal(str)
    auxiliary_diagnostic = Signal(str, str)
    subtitle_diagnostic = Signal(str)

    # CORREÇÃO: margem mínima de áudio restante no último ponto da grade.
    # Impede que o "-ss" caia além do fim do arquivo e extraia 0 amostras.
    MIN_TRECHO = 20.0
    MIN_ANCHOR_DUR = 40.0
    CONFIDENCE_INLIER_TOLERANCE = 0.5
    MIN_PEAK_RATIO = 2.0
    MIN_ENERGY = 0.004
    MIN_VALID_ANCHORS = 5
    ANCHOR_RETRY_SHIFTS = (0.0, -45.0, 45.0)

    def __init__(self, video_path: str, audio_path: str, video_dur: float, audio_dur: float | None,
                 video_audio_idx: int = 0, target_audio_idx: int = 0, *, auxiliary=None, subtitles=None):
        super().__init__()
        self.video_path = video_path
        self.audio_path = audio_path
        self.video_dur = video_dur
        self.audio_dur = audio_dur
        self.video_audio_idx = video_audio_idx
        self.target_audio_idx = target_audio_idx
        self.auxiliary = auxiliary
        self.subtitles = subtitles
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

    @diagnostic_worker("analysis.common")
    def _subtitle_changes(self, subtitles, observations, slope):
        """Verifica regiões de quebra como diagnóstico, separado do atraso global."""
        regions = []
        for left, right, old_hint, new_hint in islice(subtitles.break_candidates(), 3):
            start = left - 24.
            if self._cancelled:
                raise InterruptedError()
            if start < 0. or right + 8. > min(self.video_dur, self.audio_dur):
                continue
            jump = new_hint - old_hint
            if abs(jump - slope * (right - start)) < .24:
                continue
            before = [(t, offset) for t, offset in observations if t <= start and start - t <= 150.]
            after = [(t, offset) for t, offset in observations if t >= right and t - right <= 150.]
            # Uma medida existente calibra o atraso próprio da legenda.
            old = before[-1][1] if before and abs(before[-1][1] - old_hint) <= 2. else old_hint
            new = after[0][1] if after and abs(after[0][1] - new_hint) <= 2. else new_hint
            first = _verify_auxiliary_anchor(self, start, old, lambda: self._cancelled)
            last = _verify_auxiliary_anchor(self, right, new, lambda: self._cancelled)
            if (first is not None and last is not None
                    and self._is_reliable_measurement(*first[1:3]) and self._is_reliable_measurement(*last[1:3])
                    and abs(last[0] - first[0] - jump) <= min(.22, abs(jump) * .4)):
                regions.append((left, right))
                self.subtitle_diagnostic.emit(
                    f"[LEGENDAS] Mudança de atraso entre {left:.2f}s e {right:.2f}s confirmada pelo áudio.")
        return regions

    def run(self):
        try:
            # After speed conversion the actual output duration is not known.
            # Probe it here rather than blocking the controller/GUI thread.
            if self.audio_dur is None:
                if self._cancelled:
                    return
                duration, _, _, streams = get_file_info(
                    self.audio_path, cancel_check=lambda: self._cancelled)
                if self._cancelled:
                    return
                if not streams:
                    raise RuntimeError(tr("batch_error_dubbing_without_audio"))
                self.audio_dur = duration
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
            evidence = None
            if self.auxiliary is not None:
                self.progress.emit(tr("aux_checking"), 0)
                evidence = self.auxiliary.analyze(lambda: self._cancelled, self.auxiliary_diagnostic.emit)
            subtitles = (self.subtitles.analyze(lambda: self._cancelled, self.subtitle_diagnostic.emit)
                         if self.subtitles is not None else None)
            auxiliary_used = 0
            subtitle_used = subtitle_rejected = 0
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
                if evidence is not None:
                    sample = measurement[0] if measurement is not None else t_ref
                    hint = evidence.offset_at(sample)
                    if hint is not None and (measurement is None or abs(measurement[1] - hint) > .15):
                        verified = _verify_auxiliary_anchor(
                            self, sample, hint, lambda: self._cancelled, None, evidence.time_scale_at(sample, hint))
                        previous = measurement[1] if measurement is not None else None
                        if (verified is not None and self._is_reliable_measurement(*verified[1:3])
                                and (previous is None or _verify_auxiliary_anchor(
                                    self, sample, previous, lambda: self._cancelled) is None)):
                            measurement = (sample, *verified[:3], 1)
                            auxiliary_used += 1
                            self.auxiliary_diagnostic.emit(
                                "aux_using", f"[AUX] common t={sample:.2f} conventional={previous} "
                                f"confirmed={verified[0]:+.3f}s")
                        elif previous is not None:
                            self.auxiliary_diagnostic.emit(
                                "", f"[AUX] common t={sample:.2f} conventional={previous:+.3f}s "
                                f"auxiliary={hint:+.3f}s decision=keep_conventional")
                if measurement is None and subtitles is not None:
                    candidate = subtitles.offset_at(t_ref)
                    if candidate is not None:
                        hint, scale = candidate
                        verified = _verify_auxiliary_anchor(
                            self, t_ref, hint, lambda: self._cancelled, time_scale=scale)
                        if verified is not None and self._is_reliable_measurement(*verified[1:3]):
                            measurement = (t_ref, *verified[:3], 1)
                        else:
                            subtitle_rejected += 1
                    if measurement is None:
                        centers = subtitles.speech_centers(t_ref + 6., min(t_ref + 18., grade_fim + 6.),
                                                           expected_offset or 0.)
                        if centers:
                            measurement = self._measure_reliable_anchor(
                                centers[0], expected_offset, slope_est, REF_PONTO, ALVO_PONTO, anchor_dur)
                    if measurement and any(abs(t - measurement[0]) < 2. for t in x_times):
                        measurement = None
                    subtitle_used += measurement is not None
                if measurement is None:
                    continue
                sample_time, offset, _peak_ratio, _energy, attempt = measurement
                offsets.append(offset)
                x_times.append(sample_time)
                if attempt > 0:
                    retried_anchor_count += 1

            if subtitle_used:
                combined = " em conjunto com âncoras do áudio auxiliar" if auxiliary_used else ""
                self.subtitle_diagnostic.emit(
                    f"[LEGENDAS] {subtitle_used} âncora(s) adicional(is) confirmada(s) pela dublagem{combined}.")
            if subtitle_rejected:
                self.subtitle_diagnostic.emit(
                    f"[LEGENDAS] {subtitle_rejected} hipótese(s) descartada(s) por falta de confirmação acústica.")
            if len(offsets) < self.MIN_VALID_ANCHORS:
                self.error.emit(_trw("pontos_insuficientes"))
                return
            self.progress.emit(tr("prog_regressao"), 90)
            res = stats.theilslopes(offsets, x_times)
            slope, offset_A, low_slope, high_slope = res
            changes = (self._subtitle_changes(subtitles, sorted(zip(x_times, offsets)), slope)
                       if subtitles is not None and subtitles.anchors else ())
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
                **({"auxiliary_anchors_used": auxiliary_used} if self.auxiliary is not None else {}),
                **({"subtitle_alignment": True} if subtitle_used else {}),
                **({"subtitle_confirmed_changes": changes} if changes else {}),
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
    auxiliary_diagnostic = Signal(str, str)
    subtitle_diagnostic = Signal(str)
    subtitle_status = Signal(str)
    MIN_LISTA = 0.100
    SEARCH_NARROW = 5.0
    SEARCH_WIDE = 60.0
    REF_LEN = 30.0
    LEVEL_TOL = 0.150
    RATIO_JOIN = 2.5
    RATIO_WIDE = 6.0
    ENERGY_MIN = 0.010
    INLIER_MS = 0.300
    REFINE_REF_LEN = 10.0
    REFINE_SEARCH = 4.0
    # Tentativas locais usadas somente para recuperar âncoras que falharam na
    # grade principal. A distância é menor que o passo normal (60 s), para não
    # alterar a cobertura global nem misturar regiões cronológicas distantes.
    ANCHOR_RETRY_OFFSETS = (-24.0, -12.0, 12.0, 24.0)
    # Dois pontos consecutivos ainda podem ser uma coincidência de
    # correlação. Um nível só pode criar uma quebra automática depois de três
    # confirmações, evitando o padrão "salta e volta" de falsos positivos.
    MIN_LEVEL_ANCHORS = 3

    def __init__(self, video_path, audio_path, video_dur, audio_dur,
                 video_audio_idx=0, target_audio_idx=0,
                 min_variation=MIN_LISTA,
                 min_negative_variation=DEFAULT_NEGATIVE_VARIATION_MS / 1000.0, *,
                 reference_has_video=True, reuse_exact_chunks=None, auxiliary=None, subtitles=None):
        super().__init__()
        self.reference_has_video = bool(reference_has_video)
        self.video_path = video_path
        self.audio_path = audio_path
        self.video_dur = video_dur
        self.audio_dur = audio_dur
        self.video_audio_idx = video_audio_idx
        self.target_audio_idx = target_audio_idx
        self.auxiliary = auxiliary
        self.subtitles = subtitles or SubtitleSources(
            SubtitleSource.from_media(video_path, discover=True),
            SubtitleSource.from_media(audio_path, metadata=(None, None, {}, ())))
        self.min_variation = clamp_variation_seconds(min_variation)
        self.min_negative_variation = clamp_negative_variation_seconds(min_negative_variation)
        self.level_tolerance = level_tolerance_seconds(self.min_variation, self.min_negative_variation)
        self._cancelled = False
        self._anchor_retry_attempts = 0
        self._anchor_retry_recovered = 0
        self._chapter_boundaries_cache = None
        self._subtitle_evidence = SubtitleEvidence(None, None)
        self._subtitle_retried = self._subtitle_recovered = 0
        self._reuse_exact_chunks = (os.environ.get("DUBLASYNC_TEMPORAL_EXACT_CACHE", "1") != "0"
                                    if reuse_exact_chunks is None else bool(reuse_exact_chunks))
        self._read_profile = TemporalReadProfile(reuse=self._reuse_exact_chunks)
        self._collect_alignment_evidence = False
        self._alignment_evidence = {}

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

    def _correlate(self, *args, **kwargs):
        # A hipótese de offset pode colocar a busca estreita fora da faixa,
        # mesmo quando t está dentro da grade. Não extraia PCM inexistente.
        # Uma janela inválida não confirma nível nem gera evidência acústica;
        # as buscas alternativas da grade continuam normalmente.
        if self._cancelled:
            raise InterruptedError(tr("op_cancelada_usuario"))
        minimum = MIN_AMOSTRAS_CORRELACAO / 8000.0
        if not (correlation_window_available(args[2], args[4], self.video_dur, minimum)
                and correlation_window_available(args[3], args[5], self.audio_dur, minimum)):
            record_event("analysis.temporal.window_outside_media",
                         reference_start=args[2], target_start=args[3],
                         reference_duration=self.video_dur, target_duration=self.audio_dur)
            return 0.0, 0.0, 0.0
        if self._collect_alignment_evidence:
            # Só a grade principal e suas tentativas locais; refinamentos não
            # contam como novas âncoras independentes de compatibilidade.
            def record(offset, windows):
                self._alignment_evidence.setdefault((args[2], offset), set()).update(windows)
            kwargs["alignment_evidence_cb"] = record
        return self._read_profile.compare(
            calculate_sync_offset_detail, *args, extraction_profile=self._read_profile, **kwargs)

    def _measure(self, t, center, search):
        st = max(0.0, t - center - search)
        return self._correlate(
            self.video_path, self.audio_path, t, st,
            self.REF_LEN, self.REF_LEN + 2 * search,
            self.video_audio_idx, self.target_audio_idx,
            cancel_check=lambda: self._cancelled)

    def _measure_short(self, t, center):
        st = max(0.0, t - center - self.REFINE_SEARCH)
        return self._correlate(
            self.video_path, self.audio_path, t, st,
            self.REFINE_REF_LEN, self.REFINE_REF_LEN + 2 * self.REFINE_SEARCH,
            self.video_audio_idx, self.target_audio_idx,
            cancel_check=lambda: self._cancelled)

    def _auxiliary_anchor(self, evidence, t, measurement, minimum_ratio):
        hint = evidence.offset_at(t)
        if hint is None:
            return measurement
        offset, ratio, energy = measurement
        strong = ratio >= minimum_ratio and energy >= self.ENERGY_MIN
        if strong and abs(offset - hint) <= .15:
            return measurement
        verified = _verify_auxiliary_anchor(
            self, t, hint, lambda: self._cancelled, self._read_profile, evidence.time_scale_at(t, hint))
        if verified is not None and verified[1] >= minimum_ratio and verified[2] >= self.ENERGY_MIN:
            if not strong or not self._alignment_evidence.get((t, offset)):
                new_offset, ratio, energy, windows = verified
                self._alignment_evidence.setdefault((t, new_offset), set()).update(windows)
                self.auxiliary_diagnostic.emit(
                    "aux_using", f"[AUX] temporal t={t:.2f} conventional={offset:+.3f}s confirmed={new_offset:+.3f}s")
                return new_offset, ratio, energy
        if strong:
            self.auxiliary_diagnostic.emit(
                "", f"[AUX] temporal t={t:.2f} conventional={offset:+.3f}s "
                f"auxiliary={hint:+.3f}s decision=keep_conventional")
        return measurement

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

    def _chapter_boundaries(self, *, run=None):
        """Lê uma vez os capítulos do vídeo-guia; capítulos não criam quebras."""
        if self._chapter_boundaries_cache is not None:
            return self._chapter_boundaries_cache
        self._chapter_boundaries_cache = []
        try:
            result = (run or subprocess.run)(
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
        except InterruptedError:
            raise
        except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired):
            pass
        return self._chapter_boundaries_cache

    def _subtitle_anchor(self, time_ref, measurement, minimum_ratio):
        offset, ratio, energy = measurement
        if ratio >= minimum_ratio and energy >= self.ENERGY_MIN:
            return measurement
        candidate = self._subtitle_evidence.offset_at(time_ref)
        if candidate is None:
            return measurement
        hint, scale = candidate
        self._subtitle_retried += 1
        verified = _verify_auxiliary_anchor(
            self, time_ref, hint, lambda: self._cancelled, self._read_profile, scale)
        if verified is None or verified[1] < minimum_ratio or verified[2] < self.ENERGY_MIN:
            return measurement
        offset, ratio, energy, windows = verified
        self._alignment_evidence.setdefault((time_ref, offset), set()).update(windows)
        self._subtitle_recovered += 1
        return offset, ratio, energy

    def _reference_subtitle_gaps(self, left_t, right_t):
        timeline = self._subtitle_evidence.reference
        return timeline.local_gaps(left_t, right_t) if timeline else ()

    def _subtitle_gaps(self, raw):
        left, right = raw["left_t"], raw["right_t"]
        reference = self._reference_subtitle_gaps(left, right)
        dubbing = self._subtitle_evidence.dubbing
        if dubbing is None:
            return reference
        base = raw["old_level"] if raw["jump"] > 0 else raw["new_level"]
        return sorted(set(reference) | {(lo + base, hi + base)
                                        for lo, hi in dubbing.local_gaps(left - base, right - base)})

    def _subtitle_support_at(self, time_t, base=None):
        """Uma pausa curta ajuda a desempatar candidatos acusticamente confirmados."""
        dubbing = self._subtitle_evidence.dubbing
        dubbed_score = dubbing.pause_score(time_t - base, time_t - base) if dubbing and base is not None else 0.
        reference_score = 0.
        for gap_start, gap_end in self._reference_subtitle_gaps(time_t, time_t):
            if gap_start + 0.25 <= time_t <= gap_end - 0.25 and gap_end - gap_start <= 60.0:
                reference_score = max(reference_score, min(3.0, time_t - gap_start, gap_end - time_t))
        return max(reference_score, dubbed_score) + .5 * min(reference_score, dubbed_score)

    def _dark_intervals(self, left_t, right_t, *, bounds=None, run=None):
        """Procura fades pretos apenas entre os níveis de áudio confirmados."""
        if not self.reference_has_video:
            return []
        lower, upper = bounds or (0., float(self.video_dur))
        start = max(lower, float(left_t) - 6.0)
        end = min(upper, float(right_t) + 6.0)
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
            result = (run or subprocess.run)(
                cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=max(30.0, min(120.0, (end - start) / 4.0)),
                creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
            )
        except InterruptedError:
            raise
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

    def _investigate_levels(self, grid, measured, assigned, investigation, auxiliary):
        initial, optional = [], []
        recovered = [a < 0 or m.get("retried", False) for a, m in zip(assigned, measured)]
        observations = sorted((t, off, windows) for (t, off), windows in self._alignment_evidence.items()
                              if windows)
        for i, (t, measurement) in enumerate(zip(grid, measured)):
            sampled = measurement["t"]
            offset = measurement["offset"]
            support = self._alignment_evidence.get((sampled, offset), ())
            if not support:
                alternates = [(off, windows) for at, off, windows in observations if at == sampled]
                if alternates:
                    best, windows = max(alternates, key=lambda item: len(item[1]))
                    if all(abs(best - other) <= self.level_tolerance or len(alternative) < len(windows)
                           for other, alternative in alternates):
                        offset, support = best, windows
            eligible_support = [start for start in support if investigation.begin <= start and
                                start + BLOCK_SECONDS <= investigation.end]
            first = min(eligible_support, default=None)
            initial.append(Observation(first + BLOCK_SECONDS / 2., offset) if first is not None else None)
            if eligible_support:
                # A correlação longa pode escolher um nível que só aparece depois
                # da vinheta ou que perde apoio no fim. Investigue a borda descoberta.
                first_overlap = max(investigation.begin, offset)
                last_overlap = min(investigation.end, self.audio_dur + offset)
                if ((i == 0 and first - first_overlap >= BLOCK_SECONDS)
                        or (i == len(grid) - 1 and last_overlap - max(eligible_support) > 2 * BLOCK_SECONDS)):
                    recovered[i] = True
            hints = []
            hint = auxiliary.offset_at(t) if auxiliary is not None else None
            if hint is not None:
                hints.append((hint, "auxiliary"))
            subtitle = self._subtitle_evidence.offset_at(t)
            if subtitle is not None:
                hints.append((subtitle[0], "subtitle"))
            optional.append(hints)
        additional = investigation.adaptive_grid(grid, initial, recovered, optional)
        points = sorted([p for p in initial if p is not None] + additional, key=lambda p: p.time)
        diagnosis = diagnose(points, self.level_tolerance, investigation.end - investigation.begin)
        blocks = confirmed_blocks(points, diagnosis["slope"], self.level_tolerance) if additional else []
        return additional, blocks, diagnosis

    def _transitions_from_blocks(self, blocks, slope):
        transitions = []
        level = blocks[0]["level"]
        previous = blocks[0]
        for block in blocks[1:]:
            jump = block["level"] - level
            minimum = self.min_variation if jump >= 0. else self.min_negative_variation
            if abs(jump) + 1e-9 < minimum:
                previous = block
                continue
            left, right = previous["points"][-1].time, block["points"][0].time
            if right <= left:
                continue
            middle = (left + right) / 2.
            transitions.append({"time": middle, "jump": jump, "left_t": left, "right_t": right,
                                "old_level": level + slope * middle, "new_level": block["level"] + slope * middle,
                                "slope": slope,
                                "offset_confidence": "supported" if len(previous["points"]) >= 2 else "estimated"})
            level, previous = block["level"], block
        return transitions

    def _transition_hints(self, raw, auxiliary):
        left, right, old, new = (raw[key] for key in ("left_t", "right_t", "old_level", "new_level"))
        hints = []
        if auxiliary is not None:
            bracket = auxiliary.break_bracket(left, right, old, new)
            if bracket is not None:
                hints.append((sum(bracket) / 2., "auxiliary"))
        bracket = self._subtitle_evidence.break_bracket(left, right, old, new)
        if bracket is not None:
            hints.append((sum(bracket) / 2., "subtitle"))
        return hints

    def run(self):
        self._read_profile = TemporalReadProfile(reuse=self._reuse_exact_chunks)
        self._alignment_evidence.clear()
        self._collect_alignment_evidence = True
        try:
            durations = (self.video_dur, self.audio_dur)
            known = all(isinstance(value, (int, float)) and math.isfinite(value) and value > 0
                        for value in durations)
            anchor_dur = min(durations) if known else 0.0
            if anchor_dur < 240.0:
                self.finished.emit({
                    "ok": False,
                    "reason": "curto" if known else "duracao_indisponivel",
                    "temporal_performance": self._read_profile.snapshot(),
                    "anchors": [],
                    "min_variation": self.min_variation,
                    "min_negative_variation": self.min_negative_variation,
                    "level_tolerance": self.level_tolerance,
                })
                return
            investigation = TemporalInvestigation(self, 0.0, anchor_dur)
            grid_started = time.perf_counter()
            max_anc = 40
            passo_min = 60.0
            # A última âncora começa antes do fim para ler uma janela completa.
            limite = anchor_dur - self.REF_LEN
            passo = max(passo_min, limite / max_anc)
            n = min(max_anc, max(8, int(limite // passo) + 1))
            pontos = [limite * i / (n - 1) for i in range(n)]
            levels = []
            assigned = []
            measured = []
            cur = -1
            pending = None
            auxiliary_evidence = None
            if self.auxiliary is not None:
                self.progress.emit(tr("aux_checking"), 0)
                auxiliary_evidence = self.auxiliary.analyze(
                    lambda: self._cancelled, self.auxiliary_diagnostic.emit)
            self._subtitle_evidence = self.subtitles.analyze(
                lambda: self._cancelled, self.subtitle_diagnostic.emit,
                on_read=lambda: self.subtitle_status.emit(tr("analysis_reading_subtitles")),
            )
            for i, t in enumerate(pontos):
                if self._cancelled:
                    self.error.emit(tr("op_cancelada_usuario"))
                    return
                self.progress.emit(tr("temporal_progress"), int(5 + 82 * (i + 1) / len(pontos)))
                off_show = None
                if cur < 0:
                    st0 = max(0.0, t - 150.0)
                    off, ratio, energy = self._correlate(
                        self.video_path, self.audio_path, t, st0, 120.0, 420.0,
                        self.video_audio_idx, self.target_audio_idx,
                        cancel_check=lambda: self._cancelled)
                    if auxiliary_evidence is not None:
                        off, ratio, energy = self._auxiliary_anchor(
                            auxiliary_evidence, t, (off, ratio, energy), self.RATIO_JOIN)
                    off, ratio, energy = self._subtitle_anchor(t, (off, ratio, energy), self.RATIO_JOIN)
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
                supported_narrow = (ratio >= self.RATIO_JOIN and energy >= self.ENERGY_MIN and
                                    bool(self._alignment_evidence.get((t, off))))
                if ratio >= self.RATIO_JOIN and energy >= self.ENERGY_MIN \
                        and abs(off - levels[cur]["value"]) <= self.level_tolerance:
                    levels[cur]["count"] += 1
                    if levels[cur]["count"] >= 2:
                        levels[cur]["confirmed"] = True
                    assigned.append(cur)
                    pending = None
                    measured.append({"t": t, "offset": off})
                    continue
                if pending is None and not supported_narrow:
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
                # Direct evidence for a different level makes another wide
                # decode redundant. Weak readings retain the existing search.
                minimum_ratio = self.RATIO_JOIN if supported_narrow else self.RATIO_WIDE
                if supported_narrow:
                    offw, rw, ew = off, ratio, energy
                    investigation.stats["wide_searches_avoided"] += 1
                else:
                    offw, rw, ew = self._measure(t, levels[cur]["value"], self.SEARCH_WIDE)
                if auxiliary_evidence is not None:
                    offw, rw, ew = self._auxiliary_anchor(
                        auxiliary_evidence, t, (offw, rw, ew), minimum_ratio)
                offw, rw, ew = self._subtitle_anchor(t, (offw, rw, ew), minimum_ratio)
                off_show = offw
                if rw >= minimum_ratio and ew >= self.ENERGY_MIN:
                    pending = {"value": offw, "idx": i}
                assigned.append(-1)
                measured.append({"t": t, "offset": off_show})
            self._collect_alignment_evidence = False
            investigation.times["initial_grid"] = time.perf_counter() - grid_started
            # A decisão complementar não modifica níveis nem os checkpoints.
            # Considera apenas as medições aceitas de níveis confirmados.
            evidence = [self._alignment_evidence.get((measured[i]["t"], measured[i]["offset"]), ())
                        for i, level in enumerate(assigned)
                        if level >= 0 and levels[level]["confirmed"]]
            acoustic_confirmed = distributed_support(evidence)
            additional, blocks, diagnosis = self._investigate_levels(
                pontos, measured, assigned, investigation, auxiliary_evidence)
            self.progress.emit(tr("temporal_progress"), 95)
            if additional:
                combined_evidence = evidence + [(point.time,) for point in additional]
                acoustic_confirmed = acoustic_confirmed or distributed_support(combined_evidence)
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
            adaptive_levels = bool(blocks and (diagnosis["requires_speed_correction"] or
                                   sum(len(b["points"]) for b in blocks) >= 4))
            if adaptive_levels:
                baseline_transitions = raw_transitions
                raw_transitions = self._transitions_from_blocks(blocks, diagnosis["slope"])
                # Retain conventional transitions that are outside successfully
                # investigated regions. Inside them chronological support wins.
                if not diagnosis["requires_speed_correction"]:
                    checked_start = blocks[0]["points"][0].time
                    checked_end = blocks[-1]["points"][-1].time
                    raw_transitions.extend(item for item in baseline_transitions
                                           if not checked_start <= item["time"] <= checked_end)
                    raw_transitions.sort(key=lambda item: item["time"])
            diagnosis["kind"] = ("mixed" if raw_transitions else "speed") if diagnosis[
                "requires_speed_correction"] else ("breaks" if raw_transitions else "constant")
            transitions_refined = []
            rejected_transitions = []
            for idx, raw in enumerate(raw_transitions):
                if self._cancelled:
                    raise InterruptedError()
                self.progress.emit(tr("temporal_progress"), int(95 + 3 * (idx + 1) / len(raw_transitions)))
                lower = investigation.begin
                upper = investigation.end
                if idx:
                    previous = raw_transitions[idx - 1]
                    midpoint = (previous["time"] + raw["time"]) / 2.
                    lower = max(lower, min(raw["left_t"], max(previous["right_t"], midpoint)))
                if idx + 1 < len(raw_transitions):
                    following = raw_transitions[idx + 1]
                    midpoint = (raw["time"] + following["time"]) / 2.
                    upper = min(upper, max(raw["right_t"], min(following["left_t"], midpoint)))
                transition = investigation.refine(raw, (lower, upper),
                                                  self._transition_hints(raw, auxiliary_evidence))
                if transition["estimated"]:
                    rejected_transitions.append({
                        "time": transition["time"], "refined_time": transition.get("acoustic_time"),
                        "jump": raw["jump"],
                        "reason": "splice_review" if "acoustic_time" in transition else "local_validation",
                    })
                transitions_refined.append(transition)
            first_level = next((assigned[i] for i in range(len(assigned)) if assigned[i] >= 0), None)
            first_offset = levels[first_level]["value"] if first_level is not None else 0.0
            first_offset_uncertain = first_level is None or not levels[first_level]["confirmed"]
            if adaptive_levels and (first_level is None or blocks[0]["points"][0].time <=
                                    measured[0]["t"] + 30.):
                if abs(first_offset - blocks[0]["level"]) > 1e-6:
                    diagnosis["grid_initial_offset"] = first_offset
                first_offset = blocks[0]["level"]
                first_offset_uncertain = blocks[0]["points"][-1].time - blocks[0]["points"][0].time < BLOCK_SECONDS
            cuts, cuts_ok = [], True
            cum, s_prev = first_offset, 0.0
            for trn in transitions_refined:
                off_after = cum + trn["jump"]
                base = cum if trn["jump"] > 0 else off_after
                # Converte a régua do vídeo para a dublagem sem mover a quebra.
                s_candidate = trn["time"] - base
                # Uma posição inválida impede a aplicação; não escolhe outra.
                if not temporal_cut_is_valid(s_candidate, trn["jump"], s_prev, self.audio_dur):
                    cuts_ok = False
                    break
                cuts.append(float(s_candidate))
                cum = off_after
                s_prev = s_candidate
            transitions = transitions_refined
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
            anchors.extend({"t": a.time, "offset": a.offset, "good": True, "inlier": True,
                            "adaptive": True, "method": a.method} for a in additional)
            anchors.sort(key=lambda a: a["t"])
            goods = [a for a in anchors if a["good"]]
            xs = [a["t"] for a in goods]
            ys = [a["offset"] for a in goods]
            if len(goods) >= 2:
                res = stats.theilslopes(ys, xs)
                slope, intercept = float(res[0]), float(res[1])
            else:
                slope, intercept = 0.0, first_offset
            diagnosis["global_slope"] = slope
            slope, intercept = diagnosis["slope"], first_offset
            if self._subtitle_recovered:
                combined = " com a faixa auxiliar disponível" if auxiliary_evidence is not None else ""
                self.subtitle_diagnostic.emit(
                    f"[LEGENDAS] {self._subtitle_recovered} âncora(s) confirmada(s) pelo áudio{combined}.")
            rejected = self._subtitle_retried - self._subtitle_recovered
            if rejected:
                self.subtitle_diagnostic.emit(
                    f"[LEGENDAS] {rejected} hipótese(s) descartada(s) por falta de confirmação acústica.")
            self.progress.emit(tr("prog_analise_concluida"), 100)
            performance = self._read_profile.snapshot()
            performance.update(investigation.snapshot())
            record_event("analysis.temporal.investigation", diagnosis=diagnosis, transitions=transitions,
                         performance=performance)
            self.finished.emit({
                "ok": True,
                **({"auxiliary_alignment": True} if auxiliary_evidence is not None else {}),
                **({"subtitle_alignment": True} if self._subtitle_recovered or investigation.stats["subtitle_probe_support"] or
                   any(item.get("subtitle_support") for item in transitions) else {}),
                "temporal_performance": performance,
                "temporal_diagnosis": diagnosis,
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
                "first_offset_uncertain": first_offset_uncertain,
                # Confirmação complementar sem alterar níveis ou correções.
                "alignment_inconclusive": not acoustic_confirmed,
                "alignment_supported_anchors": sum(bool(windows) for windows in evidence),
                "alignment_distributed_support": acoustic_confirmed,
                "min_variation": self.min_variation,
                "min_negative_variation": self.min_negative_variation,
                "level_tolerance": self.level_tolerance,
            })
        except Exception as e:
            if self._cancelled:
                self.error.emit(tr("op_cancelada_usuario"))
            else:
                self.error.emit(str(e))
        finally:
            self._collect_alignment_evidence = False
            self._alignment_evidence.clear()
            record_event("analysis.temporal.performance", **self._read_profile.snapshot())
            self._read_profile.clear()


class FFmpegWorker(QThread):
    progress = Signal(str, float)
    finished = Signal(str)
    error = Signal(str)
    diagnostic = Signal(str)
    export_audio_only = None

    def _report_disk_full(self, failure):
        self.diagnostic.emit(f"[FFmpeg] Falha de armazenamento - {failure}")
        self.error.emit(failure.notice(audio_only=self.export_audio_only))

    def __init__(self, cmd: list, target_duration: float, output_path: str, stage_text: str = ""):
        super().__init__()
        self.cmd = cmd
        self.target_duration = target_duration
        self.output_path = output_path
        self.stage_text = stage_text
        self.protected_sources = ()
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

    @diagnostic_worker("process.ffmpeg_worker")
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
                disk_full = (export_disk_full(path=self.output_path, process=result, ffmpeg=True)
                             if self.export_audio_only is not None else None)
                if disk_full is not None:
                    self._report_disk_full(disk_full)
                elif result.returncode in (-28, 4294967268):
                    self.error.emit(tr("falha_espaco"))
                else:
                    self.error.emit(tr("falha_ffmpeg_codigo").format(code=result.returncode))
            else:
                required = {"audio": 1}
                mappings = [str(command[i + 1]) for i, arg in enumerate(command[:-1]) if arg == "-map"]
                audio_count = sum(":a:" in mapping and not mapping.endswith("?") for mapping in mappings)
                required["audio"] = max(1, audio_count)
                if any(":v:" in mapping and not mapping.endswith("?") for mapping in mappings):
                    required["video"] = 1
                # Cada mapa explícito de legenda é obrigatório. Mapas opcionais não são.
                subtitles = sum(":s:" in mapping and not mapping.endswith("?") for mapping in mappings)
                if subtitles:
                    required["subtitle"] = subtitles
                message = tr("output_media_invalid")
                # No mux de vídeo, o guia define um limite inferior; o áudio
                # pode estender o MKV. Na correção de velocidade, a duração
                # fornecida ao progresso nem sempre é a duração de saída.
                minimum = (self.target_duration * 0.98 if "video" in required
                           and self.target_duration and self.target_duration > 0 else None)
                validate_media_output(working_output, message, required_streams=required,
                                      minimum_duration=minimum, cancel_check=lambda: self._is_cancelled)
                sources = [command[i + 1] for i, arg in enumerate(command[:-1]) if arg == "-i"]
                if self._is_cancelled:
                    raise InterruptedError()
                commit_output_file(working_output, self.output_path, message,
                                   protected_sources=(*sources, *self.protected_sources))
                self.finished.emit(self.output_path)
        except InterruptedError:
            self.error.emit(tr("op_cancelada_usuario"))
        except Exception as e:
            disk_full = (export_disk_full(e, path=self.output_path)
                         if self.export_audio_only is not None and not self._is_cancelled else None)
            if disk_full is not None:
                self._report_disk_full(disk_full)
            else:
                self.error.emit(str(e))
        finally:
            self.process = None
            remove_output_file(working_output)
