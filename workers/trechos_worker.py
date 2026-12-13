"""Quebras de Sincronia em segundo plano, em dois passos no painel principal:
1) análise: lê o áudio inteiro do vídeo e da dublagem, mede a defasagem de perto
   e planeja um silêncio ou corte em cada salto;
2) correção: monta a faixa dublada corrigida e gera um MKV novo com ela."""
import os
import re
import shutil
import subprocess
import tempfile
import traceback

from PySide6.QtCore import QThread, Signal, QSettings

from utils import trechos_emenda_copia as emenda_copia
from utils import ffmpeg_tools
from utils.number_format import format_milliseconds
from utils import mkvtoolnix_handler as mth
from utils import sincronia_trechos as st
from utils import segmented_refinement as refinement
from utils import segmented_threshold
from utils import segmented_localization as localization
from utils import segmented_verification as verification
from utils.subtitles import SubtitleManager
from utils.process_control import process_cancellation, run_cancellable, run_streaming
from utils.export_errors import export_disk_full
from utils.audio_move import fill_file_duration, limit_initial_move, moved_audio, piece_duration
from utils.media_preview_texts import preview_text
from utils.segmented_texts import tr
from utils.media_commands import build_audio_copy_command, build_ffmpeg_mux_command
from utils.output_files import commit_output_file, remove_output_file, working_output_path
from utils.crash_journal import diagnostic_worker, record_event


def _duracao_arquivo(path: str) -> float:
    # Streams elementares com bitrate variável não têm cabeçalho de duração.
    # O ffprobe pode estimar horas para um AAC de poucos minutos; somar os
    # pacotes mede a duração real dos quadros que a emenda copiou.
    if os.path.splitext(path)[1].lower() in {".aac", ".ac3", ".eac3", ".dts", ".mp3", ".mp2"}:
        packets = run_cancellable(
            ["ffprobe", "-v", "error", "-select_streams", "a:0",
             "-show_entries", "packet=duration_time", "-of", "csv=p=0", path],
            capture_output=True, text=True, timeout=300,
            creationflags=ffmpeg_tools._creationflags(),
        )
        if packets.returncode != 0:
            raise RuntimeError(packets.stderr.strip() or tr("segmented_frames_check_error"))
        durations = []
        for value in packets.stdout.splitlines():
            try:
                durations.append(float(value.split(",", 1)[0]))
            except ValueError:
                continue
        if durations:
            return sum(durations)
    result = run_cancellable(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration",
         "-of", "default=nw=1:nk=1", path],
        capture_output=True, text=True, timeout=120,
        creationflags=ffmpeg_tools._creationflags(),
    )
    if result.returncode != 0:
        raise RuntimeError(result.stderr.strip() or tr("segmented_duration_check_error"))
    return float(result.stdout.strip())


class _Base(QThread):
    progress = Signal(str, float)
    error = Signal(str)
    diagnostic = Signal(str)

    def __init__(self):
        super().__init__()
        self._cancelled = False

    def cancel(self):
        record_event("analysis.cancel", worker=type(self).__name__)
        self._cancelled = True

    @diagnostic_worker("analysis.segmented")
    def run(self):
        with process_cancellation(self._parar):
            self._run()

    def _parar(self) -> bool:
        return self._cancelled

    def _etapa(self, chave: str, ini: float, fim: float):
        return lambda f: self.progress.emit(tr(chave), ini + (fim - ini) * f)

    def _falhou(self, e: Exception):
        cancelou = isinstance(e, InterruptedError) or self._cancelled
        if not cancelou:
            trace = "".join(traceback.format_exception(type(e), e, e.__traceback__)).strip()
            self.diagnostic.emit(f"[QUEBRAS][{type(self).__name__}] {trace}")
        self.error.emit(tr("op_cancelada_usuario") if cancelou else str(e))


