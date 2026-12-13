"""PCM localizado e cancelável para o SmartSync."""

import numpy as np
from statistics import median

from utils.smart_sync import RATE, _windows, analyze_block, isolated_moves, validate_splices
from workers.media_preview_worker import _PreviewWorker, _number


class SmartSyncWorker(_PreviewWorker):
    def __init__(self, reference, dubbing, block, plan, *, move_audio=False, auxiliary=None, subtitles=None):
        super().__init__(reference[0])
        self.sources = {"reference": reference, "dubbing": dubbing}
        self.block = block
        self.plan = plan
        self.move_audio = move_audio
        self.auxiliary = auxiliary
        self.subtitles = subtitles
        self._tracks = {}
        self._clips = {key: [] for key in self.sources}

    def _track(self, role):
        if role not in self._tracks:
            self.file_path, index = self.sources[role]
            metadata = self._metadata()
            audio = [stream for stream in metadata["streams"] if stream.get("codec_type") == "audio"]
            stream = audio[index]
            lead = max(0., _number(stream.get("start_time"), metadata["origin"]) - metadata["origin"])
            self._tracks[role] = metadata["ffmpeg"], lead, stream.get("channel_layout")
        return self._tracks[role]

    def _read(self, role, first, last):
        self._check_cancelled()
        path, index = self.sources[role]
        ffmpeg, lead, layout = self._track(role)
        origin = lead if role == "dubbing" else 0.
        start = max(round((lead - origin) * RATE), round(first * RATE))
        end = max(start, round(last * RATE))
        for left, right, pcm in self._clips[role]:
            if left <= start <= right and end <= right:
                return start / RATE, pcm[start - left:end - left]
        # Cache pequeno para as janelas próximas e os primeiros estágios.
        margin = 2 * RATE
        left = max(round((lead - origin) * RATE), start - margin)
        right = end + margin
        if end <= start:
            return start / RATE, np.empty((0, 2), dtype=np.float32)
        command = [ffmpeg, "-nostdin", "-v", "error", "-ss", f"{left / RATE + origin:.9f}",
                   "-i", path, "-map", f"0:a:{index}", "-vn", "-sn", "-dn"]
        if layout and layout not in ("mono", "stereo") and layout.startswith(("3.", "4.", "5.", "6.", "7.")):
            command.extend(("-af", "pan=stereo|c0=FL|c1=FR"))
        command.extend(("-t", f"{(right - left) / RATE:.9f}", "-ac", "2", "-ar", str(RATE),
                        "-c:a", "pcm_f32le", "-f", "f32le", "pipe:1"))
        data, _ = self._execute(command, limit=(right - left + RATE) * 8)
        pcm = np.frombuffer(data, dtype="<f4").reshape(-1, 2)
        self._clips[role].append((left, right, pcm))
        self._clips[role] = self._clips[role][-8:]
        return start / RATE, pcm[start - left:end - left]

    def _build_preview(self):
        try:
            result = analyze_block(self.block, self._read, self._check_cancelled)
            if self.auxiliary is not None:
                result = self._use_auxiliary(result)
            if self.subtitles is not None:
                result = self._use_subtitles(result)
            if self.move_audio and result["status"] == "corrected":
                moves = isolated_moves(self.plan, self.block, result["candidate_ms"], result["anchors"])
                if moves is None or self._track("dubbing")[1] > 1 / RATE:
                    return dict(result, status="inconclusive", reason="unsafe")
                return self._check_splices(dict(self.plan, audio_moves=moves), result)
            return result
        finally:
            self._clips.clear()

    def _use_auxiliary(self, result):
        diagnostics = []
        evidence = self.auxiliary.analyze(
            self._cancelled.is_set, lambda status, detail: diagnostics.append((status, detail)),
            bounds=(self.block.start, self.block.end))
        if evidence is not None:
            offsets = [evidence.offset_at(anchor.time, dubbing_native=True) for anchor in evidence.anchors]
            if all(offset is not None for offset in offsets) and max(offsets) - min(offsets) <= .075:
                hint = median(offsets) - self.block.delay
                if result["status"] in ("confirmed", "corrected"):
                    current = result["candidate_ms"] / 1000
                    if abs(current - hint) > .075:
                        diagnostics.append(("", f"[AUX] smart conventional={current:+.3f}s "
                                                f"auxiliary={hint:+.3f}s decision=keep_conventional"))
                elif result["reason"] == "insufficient":
                    proposed = analyze_block(self.block, self._read, self._check_cancelled, search_hint=hint)
                    if proposed["status"] in ("confirmed", "corrected") and abs(
                            proposed["candidate_ms"] / 1000 - hint) <= .075:
                        result = proposed
                        diagnostics.append(("aux_using", f"[AUX] smart block={self.block.start:.2f} "
                                                         f"confirmed={result['candidate_ms']:+d}ms"))
                else:
                    diagnostics.append(("", f"[AUX] smart decision=keep_{result['reason']}"))
        return dict(result, auxiliary_diagnostics=diagnostics)

    def _use_subtitles(self, result):
        diagnostics = []
        retry = result["status"] == "inconclusive" and result["reason"] == "insufficient"
        bounds = (self.block.start, self.block.end)
        evidence = self.subtitles.analyze(self._cancelled.is_set, diagnostics.append, bounds=bounds, compare=retry)
        if not retry or not (evidence.reference or evidence.dubbing):
            return dict(result, subtitle_diagnostics=diagnostics)
        dub_lead = self._track("dubbing")[1] if evidence.dubbing else 0.
        offsets = [anchor.at(anchor.time) for anchor in evidence.anchors]
        hint = (median(offsets) + dub_lead - self.block.delay
                if offsets and max(offsets) - min(offsets) <= .18
                and all(abs(anchor.slope) * (bounds[1] - bounds[0]) <= .18 for anchor in evidence.anchors)
                else None)
        centers = evidence.speech_centers(*bounds, offset=self.block.delay - dub_lead)
        alternate = centers and _windows(self.block, centers) != _windows(self.block)
        if hint is not None or alternate:
            proposed = analyze_block(self.block, self._read, self._check_cancelled,
                                     search_hint=hint, speech_centers=centers if alternate else ())
            if (proposed["status"] in ("confirmed", "corrected")
                    and (hint is None or abs(proposed["candidate_ms"] / 1000 - hint) <= .22)):
                result = dict(result, **proposed, subtitle_alignment=True)
                diagnostics.append(
                    f"[LEGENDAS] Bloco {self.block.start:.3f}s - {proposed['candidate_ms']:+d} ms confirmado pelo PCM.")
            else:
                diagnostics.append("[LEGENDAS] Hipótese no checkpoint descartada por falta de confirmação acústica.")
        return dict(result, subtitle_diagnostics=diagnostics)

    def _check_splices(self, candidate, result, *, splice_end=None):
        valid, checked, failure = validate_splices(
            self.plan, candidate, self.block, self._read, self._check_cancelled, splice_end=splice_end)
        result = dict(result, seams_checked=checked)
        if not valid:
            result.update(status="inconclusive", reason="splice")
            if splice_end is not None:
                result["splice_time"] = failure
        return result


class SmartSyncSpliceWorker(SmartSyncWorker):
    """Valida as emendas da montagem candidata em segundo plano."""

    def __init__(self, reference, dubbing, block, plan, candidate, result, splice_end):
        super().__init__(reference, dubbing, block, plan)
        self.candidate = candidate
        self.result = result
        self.splice_end = splice_end

    def _build_preview(self):
        try:
            return self._check_splices(self.candidate, self.result, splice_end=self.splice_end)
        finally:
            self._clips.clear()


class TemporalSynchronyWorker(SmartSyncWorker):
    """Mede o desvio local do áudio montado usando sua posição na fonte."""

    def __init__(self, reference, dubbing, block):
        super().__init__(reference, dubbing, block, None)

    def _build_preview(self):
        # Uma região com mapeamentos distintos exige medições distintas.
        if any(abs(delay - self.block.delay) >= .003 for _, _, delay in self.block.audio):
            return None
        result = super()._build_preview()
        if result["status"] in ("confirmed", "corrected"):
            # O candidato é o desvio da montagem atual. O resíduo do SmartSync
            # mede a dispersão entre as janelas em relação a esse candidato.
            return abs(result["candidate_ms"])
        return None
