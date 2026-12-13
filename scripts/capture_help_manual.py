"""Captura e anota a interface real com mídia local de demonstração."""

import argparse
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch
import wave

import numpy as np
from PySide6.QtCore import QPoint, QPointF, QRect, QRectF, QSettings, Qt, QTimer
from PySide6.QtGui import QColor, QFont, QFontDatabase, QImage, QImageWriter, QPainter, QPen
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QToolButton

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from controllers.features.temporal_sync_controller import TemporalSyncMixin
from controllers.main_controller import MainController
from ui.components import TrackSelectionDialog
from ui.dialogs.audio_sync import AudioSyncOffsetDialog
from ui.dialogs.keyboard_shortcuts import KeyboardShortcutsDialog
from ui.dialogs.segmented_analysis_dialog import SegmentedAnalysisDialog
from ui.dialogs.temporal_analysis_window import UnifiedTemporalPointDialog
from ui.dialogs.temporal_audio_preview import TemporalVideoRefinementDialog
from ui.main_window import MainWindow
from ui.widgets.tooltips import show_preview_tooltip
from utils.translations import set_idioma


def make_media(folder):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("FFmpeg precisa estar disponível no PATH.")
    rate = 16_000
    t = np.arange(40 * rate) / rate
    envelopes = (0.15 + 0.85 * np.sin(2 * np.pi * 0.63 * t) ** 8
                 + 0.5 * np.sin(2 * np.pi * 0.37 * t) ** 12)
    signal = envelopes * (0.46 * np.sin(2 * np.pi * 175 * t)
                          + 0.22 * np.sin(2 * np.pi * 311 * t + 2 * np.sin(t * 5)))
    pcm = (np.clip(signal, -1, 1) * 28_000).astype("<i2")
    original = folder / "original.wav"
    dubbed = folder / "dublagem.wav"
    for file, samples in ((original, pcm), (dubbed, np.roll(pcm, rate // 6))):
        with wave.open(str(file), "wb") as stream:
            stream.setparams((1, 2, rate, 0, "NONE", "not compressed"))
            stream.writeframes(samples.tobytes())
    reference = folder / "referencia.mkv"
    subprocess.run([
        ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
        "color=c=0x273c59:s=640x360:r=12:d=40,"
        "drawgrid=w=48:h=48:t=1:c=0x627d98@0.4,"
        "drawbox=x=190:y=126:w=260:h=108:c=0x1e93b6@0.9:t=fill,"
        "drawbox=x=215:y=153:w=210:h=54:c=0x79cde3@0.9:t=2",
        "-i", str(original), "-c:v", "mpeg4", "-q:v", "6", "-c:a", "pcm_s16le",
        str(reference),
    ], check=True)
    return reference, dubbed


def open_review(engine, parent, reference, dubbed):
    if engine == "segmented":
        analysis = {
            "dur": 40., "dur_dub": 40., "inicio_ref": 0.,
            "ops": [(13.2, .8), (27.2, -.6)],
            "trechos": [
                {"nivel": 0., "pts": [(2., 0.), (5., 0.), (9., 0.)]},
                {"nivel": .8, "pts": [(16., .8), (20., .8), (24., .8)],
                 "quebra_detectada": 13.4, "erro_ms": 12.},
                {"nivel": .2, "pts": [(30., .2), (35., .2), (38., .2)],
                 "quebra_detectada": 28., "conferir": [{"t": 34.}]},
            ],
        }
        window = SegmentedAnalysisDialog(
            parent, str(reference), 0, 40., str(dubbed), 0, 40.,
            {"sample_rate": 16_000, "channels": 1}, reference_fps=12.)
        window.backend.analysis = window.backend._detected_analysis = analysis
        window.backend._selected_ops = {0, 1}
        window.show_result()
        return window, window.review

    transitions = [{"time": 13.2, "cut": 13.2, "jump": .8},
                   {"time": 28., "cut": 27.2, "jump": -.6}]
    controller = TemporalSyncMixin()
    result = {"ok": True, "transitions": transitions, "confidence": "Alta",
              "first_offset": 0., "cuts_ok": True, "cuts": [13.2, 27.2],
              "anchors": [
                  {"t": time, "offset": level, "good": True, "inlier": True}
                  for time, level in [(1., -.01), (4., .01), (9., 0.), (12., -.02),
                                      (15., .79), (20., .81), (25., .8),
                                      (29., .2), (33., .19), (39., .21)]
              ]}
    controller._temporal_result = result
    controller.audio_info = {"index": 0, "sample_rate": 16_000}
    controller.dubbed_path = str(dubbed)
    controller.dubbed_dur = 40.
    controller.guide_dur = 40.
    review = UnifiedTemporalPointDialog(
        transitions, 40., parent, file_path=str(reference), audio_index=0,
        point_context=controller._temporal_video_point_context,
        validate_cut=lambda window, row, cut: controller._temporal_video_cut_error(
            controller._temporal_video_point_context(window, row), cut),
        dubbed_path=str(dubbed), preview_class=TemporalVideoRefinementDialog,
        guide_dur=40., allow_manual_jump=True)
    review._break_initial_offset = lambda: controller._review_initial_offset(result, review.get_selected())
    review._break_waveform_plan_provider = lambda **draft: controller._temporal_audio_preview_plan(review, **draft)
    review.preview.set_audio_preview_plan(lambda: controller._temporal_audio_preview_plan(review), review,
                                         initial_offset=0.)
    review.attach_analysis(result)
    review.configure_sync_menu(True, lambda: None)
    review.bind_project_actions(lambda: None, lambda: None)
    return review, review


def widget_rect(root, widget):
    return QRect(root.mapFromGlobal(widget.mapToGlobal(QPoint())), widget.size())


def wait_for_peaks(preview):
    lanes = preview.dual_waveform.lanes
    preview.prepare_initial_waveform()
    deadline = monotonic() + 12
    while monotonic() < deadline:
        if all(lane.waveform._visible_chunks() or lane.waveform._visible_peak_detail()
               for lane in lanes):
            return
        QTest.qWait(60)
        sleep(.02)
    errors = [lane.errors for lane in lanes]
    raise RuntimeError(f"As waveforms de demonstração não terminaram de carregar. {errors}")


def save_capture(output, name, root, marks=(), regions=()):
    bounds = QRect()
    targets = []
    for widget, area in marks:
        rect = widget_rect(root, widget)
        area = area.translated(rect.topLeft()) if area else rect
        targets.append(area)
        bounds = bounds.united(area)
    for region in regions:
        if isinstance(region, tuple):
            widget, rect = region
            area = rect.translated(widget_rect(root, widget).topLeft())
        else:
            area = widget_rect(root, region)
        bounds = bounds.united(area)
    bounds = bounds.adjusted(-12, -12, 12, 12).intersected(root.rect())
    source = root.grab(bounds).toImage()
    ratio = source.devicePixelRatio()
    source.setDevicePixelRatio(1)
    margin = 14
    physical_margin = round(margin * ratio)
    image = QImage(source.width() + 2 * physical_margin, source.height() + 2 * physical_margin,
                   QImage.Format.Format_RGB32)
    image.fill(QColor("#142737"))
    painter = QPainter(image)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    painter.drawImage(physical_margin, physical_margin, source)
    painter.scale(ratio, ratio)
    painter.setPen(QPen(QColor("#506275"), 1))
    painter.drawRect(QRectF(margin - 1, margin - 1, source.width() / ratio + 1,
                            source.height() / ratio + 1))
    painter.setFont(QFont("Segoe UI", 10, QFont.Weight.Bold))
    for index, target in enumerate(targets, 1):
        target = target.translated(margin - bounds.x(), margin - bounds.y())
        painter.setPen(QPen(QColor("#53c5f0"), 2))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(target.adjusted(-1, -1, 1, 1), 4, 4)
        center = QPoint(max(12, target.left() - 6), max(12, target.top() - 6))
        painter.setPen(QPen(QColor("#a6e8ff"), 1))
        painter.setBrush(QColor("#125681"))
        painter.drawEllipse(center, 10, 10)
        painter.setPen(QColor("#ffffff"))
        painter.drawText(QRect(center.x() - 10, center.y() - 10, 20, 20),
                         Qt.AlignmentFlag.AlignCenter, str(index))
    painter.end()
    _save_png(output, name, image)


def _save_png(output, name, image):
    file = output / f"{name}.png"
    writer = QImageWriter(str(file), b"png")
    writer.setQuality(0)
    if not writer.write(image):
        raise OSError(writer.errorString())
    print(f"{file.name} - {image.width()} x {image.height()} - {file.stat().st_size} bytes")


def sync_offset_diagrams(output):
    """Ilustra defasagens observadas em uma escala comum, sem depender de mídia."""
    traces = (
        ("#58dc89", ((0, 200), (10, 200))),
        ("#65b6ff", ((0, 0), (10, 300))),
        ("#ff7b81", ((0, 0), (3, 0), (3, 250), (7, 250), (7, -150), (10, -150))),
    )
    labels = {
        "pt-br": ("Defasagem (ms)", "Tempo (min)", "Começo", "Final",
                  ("Defasagem constante", "Deriva de velocidade", "Defasagem intermitente")),
        "en": ("Offset (ms)", "Time (min)", "Start", "End",
               ("Constant offset", "Speed drift", "Intermittent offset")),
    }
    title_font = QFont("Segoe UI")
    title_font.setPixelSize(23)
    title_font.setWeight(QFont.Weight.DemiBold)
    axis_font = QFont("Segoe UI")
    axis_font.setPixelSize(19)
    center = Qt.AlignmentFlag.AlignCenter
    axis = QPen(QColor("#43546a"), 1)
    zero = QPen(QColor("#91a3b8"), 1.5, Qt.PenStyle.DashLine)
    text_color = QColor("#e4effb")
    axis_text = QColor("#c5d3e4")
    for locale, (offset_label, time_label, start, end, titles) in labels.items():
        image = QImage(2016, 648, QImage.Format.Format_RGB32)
        image.fill(QColor("#101826"))
        with QPainter(image) as painter:
            painter.scale(2, 2)
            painter.setRenderHint(QPainter.RenderHint.Antialiasing)
            painter.setPen(axis_text)
            painter.setFont(axis_font)
            painter.drawText(QRectF(24, 14, 260, 26), Qt.AlignmentFlag.AlignVCenter, offset_label)
            painter.drawText(QRectF(0, 294, 1008, 25), center, time_label)

            for index, (title, (color, points)) in enumerate(zip(titles, traces)):
                panel_left = 24 + 326 * index
                plot = QRectF(panel_left + 50, 91, 240, 157)

                def point(minutes, offset):
                    return QPointF(plot.left() + minutes / 10 * plot.width(),
                                   plot.center().y() - offset / 600 * plot.height())

                painter.setPen(text_color)
                painter.setFont(title_font)
                painter.drawText(QRectF(panel_left, 45, 308, 33), center, title)
                painter.setPen(axis)
                painter.drawLine(plot.topLeft(), plot.bottomLeft())
                painter.drawLine(plot.bottomLeft(), plot.bottomRight())
                painter.setPen(zero)
                painter.drawLine(point(0, 0), point(10, 0))
                painter.setPen(axis_text)
                painter.setFont(axis_font)
                for offset, label in ((300, "+300"), (0, "0"), (-300, "-300")):
                    painter.drawText(QRectF(panel_left - 4, point(0, offset).y() - 12, 48, 24),
                                     Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, label)
                middle_ticks = ((3, "3"), (7, "7")) if index == 2 else ((5, "5"),)
                for minutes, label in ((0, start), *middle_ticks, (10, end)):
                    painter.drawText(QRectF(point(minutes, 0).x() - 47, plot.bottom() + 9, 94, 25), center, label)

                painter.setPen(QPen(QColor(color), 3.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawPolyline([point(minutes, offset) for minutes, offset in points])

        _save_png(output, f"sync-offsets-{locale}", image)


def capture_combo(output, name, control):
    control.window().activateWindow()
    QApplication.processEvents()
    control.showPopup()
    view = control.view()
    try:
        if view.isVisible():
            save_capture(output, name, view, regions=[view])
        else:
            save_capture(output, name, control.window(), regions=[control])
    finally:
        control.hidePopup()


def capture_menu(output, name, button, menu):
    menu.popup(button.mapToGlobal(QPoint(0, button.height())))
    try:
        if not menu.isVisible():
            raise RuntimeError(f"Menu indisponível para captura: {name}")
        save_capture(output, name, menu, regions=[menu])
    finally:
        menu.hide()


def player_details(output, review):
    preview = review.preview
    upper, lower = (lane.waveform for lane in preview.dual_waveform.lanes)
    save_capture(output, "time-controls", review,
                 regions=[preview.time_edit, preview.selection_mode])
    preview.selection_mode.setCurrentIndex(1)
    capture_combo(output, "time-mode", preview.selection_mode)
    preview.selection_mode.setCurrentIndex(0)
    capture_combo(output, "audio-source", preview.audio_source)
    save_capture(output, "level-and-volume", review, regions=[preview.volume])
    save_capture(output, "frame-steps", review, regions=[
        preview.btn_previous, preview.btn_next, preview.jump_buttons[-1], preview.jump_buttons[1]])
    preview.btn_pause_magnet.setChecked(True)
    save_capture(output, "pause-magnet", review, regions=[preview.btn_pause_magnet])
    preview.btn_pause_magnet.setChecked(False)
    preview.btn_loop.setChecked(True)
    y = round(upper._plot_rect().center().y())
    start = QPoint(round(upper._x_at(14.)), y)
    end = QPoint(round(upper._x_at(17.)), y)
    QTest.mousePress(upper, Qt.MouseButton.LeftButton, pos=start)
    QTest.mouseMove(upper, end)
    QTest.mouseRelease(upper, Qt.MouseButton.LeftButton, pos=end)
    QTest.qWait(180)
    if not preview._loop_bounds():
        raise RuntimeError("O intervalo de Loop não foi selecionado.")
    area = QRect(start.x() - 40, 0, end.x() - start.x() + 80, upper.height())
    save_capture(output, "loop-range", review, regions=[(upper, area), (lower, area)])
    save_capture(output, "loop-button", review,
                 regions=[preview.btn_play, preview.btn_loop])
    control = preview.btn_loop
    position = control.mapToGlobal(control.rect().center())
    show_preview_tooltip(position, control.toolTip(), control, control.rect())
    tip = next((widget for widget in QApplication.topLevelWidgets()
                if widget.windowType() == Qt.WindowType.ToolTip and widget.isVisible()), None)
    if tip is not None:
        save_capture(output, "context-hint", tip, regions=[tip])
    preview.btn_loop.setChecked(False)
    preview.btn_zoom_in.click()
    QTest.qWait(220)
    needle = preview.dual_waveform.shared_needle
    if not needle.zoom_notice_text():
        raise RuntimeError("O indicador de zoom não apareceu.")
    frames = needle._zoom_notice_rects((upper.font(), lower.font()))
    center = frames[0].center().toPoint()
    indicator = QRect(center.x() - 125, round(frames[0].top()) - 18,
                      250, round(frames[1].bottom() - frames[0].top()) + 36)
    save_capture(output, "zoom-indicator", review, regions=[(needle, indicator)])


def waveform_captures(output, review, examples_only):
    preview = review.preview
    upper, lower = (lane.waveform for lane in preview.dual_waveform.lanes)
    preview.seek_to(16., mark_edited=False, follow_waveform=False)
    upper.set_visible_range(10., 21.)
    wait_for_peaks(preview)
    playhead = round(upper._x_at(16.))
    def watermark(waveform, width):
        plot = waveform._plot_rect()
        return QRect(round(plot.center().x() + .18 * plot.width() - width / 2),
                     round(plot.top() + .78 * plot.height() - 12), width, 24)
    save_capture(output, "waveforms", review, [
        (upper, watermark(upper, 150)), (lower, watermark(lower, 180)),
        (upper, QRect(playhead - 7, 10, 14, 32)), (preview.btn_zoom_in, None),
        (preview.btn_zoom_out, None),
    ], [upper, lower])

    review.btn_move_audio.click()
    review._set_audio_move_value(review._move_targets(0)[0], -650)
    QTest.qWait(900)
    wait_for_peaks(preview)
    plot = lower._plot_rect()
    save_capture(output, "move-audio", review, [
        (review.btn_move_audio, None),
        (lower, QRect(round(lower._x_at(16.)), round(plot.center().y()) - 25,
                      round(lower._x_at(18.5) - lower._x_at(16.)), 50)),
    ], [lower])
    if not examples_only:
        save_capture(output, "initial-interval", review,
                     regions=[review.btn_initial_audio_move, review.btn_initial_smart_sync])
        review.btn_initial_audio_move.click()
        QTest.qWait(65)
        if review._initial_move_editor.isVisible():
            save_capture(output, "move-editor", review, regions=[review._initial_move_editor])
            QTest.keyClick(review._initial_move_editor, Qt.Key.Key_Escape)
    review.btn_review_undo.click()
    review.btn_move_audio.click()
    if examples_only:
        return

    upper.set_visible_range(10., 30.)
    wait_for_peaks(preview)
    first = lower._splices[0]
    left = round(lower._x_at(first.time))
    right = round(lower._x_at(first.end))
    save_capture(output, "red-block", review, [
        (lower, QRect(left - 6, round(plot.top()), 14, 18)),
        (lower, QRect(right - 7, round(plot.top()) + 22, 14, 35)),
    ], [lower])
    save_capture(output, "player", review, [
        (preview.btn_play, None), (preview.timeline, None), (preview.btn_loop, None),
    ], [preview.timeline])
    save_capture(output, "waveform-gain", review,
                 regions=[*preview.dual_waveform.gain_sliders, preview.dual_waveform.gain_icon])
    save_capture(output, "negative-checkpoint", review, regions=[
        (lower, QRect(round(lower._x_at(lower._splices[1].time)) - 110, 0, 220, lower.height()))
    ])
    player_details(output, review)

    def capture_dialog():
        active = QApplication.activeModalWidget()
        if isinstance(active, QDialog):
            save_capture(output, "insert-break", active, [], [active])
            active.reject()

    preview.seek_to(18.)
    QTest.qWait(180)
    QTimer.singleShot(120, capture_dialog)
    review.preview.btn_use.click()


def table_captures(output, review, examples_only):
    table = review.table
    header = table.horizontalHeader()
    columns = [5, 2, table.property("correctionColumn"), table.property("synchronyColumn")]
    review.preview.show_waveform.setChecked(False)
    QTest.qWait(200)
    scrollbar = review.workspace_scroll.verticalScrollBar()
    scrollbar.setValue(scrollbar.maximum())
    QTest.qWait(150)
    table.horizontalScrollBar().setValue(0)
    if not examples_only:
        header.resizeSection(4, max(header.sectionSize(4), 112))
        sync_column = table.property("synchronyColumn")
        header.resizeSection(sync_column, max(header.sectionSize(sync_column), 154))
        QApplication.processEvents()
    areas = [(header.viewport(), QRect(header.sectionViewportPosition(column), 0,
                                      header.sectionSize(column), header.height()))
             for column in columns]
    save_capture(output, "checkpoints", review, areas, [table, review.btn_points])
    if not examples_only:
        left = header.sectionViewportPosition(5)
        right = header.sectionViewportPosition(0) + header.sectionSize(0)
        save_capture(output, "checkpoint-actions", review, regions=[
            (table, QRect(left, 0, right - left, table.height()))
        ])
        sync_column = table.property("synchronyColumn")
        if table.cellWidget(1, sync_column) is not None:
            save_capture(output, "segment-compare", review, regions=[
                (table, QRect(header.sectionViewportPosition(sync_column), 0,
                              header.sectionSize(sync_column), table.height()))
            ])
        column = table.property("correctionColumn")
        table.setCurrentCell(0, column)
        table.editItem(table.item(0, column))
        QTest.qWait(100)
        editor = review._table_highlight_delegate._value_editor
        if editor is None:
            raise RuntimeError("O editor da tabela não abriu.")
        save_capture(output, "checkpoint-editor", review, regions=[
            (table, QRect(max(0, header.sectionViewportPosition(column) - 135), 0,
                          345, table.height()))
        ])
        QTest.keyClick(editor, Qt.Key.Key_Escape)
        left = max(0, header.sectionViewportPosition(4) - 95)
        save_capture(output, "fill-controls", review, regions=[
            (table, QRect(left, 0, 95 + header.sectionSize(4), table.height()))
        ])
        fill = table.cellWidget(0, 4).findChild(QToolButton)
        capture_menu(output, "fill-row-menu", fill, fill._fill_menu)
        capture_menu(output, "restore-segmented", review.compact_restore,
                     review.compact_restore.menu())
        review._remove_break(1)
        save_capture(output, "restore-correction", review, regions=[review.btn_restore_correction])
        review.btn_restore_correction.click()
        smart_column = table.property("smartSyncColumn")
        wand = table.cellWidget(0, smart_column).findChild(QToolButton)
        save_capture(output, "smartsync-row", review, regions=[
            (table, QRect(max(0, header.sectionViewportPosition(smart_column) - 110), 0,
                          230, table.height()))
        ])
        wand.click()
        QTest.qWait(90)
        if review._smart_worker is not None:
            save_capture(output, "smartsync-running", review, regions=[wand])
            review._cancel_smart_sync()
        button = review.segmented_analysis.button
        button.click()
        QTest.qWait(140)
        chart = review.segmented_chart
        save_capture(output, "segmented-chart", chart, [], [chart])


def temporal_table_captures(output, review):
    table = review.table
    header = table.horizontalHeader()
    review.preview.show_waveform.setChecked(False)
    QTest.qWait(150)
    bar = review.workspace_scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    QTest.qWait(100)
    table.horizontalScrollBar().setValue(0)
    correction = header.sectionViewportPosition(table.property("correctionColumn"))
    loop = header.sectionViewportPosition(4)
    left = max(0, min(correction, loop) - 125)
    right = max(correction, loop) + 145
    save_capture(output, "temporal-loop", review,
                 regions=[(table, QRect(left, 0, right - left, table.height()))])
    review.compact_analysis.button.click()
    QTest.qWait(160)
    bar.setValue(bar.maximum())
    QTest.qWait(80)
    save_capture(output, "temporal-chart", review, regions=[review.analysis_panel])
    review.compact_analysis.button.click()
    review.preview.show_waveform.setChecked(True)


def footer_captures(output, review):
    save_capture(output, "review-footer", review, [
        (review.btn_project, None), (review.compact_restore, None),
        (review.btn_review_undo, None), (review.btn_review_redo, None),
        (review.btn_ok, None),
    ], [review.footer_scroll])
    for name, button in (("project-menu", review.btn_project), ("synchronize-menu", review.btn_ok),
                         ("restore-temporal", review.compact_restore)):
        capture_menu(output, name, button, button.menu())


def settings_captures(output, window):
    window.resize(1050, 740)
    window.show()
    QTest.qWait(120)
    save_capture(output, "source-cards", window,
                 regions=[window.card_guide, window.card_dubbed])
    picker = TrackSelectionDialog([
        {"index": 1, "codec_name": "pcm_s16le", "channels": 2,
         "tags": {"language": "por", "title": "Dublagem"}},
        {"index": 2, "codec_name": "pcm_s16le", "channels": 2,
         "tags": {"language": "eng", "title": "Original"}},
    ], window)
    picker.table.selectRow(0)
    picker.show()
    QTest.qWait(100)
    save_capture(output, "track-selection", picker, regions=[picker])
    picker.close()
    window.tabs.setCurrentWidget(window.tab_config)
    page = window.settings_page
    card = page.temporal.parentWidget()
    page.scroll.ensureWidgetVisible(card, 5, 5)
    QTest.qWait(150)
    save_capture(output, "analysis-limits", window,
                 regions=[(card, QRect(0, 0, min(570, card.width()), card.height()))])
    dialog = KeyboardShortcutsDialog(window)
    dialog.show()
    QTest.qWait(160)
    try:
        save_capture(output, "keyboard-shortcuts", dialog, regions=[dialog])
    finally:
        dialog.close()
    window.tabs.setCurrentWidget(window.tab_sync)
    window.hide()
    window.resize(1380, 780)


def application_captures(output, window, reference, dubbed):
    folder = reference.parent
    subtitles = folder / "Exemplo S01E01.srt"
    subtitles.write_text("1\n00:00:03,000 --> 00:00:05,000\nTrecho de demonstração.\n", encoding="utf-8")
    video = folder / "Exemplo S01E01.mkv"
    dub = folder / "Exemplo S01E01.mka"
    shutil.copyfile(reference, video)
    subprocess.run([
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-i", str(dubbed),
        "-i", str(reference), "-i", str(subtitles), "-map", "0:a", "-map", "1:a", "-map", "2:s",
        "-metadata:s:a:0", "language=por", "-metadata:s:a:1", "language=eng",
        "-metadata:s:s:0", "language=por", "-c", "copy", str(dub),
    ], check=True)

    controller = window.controller
    window.resize(1180, 680)
    window.show()
    window.tabs.setCurrentWidget(window.tab_sync)
    def select_dub_track():
        dialog = QApplication.activeModalWidget()
        if isinstance(dialog, TrackSelectionDialog):
            dialog.table.selectRow(0)
            dialog.accept()

    selector = QTimer(window)
    selector.timeout.connect(select_dub_track)
    selector.start(30)
    try:
        controller.handle_guide_dropped(str(video))
        controller.handle_dubbed_dropped(str(dub), [str(subtitles)])
        deadline = monotonic() + 20
        while controller._main_metadata_worker is not None or controller._main_metadata_pending:
            if monotonic() >= deadline:
                raise RuntimeError("A inspeção das mídias de demonstração não terminou.")
            QTest.qWait(30)
    finally:
        selector.stop()
    if controller.guide_path != str(video) or controller.dubbed_path != str(dub):
        raise RuntimeError("Falha ao carregar as mídias de demonstração no Sincronizador.")
    window.auxiliary_audio.checkbox.setChecked(True)
    QTest.qWait(150)
    save_capture(output, "app-synchronizer", window, regions=[window.title_label],
                 marks=[(window.tabs.tabBar(), None), (window.card_guide, None),
                        (window.card_dubbed, None), (window.result_label, None),
                        (window.btn_analyze, None), (controller.btn_temporal, None),
                        (controller.btn_segmented, None)])
    auxiliary = window.auxiliary_audio
    save_capture(output, "app-auxiliary", window,
                 marks=[(auxiliary.checkbox, None), (auxiliary.choice, None), (auxiliary.status, None)],
                 regions=[window.card_dubbed])
    # A dublagem de demonstração foi atrasada em 1/6 s por make_media.
    controller._finalizar_analise_completa({"speed_factor": 1.0, "diff_percent": 0.0, "offset": -0.167})
    QTest.qWait(100)
    save_capture(output, "app-analysis-result", window,
                 marks=[(window.result_label, None), (controller.btn_sync_audio, None), (controller.btn_mux, None)])
    with_audio = AudioSyncOffsetDialog(-167, str(dub), window)
    with_audio.show()
    QTest.qWait(100)
    try:
        save_capture(output, "app-audio-offset", with_audio, marks=[(with_audio.edit, None)], regions=[with_audio])
    finally:
        with_audio.close()

    batch = window.tab_batch
    window.tabs.setCurrentWidget(batch)
    batch._set_reference_files([str(video)])
    batch._set_dubbed_files([str(dub), str(subtitles)])
    QTest.qWait(150)
    save_capture(output, "app-batch", batch,
                 marks=[(batch.card_references, None), (batch.card_dubbings, None),
                        (batch.pairing_table, QRect(0, 0, batch.pairing_table.width(), 90)),
                        (batch.btn_open_project, None), (batch.btn_save_project, None),
                        (batch.btn_export_report, None), (batch.btn_analyze_sync, None)])
    capture_menu(output, "app-batch-menu", batch.pairing_table, batch._create_context_menu())

    extraction = window.tab_extract
    window.tabs.setCurrentWidget(extraction)
    extraction._add_paths([str(dub), str(video)])
    deadline = monotonic() + 20
    while controller.extraction_controller._inspection_workers:
        if monotonic() >= deadline:
            raise RuntimeError("A inspeção da aba Extrair não terminou.")
        QTest.qWait(30)
    if extraction.tree.topLevelItemCount() != 2 or not extraction.tree.topLevelItem(0).childCount():
        raise RuntimeError("A aba Extrair não apresentou as trilhas de demonstração.")
    extraction.tree.expandAll()
    extraction.btn_preferred_language.click()
    QTest.qWait(120)
    save_capture(output, "app-extraction", extraction,
                 marks=[(extraction.btn_toggle_all, None), (extraction.btn_preferred_language, None),
                        (extraction.tree, QRect(0, 0, extraction.tree.width(), 210)), (extraction.btn_extract, None)])
    capture_menu(output, "app-extraction-menu", extraction.btn_toggle_all,
                 extraction._create_context_menu(extraction.tree.topLevelItem(0)))

    window.tabs.setCurrentWidget(window.tab_config)
    page = window.settings_page
    page.scroll.verticalScrollBar().setValue(0)
    QTest.qWait(100)
    extraction_card = page.track_language.parentWidget()
    save_capture(output, "app-settings", window,
                 marks=[(page.theme_buttons["escuro"][0].parentWidget(), None),
                        (page.source.parentWidget(), None),
                        (extraction_card, QRect(0, 0, extraction_card.width(), 202))])
    window.tabs.setCurrentWidget(window.tab_log)
    QTest.qWait(100)
    save_capture(output, "app-log", window.tab_log,
                 marks=[(window.btn_open_synclog_folder, None), (window.btn_open_synclog, None)],
                 regions=[window.log_text])
    window.tabs.setCurrentWidget(window.tab_lipsync)
    window.resize(950, 870)
    QTest.qWait(80)
    save_capture(output, "app-lipsync", window.lipsync_text, regions=[window.lipsync_text])
    window.tabs.setCurrentWidget(window.tab_sync)
    controller._synclog_flush_timer.stop()
    controller._synclog_cleanup_timer.stop()


def speed_report_capture(output, parent, reference, dubbed):
    window = SegmentedAnalysisDialog(
        parent, str(reference), 0, 40., str(dubbed), 0, 40.,
        {"sample_rate": 16_000, "channels": 1}, reference_fps=24.)
    panel = window.backend
    panel.analysis = {
        "dur": 40., "trechos": [{"nivel": 0., "pts": [(0., 0.), (40., -.04)]}],
        "ops": [], "diagnostico": {"requires_speed_correction": True, "speed_factor": 1.001},
    }
    try:
        window.show_result()
        QTest.qWait(180)
        report, chart = panel.report_scroll, panel.speed_chart
        height = widget_rect(report, chart).bottom() + 1
        save_capture(output, "speed-report", window,
                     regions=[(report, QRect(0, 0, report.width(), height))])
    finally:
        window.reject()


def output_mode_capture(output, parent):
    captured = []

    def capture():
        dialog = QApplication.activeModalWidget()
        if dialog is not None:
            try:
                save_capture(output, "output-mode", dialog, regions=[dialog])
                captured.append(True)
            finally:
                dialog.reject()

    QTimer.singleShot(120, capture)
    parent.controller._choose_temporal_output_mode()
    if not captured:
        raise RuntimeError("O diálogo de modo de saída não foi capturado.")



def capture_analysis_review(output, parent, reference, dubbed, engine, capture, examples_only):
    window, review = open_review(engine, parent, reference, dubbed)
    window.show()
    window.resize(1380, 780)
    QTest.qWait(600)
    try:
        capture(output, review, examples_only)
        if engine == "temporal" and not examples_only:
            footer_captures(output, review)
            temporal_table_captures(output, review)
    finally:
        window.reject()
        QTest.qWait(200)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--examples-only", action="store_true")
    modes.add_argument("--application-only", action="store_true", help="Captura apenas a janela principal e seus controles.")
    modes.add_argument("--offsets-only", action="store_true", help="Gera apenas os gráficos de defasagem.")
    parser.add_argument("--output", type=Path, default=ROOT / "manual" / "images")
    args = parser.parse_args()
    output = args.output
    output.mkdir(parents=True, exist_ok=True)
    app = QApplication.instance() or QApplication([])
    app.setQuitOnLastWindowClosed(False)
    fonts = Path("C:/Windows/Fonts")
    for name in ("segoeui.ttf", "segoeuib.ttf"):
        if (fonts / name).is_file():
            QFontDatabase.addApplicationFont(str(fonts / name))
    app.setFont(QFont("Segoe UI", 10))
    if not (args.application_only or args.examples_only):
        sync_offset_diagrams(output)
    if args.offsets_only:
        return
    with TemporaryDirectory(prefix="dublasync-manual-") as work:
        folder = Path(work)
        reference, dubbed = make_media(folder)
        settings = QSettings(str(folder / "capture.ini"), QSettings.Format.IniFormat)
        with (patch("utils.translations.QSettings", return_value=settings),
              patch("ui.main_window.QSettings", return_value=settings),
              patch("ui.styles.QSettings", return_value=settings),
              patch("ui.widgets.tooltips.QSettings", return_value=settings),
              patch("utils.shortcut_manager.QSettings", return_value=settings),
              patch("controllers.features.temporal_sync_controller.QSettings", return_value=settings),
              patch("ui.dialogs.video_refinement.QSettings", return_value=settings),
              patch("ui.widgets.fitting_table_columns.QSettings", return_value=settings),
              patch("utils.app_paths.app_data_directory", return_value=folder),
              patch("workers.waveform_peak_cache.app_data_directory", return_value=folder)):
            set_idioma("pt")
            parent = MainWindow()
            parent.aplicar_tema_escuro()
            parent.resize(1380, 780)
            if not args.examples_only:
                MainController(parent)
            if args.application_only:
                application_captures(output, parent, reference, dubbed)
                parent.close()
                return
            if not args.examples_only:
                settings_captures(output, parent)
            for engine, capture in (("temporal", waveform_captures),
                                    ("segmented", table_captures)):
                capture_analysis_review(output, parent, reference, dubbed, engine, capture, args.examples_only)
            if not args.examples_only:
                speed_report_capture(output, parent, reference, dubbed)
                output_mode_capture(output, parent)
                application_captures(output, parent, reference, dubbed)
            parent.close()


if __name__ == "__main__":
    main()
