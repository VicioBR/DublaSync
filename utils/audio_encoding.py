"""Regras comuns de recodificação e cópia com emendas locais de áudio."""

import os
from decimal import Decimal, InvalidOperation

from utils.translations import tr


_CONTAINERS = (".mkv", ".mka", ".mp4", ".m4a", ".ts", ".mov")
AUDIO_COPY_RULES = {
    "ac3": ("ac3", ".ac3", ".ac3", ("ac3",)),
    "eac3": ("eac3", ".eac3", ".eac3", ("eac3",)),
    "mp3": ("mp3", ".mp3", ".mp3", ("libmp3lame", "mp3")),
    "mp2": ("mp2", ".mp2", ".mp2", ("mp2", "libtwolame")),
    "aac": ("adts", ".aac", ".m4a", ("aac", "libfdk_aac")),
    "dts": ("dts", ".dts", ".dts", ("dca",)),
}
_LOSSY_ENCODERS = {
    "aac", "libfdk_aac", "libmp3lame", "mp3", "mp2", "libtwolame",
    "ac3", "eac3", "dca", "libopus", "opus", "libvorbis", "vorbis",
}


def _positive_int(value) -> int:
    try:
        return max(0, int(value))
    except (ValueError, TypeError, OverflowError):
        return 0


def _bitrate_bps(value) -> int:
    text = str(value or "").strip().lower()
    multiplier = 1000 if text.endswith("k") else 1000000 if text.endswith("m") else 1
    try:
        return max(0, int(Decimal(text.rstrip("km")) * multiplier))
    except (InvalidOperation, ValueError, OverflowError):
        return 0


def normalize_audio_props(stream: dict, path: str = "") -> dict:
    """Aceita tanto o stream do FFprobe quanto as propriedades do sincronizador."""
    props = dict(stream)
    tags = {str(key).casefold(): value for key, value in (stream.get("tags") or {}).items()}
    bitrate = next((rate for value in (
        stream.get("bit_rate"), tags.get("bps"), tags.get("bps-eng"), stream.get("bitrate"),
    ) if (rate := _bitrate_bps(value)) > 0), 0)
    channels = _positive_int(stream.get("channels"))
    layout = stream.get("channel_layout") or stream.get("layout")
    if not layout or str(layout).lower() == "unknown":
        layout = {1: "mono", 2: "stereo", 6: "5.1", 8: "7.1"}.get(
            channels, f"{channels}c" if channels else "")
    props.update(
        codec_name=str(stream.get("codec_name") or "unknown").lower(),
        codec_profile=str(stream.get("profile") or stream.get("codec_profile") or "").lower(),
        sample_rate=str(_positive_int(stream.get("sample_rate")) or ""),
        channels=channels, layout=str(layout),
        bit_rate=str(bitrate) if bitrate else None,
        bitrate=(f"{bitrate // 1000}k" if bitrate % 1000 == 0 else str(bitrate)) if bitrate else None,
        sample_fmt=str(stream.get("sample_fmt") or "").lower(),
        ext=os.path.splitext(path)[1].lower() if path else str(stream.get("ext") or "").lower(),
        format_name=str(stream.get("format_name") or "").lower(),
    )
    return props


def pcm_encoder(props: dict) -> str:
    props = normalize_audio_props(props)
    if props["codec_name"].startswith("pcm_"):
        return props["codec_name"]
    # Usado somente na alternativa PCM explicitamente aprovada no sincronizador.
    fmt = props["sample_fmt"]
    if "dbl" in fmt:
        return "pcm_f64le"
    if "flt" in fmt:
        return "pcm_f32le"
    bits = _positive_int(props.get("bits_per_raw_sample"))
    if bits == 24 or "s24" in fmt:
        return "pcm_s24le"
    return "pcm_s32le" if "s32" in fmt else "pcm_s16le"


def encoder_options(encoder: str, props: dict) -> list[str]:
    props = normalize_audio_props(props)
    options = []
    if encoder in _LOSSY_ENCODERS:
        if not props["bitrate"]:
            raise ValueError(tr("audio_encoding_missing_bitrate"))
        options += ["-b:a", props["bitrate"]]
    if encoder in {"dca", "opus", "vorbis"}:
        options += ["-strict", "-2"]
    if encoder == "libfdk_aac" and "he" in props["codec_profile"]:
        profile = "aac_he_v2" if "v2" in props["codec_profile"] else "aac_he"
        options += ["-profile:a", profile]
    if encoder == "flac":
        options += ["-compression_level", "5"]
    if encoder in {"flac", "alac"}:
        bits = _positive_int(props.get("bits_per_raw_sample"))
        if bits:
            options += ["-bits_per_raw_sample", str(bits)]
        fmt = props["sample_fmt"].rstrip("p")
        if fmt in {"s16", "s32"}:
            options += ["-sample_fmt", fmt + ("p" if encoder == "alac" else "")]
    return options


