"""Integração do catálogo de atalhos com os controles de análise existentes."""
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QToolButton
from utils.shortcut_manager import ShortcutManager


def install_preview_shortcuts(preview):
    manager = ShortcutManager(preview)
    preview._keyboard_shortcuts = manager
    for ident, button in (
        ('play', preview.btn_play), ('loop', preview.btn_loop),
        ('magnet', preview.btn_pause_magnet), ('previous', preview.btn_previous),
        ('next', preview.btn_next), ('back', preview.jump_buttons[-1]),
        ('forward', preview.jump_buttons[1]), ('fullscreen', preview.btn_fullscreen),
        ('zoom_in', preview.btn_zoom_in), ('zoom_out', preview.btn_zoom_out),
        ('waves', preview.show_waveform),
    ):
        manager.button(ident, button, extra=lambda: not preview._closed)
    def ready():
        return not preview._closed and preview.isEnabled() and not preview._time_edit_dirty
    def available(widget):
        return ready() and widget.isEnabled() and widget.isVisible()
    manager.bind('time', lambda: preview.time_edit.setFocus(Qt.FocusReason.ShortcutFocusReason),
                 lambda: available(preview.time_edit), preview.time_edit)
    manager.bind('mode', lambda: preview.selection_mode.setCurrentIndex(1-preview.selection_mode.currentIndex()),
                 lambda: available(preview.selection_mode), preview.selection_mode)
    manager.bind('zoom_reset', preview.waveform.reset_zoom,
                 lambda: available(preview.btn_zoom_in), preview.btn_zoom_in)
    manager.bind('start', lambda: preview.seek_to(0), lambda: available(preview.timeline))
    manager.bind('end', lambda: preview.seek_to(preview._duration), lambda: available(preview.timeline))
    # A prévia das análises tem índice 0 (original) e índice 2 (ajustada).
    # Nunca selecionar a antiga opção oculta de índice 1.
    def source_available(index):
        combo = preview.audio_source
        return (available(combo) and index < combo.count()
                and combo.model().item(index).isEnabled()
                and not combo.view().isRowHidden(index))
    def choose(index, *, preserve_transport=False):
        if source_available(index):
            switch = getattr(preview, "_switch_listening_audio", None)
            if preserve_transport and switch is not None:
                switch(index)
            else:
                preview.audio_source.setCurrentIndex(index)
            # Reutiliza o sinal emitido pela interação manual (preferência da faixa).
            preview.audio_source.activated.emit(index)
    manager.bind('original', lambda: choose(0), lambda: source_available(0), preview.audio_source)
    manager.bind('adjusted', lambda: choose(2), lambda: source_available(2), preview.audio_source)
    manager.bind('audio_switch', lambda: choose(0 if preview.audio_source.currentIndex()==2 else 2,
                                preserve_transport=True),
                 lambda: source_available(0) and source_available(2), preview.audio_source)
    def slider(ident, control, direction):
        manager.bind(ident, lambda: control.setValue(control.value()+direction*control.singleStep()),
                     lambda: available(control), control)
    slider('volume_up', preview.volume, 1)
    slider('volume_down', preview.volume, -1)
    def mute():
        control = preview.volume
        if control.value() > control.minimum():
            preview._shortcut_previous_volume = control.value()
            control.setValue(control.minimum())
        else:
            control.setValue(getattr(preview, '_shortcut_previous_volume', 80))
    manager.bind('mute', mute, lambda: available(preview.volume), preview.volume)
    for prefix, control in zip(('gain_top','gain_bottom'), preview.dual_waveform.gain_sliders):
        slider(prefix+'_up', control, 1)
        slider(prefix+'_down', control, -1)


def install_history_shortcuts(review):
    manager = ShortcutManager(review)
    review._review_shortcuts = manager
    manager.action('undo', review.action_review_undo)
    manager.action('redo', review.action_review_redo)
    manager.tip(review.btn_review_undo, 'undo')
    manager.tip(review.btn_review_redo, 'redo')
    return manager