class TrechosAnaliseWorker(_Base):
    finished = Signal(dict)
    inconclusive = Signal()
    auxiliary_diagnostic = Signal(str, str)
    subtitle_diagnostic = Signal(str)
    subtitle_status = Signal(str)

    def __init__(self, video_path: str, video_idx: int, video_dur: float,
                 dub_path: str, dub_idx: int, dub_dur: float, *, reference_has_video=True,
                 auxiliary=None, subtitles=None):
        super().__init__()
        self.reference_has_video = bool(reference_has_video)
        self.video_path, self.video_idx, self.video_dur = video_path, video_idx, video_dur
        self.dub_path, self.dub_idx, self.dub_dur = dub_path, dub_idx, dub_dur
        self.auxiliary = auxiliary
        self.subtitles = subtitles
        settings = QSettings("Vicio", "DublaSync")
        # Cada análise guarda seus limites, sem modificar constantes globais.
        self._variation_limits = {
            "limite_positivo": segmented_threshold.clamp_variation_seconds(settings.value(
                "breaks_min_variation_seconds", segmented_threshold.DEFAULT_VARIATION_MS / 1000.0)),
            "limite_negativo": segmented_threshold.clamp_negative_variation_seconds(settings.value(
                "breaks_min_negative_variation_seconds",
                segmented_threshold.DEFAULT_NEGATIVE_VARIATION_MS / 1000.0)),
        }

    def _finish_inconclusive(self):
        # A ausência de evidência acústica não é exceção de execução.
        if self._parar():
            raise InterruptedError()
        self.inconclusive.emit()

    def _auxiliary_bases(self, evidence, reference, dubbing):
        bases = []
        duration = len(reference) / st.SR_ENV
        for anchor in evidence.anchors:
            start = min(anchor.time - evidence.reference_lead, duration - st.JANELA - st.PASSO)
            confirmed = []
            for t in (start, start + st.PASSO):
                if self._parar():
                    raise InterruptedError()
                offset = evidence.offset_at(t, reference_native=True, dubbing_native=True)
                if offset is None:
                    break
                match = st._medir_regiao(reference, dubbing, t, offset)
                if match is None or abs(match[0] - offset) > .15:
                    break
                confirmed.append(match[0])
            if len(confirmed) == 2 and abs(confirmed[0] - confirmed[1]) <= .15:
                if not bases or start - bases[-1][0] >= st.PASSO:
                    bases.append((start, confirmed[0]))
        if len(bases) >= 3 and bases[-1][0] - bases[0][0] >= duration * .35:
            self.auxiliary_diagnostic.emit("aux_using", f"[AUX] segmented confirmed_local_bases={bases}")
            return bases
        return []

    def _run(self):
        try:
            evidence = None
            if self.auxiliary is not None:
                self.progress.emit(tr("aux_checking"), 0.)
                evidence = self.auxiliary.analyze(self._parar, self.auxiliary_diagnostic.emit)
            subtitles = None
            if self.subtitles is not None:
                subtitles = self.subtitles.analyze(
                    self._parar, self.subtitle_diagnostic.emit,
                    on_read=lambda: self.subtitle_status.emit(tr("analysis_reading_subtitles")),
                )
            subtitle_alignment = False
            # o áudio cru do vídeo só serve pras réguas: não fica na memória
            v = st.ler_audio(self.video_path, self.video_idx, self.video_dur,
                             self._etapa("prog_trechos_lendo_video", 0, 58), self._parar)
            ev, fv = st.envoltoria(v), st.reguas_finas(v)
            del v
            d = st.ler_audio(self.dub_path, self.dub_idx, self.dub_dur,
                             self._etapa("prog_trechos_lendo_dub", 58, 66), self._parar)
            ed, fd = st.envoltoria(d), st.reguas_finas(d)
            base = st.estimar_base(ev, ed)
            if base is None:
                self.progress.emit(tr("prog_trechos_regioes"), 66)
                bases = st.estimar_bases_locais(ev, ed, self._parar)
                if not bases and evidence is not None:
                    bases = self._auxiliary_bases(evidence, ev, ed)
                if not bases and subtitles is not None and subtitles.anchors:
                    bases = self._subtitle_bases(subtitles, ev, ed)
                    subtitle_alignment = bool(bases)
                if not bases:
                    self._finish_inconclusive()
                    return
                self.diagnostic.emit(
                    "[QUEBRAS] Bases locais confirmadas: " + "; ".join(
                        f"{st._tempo(t)}: {format_milliseconds(offset * 1000)} ms"
                        for t, offset in bases))
                pontos = st.medir_denso_local(
                    ev, ed, bases, self._etapa("prog_trechos_medindo", 66, 84), self._parar)
            else:
                if evidence is not None:
                    hint = evidence.offset_at(len(ev) / st.SR_ENV / 2,
                                              reference_native=True, dubbing_native=True)
                    if hint is not None and abs(base - hint) > .15:
                        self.auxiliary_diagnostic.emit(
                            "", f"[AUX] segmented conventional={base:+.3f}s auxiliary={hint:+.3f}s "
                            "decision=keep_conventional")
                pontos = st.medir_denso(ev, ed, base, self._etapa("prog_trechos_medindo", 66, 84), self._parar)
            self.progress.emit(tr("prog_trechos_localizando"), 85)
            trechos = st.segmentar(pontos, **self._variation_limits)
            if not trechos:
                self._finish_inconclusive()
                return
            diagnosis = localization.temporal_diagnosis(pontos, trechos)
            # A segmentação já descartou as leituras isoladas. Guarda somente
            # essa decisão para o gráfico, antes de a passada fina substituir pts.
            pontos_aceitos = {float(t) for trecho in trechos for t, _ in trecho["pts"]}
            pontos_validos = [float(t) in pontos_aceitos for t, _ in pontos]
            if not diagnosis["requires_speed_correction"]:
                diagnosis["estimated_speed_factor"] = localization.estimate_speed_factor(
                    [point for point, valid in zip(pontos, pontos_validos) if valid])
            dur = len(fv[0]) / st.FS_FINO
            dur_dub = len(d) / st.SR
            inicio_ref = st.inicio_faixa(self.video_path, self.video_idx)
            # Primeiro localiza e mede a quebra pelo áudio, sem ancorar em capítulos.
            ops = st.planejar(ev, ed, d, trechos)
            descartes = 0
            if ops:
                trechos, ops, descartes = st.limpar_plano(trechos, ops, dur, **self._variation_limits)
            if ops and not diagnosis["requires_speed_correction"]:
                # A deriva contínua deve passar primeiro pelo motor de velocidade.
                trechos, ops, limiares = st.passada_fina(fv, fd, d, trechos, ops,
                                                         self._etapa("prog_trechos_fina", 88, 99), self._parar)
                if ops:
                    trechos, ops, fora = st.limpar_plano(trechos, ops, dur, **self._variation_limits)
                    descartes += fora
                if ops:
                    st.conferir_fino(fv, fd, trechos, ops, limiares)
                    revisados, novas_ops = refinement.reavaliar_niveis(
                        fv, fd, trechos, ops, self._parar)
                    if any(a["nivel"] != b["nivel"] for a, b in zip(trechos, revisados)):
                        trechos, ops, fora = st.limpar_plano(
                            revisados, novas_ops, dur, **self._variation_limits)
                        descartes += fora
                        st.conferir_fino(fv, fd, trechos, ops, limiares)
                    inicio_dub = st.inicio_faixa(self.dub_path, self.dub_idx)
                    loader = localization.LocalAudio(
                        self.video_path, self.video_idx, inicio_ref,
                        self.dub_path, self.dub_idx, inicio_dub, self._parar)
                    energy = refinement.LocalChannelEnergy(
                        self.video_path, self.video_idx, inicio_ref,
                        self.dub_path, self.dub_idx, inicio_dub, self._parar)
                    accepted = [point for point, valid in zip(pontos, pontos_validos) if valid]
                    trechos, ops, neutros, pending = refinement.recover_uncertain_edits(
                        trechos, ops, dur, dur_dub, accepted, energy, loader, self._parar)
                    if neutros or pending:
                        descartes += neutros
                        # o plano mudou: a conferência tem que valer pro plano novo
                        st.conferir_fino(fv, fd, trechos, ops, limiares)
                    if ops:
                        self.progress.emit(tr("prog_trechos_localizando_pcm"), 99)
                        def auxiliary_bracket(left, right, old, new):
                            return evidence.break_bracket(left, right, old, new, native=True)

                        def subtitle_bracket(left, right, old, new):
                            return subtitles.break_bracket(
                                left, right, old, new, reference_lead=inicio_ref, dubbing_lead=inicio_dub)

                        trechos = localization.refine(
                            trechos, ops, loader, self._parar, dub_duration=dur_dub,
                            **({"auxiliary_bracket": auxiliary_bracket} if evidence is not None else {}),
                            **({"subtitle_bracket": subtitle_bracket} if subtitles is not None and subtitles.anchors else {}))
                        for trecho in trechos:
                            local = trecho.get("localizacao", {})
                            if local.get("auxiliary_candidate"):
                                self.auxiliary_diagnostic.emit(
                                    "aux_using", f"[AUX] segmented transition={local['video_before']:.3f}s validated")
                            if local.get("subtitle_candidate"):
                                subtitle_alignment = True
                                self.subtitle_diagnostic.emit(
                                    f"[LEGENDAS] Quebra em {local['video_before'] + inicio_ref:.3f}s confirmada pelo PCM.")
                        ops = localization.reanchor(trechos, ops)
                        # Capítulos e fades são evidências auxiliares da emenda,
                        # depois da localização PCM; nunca alteram os níveis medidos.
                        caps = [c - inicio_ref for c in st.capitulos(self.video_path)]
                        self.progress.emit(tr("prog_trechos_revisando_emendas"), 99.9)
                        trechos, ops = refinement.refinar_emendas(
                            fv, fd, trechos, ops, energy, self._parar,
                            video=self.video_path if self.reference_has_video else None,
                            dur_video=self.video_dur,
                            inicio_ref=inicio_ref, caps=caps,
                            subtitle_evidence=subtitles, inicio_dub=inicio_dub, pcm_loader=loader)
                        for trecho in trechos:
                            seam = trecho.get("emenda", {})
                            if seam.get("criterio") == "legenda":
                                subtitle_alignment = True
                                self.subtitle_diagnostic.emit(
                                    f"[LEGENDAS] Pausa usada na emenda em "
                                    f"{seam['corte'] + seam['nivel'] + inicio_ref:.3f}s, confirmada nas duas bordas.")
                        st.conferir_fino(fv, fd, trechos, ops, limiares)
                    inserted = refinement.add_review_candidates(trechos, ops, pending, dur, dur_dub)
                    descartes += len(pending) - inserted
            # a defasagem é entre os áudios decodificados; no MKV ela conta de onde a
            # faixa de áudio do vídeo começa
            inicio_dub = st.inicio_faixa(self.dub_path, self.dub_idx)
            for trecho in trechos:
                trecho["inicio_ref"] = inicio_ref
                trecho["inicio_dub"] = inicio_dub
            self.finished.emit({"trechos": trechos, "ops": ops, "dur": dur, "descartes": descartes,
                                 **({"auxiliary_alignment": True} if evidence is not None else {}),
                                 **({"subtitle_alignment": True} if subtitle_alignment else {}),
                                "dur_dub": dur_dub, "inicio_ref": inicio_ref,
                                 "inicio_dub": inicio_dub, "diagnostico": diagnosis,
                                "pontos": pontos, "pontos_validos": pontos_validos})
        except Exception as e:
            self._falhou(e)

    def _subtitle_bases(self, subtitles, reference, dubbing):
        ref_lead = st.inicio_faixa(self.video_path, self.video_idx)
        dub_lead = st.inicio_faixa(self.dub_path, self.dub_idx)
        duration = len(reference) / st.SR_ENV
        bases = []
        for fraction in (.05, .15, .3, .45, .6, .75, .9):
            t = duration * fraction
            matches = []
            for position in (t - 10., t + 10.):
                if self._parar():
                    raise InterruptedError()
                candidate = subtitles.offset_at(position + ref_lead)
                if candidate is None:
                    break
                offset, _ = candidate
                expected = offset + dub_lead - ref_lead
                match = st._medir_regiao(reference, dubbing, position - 10., expected, janela=20.)
                if match is None or abs(match[0] - expected) > .22:
                    break
                matches.append(match[0])
            if len(matches) == 2 and abs(matches[0] - matches[1]) <= .15:
                bases.append((t, sum(matches) / 2))
        if len(bases) < 3 or bases[-1][0] - bases[0][0] < duration * .35:
            self.subtitle_diagnostic.emit("[LEGENDAS] Bases locais descartadas por falta de confirmação acústica.")
            return []
        self.subtitle_diagnostic.emit(f"[LEGENDAS] {len(bases)} bases locais confirmadas pelo áudio dublado.")
        return bases


