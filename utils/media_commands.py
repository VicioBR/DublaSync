"""Construção de comandos comuns, sem escolher a política de cada motor."""

import math
import os
import tempfile

from utils.subtitles import SubtitleManager, tempo_to_float
from utils.translations import tr


def build_ffmpeg_mux_command(reference, audio, output, offset, audio_index=0,
                             subtitles=()):
    """Aplica o offset à dublagem e mantém a referência na sua linha do tempo."""
    offset = round(offset, 3)
    command = ["ffmpeg", "-y", "-fflags", "+genpts", "-v", "warning",
               "-progress", "pipe:1", "-nostats"]
    if offset >= 0:
        command += ["-i", str(reference), "-itsoffset", f"{offset:.3f}", "-i", str(audio)]
    else:
        command += ["-i", str(reference), "-ss", f"{abs(offset):.3f}", "-i", str(audio)]
    for subtitle in subtitles:
        subtitle_offset = SubtitleManager.ffmpeg_input_offset_seconds(subtitle)
        command += ["-itsoffset", f"{subtitle_offset:.6f}", "-i", subtitle.path]
    command += ["-map", "0:v:0", "-map", f"1:a:{audio_index}", "-map", "0:a?"]
    for input_index in range(2, 2 + len(subtitles)):
        command += ["-map", f"{input_index}:s:0"]
    command += ["-map", "0:s?", "-map", "0:t?", "-map_chapters", "0",
                "-map_metadata", "0", "-c", "copy", "-disposition:a", "0",
                "-metadata:s:a:0", "title=DublaSync", "-metadata:s:a:0", "language=por",
                "-disposition:a:0", "default"]
    for index, subtitle in enumerate(subtitles):
        command += [f"-metadata:s:s:{index}", f"language={subtitle.language}"]
        if subtitle.title:
            command += [f"-metadata:s:s:{index}", f"title={subtitle.title}"]
        if subtitle.category == "forced":
            command += [f"-disposition:s:{index}", "forced+default"]
        elif subtitle.category == "sdh":
            command += [f"-disposition:s:{index}", "hearing_impaired"]
    if offset < 0:
        command += ["-copypriorss", "0", "-avoid_negative_ts", "disabled"]
    return command + [str(output)]


def build_speed_filter(selected_filter, tempo):
    if selected_filter != "atempo":
        return f"rubberband=tempo={tempo}:channels=together"
    factor = tempo_to_float(tempo)
    if not math.isfinite(factor):
        raise ValueError(tr("subtitle_factor_invalid"))
    if 0.5 <= factor <= 100.0:
        return f"atempo={tempo}"
    # Cada etapa respeita a faixa do filtro. Os fatores se multiplicam.
    stages = []
    while factor < 0.5:
        stages.append("atempo=0.5")
        factor *= 2.0
    while factor > 100.0:
        stages.append("atempo=100")
        factor /= 100.0
    stages.append(f"atempo={factor}")
    return ",".join(stages)


def temporary_audio_path(prefix, extension):
    """Reserva um nome exclusivo; o chamador continua responsável pela limpeza."""
    descriptor, path = tempfile.mkstemp(prefix=prefix, suffix=extension)
    os.close(descriptor)
    os.unlink(path)
    return path


def build_audio_filter_command(source, output, audio_index, encoder, options, audio_filter):
    return ["ffmpeg", "-y", "-v", "warning", "-progress", "pipe:1", "-nostats",
            "-i", source, "-map", f"0:a:{audio_index}", "-vn", "-sn", "-dn",
            "-c:a", encoder] + list(options) + ["-filter:a", audio_filter, output]


def build_audio_copy_command(source, output, audio_index=0, *, quiet=False,
                             input_options=(), output_options=()):
    """Copia a faixa para o contêiner final sem passar por um codificador."""
    command = ["ffmpeg", "-y"]
    if quiet:
        command += ["-v", "error"]
    return command + list(input_options) + [
        "-i", str(source), "-map", f"0:a:{audio_index}", "-vn", "-sn", "-dn",
        "-map_metadata", "0", "-c:a", "copy",
    ] + list(output_options) + [str(output)]


def write_concat_list(destination, pieces):
    """Escapa os caminhos no formato do demuxer concat do FFmpeg."""
    with open(destination, "w", encoding="utf-8") as handle:
        for path in pieces:
            normalized = str(path).replace("\\", "/").replace("'", "'\\''")
            handle.write(f"file '{normalized}'\n")


def build_audio_concat_command(list_path, output, *, metadata_source="0", quiet=False):
    command = ["ffmpeg", "-y"]
    if quiet:
        command += ["-v", "error"]
    return command + ["-f", "concat", "-safe", "0", "-i", str(list_path),
                      "-map", "0:a:0", "-vn", "-sn", "-dn",
                      "-map_metadata", metadata_source, "-c:a", "copy", str(output)]
