"""Integração isolada e multiplataforma com o executável ``mkvmerge``.

Este módulo concentra configuração, validação, identificação de faixas e
muxação MKV. Ele não altera nem depende da lógica de sincronização do
DublaSync: recebe apenas os arquivos e o offset final já calculado.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
import re
import subprocess
from typing import Optional, Sequence

from PySide6.QtCore import QSettings, QThread, Signal
from utils.translations import tr
from utils.process_control import process_creationflags, run_cancellable, run_streaming, terminate_process_async
from utils.output_files import commit_output_file, remove_output_file, validate_media_output, working_output_path


SETTINGS_KEY = "mkvmerge_path"
PREFERENCE_KEY = "usar_mkvtoolnix"

# Política central para núcleos de áudio. O E-AC-3 fica explicitamente
# registrado para que uma futura versão do MKVToolNix possa ser adotada sem
# alterar o fluxo da aba Extrair; basta habilitar sua capacidade e informar a
# opção de linha de comando documentada pela ferramenta.
MKVTOOLNIX_CORE_CAPABILITIES = {
    "dca_core": {"supported": True, "option": "--reduce-to-core"},
    "eac3_core": {"supported": False, "option": None},
}


@dataclass(frozen=True)
class MkvmergeValidation:
    """Estado normalizado da configuração do MKVToolNix."""

    path: Optional[str]
    valid: bool
    version: Optional[str] = None
    error: str = ""


@dataclass(frozen=True)
class MkvToolValidation:
    """Estado de um executável complementar do pacote MKVToolNix."""

    path: Optional[str]
    valid: bool
    error: str = ""


@dataclass(frozen=True)
class MkvmergeResult:
    """Resultado normalizado de uma tentativa de muxação com mkvmerge."""

    success: bool
    output_path: str
    cancelled: bool = False
    returncode: Optional[int] = None
    message: str = ""
    details: str = ""
    command: tuple[str, ...] = field(default_factory=tuple)


def _creationflags() -> int:
    return process_creationflags()


def _output_text(result: subprocess.CompletedProcess) -> str:
    return "\n".join(part for part in (result.stdout, result.stderr) if part).strip()


def _technical_tail(text: str, limit: int = 3000) -> str:
    text = (text or "").strip()
    return text[-limit:] if len(text) > limit else text


def caminho_configurado_mkvmerge() -> Optional[str]:
    """Retorna o caminho salvo pelo usuário, sem assumir localização padrão."""

    try:
        value = QSettings("Vicio", "DublaSync").value(SETTINGS_KEY, "")
        return str(value).strip() or None
    except Exception:
        return None


def uso_mkvtoolnix_habilitado() -> bool:
    """Retorna a preferência persistida, com compatibilidade com instalações antigas."""

    try:
        value = QSettings("Vicio", "DublaSync").value(PREFERENCE_KEY, None)
        if value is None:
            return bool(caminho_configurado_mkvmerge())
        return str(value).strip().lower() not in {"false", "0", "no"}
    except Exception:
        return False


def core_extraction_option(bitstream_filter: str) -> Optional[str]:
    """Retorna a opção MKVToolNix para um núcleo que a versão atual suporta."""
    capability = MKVTOOLNIX_CORE_CAPABILITIES.get(str(bitstream_filter or ""))
    if not capability or not capability["supported"]:
        return None
    return str(capability["option"] or "") or None


def salvar_caminho_mkvmerge(executable_path: str) -> None:
    """Persiste somente o executável validado de mkvmerge."""

    QSettings("Vicio", "DublaSync").setValue(SETTINGS_KEY, str(executable_path))


def localizar_mkvmerge(directory: Optional[str]) -> Optional[str]:
    """Localiza mkvmerge na pasta escolhida pelo usuário, sem caminhos fixos.

    Instalações tradicionais costumam conter o executável na própria pasta
    selecionada, enquanto distribuições portáteis podem concentrá-lo em
    ``bin``. A validação posterior confirma que o candidato é executável.
    """

    if not directory:
        return None
    base = Path(str(directory)).expanduser()
    if not base.is_dir():
        return None
    for folder in (base, base / "bin"):
        for filename in ("mkvmerge.exe", "mkvmerge"):
            candidate = folder / filename
            if candidate.is_file():
                return str(candidate)
    return None


def localizar_ferramenta_mkvtoolnix(tool: str, configured_mkvmerge: Optional[str] = None) -> Optional[str]:
    """Localiza um executável irmão de ``mkvmerge`` na instalação configurada."""
    configured = configured_mkvmerge or caminho_configurado_mkvmerge()
    if not configured:
        return None
    base = Path(configured).expanduser().parent
    for filename in (f"{tool}.exe", tool):
        candidate = base / filename
        if candidate.is_file():
            return str(candidate)
    return None


def validar_ferramenta_mkvtoolnix(tool: str, executable_path: Optional[str] = None) -> MkvToolValidation:
    path = executable_path or localizar_ferramenta_mkvtoolnix(tool)
    if not path:
        return MkvToolValidation(None, False, error=f"O executável {tool} não foi encontrado.")
    try:
        result = subprocess.run(
            [path, "--version"], capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=10, check=False, creationflags=_creationflags(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return MkvToolValidation(path, False, error=str(exc))
    output = _output_text(result).lower()
    if result.returncode != 0 or tool.lower() not in output:
        return MkvToolValidation(path, False, error=_technical_tail(output) or f"{tool} indisponível.")
    return MkvToolValidation(path, True)


def validar_mkvextract_configurado() -> MkvToolValidation:
    """Confirma que a instalação configurada está pronta para extração MKV."""
    return validar_ferramenta_mkvtoolnix("mkvextract")


def identificar_mkv(executable_path: str, media_path: str) -> dict:
    """Versão pública da inspeção JSON para consumidores independentes."""
    try:
        result = run_cancellable(
            [executable_path, "-J", media_path], capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=60, check=False,
            creationflags=_creationflags(),
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(tr("mkv_identify_timeout").format(value0=Path(media_path).name)) from exc
    except OSError as exc:
        raise RuntimeError(tr("mkv_identify_execute_error").format(value0=exc)) from exc
    if result.returncode != 0:
        raise RuntimeError(_technical_tail(_output_text(result)) or tr("mkv_identify_failed"))
    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        raise RuntimeError(tr("mkv_response_invalid")) from exc
    if not isinstance(payload, dict):
        raise RuntimeError(tr("mkv_response_invalid"))
    return payload


def validar_mkvmerge(executable_path: Optional[str], timeout: int = 10) -> MkvmergeValidation:
    """Valida o executável executando ``mkvmerge --version`` de forma segura."""

    if not executable_path:
        return MkvmergeValidation(None, False, error=tr("mkv_not_configured"))

    path = Path(str(executable_path)).expanduser()
    if not path.is_file():
        return MkvmergeValidation(str(path), False, error=tr("mkv_executable_missing"))

    try:
        result = subprocess.run(
            [str(path), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
            creationflags=_creationflags(),
        )
    except subprocess.TimeoutExpired:
        return MkvmergeValidation(str(path), False, error=tr("mkv_validate_timeout"))
    except OSError as exc:
        return MkvmergeValidation(str(path), False, error=tr("mkv_execute_error").format(value0=exc))

    output = _output_text(result)
    if result.returncode != 0:
        detail = _technical_tail(output) or tr("mkv_exit_code").format(value0=result.returncode)
        return MkvmergeValidation(str(path), False, error=detail)
    if "mkvmerge" not in output.lower():
        return MkvmergeValidation(
            str(path),
            False,
            error=tr("mkv_executable_invalid"),
        )

    first_line = next((line.strip() for line in output.splitlines() if line.strip()), "mkvmerge")
    match = re.search(r"mkvmerge(?:\s+v(?:ersion)?\s*|\s+version\s+)(.+)", first_line, re.IGNORECASE)
    version = match.group(1).strip() if match else first_line
    return MkvmergeValidation(str(path), True, version=version)


def validar_mkvmerge_configurado() -> MkvmergeValidation:
    """Revalida o caminho salvo antes de iniciar cada muxação MKV."""

    return validar_mkvmerge(caminho_configurado_mkvmerge())


def _identificar_faixas(executable_path: str, media_path: str) -> list[dict]:
    """Obtém IDs reais de faixas para aplicar opções por arquivo corretamente."""

    payload = identificar_mkv(executable_path, media_path)
    tracks = payload.get("tracks", [])
    if not isinstance(tracks, list):
        raise RuntimeError(tr("mkv_no_tracks").format(value0=Path(media_path).name))
    return tracks


def _first_track_id(tracks: list[dict], track_type: str, path: str) -> int:
    for track in tracks:
        if track.get("type") == track_type and isinstance(track.get("id"), int):
            return track["id"]
    raise RuntimeError(tr("mkv_no_track_kind").format(value0=track_type, value1=Path(path).name))


def _audio_track_id(tracks: list[dict], audio_index: int, path: str) -> int:
    """Retorna o ID do mkvmerge para a enésima faixa de áudio do arquivo."""

    audio_tracks = [
        track for track in tracks
        if track.get("type") == "audio" and isinstance(track.get("id"), int)
    ]
    try:
        index = int(audio_index)
    except (TypeError, ValueError):
        index = 0
    if 0 <= index < len(audio_tracks):
        return audio_tracks[index]["id"]
    raise RuntimeError(
        tr("mkv_audio_track_missing").format(value0=index + 1, value1=Path(path).name)
    )


def _working_output_path(output_path: str) -> Path:
    """Cria um nome temporário no mesmo volume para evitar arquivo final parcial."""

    return working_output_path(output_path, label="mkvtoolnix", suffix=".mkv")


def construir_comando_mux(
    executable_path: str,
    guide_path: str,
    audio_path: str,
    working_output_path: str,
    offset_seconds: float,
    dubbed_audio_index: int = 0,
    subtitle_tracks: Sequence[object] = (),
) -> list[str]:
    """Monta a muxação equivalente à regra MKV existente do DublaSync.

    A fonte dublada entra primeiro para que sua faixa de áudio seja a primeira
    faixa de áudio de saída, enquanto a ordenação padrão do mkvmerge mantém o
    vídeo do guia antes das faixas de áudio. Do guia são mantidos vídeo,
    áudios originais, legendas, anexos, capítulos e metadados.
    """

    guide_tracks = _identificar_faixas(executable_path, guide_path)
    audio_tracks = _identificar_faixas(executable_path, audio_path)
    guide_video_id = _first_track_id(guide_tracks, "video", guide_path)
    dubbed_audio_id = _audio_track_id(audio_tracks, dubbed_audio_index, audio_path)
    guide_audio_ids = [
        track["id"]
        for track in guide_tracks
        if track.get("type") == "audio" and isinstance(track.get("id"), int)
    ]
    delay_ms = int(round(round(float(offset_seconds), 3) * 1000))

    # Opções antes de cada arquivo afetam exclusivamente aquele arquivo.
    command = [
        executable_path,
        "--gui-mode",
        "--output", working_output_path,
        "--no-video",
        "--no-subtitles",
        "--no-buttons",
        "--no-attachments",
        "--no-chapters",
        "--no-global-tags",
        "--no-track-tags",
        "--audio-tracks", str(dubbed_audio_id),
        "--sync", f"{dubbed_audio_id}:{delay_ms}",
        "--track-name", f"{dubbed_audio_id}:DublaSync",
        "--language", f"{dubbed_audio_id}:por",
        "--default-track-flag", f"{dubbed_audio_id}:1",
        audio_path,
        "--video-tracks", str(guide_video_id),
    ]
    for track_id in guide_audio_ids:
        command.extend(["--default-track-flag", f"{track_id}:0"])
    command.append(guide_path)
    for subtitle in subtitle_tracks:
        subtitle_path = str(getattr(subtitle, "path", ""))
        if not subtitle_path:
            continue
        subtitle_id = _first_track_id(
            _identificar_faixas(executable_path, subtitle_path),
            "subtitles",
            subtitle_path,
        )
        subtitle_delay = int(getattr(subtitle, "header_delay_ms", 0))
        subtitle_language = str(getattr(subtitle, "language", "por") or "por")
        subtitle_title = str(getattr(subtitle, "title", "") or "")
        command.extend([
            "--no-video",
            "--no-audio",
            "--no-buttons",
            "--no-attachments",
            "--no-chapters",
            "--no-global-tags",
            "--no-track-tags",
            "--subtitle-tracks", str(subtitle_id),
            "--sync", f"{subtitle_id}:{subtitle_delay}",
            "--language", f"{subtitle_id}:{subtitle_language}",
        ])
        if subtitle_title:
            command.extend(["--track-name", f"{subtitle_id}:{subtitle_title}"])
        if getattr(subtitle, "category", "normal") == "forced":
            command.extend([
                "--forced-track", f"{subtitle_id}:1",
                "--default-track-flag", f"{subtitle_id}:1",
            ])
        elif getattr(subtitle, "category", "normal") == "sdh":
            command.extend(["--hearing-impaired-flag", f"{subtitle_id}:1"])
        command.append(subtitle_path)
    return command


class MkvmergeWorker(QThread):
    """Executa o mkvmerge fora da thread da interface e emite resultado único."""

    progress = Signal(str, float)
    log = Signal(str)
    completed = Signal(object)

    def __init__(
        self,
        executable_path: str,
        guide_path: str,
        audio_path: str,
        output_path: str,
        offset_seconds: float,
        stage_text: str,
        dubbed_audio_index: int = 0,
        subtitle_tracks: Sequence[object] = (),
    ):
        super().__init__()
        self.executable_path = executable_path
        self.guide_path = guide_path
        self.audio_path = audio_path
        self.output_path = output_path
        self.offset_seconds = offset_seconds
        self.stage_text = stage_text
        self.dubbed_audio_index = dubbed_audio_index
        self.subtitle_tracks = tuple(subtitle_tracks)
        self.protected_sources = ()
        self._cancelled = False
        self.process: Optional[subprocess.Popen] = None

    def cancel(self) -> None:
        self._cancelled = True
        if self.process is not None:
            terminate_process_async(self.process)

    def _emit_result(
        self,
        *,
        success: bool,
        working_output: Optional[Path],
        returncode: Optional[int] = None,
        message: str = "",
        details: str = "",
        command: Optional[list[str]] = None,
    ) -> None:
        if not success:
            remove_output_file(working_output)
        self.completed.emit(
            MkvmergeResult(
                success=success,
                output_path=self.output_path,
                cancelled=self._cancelled,
                returncode=returncode,
                message=message,
                details=_technical_tail(details),
                command=tuple(command or ()),
            )
        )

    def run(self) -> None:
        working_output: Optional[Path] = None
        command: list[str] = []
        output_lines: list[str] = []
        try:
            self.log.emit(tr("mkv_log_start").format(value0=self.executable_path))
            working_output = _working_output_path(self.output_path)
            command = construir_comando_mux(
                self.executable_path,
                self.guide_path,
                self.audio_path,
                str(working_output),
                self.offset_seconds,
                self.dubbed_audio_index,
                self.subtitle_tracks,
            )
            self.log.emit("[MKVTOOLNIX] Executando mkvmerge.")

            def on_line(raw_line):
                line = raw_line.strip()
                if not line:
                    return
                match = re.search(r"^#GUI#progress\s+(\d+(?:\.\d+)?)%$", line)
                if match:
                    self.progress.emit(self.stage_text, max(0.0, min(100.0, float(match.group(1)))))
                else:
                    output_lines.append(line)
            result = run_streaming(
                command, on_line, cancel_check=lambda: self._cancelled,
                on_started=lambda process: setattr(self, "process", process),
                creationflags=_creationflags(),
            )
            returncode = result.returncode
            self.process = None

            if self._cancelled:
                self._emit_result(
                    success=False,
                    working_output=working_output,
                    returncode=returncode,
                    message=tr("mkv_cancelled_by_user"),
                    details="\n".join(output_lines),
                    command=command,
                )
                return
            if returncode != 0:
                details = "\n".join(output_lines)
                self.log.emit(tr("mkv_log_exit").format(value0=returncode))
                if details:
                    self.log.emit(tr("mkv_log_details").format(value0=_technical_tail(details)))
                self._emit_result(
                    success=False,
                    working_output=working_output,
                    returncode=returncode,
                    message=f"mkvmerge finalizou com código {returncode}.",
                    details=details,
                    command=command,
                )
                return
            try:
                required = {"video": 1, "audio": 1}
                if self.subtitle_tracks:
                    required["subtitle"] = len(self.subtitle_tracks)
                validate_media_output(working_output, tr("mkv_output_invalid"), required_streams=required,
                                      cancel_check=lambda: self._cancelled)
            except RuntimeError:
                self._emit_result(
                    success=False,
                    working_output=working_output,
                    returncode=returncode,
                    message=tr("mkv_output_invalid"),
                    details="\n".join(output_lines),
                    command=command,
                )
                return

            if self._cancelled:
                raise InterruptedError()
            commit_output_file(working_output, self.output_path, tr("mkv_output_invalid"),
                               protected_sources=[self.guide_path, self.audio_path,
                                                  *(track.path for track in self.subtitle_tracks),
                                                  *self.protected_sources])
            self.progress.emit(self.stage_text, 100.0)
            self._emit_result(
                success=True,
                working_output=None,
                returncode=returncode,
                command=command,
            )
        except InterruptedError:
            returncode = self.process.returncode if self.process is not None else None
            self.process = None
            self._emit_result(
                success=False, working_output=working_output,
                returncode=returncode, message=tr("mkv_cancelled_by_user"),
                details="\n".join(output_lines), command=command,
            )
        except Exception as exc:
            self.process = None
            self.log.emit(tr("mkv_log_error").format(value0=exc))
            self._emit_result(
                success=False,
                working_output=working_output,
                message=str(exc),
                details="\n".join(output_lines),
                command=command,
            )