def output_params(props: dict) -> list[str]:
    props = normalize_audio_props(props)
    if not props["sample_rate"] or not props["channels"]:
        raise ValueError(tr("audio_encoding_missing_parameters"))
    return ["-ar", props["sample_rate"], "-ac", str(props["channels"]),
            "-channel_layout", props["layout"]]


def output_extension(props: dict) -> str:
    props = normalize_audio_props(props)
    codec = props["codec_name"]
    if codec.startswith("pcm_"):
        return ".wav"
    if codec in AUDIO_COPY_RULES:
        return AUDIO_COPY_RULES[codec][2]
    return {"flac": ".flac", "alac": ".m4a", "opus": ".opus", "vorbis": ".ogg"}.get(
        codec, props["ext"] or ".wav")


def reencode_output(props: dict, encoders: set[str]) -> tuple[str, str, list[str]]:
    """Escolhe um encoder do mesmo codec; nunca aumenta bitrate nem troca formato."""
    props = normalize_audio_props(props)
    output_params(props)
    codec = props["codec_name"]
    candidates = (
        (codec,) if codec.startswith("pcm_") else
        AUDIO_COPY_RULES[codec][3] if codec in AUDIO_COPY_RULES else
        {"flac": ("flac",), "alac": ("alac",), "opus": ("libopus", "opus"),
         "vorbis": ("libvorbis", "vorbis")}.get(codec, ())
    )
    if codec == "aac" and "he" in props["codec_profile"]:
        candidates = ("libfdk_aac",)
    encoder = next((name for name in candidates if name in encoders), None)
    if encoder == "dca":
        from utils.core_logic import is_dca_experimental_supported
        if not is_dca_experimental_supported():
            encoder = None
    if encoder is None:
        raise ValueError(tr("audio_encoding_unavailable").format(codec=codec.upper()))
    return encoder, output_extension(props), encoder_options(encoder, props)


def frame_normative(props: dict) -> tuple:
    props = normalize_audio_props(props)
    sr = _positive_int(props["sample_rate"])
    if not sr:
        return None, None
    codec = props["codec_name"]
    if codec in {"ac3", "eac3"}:
        samples = 1536
    elif codec in {"mp3", "mp2"}:
        samples = 1152 if sr in {32000, 44100, 48000} else 576
    elif codec == "aac":
        samples = 2048 if "he" in props["codec_profile"] else 1024
    elif codec == "dts":
        samples = 512
    elif codec.startswith("pcm_"):
        samples = 1
    else:
        return None, None
    return samples, samples / sr * 1000.0


def copy_strategy(props: dict, encoders: set[str]) -> dict | None:
    """Estratégia única para copiar a faixa e codificar somente silêncio/emendas."""
    props = normalize_audio_props(props)
    if not props["sample_rate"] or not props["channels"]:
        return None
    codec, ext = props["codec_name"], props["ext"]
    if codec.startswith("pcm_") and (ext == ".wav" or "wav" in props["format_name"]):
        if codec not in encoders:
            return None
        return {"codec": codec, "encoder": codec, "elem_ext": ".wav", "out_ext": ".wav",
                "raw_input": True, "frame_method": "duration", "fmt": "wav",
                "encoder_options": encoder_options(codec, props), "frame_samples": 1,
                "sample_rate": props["sample_rate"], "channels": props["channels"],
                "layout": props["layout"]}
    rule = AUDIO_COPY_RULES.get(codec)
    if not rule or (codec == "aac" and "he" in props["codec_profile"]):
        return None
    fmt, elem_ext, out_ext, _ = rule
    alias = codec in {"ac3", "eac3"} and ext in {".ac3", ".eac3"}
    if ext and ext != elem_ext and not alias and ext not in _CONTAINERS:
        return None
    samples, norm_ms = frame_normative(props)
    measured_ms = props.get("frame_ms")
    if (codec == "eac3" and props.get("frame_fonte") == "medida nos pacotes"
            and measured_ms and abs(measured_ms - norm_ms) > max(0.15 * norm_ms, 0.5)):
        return None
    try:
        encoder, _, options = reencode_output(props, encoders)
    except ValueError:
        return None
    samples = _positive_int(props.get("frame_samples")) or samples
    return {
        "codec": codec, "encoder": encoder, "elem_ext": elem_ext, "out_ext": out_ext,
        "fmt": fmt, "raw_input": ext == elem_ext, "frame_method": "frames",
        "encoder_options": options, "frame_samples": samples,
        "sample_rate": props["sample_rate"], "channels": props["channels"],
        "layout": props["layout"],
    }
