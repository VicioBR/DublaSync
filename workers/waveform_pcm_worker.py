"""Lê uma janela da dublagem fonte antes dos gestos de ajuste."""

import math
import wave

import numpy as np

from utils.translations import tr
from utils.waveform_pcm import (
    EDIT_PCM_MAX_BYTES, PCM_BLOCK_SECONDS, PCM_RENDER_SOURCE_SECONDS, RATE, WaveformPCM,
    automatic_fills, pcm_bounds, source_interval,
)
from workers.media_preview_worker import _PreviewWorker, _number


class WaveformPCMWorker(_PreviewWorker):
    def __init__(self, path, index, first, last, *, rate=RATE, relative_to_track=False, prepared_pcm=None):
        super().__init__(path)
        self.index = index
        self.first = first
        self.last = last
        self.rate = rate
        self.relative_to_track = relative_to_track
        self.prepared_pcm = prepared_pcm

    def _build_preview(self):
        return _read_pcm(self, self.index, self.first, self.last, self.rate, self.relative_to_track,
                         prepared=self.prepared_pcm, max_bytes=EDIT_PCM_MAX_BYTES)


def _read_pcm(worker, index, first, last, rate, relative_to_track, *, prepared=None, max_bytes=None):
    metadata = worker._metadata()
    tracks = [stream for stream in metadata["streams"] if stream.get("codec_type") == "audio"]
    stream = tracks[index]
    if int(stream.get("sample_rate") or 0) != rate:
        return None
    lead = max(0., _number(stream.get("start_time"), metadata["origin"]) - metadata["origin"])
    same_origin = lead <= 1e-8
    if relative_to_track and not same_origin:
        return None
    block_frames = PCM_BLOCK_SECONDS * rate
    boundary, limit = pcm_bounds(first, last, block_frames)
    first_frame = max(boundary, math.ceil(lead * rate - 1e-6))
    if limit <= first_frame or max_bytes is not None and (limit - first_frame) * 4 > max_bytes:
        return None
    if prepared is not None and (prepared.rate != rate or prepared.track_origin_matches_media != same_origin):
        prepared = None
    pcm = bytearray()
    for block in range(first_frame // block_frames * block_frames, limit, block_frames):
        worker._check_cancelled()
        start = max(block, first_frame)
        end = block + block_frames
        if prepared is not None and prepared.covers(start, end):
            reused = prepared.samples[start - prepared.start:end - prepared.start]
            pcm.extend(memoryview(reused).cast("B"))
            continue
        frames = end - start
        duration = frames / rate
        previous = len(pcm)
        worker._execute([
            metadata["ffmpeg"], "-nostdin", "-v", "error", "-ss", f"{start / rate:.9f}",
            "-t", f"{duration + .05:.9f}", "-i", worker.file_path, "-map", f"0:a:{index}",
            "-vn", "-sn", "-dn", "-af",
            f"aformat=sample_fmts=fltp:sample_rates={rate}:channel_layouts=stereo,"
            f"atrim=end_sample={frames},asetpts=PTS-STARTPTS",
            "-c:a", "pcm_s16le", "-f", "s16le", "pipe:1",
        ], consumer=pcm.extend, timeout=max(45., duration))
        if len(pcm) - previous != frames * 4:
            break
    if not pcm or len(pcm) % 4:
        raise ValueError(tr("preview_audio_error"))
    # Um bloco retido pelo cache ocupa apenas os bytes das suas amostras.
    buffer = bytes(pcm) if limit - boundary <= block_frames else pcm
    samples = np.frombuffer(buffer, dtype="<i2").reshape(-1, 2)
    samples.setflags(write=False)
    return WaveformPCM(first_frame, samples, rate, track_origin_matches_media=same_origin)


def render_sample_preview(worker):
    """A escuta e a onda usam os mesmos limites em amostras e o mesmo leitor."""
    plan = worker.plan
    rate = plan["sample_rate"]
    start, end = worker.start_time, worker.end_time
    bounds = source_interval(plan, start, end, margin=0, limit=PCM_RENDER_SOURCE_SECONDS)
    if bounds is None:
        return None
    prepared = worker.prepared_pcm
    if prepared is None or prepared.rate != rate or not prepared.covers(*bounds):
        try:
            moved = bool(plan.get("audio_moves") or plan.get("initial_move_ms"))
            prepared = _read_pcm(worker, plan["audio_index"], *bounds, rate, moved)
        except (OSError, RuntimeError, ValueError):
            return None
    if prepared is None:
        return None
    indices = automatic_fills(plan, start, end)
    try:
        fills = worker._read_sample_fills(indices) if indices else None
    except (OSError, RuntimeError, ValueError):
        return None
    result = prepared.render_pcm(plan, start, end, fills=fills)
    if result is None:
        return None
    worker._check_cancelled()
    with wave.open(worker.output_path, "wb") as output:
        output.setparams((2, 2, rate, 0, "NONE", "not compressed"))
        output.writeframes(result.astype("<i2", copy=False).tobytes())
    return {"path": worker.output_path, "start": start, "end": end, "native_pcm_rate": rate}
