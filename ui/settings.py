"""Configurações dentro da janela, usando as ações e os validadores existentes."""

from pathlib import Path

from PySide6.QtCore import QEvent, QSignalBlocker, Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QCheckBox, QComboBox, QFrame, QGridLayout, QHBoxLayout,
    QLabel, QLineEdit, QPushButton, QRadioButton, QScrollArea, QSizePolicy,
    QVBoxLayout, QWidget,
)

from ui.dialogs.mpv_settings import MpvSettingsDialog
from ui.dialogs.temporal_analysis_dialogs import SegmentedThresholdDialog, TemporalThresholdDialog
from ui.styles import tema_cobalto_ativo
from ui.widgets.combo_option_delegate import ComboOptionHighlightDelegate
from ui.dialogs.storage_settings import StorageSettingsDialog
from ui.widgets.tooltips import refresh_tooltip_preference, set_tooltips_enabled, tooltips_enabled
from utils import ffmpeg_tools, mkvtoolnix_handler
from utils.mpv_texts import mpv_text
from utils.output_directory import configured_output_directory
from utils.settings_texts import settings_text as st
from utils.translations import IDIOMAS, get_idioma, tr
from utils.extraction_language import available_languages, configured_language, ietf_language_tag, save_language


class SettingsTab(QWidget):
    close_ready = Signal()

    def __init__(self, view, parent=None):
        super().__init__(parent)
        self.view = view
        self._columns = 0
        self._controller = None
        self._close_requested = False
        self._labels = []
        self._cards = []
        self._limits_saved = False
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        # QScrollArea normal: a aparência e o auto-ocultamento são compartilhados.
        self.scroll = QScrollArea()
        self.scroll.setObjectName("settingsScroll")
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.scroll.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.scroll.viewport().setCursor(Qt.CursorShape.ArrowCursor)
        self.scroll.viewport().installEventFilter(self)
        layout.addWidget(self.scroll)
        self.content = QWidget()
        self.content.setObjectName("settingsContent")
        self.content.setCursor(Qt.CursorShape.ArrowCursor)
        content_layout = QVBoxLayout(self.content)
        content_layout.setContentsMargins(18, 18, 18, 18)
        content_layout.setSpacing(16)
        self.subtitle = self._label("subtitle")
        self.subtitle.setObjectName("settingsSubtitle")
        content_layout.addWidget(self.subtitle)
        self.grid = QGridLayout()
        self.grid.setSpacing(16)
        content_layout.addLayout(self.grid)
        content_layout.addStretch()
        self._setup_appearance()
        self._setup_output()
        self._setup_extraction()
        self._setup_analysis()
        self._setup_player()
        self._setup_tools()
        self._setup_shortcuts()
        self._setup_storage()
        self._setup_restore()
        self.scroll.setWidget(self.content)
        self.view.theme_changed.connect(self.set_theme)
        self.view.idioma_changed.connect(self.retranslate)
        self._arrange_cards()
        self.retranslate()
        self.set_theme(self.view.is_dark)

    def _label(self, key, *, muted=False):
        label = QLabel(st(key))
        label.setCursor(Qt.CursorShape.ArrowCursor)
        label.setWordWrap(True)
        if muted:
            label.setObjectName("settingsHint")
        self._labels.append((label, key))
        return label

    def _card(self, title_key):
        frame = QFrame()
        frame.setObjectName("settingsCard")
        frame.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        layout = QVBoxLayout(frame)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(12)
        title = self._label(title_key)
        title.setObjectName("settingsCardTitle")
        layout.addWidget(title)
        self._cards.append(frame)
        return layout

    @staticmethod
    def _button(text=""):
        button = QPushButton(text)
        button.setMinimumHeight(34)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    @staticmethod
    def _sync_action(control, action):
        blocked = control.blockSignals(True)
        control.setChecked(action.isChecked())
        control.setEnabled(action.isEnabled())
        control.setToolTip(action.toolTip())
        if control.objectName() == "settingsTheme":
            font = control.font()
            if font.bold() != action.isChecked():
                font.setBold(action.isChecked())
                control.setFont(font)
        control.blockSignals(blocked)

    def _bind_check(self, control, action):
        control.clicked.connect(lambda _checked: action.trigger())
        action.changed.connect(lambda: self._sync_action(control, action))
        self._sync_action(control, action)

    @staticmethod
    def _path_field():
        field = QLineEdit()
        field.setReadOnly(True)
        field.setCursor(Qt.CursorShape.ArrowCursor)
        field.setMinimumWidth(0)
        field.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        field.setMinimumHeight(34)
        field.textChanged.connect(field.setToolTip)
        return field

    def _setup_appearance(self):
        layout = self._card("appearance")
        row = QHBoxLayout()
        row.addWidget(self._label("theme"))
        self.theme_group = QButtonGroup(self)
        self.theme_group.setExclusive(True)
        self.theme_buttons = {}
        for name, key, action in (("claro", "light", self.view.action_claro),
                                  ("escuro", "dark", self.view.action_escuro),
                                  ("cobalto", "cobalt", self.view.action_cobalto)):
            button = self._button(st(key))
            button.setObjectName("settingsTheme")
            button.setCheckable(True)
            self.theme_group.addButton(button)
            self._bind_check(button, action)
            self.theme_buttons[name] = (button, key)
            row.addWidget(button, 1)
        layout.addLayout(row)
        row = QHBoxLayout()
        row.addWidget(self._label("language"))
        self.language = QComboBox()
        self.language.setObjectName("settingsLanguage")
        language_view = self.language.view()
        language_view.setItemDelegate(ComboOptionHighlightDelegate(language_view))
        for code, name in IDIOMAS.items():
            self.language.addItem(name, code)
        self.language.setMinimumHeight(34)
        self.language.setCurrentIndex(self.language.findData(get_idioma()))
        self.language.currentIndexChanged.connect(
            lambda index: self.view._actions_idioma[self.language.itemData(index)].trigger())
        row.addWidget(self.language, 1)
        layout.addLayout(row)
        self.show_tooltips = QCheckBox(st("show_tooltips"))
        self.show_tooltips.setObjectName("settingsShowTooltips")
        self.show_tooltips.setChecked(tooltips_enabled())
        self.show_tooltips.toggled.connect(set_tooltips_enabled)
        layout.addWidget(self.show_tooltips)
        layout.addStretch()

    def _setup_output(self):
        layout = self._card("output")
        self.source = QRadioButton(st("source"))
        self.custom = QRadioButton(st("custom"))
        self.output_group = QButtonGroup(self)
        self.output_group.addButton(self.source)
        self.output_group.addButton(self.custom)
        self._bind_check(self.source, self.view.action_pasta_origem)
        self._bind_check(self.custom, self.view.action_pasta_personalizada)
        layout.addWidget(self.source)
        layout.addWidget(self.custom)
        self.output_path = self._path_field()
        layout.addWidget(self.output_path)
        self.output_hint = QLabel(tr("sync_output_hint"))
        self.output_hint.setObjectName("settingsHint")
        self.output_hint.setWordWrap(True)
        layout.addWidget(self.output_hint)
        row = QHBoxLayout()
        self.choose_output = self._button(st("choose"))
        self.open_output = self._button(st("open"))
        self.choose_output.clicked.connect(self.view.action_pasta_personalizada.trigger)
        self.open_output.clicked.connect(self.view.action_abrir_pasta_saida.trigger)
        self.view.action_abrir_pasta_saida.changed.connect(self.refresh_output)
        row.addWidget(self.choose_output)
        row.addWidget(self.open_output)
        row.addStretch()
        layout.addLayout(row)
        layout.addStretch()
        self.refresh_output()

    def _setup_extraction(self):
        layout = self._card("extraction")
        label = self._label("track_language")
        layout.addWidget(label)
        self.track_language = QComboBox()
        self.track_language.setObjectName("settingsTrackLanguage")
        self.track_language.setMinimumHeight(34)
        self.track_language.setMinimumWidth(0)
        self.track_language.setSizeAdjustPolicy(QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon)
        self.track_language.setMinimumContentsLength(18)
        self.track_language.setMaxVisibleItems(10)
        # O popup de menu de alguns estilos ignora maxVisibleItems.
        self.track_language.setStyleSheet("QComboBox { combobox-popup: 0; }")
        self.track_language.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.track_language.view().setItemDelegate(ComboOptionHighlightDelegate(self.track_language.view()))
        label.setBuddy(self.track_language)
        layout.addWidget(self.track_language)
        layout.addWidget(self._label("track_language_hint", muted=True))
        self._refresh_track_language()
        self.track_language.currentIndexChanged.connect(self._save_track_language)
        layout.addStretch()

    def _refresh_track_language(self):
        with QSignalBlocker(self.track_language):
            self.track_language.clear()
            for code, name in available_languages():
                self.track_language.addItem(f"{name} - {ietf_language_tag(code)}", code)
            self.track_language.setCurrentIndex(self.track_language.findData(configured_language()))
        self.track_language.setAccessibleName(st("track_language"))

    def _save_track_language(self, index):
        if index < 0:
            return
        save_language(self.track_language.itemData(index))
        self.view.tab_extract.refresh_preferred_language()

    def _setup_analysis(self):
        layout = self._card("analysis")
        self.complete_analysis = QCheckBox()
        self._bind_check(self.complete_analysis, self.view.action_analise_completa)
        layout.addWidget(self.complete_analysis)
        layout.addWidget(self._label("limits_hint", muted=True))
        self.temporal = TemporalThresholdDialog(
            self.view._temporal_min_variation_seconds, self.view._temporal_variation_unit,
            self, self.view.is_dark,
            current_negative_seconds=self.view._temporal_min_negative_variation_seconds,
            current_negative_unit=self.view._temporal_negative_variation_unit, embedded=True)
        layout.addWidget(self._label("temporal"))
        layout.addWidget(self.temporal)
        self.segmented = SegmentedThresholdDialog(
            self.view._segmented_min_variation_seconds, self.view._segmented_variation_unit,
            self, self.view.is_dark,
            current_negative_seconds=self.view._segmented_min_negative_variation_seconds,
            current_negative_unit=self.view._segmented_negative_variation_unit, embedded=True)
        layout.addWidget(self._label("segmented"))
        layout.addWidget(self.segmented)
        self.apply_limits = self._button(st("apply_limits"))
        self.apply_limits.clicked.connect(self._apply_limits)
        layout.addWidget(self.apply_limits, 0, Qt.AlignmentFlag.AlignLeft)
        self.limits_status = QLabel()
        self.limits_status.setObjectName("settingsHint")
        self.limits_status.setWordWrap(True)
        self.limits_status.hide()
        layout.addWidget(self.limits_status)
        for editor in (self.temporal, self.segmented):
            editor.value_spin.valueChanged.connect(self._clear_limits_status)
            editor.negative_spin.valueChanged.connect(self._clear_limits_status)
            editor.unit_combo.currentIndexChanged.connect(self._clear_limits_status)
            editor.negative_unit_combo.currentIndexChanged.connect(self._clear_limits_status)
        layout.addStretch()

    def _setup_player(self):
        layout = self._card("player")
        self.player = MpvSettingsDialog(self, embedded=True)
        self.player.folder.setCursor(Qt.CursorShape.ArrowCursor)
        self.player.status_label.setCursor(Qt.CursorShape.ArrowCursor)
        for label in (self.player.introduction, self.player.hint_label):
            label.setObjectName("settingsHint")
        self.player.worker_idle.connect(self._player_idle)
        layout.addWidget(self.player)
        layout.addStretch()

    def _setup_tools(self):
        layout = self._card("tools")
        self.ffmpeg_status = QLabel()
        self.ffmpeg_status.setObjectName("settingsHint")
        self.ffmpeg_status.setWordWrap(True)
        layout.addWidget(self.ffmpeg_status)
        self.ffmpeg_button = self._button()
        self.ffmpeg_button.setEnabled(False)
        self.ffmpeg_button.clicked.connect(self._open_ffmpeg)
        layout.addWidget(self.ffmpeg_button, 0, Qt.AlignmentFlag.AlignLeft)
        self.use_mkv = QCheckBox(st("use_mkv"))
        self.use_mkv.setEnabled(False)
        layout.addWidget(self.use_mkv)
        self.mkv_path = self._path_field()
        layout.addWidget(self.mkv_path)
        self.choose_mkv = self._button(st("choose"))
        self.choose_mkv.setEnabled(False)
        self.choose_mkv.clicked.connect(self._choose_mkv)
        layout.addWidget(self.choose_mkv, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()

    def _setup_shortcuts(self):
        layout = self._card("keyboard_shortcuts")
        self.keyboard_shortcuts_button = self._button(st("keyboard_shortcuts"))
        self.keyboard_shortcuts_button.clicked.connect(self._open_keyboard_shortcuts)
        layout.addWidget(self.keyboard_shortcuts_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()

    def _open_keyboard_shortcuts(self):
        from ui.dialogs.keyboard_shortcuts import KeyboardShortcutsDialog
        KeyboardShortcutsDialog(self).exec()

    def _setup_storage(self):
        layout = self._card("storage_section")
        self.storage_button = self._button(st("storage"))
        self.storage_button.clicked.connect(self._open_storage)
        layout.addWidget(self.storage_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()

        # Keep both cards stacked even when the settings grid has two columns.
        shortcuts_card, storage_card = self._cards[-2:]
        stack = QWidget()
        stack_layout = QVBoxLayout(stack)
        stack_layout.setContentsMargins(0, 0, 0, 0)
        stack_layout.setSpacing(self.grid.spacing())
        stack_layout.addWidget(shortcuts_card)
        stack_layout.addWidget(storage_card)
        self._cards[-2:] = [stack]

        # The dialog lives as long as SettingsTab, not just while visible:
        # storage owns the existing periodic timer and in-flight cleanup.
        self.storage_dialog = StorageSettingsDialog(self)
        self.storage = self.storage_dialog.storage

    def _open_storage(self):
        self.storage_dialog.exec()

    def start_storage_maintenance(self):
        self.storage.start()

    def _setup_restore(self):
        layout = self._card("restore")
        layout.addWidget(self._label("restore_hint", muted=True))
        self.restore_button = self._button(st("restore"))
        self.restore_button.setObjectName("settingsRestore")
        self.restore_button.clicked.connect(self.view.action_redefinir_configuracoes.trigger)
        layout.addWidget(self.restore_button, 0, Qt.AlignmentFlag.AlignLeft)
        layout.addStretch()

    def bind_controller(self, controller):
        if self._controller is not None:
            return
        self._controller = controller
        self.storage.controller = controller
        self._bind_check(self.use_mkv, controller.action_mkvtoolnix)
        controller.action_mkvtoolnix.triggered.connect(self.refresh_tools)
        controller.action_ffmpeg.changed.connect(
            lambda: self.ffmpeg_button.setEnabled(controller.action_ffmpeg.isEnabled()))
        self.ffmpeg_button.setEnabled(controller.action_ffmpeg.isEnabled())
        self.choose_mkv.setEnabled(True)
        self.refresh_tools()

    def _open_ffmpeg(self):
        if self._controller is not None:
            self._controller.action_ffmpeg.trigger()
            self.refresh_tools()

    def _choose_mkv(self):
        if self._controller is not None:
            self._controller._escolher_mkvmerge()
            self.refresh_tools()

    def refresh_output(self):
        path = configured_output_directory()
        self.output_path.setText(path)
        self.output_path.setToolTip(self.view.action_pasta_personalizada.toolTip())
        self.source.setToolTip(self.view.action_pasta_origem.toolTip())
        self.output_hint.setText(tr("sync_output_hint"))
        self.output_path.setCursorPosition(0)
        self.open_output.setEnabled(self.view.action_abrir_pasta_saida.isEnabled())
        self._sync_action(self.source, self.view.action_pasta_origem)
        self._sync_action(self.custom, self.view.action_pasta_personalizada)

    def refresh_tools(self, *_args):
        path = mkvtoolnix_handler.caminho_configurado_mkvmerge()
        self.mkv_path.setText(str(Path(path).parent) if path else "")
        self.mkv_path.setCursorPosition(0)
        executable = ffmpeg_tools.find_ffmpeg_exe()
        self.ffmpeg_status.setText(st("ffmpeg_found" if executable else "ffmpeg_missing"))
        self.ffmpeg_status.setToolTip(executable or "")
        if self._controller is not None:
            self._sync_action(self.use_mkv, self._controller.action_mkvtoolnix)

    def _apply_limits(self):
        for editor in (self.temporal, self.segmented):
            editor.value_spin.interpretText()
            editor.negative_spin.interpretText()
        self.view._salvar_limite_analise_temporal(self.temporal)
        self.view._salvar_limite_analise_segmentada(self.segmented)
        self._limits_saved = True
        self.limits_status.setText(st("limits_saved"))
        self.limits_status.show()

    def _clear_limits_status(self, *_args):
        self._limits_saved = False
        self.limits_status.hide()

    def refresh_after_reset(self, selected):
        if "preferences" in selected:
            with QSignalBlocker(self.show_tooltips):
                self.show_tooltips.setChecked(tooltips_enabled())
            refresh_tooltip_preference()
            self._refresh_track_language()
            self.view.tab_extract.refresh_preferred_language()
        if "analysis" in selected:
            self.temporal.set_values(self.view._temporal_min_variation_seconds,
                                     self.view._temporal_variation_unit,
                                     self.view._temporal_min_negative_variation_seconds,
                                     self.view._temporal_negative_variation_unit)
        if "segmented_analysis" in selected:
            self.segmented.set_values(self.view._segmented_min_variation_seconds,
                                      self.view._segmented_variation_unit,
                                      self.view._segmented_min_negative_variation_seconds,
                                      self.view._segmented_negative_variation_unit)
        if "analysis" in selected or "segmented_analysis" in selected:
            self._clear_limits_status()
        if "player" in selected:
            self.player.refresh_saved()
        self.refresh_output()
        self.refresh_tools()

    def prepare_close(self):
        if self.player._worker is None:
            return True
        self._close_requested = True
        self.player.reject()
        return False

    def _player_idle(self):
        if self._close_requested:
            self._close_requested = False
            self.close_ready.emit()

    def _arrange_cards(self):
        columns = 2 if self.scroll.width() >= 850 else 1
        if columns == self._columns:
            return
        self._columns = columns
        for index, card in enumerate(self._cards):
            self.grid.removeWidget(card)
            self.grid.addWidget(card, index // columns, index % columns)
        self.grid.setColumnStretch(0, 1)
        self.grid.setColumnStretch(1, 1 if columns == 2 else 0)

    def eventFilter(self, watched, event):
        if watched is self.scroll.viewport() and event.type() == QEvent.Type.Resize:
            self._arrange_cards()
        return super().eventFilter(watched, event)

    def showEvent(self, event):
        super().showEvent(event)
        self.view._atualizar_menu_pasta_saida()
        self.refresh_output()
        self.refresh_tools()

    def retranslate(self, *_args):
        for label, key in self._labels:
            label.setText(mpv_text("menu") if key == "player" else st(key))
        for button, key in self.theme_buttons.values():
            button.setText(st(key))
        blocked = self.language.blockSignals(True)
        self.language.setCurrentIndex(self.language.findData(get_idioma()))
        self.language.blockSignals(blocked)
        self.language.setAccessibleName(st("language"))
        self.show_tooltips.setText(st("show_tooltips"))
        self.show_tooltips.setToolTip(st("show_tooltips_tip"))
        self._refresh_track_language()
        self.source.setText(st("source"))
        self.custom.setText(st("custom"))
        self.output_path.setPlaceholderText(st("no_folder"))
        self.output_path.setAccessibleName(st("output"))
        self.choose_output.setText(st("choose"))
        self.open_output.setText(st("open"))
        self.complete_analysis.setText(tr("complete_analysis_option"))
        self.complete_analysis.setToolTip(tr("complete_analysis_tip"))
        for editor in (self.temporal, self.segmented):
            editor.retranslate()
            editor.positive_label.setText(st("positive"))
            editor.negative_label.setText(st("negative"))
            editor.positive_label.setToolTip(tr("temporal_limit_positive"))
            editor.negative_label.setToolTip(tr("temporal_limit_negative"))
            editor.value_spin.setAccessibleName(editor.windowTitle() + " - " + st("positive"))
            editor.negative_spin.setAccessibleName(editor.windowTitle() + " - " + st("negative"))
            editor.btn_reset.setText(st("defaults"))
        self.apply_limits.setText(st("apply_limits"))
        if self._limits_saved:
            self.limits_status.setText(st("limits_saved"))
        self.player.retranslate()
        self.ffmpeg_button.setText(tr("menu_ffmpeg"))
        self.use_mkv.setText(st("use_mkv"))
        self.choose_mkv.setText(st("choose"))
        self.mkv_path.setPlaceholderText(st("no_mkv"))
        self.mkv_path.setAccessibleName(tr("menu_mkvtoolnix"))
        self.keyboard_shortcuts_button.setText(st("keyboard_shortcuts"))
        self.restore_button.setText(st("restore"))
        self.storage_button.setText(st("storage"))
        self.storage_dialog.retranslate()
        self.refresh_tools()

    def set_theme(self, is_dark):
        cobalt = is_dark and tema_cobalto_ativo()
        bg = "#080c12" if cobalt else "#1e1e1e" if is_dark else "#f7f3ea"
        surface = "#101826" if cobalt else "#222223" if is_dark else "#fffdf8"
        text = "#9aa8ba" if cobalt else "#e7d9b8" if is_dark else "#443b32"
        muted = "#9aa8ba" if cobalt else "#beb18f" if is_dark else "#786b5c"
        border = "#202a3b" if cobalt else "#665a43" if is_dark else "#e0d3c0"
        accent = "#22c55e" if cobalt else "#c9a968" if is_dark else "#007acc"
        selected_text = "#080c12" if cobalt else "#1e1e1e" if is_dark else "#ffffff"
        self.setStyleSheet(f'''
            QWidget#settingsContent, QScrollArea#settingsScroll {{ background: {bg}; }}
            QFrame#settingsCard {{ background: {surface}; border: 1px solid {border}; border-radius: 6px; }}
            QLabel {{ color: {text}; background: transparent; }}
            QLabel#settingsSubtitle {{ font-size: 17px; font-weight: bold; }}
            QLabel#settingsCardTitle {{ font-size: 17px; font-weight: bold; }}
            QLabel#settingsHint {{ color: {muted}; }}
            QLineEdit, QComboBox, QDoubleSpinBox, QSpinBox {{ background: {bg}; color: {text};
                border: 1px solid {border}; border-radius: 4px; padding: 5px; min-height: 20px; }}
            QLineEdit:focus, QComboBox:focus, QDoubleSpinBox:focus, QSpinBox:focus {{ border-color: {accent}; }}
            QDoubleSpinBox#settingsThresholdSpin, QComboBox#settingsThresholdUnit {{ min-height: 22px; }}
            QPushButton#settingsTheme:checked {{ background: {accent}; color: {selected_text}; border-color: {accent}; }}
            QPushButton#settingsRestore {{ border-color: #a95549; }}
        ''')
        combo_style = f'''
            QListView {{ background: {surface}; color: {text};
                border: 1px solid {border}; outline: none;
                selection-background-color: {accent}; selection-color: {selected_text}; }}
        '''
        for combo in (self.language, self.track_language):
            combo.view().setStyleSheet(combo_style)
        for editor in (self.temporal, self.segmented):
            editor._remove_value_selection_highlight()
            editor._remove_value_selection_highlight(editor.negative_spin)