def install_review_shortcuts(review):
    m = review._review_shortcuts
    def ready():
        return review._review_enabled and not review._review_running and not review.preview._closed
    def row():
        return review._active_row
    def valid():
        return ready() and 0 <= row() < review.table.rowCount() and review.table.isEnabled()
    def navigate(delta):
        review._cancel_table_seek()
        target = row()+delta
        review._activate_row(target, follow_waveform=False)
    for ident, delta in (('point_prev', -1), ('point_next', 1)):
        m.bind(ident, lambda d=delta: navigate(d),
               lambda d=delta: ready() and 0 <= row()+d < review.table.rowCount())
    def toggle():
        item = review.table.item(row(), 0)
        item.setCheckState(Qt.CheckState.Unchecked if item.checkState()==Qt.CheckState.Checked else Qt.CheckState.Checked)
    def selected():
        return valid() and any(index.row() == row() for index in review.table.selectedIndexes())
    m.bind('point_toggle', toggle, lambda: selected() and bool(review.table.item(row(),0).flags() & Qt.ItemFlag.ItemIsUserCheckable))
    m.bind('delete', lambda: review._remove_break(row()), selected)
    for button in review.table.findChildren(QToolButton, 'checkpointRemoveBreak'):
        m.tip(button, 'delete')
    m.button('insert', review.preview.btn_use, extra=ready)
    m.button('points', review.btn_points)
    m.button('move', review.btn_move_audio, extra=ready)
    # Os controles originais podem estar representados por itens de menu no layout fixo.
    for ident, button in (('restore', review.btn_restore_point), ('restore_all', review.btn_restore), ('all_toggle', review.btn_toggle_all)):
        m.button(ident, button, visible=False, extra=ready)
    review._analysis_help.configure_review(review)
    m.button('project', review.btn_project, menu=True)
    m.action('import', review.action_import_project, lambda: review.btn_project.isEnabled())
    m.action('export', review.action_export_project, lambda: review.btn_project.isEnabled())
    m.button('close', review.btn_cancel)
    if hasattr(review, '_restore_current_action'):
        m.menu_hint(review._restore_current_action, 'restore')
        m.menu_hint(review._restore_all_action, 'restore_all')
        m.menu_hint(review._toggle_all_action, 'all_toggle')


def install_sync_shortcuts(review, video, audio, cancel, refresh=None):
    m = review._review_shortcuts
    m.button('sync', review.btn_ok, menu=True)
    def allowed(action):
        if refresh is not None:
            refresh()
        return review.btn_ok.isEnabled() and action.isEnabled()
    m.action('sync_video', video, lambda: allowed(video))
    m.action('sync_audio', audio, lambda: allowed(audio))
    m.button('cancel', cancel)
    review._analysis_help.associate(cancel, "output.errors")


def install_segmented_shortcuts(review):
    m = review._review_shortcuts
    def ready():
        return review._review_enabled and not review._review_running
    def fill_button():
        row = review._active_row
        if not 0 <= row < review.table.rowCount():
            return None
        container = review.table.cellWidget(row,4)
        return container.findChild(QToolButton, 'checkpointFillMode') if container else None
    def can_fill():
        button = fill_button()
        return ready() and button is not None and button.isEnabled() and button.isVisible()
    m.bind('fill', lambda: fill_button()._open_fill_menu(), can_fill)
    for r in range(review.table.rowCount()):
        container = review.table.cellWidget(r, 4)
        if container is not None:
            button = container.findChild(QToolButton, 'checkpointFillMode')
            if button is not None:
                m.tip(button, 'fill')
    m.bind('fill_all', review.fill_header_button._open_fill_menu,
           lambda: ready() and review.fill_header_button.isEnabled() and review.fill_header_button.isVisible(),
           review.fill_header_button)
    m.button('restore_correction', review.btn_restore_correction, extra=ready)
    m.button('chart', review.segmented_analysis.button)
    review._analysis_help.associate(review.btn_restore_correction, "history.segmented-restore")
    review._analysis_help.associate(review.segmented_analysis.button, "results.segmented")
    review._analysis_help.associate(review.segmented_chart, "results.segmented")