class _CopyUnavailable(RuntimeError):
    """A emenda híbrida falhou; recodificação integral exige confirmação."""


class TrechosReplanejarWorker(_Base):
    finished = Signal(object)

    def __init__(self, video_path: str, video_idx: int, inicio_ref: float,
                 dub_path: str, dub_idx: int, trechos: list, ops: list,
                 selecionados: set, dur_dub: float):
        super().__init__()
        self.video_path, self.video_idx, self.inicio_ref = video_path, video_idx, inicio_ref
        self.dub_path, self.dub_idx = dub_path, dub_idx
        self.trechos, self.ops, self.selecionados = trechos, ops, selecionados
        self.dur_dub = dur_dub

    def _run(self):
        try:
            cortes = st.replanejar_selecao_local(
                self.video_path, self.video_idx, self.inicio_ref,
                self.dub_path, self.dub_idx,
                st.inicio_faixa(self.dub_path, self.dub_idx),
                self.trechos, self.ops, self.selecionados, self.dur_dub, self._parar)
            self.finished.emit(cortes)
        except Exception as e:
            self._falhou(e)


class TrechosCorrecaoWorker(_Base):
    finished = Signal(str)
    log = Signal(str)
    copy_unavailable = Signal(str)

    def __init__(self, video_path: str, video_dur: float, dub_path: str, dub_stream: dict, dub_idx: int,
                 ops: list, offset: float, dur_dub: float, saida: str,
                 video_idx: int = 0, inicio_ref: float = 0.0, trechos: list = None,
                 so_audio: bool = False, subtitle_tracks=(), output_mode: str = "copy",
                 fill_modes: list = None, use_mkvtoolnix: bool = True, *,
                 audio_moves=(), initial_move_ms=0):
        super().__init__()
        self.video_path, self.video_dur, self.video_idx = video_path, video_dur, video_idx
        self.dub_path, self.dub_stream, self.dub_idx = dub_path, dub_stream, dub_idx
        self.ops, self.offset, self.dur_dub, self.saida = ops, offset, dur_dub, saida
        self._working_output = str(working_output_path(saida, label="segmentada"))
        self.inicio_ref, self.trechos, self.so_audio = inicio_ref, trechos or [], so_audio
        self.subtitle_tracks = tuple(subtitle_tracks)
        self.output_mode = output_mode
        self.fill_modes = fill_modes
        self.use_mkvtoolnix = use_mkvtoolnix
        self.audio_moves = audio_moves
        self.initial_move_ms = initial_move_ms
        self._audio_mux_offset = 0. if audio_moves or initial_move_ms else self.offset

    def _preencher(self, pasta: str) -> list | None:
        """Prepara o ambiente da dublagem para os buracos que não ficam em silêncio."""
        if not self.trechos:
            return None
        self.progress.emit(tr("prog_trechos_emendas"), 0)

        def avisar(modo, t, g):
            self.log.emit(tr("tr_log_emenda_" + modo).format(
                t=st._tempo(t), v=format_milliseconds(g * 1000)))

        return st.gerar_preenchimentos(self.video_path, self.video_idx, self.inicio_ref,
                                       self.dub_path, self.dub_idx, st.inicio_faixa(self.dub_path, self.dub_idx),
                                       self.trechos, self.ops, self.dub_stream.get("channels"),
                                       self.dub_stream.get("sample_rate"), pasta, avisar,
                                       self.fill_modes, dur_dub=self.dur_dub)

    def _mkvmerge(self, cmd: list, progress_cb):
        avisos = []

        def on_line(linha):
            m = re.search(r"#GUI#progress\s+(\d+)%", linha)
            if m:
                progress_cb(int(m.group(1)) / 100)
            elif re.search(r"(?i)\b(error|erro)\b", linha) and not linha.startswith("#GUI#"):
                avisos.append(linha.strip())

        proc = run_streaming(cmd, on_line, cancel_check=self._parar)
        if self._cancelled:
            raise InterruptedError()
        disk_full = export_disk_full("\n".join(avisos), path=self.saida, process=proc)
        if proc.returncode != 0 and disk_full is not None:
            raise disk_full
        # mkvmerge: 0 = OK, 1 = concluído com avisos (arquivo válido), 2 = erro
        if proc.returncode not in (0, 1):
            extra = ("\n" + "\n".join(avisos[-6:])) if avisos else ""
            raise RuntimeError(tr("mkv_falha_mkvmerge").format(code=proc.returncode) + extra)

    def _ffmpeg_mux(self, audio_path: str, subtitles: list, progress_cb):
        """Segue a montagem MKV do sincronizador, copiando as faixas prontas."""
        cmd = build_ffmpeg_mux_command(
            self.video_path, audio_path, self._working_output, self._audio_mux_offset, 0, subtitles,
        )
        if self._cancelled:
            raise InterruptedError()
        avisos = []

        def on_line(linha):
            match = re.match(r"out_time_us=(-?\d+)", linha.strip())
            if match and self.video_dur > 0:
                progress_cb(max(0.0, min(1.0, int(match.group(1)) / 1e6 / self.video_dur)))
            elif not re.match(r"^[a-z_]+=", linha):
                avisos.append(linha.strip())
                del avisos[:-6]

        proc = run_streaming(cmd, on_line, cancel_check=self._parar)
        if self._cancelled:
            raise InterruptedError()
        if proc.returncode != 0:
            disk_full = export_disk_full("\n".join(avisos), path=self.saida, process=proc, ffmpeg=True)
            if disk_full is not None:
                raise disk_full
            extra = ("\n" + "\n".join(avisos)) if avisos else ""
            raise RuntimeError(tr("falha_ffmpeg_codigo").format(code=proc.returncode) + extra)

    def _apagar_saida(self):
        remove_output_file(self._working_output)

    def _report_disk_full(self, error):
        self.diagnostic.emit(f"[QUEBRAS] Falha de armazenamento - {error}")
        self.error.emit(error.notice(audio_only=self.so_audio))

    def _commit_output(self, *, mux_offset=0.):
        if self._cancelled:
            raise InterruptedError()
        self.progress.emit(tr("prog_trechos_verificando_saida"), 98)
        expected_duration = self._assembly_info["duration"]
        unit_seconds = self._assembly_info["quadro_ms"] / 1000
        if mux_offset < 0.:
            trim = verification.mkvmerge_audio_trim(
                self._working_output, mux_offset, expected_duration, unit_seconds, self._parar)
            self._assembly_report["mux_trim"] = trim
            expected_duration -= trim["discarded_seconds"]
        self._assembly_report["decode"] = verification.validate_decode(
            self._working_output, expected_duration, unit_seconds, self._parar)
        if self._cancelled:
            raise InterruptedError()
        sources = [self.video_path, self.dub_path]
        for track in self.subtitle_tracks:
            sources.extend(SubtitleManager.related_paths(track.path))
        commit_output_file(self._working_output, self.saida, tr("media_saida_truncada"),
                           protected_sources=sources)
        self.log.emit(verification.describe_report(self._assembly_report))

    def _preparar_legendas(self, directory: str):
        if not self.subtitle_tracks:
            return []
        # Quebras marca o início da remoção; o motor de legendas usa o fim.
        transitions = [
            {"cut": cut - min(0.0, jump), "jump": jump}
            for cut, jump in getattr(self, "_effective_ops", self.ops)
        ]
        return SubtitleManager.prepare_tracks(
            self.subtitle_tracks,
            time_scale=1.0,
            offset_seconds=getattr(self, "_subtitle_offset", self.offset),
            output_directory=directory,
            base_name=os.path.splitext(os.path.basename(self.saida))[0],
            rewrite=True,
            segment_transitions=transitions,
        )

    def _run(self):
        tmp, pasta = None, None
        writing_destination = False
        try:
            if self.output_mode not in {"copy", "reencode"}:
                raise ValueError(tr("segmented_mode_invalid"))
            if self.output_mode == "copy" and (self.audio_moves or self.initial_move_ms):
                raise _CopyUnavailable(preview_text("move_audio_reencode"))
            strat = emenda_copia.estrategia(self.dub_stream, self.dub_path) if self.output_mode == "copy" else None
            if self.output_mode == "copy" and strat is None:
                raise _CopyUnavailable(tr("segmentada_copia_indisponivel"))
            pasta = tempfile.mkdtemp(prefix="dublasync_emenda_")
            preench = self._preencher(pasta)
            if self._cancelled:
                raise InterruptedError()
            # Só o áudio: o atraso inicial entra na faixa; no MKV, quem aplica é o muxador.
            ops = ([(0.0, self.offset)] + list(self.ops)) if self.so_audio else self.ops
            preench_ops = ([None] + list(preench or [None] * len(self.ops))) if self.so_audio else preench
            expected = self.dur_dub + sum(g for _, g in ops)
            montage = {}
            if self.audio_moves or self.initial_move_ms:
                rate = int(self.dub_stream.get("sample_rate") or 48000)
                delta = limit_initial_move(self.dur_dub, self.offset, self.initial_move_ms) / 1000
                plan = {"duration": self.dur_dub, "first_offset": self.offset + delta,
                        "dubbed_start": 0., "sample_rate": rate, "audio_moves": self.audio_moves,
                        "fill_durations": {i: fill_file_duration(path) for i, path in enumerate(preench or ()) if path},
                        "transitions": [{"cut": cut, "jump": jump} for cut, jump in self.ops]}
                pieces, _ = moved_audio(plan)
                expected = piece_duration(pieces)
                ops, preench_ops = self.ops, preench
                montage["move_plan"] = (pieces, rate)
            # No modo híbrido, preserva os quadros comprimidos da dublagem fora das emendas.
            if self.output_mode == "copy":
                self.log.emit(tr("tr_log_copia_iniciando"))
                fd, tmp = tempfile.mkstemp(suffix=strat["ext"], prefix="dublasync_trecho_")
                os.close(fd)
                try:
                    info = emenda_copia.montar(
                        self.dub_path, self.dub_idx, self.dub_stream, ops,
                        preench_ops, tmp, pasta, strat,
                        self._etapa("prog_trechos_montando", 0, 15), self._parar)
                except (RuntimeError, ValueError) as e:
                    raise _CopyUnavailable(str(e)) from e
                self.log.emit(tr("tr_log_sem_conversao").format(
                    codec=strat["codec"].upper(),
                    pct=round(100 * info["copiado"] / max(1, os.path.getsize(tmp)), 1),
                    quadro=format_milliseconds(info["quadro_ms"]),
                    erro=format_milliseconds(abs(info["erro_ms"]))))
            else:
                enc, ext, encoder_opts, audio_params = st.parametros_saida(self.dub_stream)
                fd, tmp = tempfile.mkstemp(suffix=ext, prefix="dublasync_trecho_")
                os.close(fd)
                self.log.emit(tr("tr_log_recodificando").format(
                    codec=str(self.dub_stream.get("codec_name", "?")).upper(), enc=enc))
                st.montar(self.dub_path, self.dub_idx, ops, tmp, enc, encoder_opts, audio_params,
                          expected, self._etapa("prog_trechos_montando", 0, 15), self._parar,
                          preench_ops, **montage)
                self.log.emit(tr("tr_log_recodificado"))
                from workers.audio_sync_worker import AudioSyncWorker
                encoded_props = AudioSyncWorker._probe_props(tmp, 0) or self.dub_stream
                info = {"duration":expected, "edits":[],
                        "quadro_ms":float(encoded_props.get("frame_ms") or 1000/float(encoded_props["sample_rate"]))}
            self._assembly_info = info
            mux_offset = 0. if self.so_audio else round(self._audio_mux_offset, 3)
            self._assembly_report = verification.map_rulers(
                info, mux_offset,
                st.inicio_faixa(self.dub_path,self.dub_idx), self.inicio_ref, self.trechos)
            self._assembly_report["mode"] = "copy_with_encoded_fill" if self.output_mode == "copy" else "reencoded"
            self._assembly_report["alignment"] = verification.measure_output(
                self.video_path,self.video_idx,self.inicio_ref,tmp,
                info.get("edits",[]),info["duration"],
                mux_offset-self.inicio_ref,self._parar)
            verification.assess_alignment(self._assembly_report)
            if info.get("edits"):
                effective = info["edits"][1:] if self.so_audio else info["edits"]
                self._effective_ops = [(e["source_start"],e["applied_delta"]) for e in effective]
                self._subtitle_offset = info["edits"][0]["applied_delta"] if self.so_audio else self.offset
            if self.so_audio:
                writing_destination = True
                self.progress.emit(tr("prog_trechos_salvando"), 90)
                if os.path.splitext(tmp)[1].lower() != os.path.splitext(self.saida)[1].lower():
                    result = run_cancellable(
                        build_audio_copy_command(tmp, self._working_output, quiet=True),
                        capture_output=True, text=True, cancel_check=self._parar,
                        creationflags=ffmpeg_tools._creationflags(),
                    )
                    if result.returncode != 0:
                        disk_full = export_disk_full(path=self.saida, process=result, ffmpeg=True)
                        if disk_full is not None:
                            raise disk_full
                        raise RuntimeError(result.stderr.strip() or tr("segmented_mux_error"))
                else:
                    shutil.move(tmp, self._working_output)
                    tmp = None
                if self._cancelled:
                    raise InterruptedError()
                if _duracao_arquivo(self._working_output) < expected * 0.98:
                    raise RuntimeError(tr("media_saida_truncada"))
                self._commit_output()
                self.log.emit(tr("tr_log_audio_delay").format(
                    v=format_milliseconds(self.offset * 1000)))
                try:
                    subtitles = self._preparar_legendas(os.path.dirname(self.saida))
                    if subtitles:
                        self.log.emit(
                            tr("subtitle_log_external_synced").format(value0=len(subtitles)))
                except Exception as exc:
                    self.log.emit(
                        tr("subtitle_log_export_error").format(value0=exc))
            else:
                # Usa a muxação já configurada no DublaSync, sem afetar o motor temporal.
                if self.use_mkvtoolnix:
                    validacao = mth.validar_mkvmerge_configurado()
                    if not validacao.valid:
                        raise RuntimeError(validacao.error)
                    self.log.emit(tr("log_mkvtoolnix_validado").format(
                        path=validacao.path, version=validacao.version or "mkvmerge"))
                    subtitles = self._preparar_legendas(pasta)
                    writing_destination = True
                    cmd = mth.construir_comando_mux(
                        validacao.path, self.video_path, tmp, self._working_output, self._audio_mux_offset,
                        0, subtitles)
                    self.log.emit(tr("log_mkvtoolnix_iniciando"))
                    self._mkvmerge(cmd, self._etapa("prog_trechos_mux", 15, 97))
                else:
                    subtitles = self._preparar_legendas(pasta)
                    writing_destination = True
                    self.log.emit(tr("log_mkvtoolnix_desativado"))
                    self.log.emit(tr("log_ffmpeg_mux_iniciando"))
                    self._ffmpeg_mux(tmp, subtitles, self._etapa("prog_trechos_mux", 15, 97))
                if self._cancelled:         # cancelou no fim da muxação: não fica arquivo
                    raise InterruptedError()
                self.progress.emit(tr("prog_trechos_conferindo"), 98)
                if self.video_dur > 0 and _duracao_arquivo(self._working_output) < self.video_dur * 0.98:
                    raise RuntimeError(tr("media_saida_truncada"))
                self._commit_output(mux_offset=mux_offset)
                self.log.emit(tr("log_mkvtoolnix_concluido" if self.use_mkvtoolnix
                                 else "log_ffmpeg_mux_concluido"))
            self.finished.emit(self.saida)
        except _CopyUnavailable as e:
            self._apagar_saida()
            if self._cancelled:
                self._falhou(InterruptedError())
            else:
                disk_full = export_disk_full(e, path=tmp or pasta, temporary=True)
                if disk_full is not None:
                    self._report_disk_full(disk_full)
                else:
                    self.copy_unavailable.emit(str(e))
        except Exception as e:
            self._apagar_saida()
            disk_full = (None if self._cancelled or isinstance(e, InterruptedError) else export_disk_full(
                e, path=self.saida if writing_destination else tmp or pasta,
                temporary=not writing_destination))
            if disk_full is not None:
                self._report_disk_full(disk_full)
            else:
                self._falhou(e)
        finally:
            self._apagar_saida()
            if tmp and os.path.exists(tmp):
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            if pasta:
                shutil.rmtree(pasta, ignore_errors=True)


class TrechosClipesWorker(_Base):
    """Vídeos curtos de um trecho incerto, com a dublagem em posições diferentes, pra
    conferir pelo olho (janela Conferir)."""
    finished = Signal(list)

    def __init__(self, fonte: dict, t: float, dur: float, deslocamentos: list, pasta: str):
        super().__init__()
        self.fonte, self.t, self.dur = fonte, t, dur
        self.deslocamentos, self.pasta = deslocamentos, pasta

    def _run(self):
        try:
            f = self.fonte
            self.finished.emit(st.gerar_clipes(f["video"], f["dub"], f["dub_idx"], f["inicio_dub"], f["inicio_ref"],
                                               f["nivel"], self.t, self.dur, self.deslocamentos, self.pasta,
                                               self._etapa("conf_gerando", 0, 100), self._parar))
        except Exception as e:
            self._falhou(e)
