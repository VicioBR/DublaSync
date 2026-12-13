"""Exporta e restaura revisões sem executar novamente os motores de análise."""

from pathlib import Path

from PySide6.QtWidgets import QFileDialog, QMessageBox
from shiboken6 import isValid
from workers.media_metadata import inspect_media_with_progress

from utils.analysis_project import (
    AnalysisProjectError, ROLES, find_media, find_subtitle, load_project, media_matches, media_name,
    save_project, segmented_base, subtitle_matches,
)
from utils.analysis_project_texts import analysis_project_text as text
from utils.audio_encoding import normalize_audio_props
from utils.batch_project_texts import project_text as batch_text
from utils.core_logic import get_file_info
from utils.subtitles import SubtitleTrack
from utils.translations import TRADUCOES, tr


class AnalysisProjectController:
    def __init__(self, controller):
        self.controller = controller
        self.view = controller.view

    def bind_temporal(self, review):
        controller = self.controller
        media = ((controller.guide_path, controller.guide_audio_idx),
                 (controller.dubbed_path, controller.audio_info.get("index", 0)))
        analysis = dict(controller._temporal_result)
        analysis.setdefault("first_offset", 0.)
        analysis.setdefault("cuts", [])
        review.bind_project_actions(
            lambda: self.export(review, "temporal", media, analysis),
            lambda: self.open(parent=review),
        )

    def bind_segmented(self, review, panel):
        base = review._base_break_plan
        analysis = {"current": base.current, "detected": base.detected,
                    "selected": sorted(base.selected), "overrides": base.cut_overrides,
                    "fill_modes": review._base_fill_modes}
        media = ((panel.video_path, panel.video_idx), (panel.dub_path, panel.dub_idx))
        review.bind_project_actions(
            lambda: self.export(review, "segmented", media, analysis),
            lambda: self.open(parent=review),
        )

    def _error(self, parent, error):
        detail = str(error)
        if isinstance(error, AnalysisProjectError):
            detail = {"invalid": text("invalid"), "version": batch_text("version"),
                      "source_destination": text("source_destination"), "too_large": text("too_large")}.get(detail, detail)
        QMessageBox.critical(parent, tr("popup_erro"), batch_text("error").format(error=detail))

    @staticmethod
    def _confirm(parent, title, message):
        yes, no = QMessageBox.StandardButton.Yes, QMessageBox.StandardButton.No
        return QMessageBox.question(parent, title, message, yes | no, no) == yes

    def export(self, review, engine, media, analysis):
        if review._review_running:
            return False
        path, _ = QFileDialog.getSaveFileName(review, text("save"), text("name"), batch_text("project_filter"))
        if not path:
            return False
        if Path(path).suffix.lower() != ".json":
            path += ".json"
            if Path(path).exists() and not self._confirm(
                    review, text("save"), batch_text("overwrite").format(path=path)):
                return False
        try:
            if hasattr(review, "_smart_reconcile"):
                review._smart_reconcile()
                review._smart_refresh_display()
            state = review.review_state()
            subtitles = {"reference": self.controller.guide_subtitle_tracks, "dubbing": self.controller.subtitle_tracks}
            save_project(path, engine, media, analysis, state, subtitles=subtitles)
            review.mark_review_saved(state)
        except (OSError, ValueError, TypeError) as error:
            self._error(review, error)
            return False
        review.set_status(text("saved"))
        return True

    def open(self, parent):
        controller = self.controller
        temporal = controller._temporal_point_dialog
        segmented = controller._segmented_panel
        if (controller._main_metadata_worker is not None or self.view.btn_cancel.isVisible()
                or (temporal is not None and temporal._review_running)
                or (segmented is not None and segmented._busy())):
            return
        path, _ = QFileDialog.getOpenFileName(parent, text("open"), "", batch_text("project_filter"))
        if not path:
            return
        try:
            document = load_project(path)
            sources = self._locate_sources(parent, path, document["files"])
            if sources is None:
                return
            subtitles = self._locate_subtitles(parent, path, document.get("subtitles", {}))
            if subtitles is None:
                return
            generation = controller._operation_generation
            metadata = inspect_media_with_progress(
                parent, tuple(sources[role] for role in ROLES), get_file_info,
                retained_workers=controller._main_metadata_retiring)
            if (metadata is None or generation != controller._operation_generation
                    or not isValid(parent)):
                return
            media, stream = self._probe_sources(sources, document["files"], metadata=metadata)
            media.update(guide_subtitle_tracks=subtitles["reference"], subtitle_tracks=subtitles["dubbing"])
            if (controller.guide_path or controller.dubbed_path) and not self._confirm(
                    parent, text("open"), text("replace")):
                return
            self._restore(document["state"], media, stream)
        except (OSError, ValueError, TypeError, IndexError, KeyError, RuntimeError) as error:
            if isValid(parent):
                self._error(parent, error)

    @staticmethod
    def _locate_sources(parent, project_path, files):
        sources = {}
        for role in ROLES:
            entry = files[role]
            path = find_media(project_path, entry)
            if path is None:
                name = media_name(entry["path"])
                path, _ = QFileDialog.getOpenFileName(
                    parent, text(role).format(name=name), str(Path(project_path).parent))
                if not path:
                    return None
                if not media_matches(path, entry):
                    raise AnalysisProjectError(text("different_media").format(name=name))
            sources[role] = path
        return sources

    @staticmethod
    def _locate_subtitles(parent, project_path, subtitle_entries):
        tracks = {role: [] for role in ROLES}
        for role in ROLES:
            for entry in subtitle_entries.get(role, ()):
                path = find_subtitle(project_path, entry)
                if path is None:
                    name = media_name(entry["path"])
                    path, _ = QFileDialog.getOpenFileName(
                        parent, text("locate_subtitle").format(name=name), str(Path(project_path).parent))
                    if not path:
                        return None
                    if not subtitle_matches(path, entry):
                        raise AnalysisProjectError(text("different_subtitle").format(name=name))
                tracks[role].append(SubtitleTrack(path, entry["category"], entry["language"], entry["title"]))
        return tracks

    @staticmethod
    def _probe_sources(sources, files, *, metadata=None):
        reference, dubbing = (sources[role] for role in ROLES)
        guide_index, dubbed_index = (files[role]["track"] for role in ROLES)
        if metadata is None:
            # Non-GUI helper calls (including regression fixtures) retain the API.
            metadata = (get_file_info(reference), get_file_info(dubbing))
        guide_metadata, dubbed_metadata = metadata
        guide_duration, fps, probe, guide_streams = guide_metadata
        dubbed_duration, _, _, dubbed_streams = dubbed_metadata
        for path, index, duration, streams in (
                (reference, guide_index, guide_duration, guide_streams),
                (dubbing, dubbed_index, dubbed_duration, dubbed_streams)):
            if not duration or duration <= 0 or index >= len(streams):
                raise AnalysisProjectError(text("missing_track").format(name=media_name(path)))
        stream = dubbed_streams[dubbed_index]
        audio_info = {**stream, "index": dubbed_index, "codec_name": stream.get("codec_name", "ac3"),
                      "sample_rate": stream.get("sample_rate", "48000"), "channels": stream.get("channels", 2),
                      "bitrate": normalize_audio_props(stream).get("bit_rate")}
        has_video = any(track.get("codec_type") == "video" for track in probe.get("streams", []))
        media = {"guide_path": reference, "guide_audio_idx": guide_index, "guide_dur": guide_duration,
                 "guide_fps": fps or 0., "guide_has_video": has_video,
                 "dubbed_path": dubbing, "dubbed_dur": dubbed_duration, "audio_info": audio_info,
                 "subtitle_tracks": [], "guide_subtitle_tracks": [],
                 "_guide_metadata": guide_metadata, "_dubbed_metadata": dubbed_metadata,
                 "_auxiliary_selection": -1, "_auxiliary_reference": None}
        return media, stream

    def _restore(self, state, media, stream):
        controller = self.controller
        engine, analysis = state["engine"], state["analysis"]
        previous = {key: getattr(controller, key) for key in (*media, "_temporal_result")}
        window = None
        try:
            # Construtores e validadores usam a sessão. A revisão antiga fica
            # aberta até o candidato concluir a validação.
            vars(controller).update(media)
            if engine == "temporal":
                for key in ("conf_alta", "conf_media", "conf_baixa", "conf_indeterminada"):
                    if any(analysis.get("confidence") == language.get(key) for language in TRADUCOES.values()):
                        analysis = {**analysis, "confidence": tr(key)}
                        break
                controller._temporal_result = analysis
                window = controller._build_temporal_point_selection()
                window.restore_review_state(state["review"])
                window._reset_review_history()
            else:
                plan, fills = segmented_base(analysis)
                window = controller._build_segmented_window(stream)
                panel = window.backend
                panel.analysis, panel._detected_analysis = plan.current, plan.detected
                panel._selected_ops, panel._cut_overrides, panel._fill_modes = plan.selected, plan.cut_overrides, fills
                window._create_review(state["review"])
                window._prepare_for_show()
        except Exception:
            if window is not None:
                window.reject()
                window.deleteLater()
            raise
        finally:
            vars(controller).update(previous)
        controller._install_analysis_project_media(media)
        if engine == "temporal":
            controller._temporal_result = analysis
            controller._show_temporal_point_selection(window)
        else:
            controller._bind_segmented_window(window, analyzing=False)
            window.show()
            window.raise_()
            window.activateWindow()
