"""Modelos e regras puras da aba Extrair.

Nada neste módulo participa do fluxo de sincronização. Ele apenas descreve
conteúdos de mídia, decide se a cópia direta é possível e cria nomes seguros.
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import unicodedata
from dataclasses import dataclass, replace
from functools import lru_cache
from pathlib import Path

from PySide6.QtCore import QLocale

from utils.translations import tr
from utils.process_control import run_cancellable
from utils import ffmpeg_tools as ft
from utils import mkvtoolnix_handler as mth


_INVALID_FILENAME = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_SPACE_RUN = re.compile(r"\s+")
_RELEASE_MARKER = re.compile(
    r"(?:^|[._\s-])(?:"
    r"(?:2160|1440|1080|720|576|480)p|\d{3,4}x\d{3,4}|"
    r"web[._\s-]?(?:dl|rip)|blu[._\s-]?ray|b[dr]remux|brrip|hdrip|dvdrip|hdtv|"
    r"dsnp|amzn|nf|netflix|atvp|hmax|max|pcok|"
    r"(?:ddp?|e[._\s-]?ac)[._\s-]?\d(?:[._\s-]\d)?|"
    r"atmos|truehd|dts(?:[._\s-]?(?:hd|ma|x))?|aac|flac|mp3|"
    r"h[._\s-]?26[45]|x26[45]|hevc|avc|av1|vp9|dual|proper|repack"
    r")(?=$|[._\s-])",
    re.IGNORECASE,
)
_TRACK_MARKER = re.compile(
    r"(?:^|[._\s-])(?:audio|subtitle|subtitles|legenda)[._\s-]+\d{1,3}(?=$|[._\s-])",
    re.IGNORECASE,
)
_LANGUAGE_ROLE_SUFFIXES = {
    "padrao", "default", "forced", "forcado", "forcada", "commentary",
    "comentario", "sdh", "full", "core",
}

_EXTENSIONS = {
    "h264": "h264", "avc": "h264", "hevc": "hevc", "h265": "hevc",
    "mpeg1video": "m1v", "mpeg2video": "m2v", "mpeg4": "m4v", "h263": "h263",
    "vc1": "vc1", "vp8": "ivf", "vp9": "ivf", "av1": "ivf", "theora": "ogv",
    "mjpeg": "mjpg", "prores": "mov", "dnxhd": "dnxhd", "ffv1": "mkv",
    "aac": "m4a", "ac3": "ac3",
    "eac3": "eac3", "truehd": "thd", "dts": "dts", "flac": "flac",
    "mp1": "mp1", "mp2": "mp2", "mp3": "mp3", "opus": "opus", "vorbis": "ogg",
    "alac": "m4a", "wavpack": "wv", "tta": "tta", "speex": "ogg",
    "wmav1": "wma", "wmav2": "wma", "wmapro": "wma", "wmavoice": "wma",
    "amr_nb": "amr", "amr_wb": "amr", "pcm_s16le": "wav", "pcm_s24le": "wav",
    "pcm_s32le": "wav", "pcm_s16be": "wav", "pcm_s24be": "wav", "pcm_s32be": "wav",
    "pcm_f32le": "wav", "pcm_f64le": "wav", "subrip": "srt", "mov_text": "srt",
    "ass": "ass", "ssa": "ssa", "webvtt": "vtt", "hdmv_pgs_subtitle": "sup",
    "dvd_subtitle": "sub", "dvb_subtitle": "dvb", "vobsub": "sub", "ttf": "ttf", "otf": "otf",
    # Identificadores Matroska usados pelo mkvmerge/mkvextract.
    "v_mpeg4_iso_avc": "h264", "v_mpegh_iso_hevc": "hevc", "v_mpeg2": "m2v",
    "a_aac": "m4a", "a_ac3": "ac3", "a_eac3": "eac3", "a_truehd": "thd",
    "a_dts": "dts", "a_flac": "flac", "a_mpeg_l3": "mp3", "a_opus": "opus",
    "a_vorbis": "ogg", "a_pcm_int_lit": "wav", "ac_3": "ac3", "e_ac_3": "eac3",
    "s_text_utf8": "srt", "s_text_ass": "ass", "s_text_ssa": "ssa",
    "s_text_webvtt": "vtt", "s_hdmv_pgs": "sup", "s_vobsub": "sub",
    # Nomes descritivos que o mkvmerge também pode devolver na chave ``codec``.
    "subrip_srt": "srt", "subrip": "srt", "utf_8_plain_text": "srt",
    "mpeg_4_aac": "m4a", "mpeg4_aac": "m4a", "aac_lc": "m4a",
    "aac_he": "m4a", "aac_he_v2": "m4a", "dts_hd": "dts",
    "dts_hd_ma": "dts", "dts_express": "dts", "dolby_truehd": "thd",
    "lpcm": "wav", "a_alac": "m4a", "a_wavpack4": "wv",
    "a_mpeg_l2": "mp2", "a_mpeg_l1": "mp1", "a_pcm_float_ieee": "wav",
    "s_dvd_subtitle": "sub", "s_text_usf": "usf", "s_kate": "kate",
    "v_vp8": "ivf", "v_vp9": "ivf", "v_av1": "ivf", "v_mpeg4_ms_v3": "avi",
}

_FFMPEG_COPY_CODECS = {
    "h264", "avc", "hevc", "h265", "mpeg1video", "mpeg2video", "mpeg4", "h263",
    "vc1", "vp8", "vp9", "av1", "theora", "mjpeg", "prores", "dnxhd", "ffv1",
    "aac", "ac3", "eac3", "truehd", "dts", "flac", "mp1", "mp2", "mp3", "opus",
    "vorbis", "alac", "wavpack", "tta", "speex", "wmav1", "wmav2", "wmapro",
    "wmavoice", "amr_nb", "amr_wb", "pcm_s16le", "pcm_s24le", "pcm_s32le",
    "pcm_s16be", "pcm_s24be", "pcm_s32be", "pcm_f32le", "pcm_f64le", "subrip",
    "mov_text", "ass", "ssa", "webvtt", "hdmv_pgs_subtitle", "dvd_subtitle",
    "dvb_subtitle", "vobsub",
    "ac_3", "e_ac_3", "a_aac", "a_ac3", "a_eac3", "a_truehd", "a_dts",
    "a_flac", "a_mpeg_l3", "a_opus", "a_vorbis", "a_pcm_int_lit",
    "s_text_utf8", "s_text_ass", "s_text_ssa", "s_text_webvtt",
}


def _codec_key(codec: str) -> str:
    return re.sub(r"[^a-z0-9]+", "_", str(codec or "").lower()).strip("_")


def is_aac_codec(codec: str) -> bool:
    """Indica se o identificador representa uma faixa AAC."""
    normalized = _codec_key(codec)
    return normalized in {"aac", "a_aac", "mpeg4_aac", "mpeg_4_aac"} or normalized.startswith("aac_")


@dataclass(frozen=True)
class ExtractionItem:
    source_path: str
    kind: str
    order: int
    stream_index: int | None
    codec: str = ""
    language: str = "und"
    title: str = ""
    channels: int | None = None
    default: bool = False
    forced: bool = False
    engine: str = "ffmpeg"
    supported: bool = True
    reason: str = ""
    mkv_id: int | None = None
    extension: str = "bin"
    language_ietf: str = ""
    resolution: str = ""
    bitrate: int | None = None
    bitrate_mode: str = ""
    channel_layout: str = ""
    hearing_impaired: bool = False
    commentary: bool = False
    duration_seconds: float | None = None
    profile: str = ""
    bitstream_filter: str = ""
    embedded_core: bool = False
    # Para uma saída MKA, reúne as faixas selecionadas que serão remuxadas no
    # mesmo contêiner. Os demais tipos de extração permanecem individuais.
    bundle_items: tuple["ExtractionItem", ...] = ()

    @property
    def display_name(self) -> str:
        labels = {"video": "Vídeo", "audio": "Áudio", "subtitle": "Legenda",
                  "chapters": "Capítulos", "attachment": "Anexo", "tags": "Tags"}
        details = [labels.get(self.kind, self.kind.title())]
        if self.codec:
            details.append(self.codec.upper())
        if self.language and self.language != "und":
            details.append(self.language)
        if self.title:
            details.append(self.title)
        if self.channels:
            details.append(f"{self.channels} canais")
        if self.forced:
            details.append("Forçada")
        elif self.default:
            details.append("Padrão")
        return " - ".join(details)


def audio_core_filter(item: ExtractionItem) -> str:
    """Retorna o filtro de extração direta do núcleo, quando a faixa o suporta."""
    if item.kind != "audio":
        return ""
    codec = _codec_key(item.codec)
    description = f"{item.codec} {item.profile}".casefold()
    if "dts" in codec and ("dts-hd" in description or "dts_hd" in description):
        return "dca_core"
    if codec in {"eac3", "e_ac_3", "a_eac3"} and (item.channels or 0) > 6:
        return "eac3_core"
    return ""


def is_truehd_audio(item: ExtractionItem) -> bool:
    return item.kind == "audio" and "truehd" in _codec_key(item.codec)


def is_ac3_audio(item: ExtractionItem) -> bool:
    return item.kind == "audio" and _codec_key(item.codec) in {"ac3", "a_ac3", "ac_3"}


def core_extraction_item(item: ExtractionItem) -> ExtractionItem | None:
    """Cria a opção virtual de núcleo sem alterar a faixa original."""
    bitstream_filter = audio_core_filter(item)
    if not bitstream_filter:
        return None
    # O núcleo pode ter taxa e canais diferentes da faixa completa. Não
    # reutilizamos metadados que ainda não foram medidos no arquivo de saída.
    return replace(
        item,
        default=False,
        bitrate=None,
        bitrate_mode="",
        channel_layout="",
        channels=None,
        bitstream_filter=bitstream_filter,
    )


@dataclass(frozen=True)
class InspectionEngines:
    """Ferramentas validadas uma vez para todo um lote de inspeção."""

    mkvextract_path: str | None
    mkvmerge_path: str | None
    ffmpeg_path: str | None


def resolve_inspection_engines(paths: list[str] | None = None) -> InspectionEngines:
    """Evita executar verificações de versão para cada arquivo adicionado."""
    ffmpeg_path = ft.find_ffmpeg_exe()
    if paths and not any(Path(path).suffix.lower() == ".mkv" for path in paths):
        # Um lote somente com MP4/AVI/etc. não depende do MKVToolNix.
        return InspectionEngines(None, None, ffmpeg_path)
    if not mth.uso_mkvtoolnix_habilitado():
        # A preferência da tela de configurações prevalece mesmo quando os
        # executáveis continuam configurados no computador.
        return InspectionEngines(None, None, ffmpeg_path)
    mkvextract = mth.validar_mkvextract_configurado()
    mkvmerge = mth.validar_mkvmerge_configurado()
    return InspectionEngines(
        mkvextract.path if mkvextract.valid else None,
        mkvmerge.path if mkvmerge.valid else None,
        ffmpeg_path,
    )


def sanitize_component(value: str) -> str:
    cleaned = _INVALID_FILENAME.sub("_", str(value or "").strip())
    cleaned = _SPACE_RUN.sub(" ", cleaned).strip(" .")
    return cleaned[:80]


def cleaned_media_stem(source_path: str, strip_language_suffix: bool = False) -> str:
    """Remove sufixos técnicos de release sem tocar no título do episódio."""
    raw_stem = Path(source_path).stem
    markers = [
        marker.start() for pattern in (_RELEASE_MARKER, _TRACK_MARKER)
        if (marker := pattern.search(raw_stem))
    ]
    title = raw_stem[:min(markers)] if markers else raw_stem
    if not markers and strip_language_suffix and (language_code := _filename_language(source_path)):
        language = QLocale.codeToLanguage(language_code.split("-", 1)[0])
        tokens = list(re.finditer(r"[^._\s]+", raw_stem))
        original_count = len(tokens)
        while tokens:
            token = tokens[-1].group()
            if _fold_language_name(token) in _LANGUAGE_ROLE_SUFFIXES or _language_token(token) == language:
                tokens.pop()
            else:
                break
        if tokens and len(tokens) < original_count:
            title = raw_stem[:tokens[-1].end()]
    title = re.sub(r"[._]+", " ", title).strip(" -.")
    return sanitize_component(title) or "extracao"


def recommended_extension(codec: str, kind: str, filename: str = "") -> str:
    suffix = Path(filename).suffix.lower().lstrip(".")
    normalized = _codec_key(codec)
    # ``mov_text``/``tx3g`` só existe dentro de um contêiner MP4/3GP. Para
    # uma extração avulsa, a saída interoperável é SRT (convertida pelo FFmpeg).
    if kind == "subtitle" and normalized in {"mov_text", "tx3g"}:
        return "srt"
    if kind == "attachment" and suffix:
        return suffix
    if kind == "chapters":
        return "txt"
    if kind == "tags":
        return "xml"
    return _EXTENSIONS.get(normalized, suffix or "bin")


def output_filename(item: ExtractionItem) -> str:
    infer_language = item.kind in {"audio", "subtitle"} and all(
        not value or str(value).casefold() == "und"
        for value in (item.language_ietf, item.language)
    )
    stem = cleaned_media_stem(item.source_path, strip_language_suffix=infer_language)
    if item.kind == "mka":
        return f"{stem} - Áudio + Legendas.mka"
    if item.kind == "audio":
        parts = [stem, _track_language(item), _display_codec(item)]
        if bitrate := _display_bitrate(item):
            parts.append(bitrate)
        if channel_layout := _channel_layout(item):
            parts.append(channel_layout)
    elif item.kind == "subtitle":
        parts = [stem, _track_language(item), _subtitle_type(item)]
    elif item.kind == "chapters":
        parts = [stem, "Chapters"]
    else:
        kind = {"attachment": "anexo"}.get(item.kind, item.kind)
        parts = [stem, kind]
        if item.kind not in {"chapters", "tags"}:
            parts.append(f"{max(1, item.order):02d}")
        if item.language and item.language != "und":
            parts.append(sanitize_component(item.language))
        if item.title:
            title = Path(item.title).stem if item.kind == "attachment" else item.title
            parts.append(sanitize_component(title))
        if item.default:
            parts.append("Padrão")
        if item.forced:
            parts.append("Forçada")
    extension = sanitize_component(item.extension) or "bin"
    separator = " - " if item.kind in {"audio", "subtitle", "chapters"} else "."
    return separator.join(part for part in parts if part) + f".{extension}"


def _track_language(item: ExtractionItem) -> str:
    """Prioriza a etiqueta IETF, como pt-BR, quando ela estiver disponível."""
    for language in (item.language_ietf, item.language):
        if language and str(language).casefold() != "und":
            return sanitize_component(language)
    return _filename_language(item.source_path) or "und"


def _fold_language_name(value: str) -> str:
    normalized = unicodedata.normalize("NFKD", value.casefold())
    return "".join(char for char in normalized if not unicodedata.combining(char))


def _language_token(token: str) -> QLocale.Language:
    if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", token):
        language = QLocale.codeToLanguage(token.split("-", 1)[0])
        if language != QLocale.Language.AnyLanguage:
            return language
    match = _language_names().get(_fold_language_name(token))
    return match[1] if match else QLocale.Language.AnyLanguage


@lru_cache(maxsize=1)
def _language_names() -> dict[str, tuple[str, QLocale.Language]]:
    """Reconhece nomes de idiomas sem manter uma lista fixa de três idiomas."""
    names = {}
    for language in QLocale.Language:
        code = QLocale.languageToCode(language)
        if not code or language == QLocale.Language.AnyLanguage:
            continue
        for name in (QLocale.languageToString(language), QLocale(language).nativeLanguageName()):
            if name:
                folded = _fold_language_name(name)
                names[folded] = (code, language)
                for separator in (" de ", " do ", " da "):
                    if separator in folded:
                        names[folded.split(separator, 1)[0]] = (code, language)
    names.update({
        "brazilian": ("pt-BR", QLocale.Language.Portuguese),
        "brasileiro": ("pt-BR", QLocale.Language.Portuguese),
        "brasileira": ("pt-BR", QLocale.Language.Portuguese),
        "brazilian portuguese": ("pt-BR", QLocale.Language.Portuguese),
        "portugues brasileiro": ("pt-BR", QLocale.Language.Portuguese),
    })
    return names


def _filename_language(source_path: str) -> str:
    """Usa um idioma reconhecível no nome quando a faixa informa ``und``."""
    tokens = [token for token in re.split(r"[._\s]+", Path(source_path).stem) if token]
    if not tokens:
        return ""
    marked = None
    for index, token in enumerate(tokens[:-2]):
        if token.casefold() in {"audio", "subtitle", "subtitles", "legenda", "track", "faixa"}:
            if tokens[index + 1].isdigit():
                marked = tokens[index + 2:index + 7]
                break
    if marked is None and (
        _fold_language_name(tokens[-1]) not in _LANGUAGE_ROLE_SUFFIXES
        and _language_token(tokens[-1]) == QLocale.Language.AnyLanguage
    ):
        return ""
    candidates = marked if marked is not None else tokens[-5:]
    found: list[tuple[str, QLocale.Language, bool]] = []
    for index, token in enumerate(candidates):
        if re.fullmatch(r"[A-Za-z]{2,3}(?:-[A-Za-z0-9]{2,8})*", token):
            base = token.split("-", 1)[0]
            language = QLocale.codeToLanguage(base)
            if language != QLocale.Language.AnyLanguage and (
                marked is not None or "-" in token or token.islower() or token.isupper()
            ):
                found.append((token, language, True))
                continue
        for width in (3, 2, 1):
            name = _fold_language_name(" ".join(candidates[index:index + width]))
            match = _language_names().get(name)
            if match:
                found.append((match[0], match[1], False))
                break
    if not found or len({language for _, language, _ in found}) != 1:
        return ""
    explicit = next((label for label, _, is_code in found if is_code), None)
    regional_name = next(
        (label for label, _, is_code in found if not is_code and "-" in label), None
    )
    # Um nome regional (Brazilian) especifica o código genérico por/pt.
    # Uma etiqueta regional explícita, como pt-PT, continua sendo soberana.
    chosen = explicit if explicit and "-" in explicit else regional_name or explicit or found[0][0]
    return sanitize_component(chosen)


def _display_codec(item: ExtractionItem) -> str:
    if item.embedded_core:
        return "TrueHD Core"
    if item.bitstream_filter == "dca_core":
        return "DTS Core"
    if item.bitstream_filter == "eac3_core":
        return "EAC3 Core"
    normalized = _codec_key(item.codec)
    labels = {
        "ac3": "AC3", "a_ac3": "AC3", "eac3": "EAC3", "e_ac_3": "EAC3", "a_eac3": "EAC3",
        "truehd": "TrueHD", "a_truehd": "TrueHD", "dts_hd": "DTS-HD",
        "dts_hd_ma": "DTS-HD MA", "aac_lc": "AAC", "aac_he": "AAC HE",
        "aac_he_v2": "AAC HEv2", "a_aac": "AAC",
    }
    return labels.get(normalized, sanitize_component(str(item.codec or "Áudio").upper()))


def _channel_layout(item: ExtractionItem) -> str:
    if item.channel_layout:
        layout = re.sub(r"\s*\([^)]*\)$", "", sanitize_component(item.channel_layout))
        named_layouts = {
            "mono": "1.0", "stereo": "2.0", "quad": "4.0",
            "hexagonal": "6.0", "octagonal": "8.0", "cube": "8.0",
            "downmix": "2.0", "lcr": "3.0",
        }
        return named_layouts.get(layout.casefold(), layout)
    layouts = {1: "1.0", 2: "2.0", 3: "2.1", 4: "4.0", 5: "5.0", 6: "5.1", 7: "6.1", 8: "7.1"}
    return layouts.get(item.channels, f"{item.channels} canais" if item.channels else "")


def _display_bitrate(item: ExtractionItem) -> str:
    if item.bitrate_mode == "variable":
        return "VBR"
    if not item.bitrate or item.bitrate <= 0:
        return ""
    if item.bitrate >= 1_000_000:
        return f"{item.bitrate / 1_000_000:.1f}".rstrip("0").rstrip(".") + "Mbps"
    return f"{round(item.bitrate / 1000)}k"


def _subtitle_type(item: ExtractionItem) -> str:
    title = str(item.title or "").casefold()
    if item.forced:
        return "Forçada"
    if item.hearing_impaired or "sdh" in title or "cc" in title:
        return "SDH"
    if item.commentary or any(marker in title for marker in ("commentary", "comentário", "comentario")):
        return "Comentário"
    return "Completa"


def non_colliding_path(directory: str | Path, filename: str) -> Path:
    directory = Path(directory)
    candidate = directory / filename
    counter = 2
    while candidate.exists():
        candidate = directory / f"{Path(filename).stem} ({counter}){Path(filename).suffix}"
        counter += 1
    return candidate


def ffmpeg_copy_supported(codec: str, kind: str) -> tuple[bool, str]:
    codec = _codec_key(codec)
    if kind == "attachment":
        return True, ""
    if kind not in {"video", "audio", "subtitle"}:
        return False, tr("extract_specialized_engine_required")
    if codec not in _FFMPEG_COPY_CODECS:
        return False, tr("extract_content_conversion_required")
    return True, ""


def _language(tags: dict) -> str:
    return str((tags or {}).get("language") or "und")


def _integer(value: object) -> int | None:
    try:
        result = int(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _duration_seconds(value: object) -> float | None:
    try:
        result = float(str(value).strip())
    except (TypeError, ValueError):
        return None
    return result if result > 0 else None


def _bitrate_mode(stream: dict, tags: dict) -> str:
    value = " ".join(str(candidate or "") for candidate in (
        stream.get("bit_rate_mode"), tags.get("bit_rate_mode"), tags.get("BPS_MODE"),
        tags.get("BITRATE_MODE"),
    )).casefold()
    if any(marker in value for marker in ("vbr", "variable", "variável")):
        return "variable"

    # Em AAC dentro de MP4/M4A, o modo pode não ser exposto textualmente pelo
    # FFprobe. Quando a própria faixa informa um teto acima da taxa média,
    # trata-se de VBR mesmo que a diferença seja pequena (por exemplo,
    # 492 kb/s de média e 507 kb/s de máximo).
    bitrate = _integer(
        stream.get("bit_rate") or tags.get("BPS") or tags.get("bit_rate")
    )
    maximum_bitrate = _integer(
        stream.get("max_bit_rate")
        or stream.get("max_bitrate")
        or tags.get("MAX_BIT_RATE")
        or tags.get("MAX_BITRATE")
        or tags.get("BPS_MAX")
    )
    if bitrate and maximum_bitrate and maximum_bitrate > bitrate:
        return "variable"
    return ""


def _audio_metadata(stream: dict, tags: dict) -> dict[str, object]:
    return {
        "bitrate": _integer(stream.get("bit_rate") or tags.get("BPS") or tags.get("bit_rate")),
        "bitrate_mode": _bitrate_mode(stream, tags),
        "channel_layout": str(stream.get("channel_layout") or ""),
        "duration_seconds": _duration_seconds(stream.get("duration")),
        "profile": str(stream.get("profile") or ""),
    }


def _packet_bitrate_is_variable(
    probe: str, path: str, audio_index: int,
) -> bool:
    """Confirma VBR pela variação real dos tamanhos dos frames."""
    try:
        result = run_cancellable(
            [
                probe, "-v", "error", "-select_streams", f"a:{audio_index}",
                "-read_intervals", "%+12", "-show_entries",
                "packet=size", "-of", "json", path,
            ],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=30, check=False,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    if result.returncode != 0:
        return False

    try:
        packets = json.loads(result.stdout or "{}").get("packets", [])
    except json.JSONDecodeError:
        return False
    sizes = sorted(
        size for packet in packets
        if (size := _integer(packet.get("size"))) is not None
    )
    if len(sizes) < 24:
        return False
    low = sizes[max(0, int(len(sizes) * 0.10) - 1)]
    high = sizes[min(len(sizes) - 1, int(len(sizes) * 0.90))]
    # Em CBR, os frames se repetem (por exemplo, 128/128 ou 126/126). Uma
    # diferença isolada de 1 byte pode ocorrer pelo arredondamento da duração
    # do frame; acima disso, há variação real e a faixa é VBR.
    return high - low > 1


def _mp4_child_boxes(payload: bytes):
    """Percorre caixas ISO BMFF já carregadas na memória."""
    offset = 0
    total = len(payload)
    while offset + 8 <= total:
        size = int.from_bytes(payload[offset:offset + 4], "big")
        box_type = payload[offset + 4:offset + 8]
        header_size = 8
        if size == 1:
            if offset + 16 > total:
                return
            size = int.from_bytes(payload[offset + 8:offset + 16], "big")
            header_size = 16
        elif size == 0:
            size = total - offset
        if size < header_size or offset + size > total:
            return
        yield box_type, payload[offset + header_size:offset + size]
        offset += size


def _mp4_first_child(payload: bytes, box_type: bytes) -> bytes | None:
    return next(
        (content for child_type, content in _mp4_child_boxes(payload)
         if child_type == box_type),
        None,
    )


def _mp4_descriptor_size(data: bytes, offset: int) -> tuple[int, int] | None:
    """Lê o tamanho de um descritor MPEG-4, codificado em até quatro bytes."""
    size = 0
    for _ in range(4):
        if offset >= len(data):
            return None
        byte = data[offset]
        offset += 1
        size = (size << 7) | (byte & 0x7F)
        if not byte & 0x80:
            return size, offset
    return None


def _mp4_esds_bitrates(track_payload: bytes) -> tuple[int, int] | None:
    """Obtém ``avgBitrate`` e ``maxBitrate`` do descritor AAC ``esds``."""
    position = 0
    while True:
        position = track_payload.find(b"esds", position)
        if position < 4:
            return None
        box_start = position - 4
        box_size = int.from_bytes(track_payload[box_start:position], "big")
        box_end = box_start + box_size
        position += 4
        if box_size < 12 or box_end > len(track_payload):
            continue
        # Os quatro primeiros bytes são a versão e as flags da FullBox.
        descriptors = track_payload[position:box_end]
        # ``DecoderConfigDescriptor`` fica aninhado no descritor ES; por isso
        # a busca percorre seus bytes em vez de pular o bloco pai inteiro.
        for cursor in range(4, max(4, len(descriptors) - 1)):
            if descriptors[cursor] != 0x04:
                continue
            size_info = _mp4_descriptor_size(descriptors, cursor + 1)
            if size_info is None:
                continue
            descriptor_size, content_start = size_info
            content_end = content_start + descriptor_size
            if content_end > len(descriptors):
                continue
            if descriptor_size >= 13:
                decoder_config = descriptors[content_start:content_end]
                if decoder_config[0] != 0x40:  # MPEG-4 Audio
                    continue
                maximum = int.from_bytes(decoder_config[5:9], "big")
                average = int.from_bytes(decoder_config[9:13], "big")
                return average, maximum


def _mp4_moov_payload(path: str) -> bytes | None:
    """Carrega somente a caixa ``moov``, sem ler o conteúdo de vídeo."""
    try:
        file_size = os.path.getsize(path)
        with open(path, "rb") as media_file:
            offset = 0
            while offset + 8 <= file_size:
                header = media_file.read(8)
                if len(header) != 8:
                    return None
                box_size = int.from_bytes(header[:4], "big")
                box_type = header[4:]
                header_size = 8
                if box_size == 1:
                    extended_size = media_file.read(8)
                    if len(extended_size) != 8:
                        return None
                    box_size = int.from_bytes(extended_size, "big")
                    header_size = 16
                elif box_size == 0:
                    box_size = file_size - offset
                if box_size < header_size or offset + box_size > file_size:
                    return None
                content_size = box_size - header_size
                if box_type == b"moov":
                    # Metadados de um arquivo comum ocupam poucos megabytes.
                    # O limite impede alocar um arquivo malformado inteiro.
                    if content_size > 32 * 1024 * 1024:
                        return None
                    content = media_file.read(content_size)
                    return content if len(content) == content_size else None
                media_file.seek(content_size, 1)
                offset += box_size
    except OSError:
        return None
    return None


def _mp4_aac_vbr_in_moov(moov: bytes) -> dict[int, bool]:
    """Indica VBR das faixas AAC contidas em uma caixa ``moov``."""
    result: dict[int, bool] = {}
    audio_order = 0
    for box_type, track in _mp4_child_boxes(moov):
        if box_type != b"trak":
            continue
        media = _mp4_first_child(track, b"mdia")
        handler = _mp4_first_child(media or b"", b"hdlr")
        # FullBox (4 bytes) + pre_defined (4 bytes) + handler_type (4 bytes).
        if not handler or len(handler) < 12 or handler[8:12] != b"soun":
            continue
        audio_order += 1
        bitrates = _mp4_esds_bitrates(track)
        if not bitrates:
            continue
        average, maximum = bitrates
        if average > 0 and maximum > average:
            result[audio_order] = True
    return result


def _mp4_aac_vbr_by_order(path: str) -> dict[int, bool]:
    """Indica VBR das faixas AAC pelo descritor nativo do MP4/M4A."""
    if Path(path).suffix.lower() not in {".mp4", ".m4a", ".m4v", ".mov"}:
        return {}
    moov = _mp4_moov_payload(path)
    return _mp4_aac_vbr_in_moov(moov) if moov else {}


def _audio_metadata_by_order(path: str, ffmpeg_path: str | None) -> dict[int, dict[str, object]]:
    """Obtém dados técnicos ausentes na resposta do mkvmerge."""
    ffmpeg = ffmpeg_path or ft.find_ffmpeg_exe()
    if not ffmpeg:
        return {}
    probe = str(Path(ffmpeg).with_name("ffprobe.exe" if Path(ffmpeg).suffix.lower() == ".exe" else "ffprobe"))
    try:
        result = run_cancellable(
            [probe, "-v", "error", "-show_streams", "-of", "json", path],
            capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
            check=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
        )
        payload = json.loads(result.stdout or "{}") if result.returncode == 0 else {}
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError):
        return {}
    metadata: dict[int, dict[str, object]] = {}
    order = 0
    for stream in payload.get("streams", []):
        if stream.get("codec_type") == "audio":
            order += 1
            technical = _audio_metadata(stream, stream.get("tags", {}) or {})
            if not technical["bitrate_mode"] and _packet_bitrate_is_variable(
                probe, path, order - 1
            ):
                technical["bitrate_mode"] = "variable"
            metadata[order] = technical
    return metadata


def _mkv_items(path: str, engines: InspectionEngines | None = None) -> list[ExtractionItem]:
    engines = engines or resolve_inspection_engines()
    if not engines.mkvextract_path:
        # Sem mkvextract, FFprobe fornece os índices reais que o FFmpeg precisa
        # para uma cópia direta. Não reutilize IDs do mkvmerge como índices.
        return _ffprobe_items(path, engine="ffmpeg", ffmpeg_path=engines.ffmpeg_path)
    engine = "mkvtoolnix"
    if not engines.mkvmerge_path:
        return _ffprobe_items(path, engine="ffmpeg", ffmpeg_path=engines.ffmpeg_path)
    payload = mth.identificar_mkv(engines.mkvmerge_path, path)
    items: list[ExtractionItem] = []
    counts: dict[str, int] = {}
    audio_metadata = _audio_metadata_by_order(path, engines.ffmpeg_path)
    for track in payload.get("tracks", []):
        raw_kind = track.get("type", "")
        kind = {"subtitles": "subtitle"}.get(raw_kind, raw_kind)
        if kind not in {"video", "audio", "subtitle"}:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        props = track.get("properties", {}) or {}
        codec = str(track.get("codec") or props.get("codec_id") or "")
        codec_id = str(props.get("codec_id") or "")
        supported = engine == "mkvtoolnix"
        reason = "" if supported else ffmpeg_copy_supported(codec, kind)[1]
        technical = audio_metadata.get(counts[kind], {}) if kind == "audio" else {}
        items.append(ExtractionItem(
            source_path=path, kind=kind, order=counts[kind], stream_index=None,
            codec=codec, language=str(props.get("language") or "und"),
            title=str(props.get("track_name") or ""),
            channels=props.get("audio_channels"), default=bool(props.get("default_track")),
            forced=bool(props.get("forced_track")), engine=engine, supported=supported,
            reason=reason, mkv_id=track.get("id"),
            # O codec_id é estável e específico no Matroska (por exemplo,
            # S_TEXT/UTF8), enquanto ``codec`` pode ser apenas um nome amplo.
            extension=recommended_extension(codec_id or codec, kind),
            language_ietf=str(props.get("language_ietf") or ""),
            resolution=str(props.get("pixel_dimensions") or ""),
            bitrate=technical.get("bitrate"),
            bitrate_mode=str(technical.get("bitrate_mode") or ""),
            channel_layout=str(technical.get("channel_layout") or ""),
            hearing_impaired=bool(props.get("hearing_impaired_flag")),
            commentary=bool(props.get("commentary")),
            duration_seconds=technical.get("duration_seconds"),
            profile=str(technical.get("profile") or codec),
        ))
    attachments = payload.get("attachments", []) or []
    for index, attachment in enumerate(attachments, 1):
        name = str(attachment.get("file_name") or attachment.get("name") or "")
        items.append(ExtractionItem(path, "attachment", index, None,
            codec=str(attachment.get("content_type") or ""), title=name,
            engine=engine, supported=engine == "mkvtoolnix",
            reason=tr("extract_specialized_engine_required") if engine != "mkvtoolnix" else "",
            mkv_id=attachment.get("id"), extension=recommended_extension("", "attachment", name)))
    if (payload.get("chapters") or
            payload.get("container", {}).get("properties", {}).get("chapters")):
        items.append(ExtractionItem(path, "chapters", 1, None, title="OGM", engine=engine,
            supported=engine == "mkvtoolnix", reason=tr("extract_specialized_engine_required") if engine != "mkvtoolnix" else "", extension="txt"))
    if payload.get("global_tags"):
        items.append(ExtractionItem(path, "tags", 1, None, engine=engine,
            supported=engine == "mkvtoolnix", reason=tr("extract_specialized_engine_required") if engine != "mkvtoolnix" else "", extension="xml"))
    return items


def _ffprobe_items(
    path: str,
    engine: str = "ffmpeg",
    ffmpeg_path: str | None = None,
) -> list[ExtractionItem]:
    ffmpeg = ffmpeg_path or ft.find_ffmpeg_exe()
    if not ffmpeg:
        raise RuntimeError(tr("extract_inspect_ffmpeg_missing"))
    probe = str(Path(ffmpeg).with_name("ffprobe.exe" if Path(ffmpeg).suffix.lower() == ".exe" else "ffprobe"))
    result = run_cancellable([probe, "-v", "error", "-show_streams", "-show_chapters", "-show_format", "-of", "json", path],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
        check=False, creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)
    if result.returncode != 0:
        raise RuntimeError((result.stderr or tr("extract_inspect_failed")).strip())
    payload = json.loads(result.stdout or "{}")
    items: list[ExtractionItem] = []
    counts: dict[str, int] = {}
    # Em muitos MKVs, o ffprobe informa a duração somente no contêiner, não
    # em cada fluxo. Ela é uma referência segura para o progresso da cópia
    # direta e evita que a extração pareça congelada em 0%.
    container_duration = _duration_seconds(
        (payload.get("format") or {}).get("duration")
    )
    mp4_aac_vbr = _mp4_aac_vbr_by_order(path)
    for stream in payload.get("streams", []):
        kind = {"subtitle": "subtitle"}.get(stream.get("codec_type"), stream.get("codec_type"))
        if kind not in {"video", "audio", "subtitle", "attachment"}:
            continue
        counts[kind] = counts.get(kind, 0) + 1
        codec = str(stream.get("codec_name") or "")
        supported, reason = ffmpeg_copy_supported(codec, kind)
        disposition = stream.get("disposition", {}) or {}
        tags = stream.get("tags", {}) or {}
        language = _language(tags)
        width, height = stream.get("width"), stream.get("height")
        resolution = f"{width}x{height}" if kind == "video" and width and height else ""
        language_ietf = str(tags.get("language_ietf") or "")
        if not language_ietf and re.fullmatch(r"[a-z]{2,3}(?:-[a-z0-9]{2,8})+", language, re.IGNORECASE):
            language_ietf = language
        title = str(tags.get("filename") or tags.get("title") or "")
        technical = _audio_metadata(stream, tags) if kind == "audio" else {}
        if (
            kind == "audio"
            and is_aac_codec(codec)
            and not technical["bitrate_mode"]
            and mp4_aac_vbr.get(counts[kind], False)
        ):
            technical["bitrate_mode"] = "variable"
        if kind == "audio" and not technical["bitrate_mode"] and _packet_bitrate_is_variable(
            probe, path, counts[kind] - 1
        ):
            technical["bitrate_mode"] = "variable"
        items.append(ExtractionItem(path, kind, counts[kind], stream.get("index"), codec,
            language, title,
            stream.get("channels"), bool(disposition.get("default")), bool(disposition.get("forced")),
            engine, supported, reason,
            extension=recommended_extension(codec, kind, title),
            language_ietf=language_ietf, resolution=resolution,
            bitrate=technical.get("bitrate"),
            bitrate_mode=str(technical.get("bitrate_mode") or ""),
            channel_layout=str(technical.get("channel_layout") or ""),
            hearing_impaired=bool(disposition.get("hearing_impaired")),
            commentary=bool(disposition.get("comment") or tags.get("commentary")),
            duration_seconds=(
                _duration_seconds(stream.get("duration"))
                or container_duration
            ),
            profile=str(technical.get("profile") or stream.get("profile") or ""),
        ))
    if payload.get("chapters"):
        items.append(ExtractionItem(path, "chapters", 1, None, title="OGM", engine=engine, supported=False,
            reason=tr("extract_chapters_mkv_required"), extension="txt"))
    return items


def inspect_media(path: str, engines: InspectionEngines | None = None) -> list[ExtractionItem]:
    if Path(path).suffix.lower() == ".mkv":
        return _mkv_items(path, engines)
    return _ffprobe_items(path, ffmpeg_path=engines.ffmpeg_path if engines else None)
