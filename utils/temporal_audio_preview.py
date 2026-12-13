"""Plano de trechos compartilhado pela saída temporal e sua prévia local."""

from utils.translations import tr
import math


def temporal_audio_ranges(audio_duration, first_offset, transitions):
    source_start = abs(first_offset) if first_offset < 0 else 0.0
    if source_start >= audio_duration - 0.01:
        raise ValueError(tr("hybrid_initial_offset_too_large"))
    ranges = []
    cursor = source_start
    pending_fill = (
        {"duration": first_offset, "mode": "silence", "loop_start": None}
        if first_offset > 0 else None
    )
    for transition in transitions:
        jump = float(transition["jump"])
        cut = float(transition["cut"])
        before = cut if jump > 0 else cut + jump
        after = cut
        if before <= cursor + 0.01 or after >= audio_duration:
            raise ValueError(tr("temporal_preview_segments_invalid"))
        ranges.append({"start": cursor, "end": before, "fill": pending_fill})
        cursor = after
        pending_fill = (
            {"duration": jump,
             "mode": "loop" if transition.get("fill_mode") == "loop" else "silence",
             "loop_start": cut,
             "loop_available": audio_duration - cut}
            if jump > 0 else None
        )
    if cursor >= audio_duration - 0.01:
        raise ValueError(tr("temporal_preview_no_remaining_audio"))
    ranges.append({"start": cursor, "end": audio_duration, "fill": pending_fill})
    return ranges


def build_temporal_preview_command(ffmpeg, input_path, audio_index, ranges,
                                   start, end, output_path, *, loop_limit=1.5,
                                   min_loop_duration=0.015, sample_rate=48000,
                                   exact_initial_silence=False):
    """Decodifica somente as partes que intersectam a janela da prévia.

    Os horários start/end pertencem à saída corrigida. O áudio anterior à
    janela não é gerado; seu tempo apenas localiza os trechos de origem.
    """
    if not all(math.isfinite(value) for value in (start, end)) or end <= start or start < 0:
        raise ValueError(tr("temporal_preview_interval_invalid"))
    command = [str(ffmpeg), "-y", "-v", "error", "-nostdin"]
    filters, labels = [], []
    position = 0.0

    def add_piece(kind, duration, source_start=0.0, loop_duration=None, phase=0.0):
        index = len(labels)
        if kind == "silence":
            command.extend(["-f", "lavfi", "-t", f"{duration:.9f}", "-i",
                            f"anullsrc=r={sample_rate}:cl=stereo"])
            source = f"[{index}:a:0]"
        else:
            input_duration = loop_duration if kind == "loop" else duration
            command.extend(["-ss", f"{source_start:.9f}", "-t", f"{input_duration:.9f}",
                            "-i", str(input_path)])
            source = f"[{index}:a:{int(audio_index)}]"
        chain = (source + "asetpts=PTS-STARTPTS,"
                 f"aformat=sample_fmts=fltp:sample_rates={sample_rate}:channel_layouts=stereo")
        if kind == "loop":
            samples = max(1, int(round(loop_duration * sample_rate)))
            chain += f",aloop=loop=-1:size={samples},atrim=start={phase:.9f}:duration={duration:.9f}"
        else:
            chain += f",atrim=duration={duration:.9f}"
        label = f"[p{index}]"
        filters.append(chain + ",asetpts=PTS-STARTPTS" + label)
        labels.append(label)

    for index, item in enumerate(ranges):
        fill = item["fill"]
        if fill:
            duration = fill["duration"]
            if fill["mode"] == "silence" and not (index == 0 and exact_initial_silence):
                duration = round(duration * 1000) / 1000
            left, right = max(start, position), min(end, position + duration)
            if right > left:
                if fill["mode"] == "loop":
                    loop_duration = min(fill["duration"], loop_limit, fill["loop_available"])
                    if loop_duration < min_loop_duration:
                        raise ValueError(tr("hybrid_loop_source_short"))
                    add_piece("loop", right - left, fill["loop_start"],
                              loop_duration, (left - position) % loop_duration)
                else:
                    add_piece("silence", right - left)
            position += duration
        duration = item["end"] - item["start"]
        left, right = max(start, position), min(end, position + duration)
        if right > left:
            add_piece("audio", right - left, item["start"] + left - position)
        position += duration
        if position >= end:
            break
    if not labels:
        raise ValueError(tr("preview_audio_unavailable"))
    filters.append("".join(labels) + f"concat=n={len(labels)}:v=0:a=1[out]")
    command.extend(["-filter_complex", ";".join(filters), "-map", "[out]",
                    "-vn", "-sn", "-dn", "-c:a", "pcm_s16le", str(output_path)])
    return command
