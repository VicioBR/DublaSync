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
from utils.segmented_texts import tr
from utils.media_commands import build_audio_copy_command, build_ffmpeg_mux_command
from utils.output_files import commit_output_file, remove_output_file, working_output_path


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
        self._cancelled = True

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

    def __init__(self, video_path: str, video_idx: int, video_dur: float,
                 dub_path: str, dub_idx: int, dub_dur: float):
        super().__init__()
        self.video_path, self.video_idx, self.video_dur = video_path, video_idx, video_dur
        self.dub_path, self.dub_idx, self.dub_dur = dub_path, dub_idx, dub_dur
        settings = QSettings("Vicio", "DublaSync")
        # Cada análise guarda seus limites, sem modificar constantes globais.
        self._variation_limits = {
            "limite_positivo": segmented_threshold.clamp_variation_seconds(settings.value(
                "breaks_min_variation_seconds", segmented_threshold.DEFAULT_VARIATION_MS / 1000.0)),
            "limite_negativo": segmented_threshold.clamp_negative_variation_seconds(settings.value(
                "breaks_min_negative_variation_seconds",
                segmented_threshold.DEFAULT_NEGATIVE_VARIATION_MS / 1000.0)),
        }

    def _run(self):
        try:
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
                if not bases:
                    raise RuntimeError(tr("trechos_erro_base"))
                self.diagnostic.emit(
                    "[QUEBRAS] Bases locais confirmadas: " + "; ".join(
                        f"{st._tempo(t)}: {format_milliseconds(offset * 1000)} ms"
                        for t, offset in bases))
                pontos = st.medir_denso_local(
                    ev, ed, bases, self._etapa("prog_trechos_medindo", 66, 84), self._parar)
            else:
                pontos = st.medir_denso(ev, ed, base, self._etapa("prog_trechos_medindo", 66, 84), self._parar)
            self.progress.emit(tr("prog_trechos_localizando"), 85)
            trechos = st.segmentar(pontos, **self._variation_limits)
            if not trechos:
                raise RuntimeError(tr("trechos_erro_poucos_pontos"))
            diagnosis = localization.temporal_diagnosis(pontos, trechos)
            # A segmentação já descartou as leituras isoladas. Guarda somente
            # essa decisão para o gráfico, antes de a passada fina substituir pts.
            pontos_aceitos = {float(t) for trecho in trechos for t, _ in trecho["pts"]}
            pontos_validos = [float(t) in pontos_aceitos for t, _ in pontos]
            dur = len(fv[0]) / st.FS_FINO
            # marcas de capítulo no tempo do áudio decodificado (o vídeo pode começar depois)
            inicio_ref = st.inicio_faixa(self.video_path, self.video_idx)
            caps = [c - inicio_ref for c in st.capitulos(self.video_path)]
            ops = st.planejar(ev, ed, d, trechos, fv, fd, caps)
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
                    trechos, ops, neutros = st.neutralizar_incertos(trechos, ops, dur)
                    if neutros:
                        descartes += neutros
                        # o plano mudou: a conferência tem que valer pro plano novo
                        st.conferir_fino(fv, fd, trechos, ops, limiares)
                    if ops:
                        inicio_dub = st.inicio_faixa(self.dub_path, self.dub_idx)
                        self.progress.emit(tr("prog_trechos_localizando_pcm"), 99)
                        loader = localization.LocalAudio(
                            self.video_path, self.video_idx, inicio_ref,
                            self.dub_path, self.dub_idx, inicio_dub, self._parar)
                        trechos = localization.refine(trechos, ops, loader, self._parar)
                        ops = localization.reanchor(trechos, ops)
                        self.progress.emit(tr("prog_trechos_fades"), 99)
                        ops, _ = st.refinar_incertos_por_fade(
                            self.video_path, self.video_dur, inicio_ref, d, trechos, ops, caps,
                            self._parar, self._etapa("prog_trechos_fades", 99, 99.9))
                        # O salto e a classificação de incerteza permanecem os mesmos:
                        # encontrar um fade não confirma a medida de sincronismo.
                        self.progress.emit(tr("prog_trechos_revisando_emendas"), 99.9)
                        energy = refinement.LocalChannelEnergy(
                            self.video_path, self.video_idx, inicio_ref,
                            self.dub_path, self.dub_idx, st.inicio_faixa(self.dub_path, self.dub_idx),
                            self._parar)
                        trechos, ops = refinement.refinar_emendas(
                            fv, fd, trechos, ops, energy, self._parar)
                        st.conferir_fino(fv, fd, trechos, ops, limiares)
            # a defasagem é entre os áudios decodificados; no MKV ela conta de onde a
            # faixa de áudio do vídeo começa
            inicio_dub = st.inicio_faixa(self.dub_path, self.dub_idx)
            for trecho in trechos:
                trecho["inicio_ref"] = inicio_ref
                trecho["inicio_dub"] = inicio_dub
            self.finished.emit({"trechos": trechos, "ops": ops, "dur": dur, "descartes": descartes,
                                "dur_dub": len(d) / st.SR, "inicio_ref": inicio_ref,
                                 "inicio_dub": inicio_dub, "diagnostico": diagnosis,
                                "pontos": pontos, "pontos_validos": pontos_validos})
        except Exception as e:
            self._falhou(e)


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
                 fill_modes: list = None, use_mkvtoolnix: bool = True):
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
        # mkvmerge: 0 = OK, 1 = concluído com avisos (arquivo válido), 2 = erro
        if proc.returncode not in (0, 1):
            extra = ("\n" + "\n".join(avisos[-6:])) if avisos else ""
            raise RuntimeError(tr("mkv_falha_mkvmerge").format(code=proc.returncode) + extra)

    def _ffmpeg_mux(self, audio_path: str, subtitles: list, progress_cb):
        """Segue a montagem MKV do sincronizador, copiando as faixas prontas."""
        cmd = build_ffmpeg_mux_command(
            self.video_path, audio_path, self._working_output, self.offset, 0, subtitles,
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
            extra = ("\n" + "\n".join(avisos)) if avisos else ""
            raise RuntimeError(tr("falha_ffmpeg_codigo").format(code=proc.returncode) + extra)

    def _apagar_saida(self):
        remove_output_file(self._working_output)
        remove_output_file(str(self._working_output) + ".sincronia.json")

    def _commit_output(self):
        if self._cancelled:
            raise InterruptedError()
        self.progress.emit(tr("prog_trechos_verificando_saida"), 98)
        self._assembly_report["decode"] = verification.validate_decode(
            self._working_output, self._assembly_info["duration"],
            self._assembly_info["quadro_ms"] / 1000, self._parar)
        pending_report = verification.save_report(self._working_output, self._assembly_report)
        commit_output_file(self._working_output, self.saida, tr("media_saida_truncada"))
        report_path = str(self.saida) + ".sincronia.json"
        os.replace(pending_report, report_path)
        self.log.emit(verification.describe_report(self._assembly_report))
        self.log.emit(tr("seam_report_saved").format(path=report_path))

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
        try:
            if self.output_mode not in {"copy", "reencode"}:
                raise ValueError(tr("segmented_mode_invalid"))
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
                          self.dur_dub + sum(g for _, g in ops),
                          self._etapa("prog_trechos_montando", 0, 15), self._parar, preench_ops)
                self.log.emit(tr("tr_log_recodificado"))
                from workers.audio_sync_worker import AudioSyncWorker
                encoded_props = AudioSyncWorker._probe_props(tmp, 0) or self.dub_stream
                info = {"duration":self.dur_dub + sum(g for _,g in ops), "edits":[],
                        "quadro_ms":float(encoded_props.get("frame_ms") or 1000/float(encoded_props["sample_rate"]))}
            self._assembly_info = info
            mux_offset = 0. if self.so_audio else round(self.offset,3)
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
                self.progress.emit(tr("prog_trechos_salvando"), 90)
                if os.path.splitext(tmp)[1].lower() != os.path.splitext(self.saida)[1].lower():
                    result = run_cancellable(
                        build_audio_copy_command(tmp, self._working_output, quiet=True),
                        capture_output=True, text=True, cancel_check=self._parar,
                        creationflags=ffmpeg_tools._creationflags(),
                    )
                    if result.returncode != 0:
                        raise RuntimeError(result.stderr.strip() or tr("segmented_mux_error"))
                else:
                    shutil.move(tmp, self._working_output)
                    tmp = None
                if self._cancelled:
                    raise InterruptedError()
                esperado = self.dur_dub + sum(g for _, g in ops)
                if _duracao_arquivo(self._working_output) < esperado * 0.98:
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
                    cmd = mth.construir_comando_mux(
                        validacao.path, self.video_path, tmp, self._working_output, self.offset,
                        0, subtitles)
                    self.log.emit(tr("log_mkvtoolnix_iniciando"))
                    self._mkvmerge(cmd, self._etapa("prog_trechos_mux", 15, 97))
                else:
                    subtitles = self._preparar_legendas(pasta)
                    self.log.emit(tr("log_mkvtoolnix_desativado"))
                    self.log.emit(tr("log_ffmpeg_mux_iniciando"))
                    self._ffmpeg_mux(tmp, subtitles, self._etapa("prog_trechos_mux", 15, 97))
                if self._cancelled:         # cancelou no fim da muxação: não fica arquivo
                    raise InterruptedError()
                self.progress.emit(tr("prog_trechos_conferindo"), 98)
                if self.video_dur > 0 and _duracao_arquivo(self._working_output) < self.video_dur * 0.98:
                    raise RuntimeError(tr("media_saida_truncada"))
                self._commit_output()
                self.log.emit(tr("log_mkvtoolnix_concluido" if self.use_mkvtoolnix
                                 else "log_ffmpeg_mux_concluido"))
            self.finished.emit(self.saida)
        except _CopyUnavailable as e:
            self._apagar_saida()
            if self._cancelled:
                self._falhou(InterruptedError())
            else:
                self.copy_unavailable.emit(str(e))
        except Exception as e:
            self._apagar_saida()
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
