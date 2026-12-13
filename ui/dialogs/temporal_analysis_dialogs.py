"""Diálogos da análise e correção temporal."""

import math
import re

from shiboken6 import isValid
from PySide6.QtCore import QEvent, QLocale, QObject, QSize, Qt, Signal
from PySide6.QtGui import QBrush, QColor, QCursor, QPalette
from PySide6.QtWidgets import (
    QApplication, QAbstractItemView, QDialog, QHBoxLayout,
    QComboBox, QDoubleSpinBox, QFrame, QGridLayout, QLabel, QMenu, QMessageBox, QPushButton,
    QSizePolicy, QStyledItemDelegate, QStyle, QStyleOptionViewItem, QTableWidget,
    QTableWidgetItem, QVBoxLayout, QWidget,
)

from ui.dialogs.analysis_message import analysis_message_box
from ui.styles import (
    obter_estilo_botoes_global,
    obter_paleta_destaque_correcao,
)
from ui.widgets.activity_scroll_area import ActivityScrollArea
from ui.widgets.responsive_button_layout import ResponsiveButtonLayout
from ui.widgets.window_layout import (
    HorizontalControlsScrollArea, configure_analysis_window, ensure_analysis_taskbar_entry,
    install_half_screen_resize, place_analysis_centered, set_analysis_window_title,
    unify_analysis_horizontal_scroll,
)
from ui.widgets.temporal_analysis_panel import TemporalAnalysisPanel
from ui.widgets.theme_chevron_button import ThemeChevronPushButton
from utils.core_logic import format_time
from utils.number_format import format_milliseconds, parse_localized_number
from utils.audio_sync_texts import _as_tr
from utils.temporal_threshold import (
    DEFAULT_NEGATIVE_VARIATION_MS, DEFAULT_VARIATION_MS, MAX_VARIATION_MS,
    MIN_NEGATIVE_VARIATION_MS, MIN_VARIATION_MS,
    clamp_negative_variation_seconds, clamp_variation_seconds, format_variation_limits,
)
from utils import segmented_threshold
from utils.translations import get_idioma, tr
from utils.translation_helpers import tr_or_fallback as _tr_temporal
from utils.media_preview_texts import preview_text
from ui.dialogs.review_actions import ReviewActionsMixin


def _parse_time_text(texto: str):
    t = (texto or "").strip()
    if t.startswith("~"):
        t = t[1:].strip()
    if not t:
        return None
    t = t.replace(",", ".")
    m = re.fullmatch(r"(\d+):(\d{1,2}):(\d{1,2}(?:\.\d+)?)", t)
    if m:
        h, mi, s = m.groups()
        return int(h) * 3600 + int(mi) * 60 + float(s)
    m = re.fullmatch(r"(\d{1,2}):(\d{1,2}(?:\.\d+)?)", t)
    if m:
        mi, s = m.groups()
        return int(mi) * 60 + float(s)
    m = re.fullmatch(r"(\d+(?:\.\d+)?)", t)
    if m:
        return float(m.group(1))
    return None


def _parse_jump_text(texto: str):
    """Converte um salto digitado para segundos."""
    value = (texto or "").strip().lower()
    if not value:
        return None
    multiplier = 0.001
    if value.endswith("ms"):
        value = value[:-2].strip()
    elif value.endswith("s"):
        value = value[:-1].strip()
        multiplier = 1.0
    try:
        number = (float(value.replace(",", ".")) if multiplier == 1.0
                  else parse_localized_number(value))
        return number * multiplier
    except ValueError:
        return None


def _format_temporal_variation(value_seconds: float,
                               negative_seconds: float = DEFAULT_NEGATIVE_VARIATION_MS / 1000.0) -> str:
    separator = "," if get_idioma() in {"pt", "es"} else "."
    return format_variation_limits(value_seconds, negative_seconds, separator)


class _ContentWidthThresholdSpinBox(QDoubleSpinBox):
    """Dimensiona o campo embutido pelo número exibido, inclusive durante a edição."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        self.textChanged.connect(lambda _text: self._fit_current_text())
        self.lineEdit().textEdited.connect(lambda _text: self._fit_current_text())
        self._fit_current_text()

    def _fit_current_text(self):
        self.setFixedWidth(self.sizeHint().width())

    def sizeHint(self):
        size = super().sizeHint()
        text_width = self.lineEdit().fontMetrics().horizontalAdvance(self.lineEdit().text())
        # Reserva o espaço dos dois botões de passo, do cursor e das margens do tema.
        return QSize(max(82, text_width + 60), size.height())

    def minimumSizeHint(self):
        return self.sizeHint()


class TemporalThresholdDialog(QDialog):
    """Configura separadamente os saltos positivos e negativos da análise."""

    _positive_default_ms = DEFAULT_VARIATION_MS
    _negative_default_ms = DEFAULT_NEGATIVE_VARIATION_MS
    _positive_min_ms = MIN_VARIATION_MS
    _negative_min_ms = MIN_NEGATIVE_VARIATION_MS
    _max_ms = MAX_VARIATION_MS
    _text_prefix = "temporal_limit"
    _clamp_positive = staticmethod(clamp_variation_seconds)
    _clamp_negative = staticmethod(clamp_negative_variation_seconds)
    _format_limits = staticmethod(format_variation_limits)

    def __init__(
        self,
        current_seconds: float | None = None,
        current_unit: str = "ms",
        parent=None,
        is_dark: bool = True,
        *,
        current_negative_seconds: float | None = None,
        current_negative_unit: str = "ms",
        embedded: bool = False,
    ):
        super().__init__(parent)
        self._embedded = embedded
        if embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        if current_seconds is None:
            current_seconds = self._positive_default_ms / 1000.0
        if current_negative_seconds is None:
            current_negative_seconds = self._negative_default_ms / 1000.0
        self._unit = current_unit if current_unit in {"ms", "s"} else "ms"
        self._negative_unit = current_negative_unit if current_negative_unit in {"ms", "s"} else "ms"
        self.setWindowTitle(tr(f"{self._text_prefix}_title"))
        self.setMinimumWidth(0 if embedded else 430)

        layout = QVBoxLayout(self)
        if embedded:
            layout.setContentsMargins(0, 0, 0, 0)
        self.prompt_label = QLabel(tr(f"{self._text_prefix}_prompt"))
        self.prompt_label.setWordWrap(True)
        if not embedded:
            layout.addWidget(self.prompt_label)
        self.positive_label = QLabel(tr("temporal_limit_positive"))
        if not embedded:
            layout.addWidget(self.positive_label)

        self.value_spin = _ContentWidthThresholdSpinBox() if embedded else QDoubleSpinBox()
        if embedded:
            self.value_spin.setObjectName("settingsThresholdSpin")
        self.value_spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.value_spin.setLocale(QLocale({"pt": "pt_BR", "en": "en_US", "es": "es_ES"}
                                           .get(get_idioma(), "pt_BR")))
        self.value_spin.setGroupSeparatorShown(True)
        self.value_spin.setKeyboardTracking(False)
        self._remove_value_selection_highlight()
        self.unit_combo = QComboBox()
        if embedded:
            self.unit_combo.setObjectName("settingsThresholdUnit")
        self.unit_combo.addItem("ms", "ms")
        self.unit_combo.addItem("s", "s")
        if not embedded:
            value_row = QHBoxLayout()
            value_row.addWidget(self.value_spin, 1)
            value_row.addWidget(self.unit_combo)
            layout.addLayout(value_row)

        self.negative_label = QLabel(tr("temporal_limit_negative"))
        if not embedded:
            layout.addWidget(self.negative_label)
        self.negative_spin = _ContentWidthThresholdSpinBox() if embedded else QDoubleSpinBox()
        if embedded:
            self.negative_spin.setObjectName("settingsThresholdSpin")
        self.negative_spin.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.negative_spin.setLocale(self.value_spin.locale())
        self.negative_spin.setGroupSeparatorShown(True)
        self.negative_spin.setKeyboardTracking(False)
        self._remove_value_selection_highlight(self.negative_spin)
        self.negative_unit_combo = QComboBox()
        if embedded:
            self.negative_unit_combo.setObjectName("settingsThresholdUnit")
        self.negative_unit_combo.addItem("ms", "ms")
        self.negative_unit_combo.addItem("s", "s")
        if embedded:
            self._fields_grid = QGridLayout()
            self._fields_columns = 0
            layout.addLayout(self._fields_grid)
        else:
            negative_row = QHBoxLayout()
            negative_row.addWidget(self.negative_spin, 1)
            negative_row.addWidget(self.negative_unit_combo)
            layout.addLayout(negative_row)

        self.hint_label = QLabel(
            tr(f"{self._text_prefix}_hint").format(
                minimo=f"{self._positive_min_ms}ms",
                minimo_negativo=f"{self._negative_min_ms}ms",
                maximo=f"{self._max_ms // 1000}s",
                padrao=self._format_limits(
                    self._positive_default_ms / 1000.0, self._negative_default_ms / 1000.0,
                    "," if get_idioma() in {"pt", "es"} else ".",
                ),
            )
        )
        self.hint_label.setWordWrap(True)
        if embedded:
            for control in (self.value_spin, self.negative_spin):
                control.setToolTip(self.hint_label.text())
        else:
            layout.addWidget(self.hint_label)

        self.btn_reset = QPushButton(tr("temporal_limit_reset"))
        self.btn_confirm = QPushButton(tr("temporal_limit_confirm"))
        self.btn_cancel = QPushButton(tr("btn_cancelar"))
        self.btn_reset.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_confirm.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_cancel.setCursor(Qt.CursorShape.PointingHandCursor)
        button_style = obter_estilo_botoes_global(is_dark)
        if not embedded:
            for button in (self.btn_reset, self.btn_confirm, self.btn_cancel):
                button.setStyleSheet(button_style)
        self.btn_reset.clicked.connect(self._reset_default)
        self.btn_confirm.clicked.connect(self.accept)
        self.btn_cancel.clicked.connect(self.reject)
        if not embedded:
            buttons = QHBoxLayout()
            buttons.addStretch()
            buttons.addWidget(self.btn_reset)
            buttons.addWidget(self.btn_confirm)
            buttons.addWidget(self.btn_cancel)
            layout.addLayout(buttons)
        if embedded:
            for hidden in (self.prompt_label, self.hint_label, self.btn_confirm, self.btn_cancel):
                hidden.setParent(self)
                hidden.hide()
            self.btn_reset.setAutoDefault(False)
            self._arrange_fields()

        initial_seconds = self._clamp_positive(current_seconds)
        initial_index = 0 if self._unit == "ms" else 1
        self.unit_combo.setCurrentIndex(initial_index)
        self._configure_value_spin(initial_seconds)
        self.unit_combo.currentIndexChanged.connect(self._change_unit)
        self.negative_unit_combo.setCurrentIndex(0 if self._negative_unit == "ms" else 1)
        self._configure_negative_value_spin(self._clamp_negative(current_negative_seconds))
        self.negative_unit_combo.currentIndexChanged.connect(self._change_negative_unit)

    def _arrange_fields(self):
        if self._fields_columns == 4:
            return
        self._fields_columns = 4
        controls = (self.positive_label, self.value_spin, self.unit_combo,
                    self.negative_label, self.negative_spin, self.negative_unit_combo,
                    self.btn_reset)
        for index, control in enumerate(controls):
            row, column = ((0, index) if index < 3 else (1, index - 3))
            self._fields_grid.addWidget(control, row, column)
        self._fields_grid.setColumnStretch(4, 1)

    def keyPressEvent(self, event):
        if self._embedded:
            QWidget.keyPressEvent(self, event)
        else:
            super().keyPressEvent(event)

    def set_values(self, positive: float, unit: str, negative: float, negative_unit: str) -> None:
        """Atualiza os campos da aba sem modificar as preferências salvas."""
        self._unit = unit if unit in {"ms", "s"} else "ms"
        self._negative_unit = negative_unit if negative_unit in {"ms", "s"} else "ms"
        for combo, selected in ((self.unit_combo, self._unit),
                                (self.negative_unit_combo, self._negative_unit)):
            blocked = combo.blockSignals(True)
            combo.setCurrentIndex(combo.findData(selected))
            combo.blockSignals(blocked)
        self._configure_value_spin(self._clamp_positive(positive))
        self._configure_negative_value_spin(self._clamp_negative(negative))

    def retranslate(self) -> None:
        self.setWindowTitle(tr(f"{self._text_prefix}_title"))
        self.prompt_label.setText(tr(f"{self._text_prefix}_prompt"))
        self.positive_label.setText(tr("temporal_limit_positive"))
        self.negative_label.setText(tr("temporal_limit_negative"))
        self.hint_label.setText(tr(f"{self._text_prefix}_hint").format(
            minimo=f"{self._positive_min_ms}ms", minimo_negativo=f"{self._negative_min_ms}ms",
            maximo=f"{self._max_ms // 1000}s",
            padrao=self._format_limits(self._positive_default_ms / 1000.0,
                                      self._negative_default_ms / 1000.0,
                                      "," if get_idioma() in {"pt", "es"} else ".")))
        for spin in (self.value_spin, self.negative_spin):
            spin.setLocale(QLocale({"pt": "pt_BR", "en": "en_US", "es": "es_ES"}
                                  .get(get_idioma(), "pt_BR")))
            spin.setToolTip(self.hint_label.text())
            self._remove_value_selection_highlight(spin)
        self.btn_reset.setText(tr("temporal_limit_reset"))
        self.btn_confirm.setText(tr("temporal_limit_confirm"))
        self.btn_cancel.setText(tr("btn_cancelar"))

    def _configure_value_spin(self, seconds: float) -> None:
        self.value_spin.blockSignals(True)
        if self._unit == "ms":
            self.value_spin.setDecimals(0)
            self.value_spin.setRange(self._positive_min_ms, self._max_ms)
            self.value_spin.setSingleStep(5)
            self.value_spin.setValue(round(seconds * 1000.0))
        else:
            self.value_spin.setDecimals(3)
            self.value_spin.setRange(
                self._positive_min_ms / 1000.0,
                self._max_ms / 1000.0,
            )
            self.value_spin.setSingleStep(0.005)
            self.value_spin.setValue(seconds)
        self.value_spin.blockSignals(False)

    def _configure_negative_value_spin(self, seconds: float) -> None:
        self.negative_spin.blockSignals(True)
        if self._negative_unit == "ms":
            self.negative_spin.setDecimals(0)
            self.negative_spin.setRange(-self._max_ms, -self._negative_min_ms)
            self.negative_spin.setSingleStep(5)
            self.negative_spin.setValue(-round(seconds * 1000.0))
        else:
            self.negative_spin.setDecimals(3)
            self.negative_spin.setRange(-self._max_ms / 1000.0, -self._negative_min_ms / 1000.0)
            self.negative_spin.setSingleStep(0.005)
            self.negative_spin.setValue(-seconds)
        self.negative_spin.blockSignals(False)

    def _remove_value_selection_highlight(self, spin=None) -> None:
        """Mantém o valor legível quando o campo numérico recebe foco.

        A paleta atual fornece as mesmas cores do tema ativo; assim, a seleção
        continua funcionando para edição, mas não ganha o realce visual padrão
        do Qt sobre o número.
        """
        spin = self.value_spin if spin is None else spin
        palette = spin.palette()
        background = palette.color(QPalette.ColorRole.Base).name()
        foreground = palette.color(QPalette.ColorRole.Text).name()
        spin.setStyleSheet(
            "QDoubleSpinBox, QDoubleSpinBox QLineEdit {"
            f"selection-background-color: {background};"
            f"selection-color: {foreground};"
            "}"
        )

    def _change_unit(self, index: int) -> None:
        seconds = self.value_seconds()
        self._unit = str(self.unit_combo.itemData(index))
        self._configure_value_spin(seconds)

    def _reset_default(self) -> None:
        """Restaura os limites padrão sem fechar a janela."""
        self._unit = "ms"
        self.unit_combo.blockSignals(True)
        self.unit_combo.setCurrentIndex(0)
        self.unit_combo.blockSignals(False)
        self._configure_value_spin(self._positive_default_ms / 1000.0)
        self._negative_unit = "ms"
        self.negative_unit_combo.blockSignals(True)
        self.negative_unit_combo.setCurrentIndex(0)
        self.negative_unit_combo.blockSignals(False)
        self._configure_negative_value_spin(self._negative_default_ms / 1000.0)

    def _change_negative_unit(self, index: int) -> None:
        seconds = self.negative_value_seconds()
        self._negative_unit = str(self.negative_unit_combo.itemData(index))
        self._configure_negative_value_spin(seconds)

    def negative_value_seconds(self) -> float:
        value = float(self.negative_spin.value())
        seconds = value / 1000.0 if self._negative_unit == "ms" else value
        return self._clamp_negative(seconds)

    def selected_negative_unit(self) -> str:
        return self._negative_unit

    def value_seconds(self) -> float:
        value = float(self.value_spin.value())
        seconds = value / 1000.0 if self._unit == "ms" else value
        return self._clamp_positive(seconds)

    def selected_unit(self) -> str:
        return self._unit


class SegmentedThresholdDialog(TemporalThresholdDialog):
    """Usa os mesmos controles com os limites próprios da análise segmentada."""

    _positive_default_ms = segmented_threshold.DEFAULT_VARIATION_MS
    _negative_default_ms = segmented_threshold.DEFAULT_NEGATIVE_VARIATION_MS
    _positive_min_ms = segmented_threshold.MIN_VARIATION_MS
    _negative_min_ms = segmented_threshold.MIN_NEGATIVE_VARIATION_MS
    _max_ms = segmented_threshold.MAX_VARIATION_MS
    _text_prefix = "segmented_limit"
    _clamp_positive = staticmethod(segmented_threshold.clamp_variation_seconds)
    _clamp_negative = staticmethod(segmented_threshold.clamp_negative_variation_seconds)
    _format_limits = staticmethod(segmented_threshold.format_variation_limits)


# ====================== JANELA: SELEÇÃO DE PONTOS ======================
class _CheckableTableCellDelegate(QStyledItemDelegate):
    """Alterna indicadores de tabela ao clicar em qualquer ponto da célula."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.center_checkboxes = False

    def paint(self, painter, option, index):
        clean_option = QStyleOptionViewItem(option)
        clean_option.state &= ~(
            QStyle.StateFlag.State_HasFocus
            | QStyle.StateFlag.State_Selected
        )
        if self.center_checkboxes and index.flags() & Qt.ItemFlag.ItemIsUserCheckable:
            self.initStyleOption(clean_option, index)
            style = option.widget.style() if option.widget else QApplication.style()
            indicator_rect = style.subElementRect(
                QStyle.SubElement.SE_ItemViewItemCheckIndicator, clean_option, option.widget
            )
            indicator_rect.moveCenter(option.rect.center())
            indicator_option = QStyleOptionViewItem(clean_option)
            indicator_option.rect = indicator_rect
            indicator_option.state &= ~(
                QStyle.StateFlag.State_On | QStyle.StateFlag.State_Off
                | QStyle.StateFlag.State_NoChange
            )
            indicator_option.state |= {
                Qt.CheckState.Checked: QStyle.StateFlag.State_On,
                Qt.CheckState.Unchecked: QStyle.StateFlag.State_Off,
                Qt.CheckState.PartiallyChecked: QStyle.StateFlag.State_NoChange,
            }[clean_option.checkState]
            clean_option.features &= ~QStyleOptionViewItem.ViewItemFeature.HasCheckIndicator
            style.drawControl(QStyle.ControlElement.CE_ItemViewItem, clean_option, painter, option.widget)
            style.drawPrimitive(
                QStyle.PrimitiveElement.PE_IndicatorItemViewItemCheck,
                indicator_option, painter, option.widget,
            )
            return
        super().paint(painter, clean_option, index)

    def editorEvent(self, event, model, option, index):
        if not (index.flags() & Qt.ItemFlag.ItemIsUserCheckable):
            return super().editorEvent(event, model, option, index)

        if event.type() == QEvent.Type.MouseButtonPress:
            return True

        if event.type() == QEvent.Type.MouseButtonRelease:
            current_state = index.data(Qt.ItemDataRole.CheckStateRole)
            is_checked = current_state in (Qt.CheckState.Checked, Qt.CheckState.Checked.value)
            new_state = Qt.CheckState.Unchecked if is_checked else Qt.CheckState.Checked
            model.setData(index, new_state, Qt.ItemDataRole.CheckStateRole)
            return True

        return super().editorEvent(event, model, option, index)


class _EditableValueCursorFilter(QObject):
    """Indica as células ajustáveis sem transmitir a mãozinha aos editores."""

    def __init__(self, table):
        super().__init__(table)
        self.table = table
        self.viewport = table.viewport()
        table.setMouseTracking(True)
        self.viewport.setCursor(Qt.CursorShape.ArrowCursor)
        table.model().dataChanged.connect(self._refresh_cursor)
        self._global_filter_active = False
        table.installEventFilter(self)
        self._set_global_filter(table.isVisible())

    def _set_global_filter(self, enabled):
        if self._global_filter_active == enabled:
            return
        app = QApplication.instance()
        if app is None or not isValid(app):
            return
        self._global_filter_active = enabled
        if enabled:
            app.installEventFilter(self)
        else:
            app.removeEventFilter(self)

    def _set_cursor(self, shape):
        viewport = self.viewport
        if viewport.cursor().shape() != shape:
            viewport.setCursor(shape)

    def _cursor_at(self, position):
        index = self.table.indexAt(position)
        required = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsEditable
        if (self.table.isEnabled() and index.isValid()
                and index.column() in (2, self.table.property("correctionColumn"))
                and index.flags() & required == required):
            return Qt.CursorShape.PointingHandCursor
        return Qt.CursorShape.ArrowCursor

    def _refresh_cursor(self, *args):
        viewport = self.viewport
        if not isValid(self.table) or not isValid(viewport) or not self.table.isVisible():
            return
        position = viewport.mapFromGlobal(QCursor.pos())
        shape = (self._cursor_at(position)
                 if viewport.underMouse() and viewport.childAt(position) is None
                 else Qt.CursorShape.ArrowCursor)
        self._set_cursor(shape)

    def eventFilter(self, watched, event):
        if (not isinstance(watched, QObject) or not isValid(watched)
                or not isValid(self.table) or not isValid(self.viewport)):
            return False
        if watched is self.table:
            if event.type() == QEvent.Type.Show:
                self._set_global_filter(True)
            elif event.type() == QEvent.Type.Hide:
                self._set_global_filter(False)
                self._set_cursor(Qt.CursorShape.ArrowCursor)
        if event.type() not in (QEvent.Type.Enter, QEvent.Type.MouseMove,
                                QEvent.Type.Leave, QEvent.Type.Hide,
                                QEvent.Type.EnabledChange):
            return False
        viewport = self.viewport
        if watched is viewport:
            if event.type() in (QEvent.Type.Enter, QEvent.Type.MouseMove):
                self._set_cursor(self._cursor_at(event.position().toPoint()))
            elif event.type() in (QEvent.Type.Leave, QEvent.Type.Hide):
                self._set_cursor(Qt.CursorShape.ArrowCursor)
        elif watched is self.table and event.type() == QEvent.Type.EnabledChange:
            self._refresh_cursor()
        elif (event.type() in (QEvent.Type.Enter, QEvent.Type.MouseMove)
                and isinstance(watched, QWidget) and viewport.isAncestorOf(watched)):
            self._set_cursor(Qt.CursorShape.ArrowCursor)
        return False


class TemporalPointSelectionDialog(ReviewActionsMixin, QDialog):
    HELP_ENGINE = "temporal"
    COLUMN_SETTINGS_KEY = "segmented_preview/table_columns/temporal_selection"

    correctionsConfirmed = Signal()

    def __init__(self, transitions: list, dubbed_dur: float = 0.0, parent=None,
                 is_dark: bool = True, allow_manual_jump: bool = False,
                 refine_callback=None, to_audio_cut=None, validate_cut=None,
                 guide_dur: float = 0.0, validate_jumps=None, embedded: bool = False,
                 reference_path=None):
        super().__init__(parent)
        self.setProperty("analysisScrollbars", True)
        self._embedded = bool(embedded)
        if self._embedded:
            self.setWindowFlags(Qt.WindowType.Widget)
        else:
            configure_analysis_window(self)
        self.analysis_panel = None
        self.sync_menu = None
        self.sync_audio_only = True
        self._sync_has_video = False
        self._sync_cancel_button = None
        self._review_enabled = bool(transitions)
        self._is_dark = bool(is_dark)
        self._title_reference_path = reference_path
        self._refresh_analysis_title()
        self.resize(560, 400)
        self._dubbed_dur = float(dubbed_dur or 0.0)
        self._guide_dur = float(guide_dur or 0.0)
        self._to_audio_cut = to_audio_cut
        self._validate_cut = validate_cut
        self._original_video_times = [float(t.get("time", 0.0)) for t in transitions]
        self._allow_manual_jump = bool(allow_manual_jump)
        # Guarda o atraso total após o ponto, para preservar ajustes posteriores.
        self._jump_drafts = {}
        self._validate_jumps = validate_jumps
        self._original_audio_cuts = [
            float(t.get("cut", t.get("time", 0.0))) for t in transitions
        ]
        self._original_jumps = [float(t.get("jump", 0.0)) for t in transitions]
        self._default_fg = None
        self._formatting = False
        self._video_refined_cuts = {}
        self._video_refined_times = {}
        self._video_refinement = None
        self._refine_callback = refine_callback
        layout = QVBoxLayout(self)
        lbl = QLabel(_tr_temporal(
            "temporal_sel_explicacao",
            "Marque os pontos de assincronia que você deseja aplicar.\n"
            "Os pontos desmarcados serão ignorados.\n\n"
            "A correção será aplicada na posição apresentada ou ajustada por você. "
            "Confira o trecho antes de corrigir; o ponto não será deslocado automaticamente."
        ))
        lbl.setWordWrap(True)
        self.explanation_label = lbl
        lbl.setStyleSheet("font-size: 13px; margin-bottom: 6px;")
        layout.addWidget(lbl)
        lbl_dica = QLabel(_tr_temporal(
            "temporal_sel_dica",
            "Dica: edite o vídeo-guia; o corte na dublagem é calculado automaticamente. Os separadores "
            "(: e .) são inseridos automaticamente enquanto você digita.\n"
            "Pontos editados ficam destacados "
            "em amarelo."
        ))
        lbl_dica.setWordWrap(True)
        self.hint_label = lbl_dica
        if self._allow_manual_jump:
            lbl_dica.setText(
                lbl_dica.text()
                + "\n" + preview_text("jump_edit_hint")
            )
        dica_color = "#f1c40f" if is_dark else "#005999"
        lbl_dica.setStyleSheet(f"font-size: 12px; color: {dica_color}; margin-bottom: 10px;")
        layout.addWidget(lbl_dica)
        has_preview = callable(refine_callback)
        self.table = QTableWidget(len(transitions), 6 if has_preview else 5)
        header_class = getattr(self, "TABLE_HEADER_CLASS", None)
        if header_class is not None:
            self.table.setHorizontalHeader(header_class(Qt.Orientation.Horizontal, self.table))
        self.table.setProperty("correctionColumn", 3)
        self._value_cursor_filter = _EditableValueCursorFilter(self.table)
        self._checkbox_delegate = _CheckableTableCellDelegate(self.table)
        self.table.setItemDelegateForColumn(0, self._checkbox_delegate)
        self.table.setItemDelegateForColumn(4, self._checkbox_delegate)
        self.table.setHorizontalHeaderLabels([
            _tr_temporal("temporal_sel_col_aplicar", "#"),
            _tr_temporal("temporal_sel_col_audio", "Corte na dublagem"),
            _tr_temporal("temporal_sel_col_video", "Vídeo referência"),
            _tr_temporal("temporal_sel_col_salto", "Correção"),
            _tr_temporal("temporal_sel_col_loop", "Loop"),
        ] + ([preview_text("refine")] if has_preview else []))
        self.table.horizontalHeaderItem(1).setToolTip(preview_text("audio_cut_tip"))
        self.table.horizontalHeaderItem(2).setToolTip(_tr_temporal(
            "temporal_sel_col_video_tip", "Tempo no vídeo referência (editável)"))
        self.table.horizontalHeaderItem(3).setToolTip(preview_text("correction_column_tip"))
        self.table.horizontalHeaderItem(0).setTextAlignment(Qt.AlignmentFlag.AlignCenter)
        self.table.verticalHeader().setVisible(False)
        self.table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        for row, trn in enumerate(transitions):
            check_item = QTableWidgetItem()
            check_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
            check_item.setCheckState(Qt.CheckState.Checked)
            audio_item = QTableWidgetItem(f"{format_time(trn.get('cut', 0.0))[:12]}")
            audio_item.setFlags(Qt.ItemFlag.ItemIsEnabled)
            guide_item = QTableWidgetItem(f"{format_time(trn.get('time', 0.0))[:12]}")
            guide_item.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsEditable)
            if trn.get("estimated"):
                guide_item.setToolTip(preview_text("estimated_point_tip"))
            if self._default_fg is None:
                self._default_fg = audio_item.foreground()
            jump = float(trn.get('jump', 0.0))
            jump_item = QTableWidgetItem(f"{format_milliseconds(jump * 1000, always_sign=True)} ms")
            jump_item.setFlags(
                Qt.ItemFlag.ItemIsEnabled
                | (Qt.ItemFlag.ItemIsEditable if self._allow_manual_jump else Qt.ItemFlag.NoItemFlags)
            )
            if self._allow_manual_jump:
                jump_item.setToolTip(
                    preview_text("jump_edit_tip")
                )
            loop_item = QTableWidgetItem()
            if jump > 0:
                loop_item.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled)
                loop_item.setCheckState(Qt.CheckState.Unchecked)
                loop_item.setToolTip(_tr_temporal(
                    "temporal_sel_loop_tooltip",
                    "Repete um trecho local em vez de inserir silêncio. Desmarcado por segurança."
                ))
            else:
                loop_item.setFlags(Qt.ItemFlag.NoItemFlags)
                loop_item.setText("-")
                loop_item.setToolTip(_tr_temporal(
                    "temporal_sel_loop_indisponivel",
                    "Loop só pode ser usado quando a correção adiciona tempo ao áudio."
                ))
            self.table.setItem(row, 0, check_item)
            self.table.setItem(row, 1, audio_item)
            self.table.setItem(row, 2, guide_item)
            self.table.setItem(row, 3, jump_item)
            self.table.setItem(row, 4, loop_item)
            if has_preview:
                refine = QPushButton(preview_text("refine"))
                refine.setAutoDefault(False)
                refine.clicked.connect(
                    lambda checked=False, point=row: self._refine_callback(point, self)
                )
                self.table.setCellWidget(row, 5, refine)
        header = self.table.horizontalHeader()
        table_height = (
            header.height()
            + sum(self.table.rowHeight(row) for row in range(self.table.rowCount()))
            + self.table.frameWidth() * 2
        )
        self.table.setFixedHeight(min(320, max(1, table_height)))
        self.table.setSizePolicy(
            QSizePolicy.Policy.Ignored,
            QSizePolicy.Policy.Fixed,
        )
        self.table.verticalHeader().sectionResized.connect(self._update_table_height)
        layout.addWidget(self.table)
        self.table.itemChanged.connect(self._on_cell_changed)
        btn_layout = ResponsiveButtonLayout()
        self.btn_toggle_all = QPushButton()
        btn_restore = QPushButton(_tr_temporal("temporal_sel_restaurar", "Restaurar Tempos"))
        btn_cancel = QPushButton(tr("btn_cancelar"))
        btn_ok = ThemeChevronPushButton("OK")
        self.btn_restore = btn_restore
        self.btn_cancel = btn_cancel
        self.btn_ok = btn_ok
        btn_cancel.setProperty("footerPrimaryAction", True)
        btn_ok.setProperty("footerPrimaryAction", True)
        self.selection_buttons = btn_layout
        self.btn_toggle_all.clicked.connect(self._alternar_marcacao)
        btn_restore.clicked.connect(self._restore_times)
        btn_cancel.clicked.connect(self._request_review_close)
        btn_ok.clicked.connect(self.accept)
        btn_layout.addWidget(btn_restore)
        btn_layout.addWidget(self.btn_toggle_all)
        btn_layout.addWidget(btn_cancel)
        btn_layout.addWidget(btn_ok)
        self.footer_scroll = HorizontalControlsScrollArea(btn_layout, self)
        layout.addWidget(self.footer_scroll)
        self._atualizar_botao_marcacao()
        layout.activate()
        from ui.widgets.fitting_table_columns import FittingTableColumns
        self._fitting_columns = FittingTableColumns(self.table)
        self._fitting_columns.columnsFitted.connect(self._update_table_height)
        self._fitting_columns.configure(settings_key=self.COLUMN_SETTINGS_KEY)
        layout.activate()
        table_width = (
            self.table.verticalHeader().width()
            + sum(self.table.columnWidth(column) for column in range(self.table.columnCount()))
            + self.table.frameWidth() * 2
        )
        buttons = (btn_restore, self.btn_toggle_all, btn_cancel, btn_ok)
        buttons_width = sum(button.sizeHint().width() for button in buttons)
        buttons_width += btn_layout.spacing() * (len(buttons) - 1)
        margins = layout.contentsMargins()
        content_width = max(table_width, buttons_width) + margins.left() + margins.right()
        self.resize(max(560, content_width), self.sizeHint().height())
        for button in (self.btn_restore, self.btn_toggle_all, self.btn_ok):
            button.setEnabled(self._review_enabled)
        self._init_review_actions()
        from ui.dialogs.analysis_help import AnalysisHelp
        self._analysis_help = AnalysisHelp(self, self.HELP_ENGINE, self._review_shortcuts)
        self._analysis_help.table = self.table
        for widget, topic in ((self.btn_review_undo, "history.undo"),
                              (self.btn_review_redo, "history.redo"),
                              (self.btn_restore, "history.restore"),
                              (self.btn_toggle_all, "checkpoints.enabled"),
                              (self.btn_ok, "output.review")):
            self._analysis_help.associate(widget, topic)
        if not self._embedded:
            install_half_screen_resize(self)

    def _analysis_title_label(self):
        return _tr_temporal("temporal_sel_titulo", "Selecionar pontos de correção")

    def _refresh_analysis_title(self):
        set_analysis_window_title(self, self._analysis_title_label(), self._title_reference_path)

    def _ensure_taskbar_entry(self):
        ensure_analysis_taskbar_entry(self)

    def showEvent(self, event):
        self._ensure_taskbar_entry()
        super().showEvent(event)
        if (not self._embedded and not event.spontaneous()
                and not getattr(self, "_analysis_positioned", False)):
            self._analysis_positioned = place_analysis_centered(self)

    def _update_table_height(self, *args):
        height = (self.table.horizontalHeader().height()
                  + self.table.verticalHeader().length()
                  + self.table.frameWidth() * 2)
        if (self.table.horizontalScrollBarPolicy() != Qt.ScrollBarPolicy.ScrollBarAlwaysOff
                and self.table.horizontalScrollBar().maximum() > self.table.horizontalScrollBar().minimum()):
            height += self.table.horizontalScrollBar().sizeHint().height()
        if self.table.verticalScrollBarPolicy() == Qt.ScrollBarPolicy.ScrollBarAlwaysOff:
            self.table.setFixedHeight(max(1, height))
        else:
            self.table.setFixedHeight(min(320, max(1, height)))

    def _create_analysis_panel(self, result):
        self.analysis_panel = TemporalAnalysisPanel(result, self, self._is_dark)
        self._analysis_help.associate(self.analysis_panel, "results.temporal")
        self._analysis_help.associate(self.analysis_panel.btn_chart, "results.temporal")
        self.lbl_operation_status = QLabel()
        self.lbl_operation_status.setWordWrap(True)
        self.lbl_operation_status.hide()
        footer_layout = self.footer_scroll.parentWidget().layout()
        footer_layout.insertWidget(footer_layout.indexOf(self.footer_scroll), self.lbl_operation_status)
        if result.get("alignment_inconclusive", False):
            self.set_status(tr("analysis_inconclusive_title"))
        elif result.get("ok", False) and not result.get("transitions", []):
            self.set_status(_tr_temporal("temporal3_nada", "Nenhuma quebra de sincronia detectada. ✔"))
        return self.analysis_panel

    def attach_analysis(self, result):
        """Compõe a revisão sem vídeo com o gráfico e um único rodapé."""
        panel = self._create_analysis_panel(result)
        layout = self.layout()
        for widget in (self.explanation_label, self.hint_label, self.table):
            layout.removeWidget(widget)
        self.explanation_label.hide()
        self.hint_label.hide()
        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 0)
        content_layout.addWidget(self.table)
        self.table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._update_table_height()
        content_layout.addWidget(panel)
        self.workspace_scroll = ActivityScrollArea()
        self.workspace_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.workspace_scroll.setWidgetResizable(True)
        self.workspace_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAsNeeded)
        self.workspace_scroll.setWidget(content)
        layout.insertWidget(0, self.workspace_scroll, 1)
        self._install_project_menu()
        self.btn_ok.setText(preview_text("confirm_points"))
        unify_analysis_horizontal_scroll(self)
        self.resize(max(750, self.width()), 620)

    def _install_project_menu(self):
        self.btn_project = ThemeChevronPushButton("", self)
        self.btn_project.setObjectName("analysisProjectButton")
        self.btn_project.setAutoDefault(False)
        menu = QMenu(self.btn_project)
        self.action_export_project = menu.addAction("")
        self.action_import_project = menu.addAction("")
        self.btn_project.setMenu(menu)
        self.btn_project.setEnabled(False)
        self._retranslate_project_menu()
        self._analysis_help.associate(self.btn_project, "projects")
        self.selection_buttons.insertWidget(0, self.btn_project)

    def bind_project_actions(self, export, open_project):
        self._export_review_project = export
        self.action_export_project.triggered.connect(self.export_review_project)
        self.action_import_project.triggered.connect(open_project)
        self.btn_project.setProperty("projectActionsBound", True)
        self.btn_project.setEnabled(not self._review_running)

    def can_export_review_project(self):
        return callable(getattr(self, "_export_review_project", None)) and not self._review_running

    def export_review_project(self):
        if not self.can_export_review_project():
            return False
        return self._export_review_project() is True

    def _request_review_close(self):
        from ui.dialogs.analysis_close import request_analysis_close
        request_analysis_close(self.window() if self._embedded else self, self)

    def closeEvent(self, event):
        if not self._embedded:
            from ui.dialogs.analysis_close import confirm_analysis_close
            if not confirm_analysis_close(self, self):
                event.ignore()
                return
        super().closeEvent(event)

    def _retranslate_project_menu(self):
        from utils.analysis_project_texts import analysis_project_text

        if hasattr(self, "btn_project"):
            self.btn_project.setText(analysis_project_text("button"))
            self.action_export_project.setText(analysis_project_text("export"))
            self.action_import_project.setText(analysis_project_text("import"))

    def configure_sync_menu(self, has_video, cancel_callback):
        self._sync_has_video = bool(has_video)
        self.btn_ok.clicked.disconnect(self.accept)
        self.sync_menu = QMenu(self.btn_ok)
        self.action_sync_video = self.sync_menu.addAction(tr("btn_sincronizar_video"))
        self.action_sync_audio = self.sync_menu.addAction(_as_tr("btn", "Sincronizar Áudio"))
        self.action_sync_video.triggered.connect(lambda: self._request_sync(False))
        self.action_sync_audio.triggered.connect(lambda: self._request_sync(True))
        self.btn_ok.setMenu(self.sync_menu)
        self.selection_buttons.removeWidget(self.btn_cancel)
        self.selection_buttons.insertWidget(
            self.selection_buttons.indexOf(self.btn_ok), self.btn_cancel)
        self._sync_cancel_button = QPushButton(tr("btn_cancelar"), self)
        self._sync_cancel_button.setAutoDefault(False)
        self._sync_cancel_button.clicked.connect(cancel_callback)
        self._sync_cancel_button.hide()
        self.selection_buttons.insertWidget(
            self.selection_buttons.indexOf(self.btn_cancel), self._sync_cancel_button)
        self.hint_label.setText(self.hint_label.text() + "\n" + preview_text("synchronize_tip"))
        self.retranslate_sync_menu()
        self.set_running(False)
        from ui.dialogs.analysis_shortcuts import install_sync_shortcuts
        install_sync_shortcuts(self, self.action_sync_video, self.action_sync_audio,
                               self._sync_cancel_button)

    def retranslate_sync_menu(self):
        self._refresh_analysis_title()
        self._retranslate_project_menu()
        if self.sync_menu is None:
            return
        self.btn_ok.setText(preview_text("synchronize"))
        self.btn_cancel.setText(tr("btn_fechar"))
        self._sync_cancel_button.setText(tr("btn_cancelar"))
        self.action_sync_video.setText(tr("btn_sincronizar_video"))
        self.action_sync_audio.setText(_as_tr("btn", "Sincronizar Áudio"))

    def _request_sync(self, audio_only):
        if self._review_running or not self._review_enabled:
            return
        if not audio_only and not self._sync_has_video:
            return
        self.sync_audio_only = audio_only
        self.accept()

    def set_status(self, text):
        self.lbl_operation_status.setText(text)
        self.lbl_operation_status.setVisible(bool(text))

    def set_running(self, running):
        self._review_running = bool(running)
        if hasattr(self, "btn_project"):
            self.btn_project.setEnabled(not running and bool(self.btn_project.property("projectActionsBound")))
        self._update_review_actions()
        self.table.setEnabled(not running and self._review_enabled)
        for name in ("btn_restore", "btn_restore_point", "btn_toggle_all", "btn_ok"):
            button = getattr(self, name, None)
            if button is not None:
                button.setEnabled(not running and self._review_enabled)
        if running:
            self.set_status(_tr_temporal("temporal_aplicando", "Aplicando correção temporal..."))
        if self.sync_menu is not None:
            self.action_sync_audio.setEnabled(not running and self._review_enabled)
            self.action_sync_video.setEnabled(not running and self._review_enabled and self._sync_has_video)
            self._sync_cancel_button.setVisible(running)

    def set_review_enabled(self, enabled):
        """Permite consultar o resultado sem liberar correções indisponíveis."""
        self._review_enabled = bool(enabled and self.table.rowCount())
        self.set_running(False)

    def set_finished(self, can_apply):
        # A revisão manual continua disponível, com as validações existentes.
        self.set_running(False)

    def set_video_cut(self, row: int, audio_cut: float, video_time: float) -> None:
        """Importa uma escolha explícita, preservando o timestamp além dos ms."""
        self._formatting = True
        try:
            self._video_refined_cuts[row] = float(audio_cut)
            self._video_refined_times[row] = float(video_time)
            self.table.item(row, 1).setText(format_time(audio_cut)[:12])
            self.table.item(row, 2).setText(format_time(video_time)[:12])
        finally:
            self._formatting = False
        self._check_item_color(self.table.item(row, 2))
        self._record_review_state()

    def _refresh_video_cuts(self):
        """Converte os horários editados usando a mesma régua do player."""
        if self._formatting:
            return
        self._formatting = True
        try:
            selected = self._selected_jump_rows()
            initial_row = min(selected) if selected and getattr(self, "_initial_sync", None) else None
            for row in range(self.table.rowCount()):
                guide_item = self.table.item(row, 2)
                audio_item = self.table.item(row, 1)
                text = guide_item.text().strip()
                if (text == format_time(self._original_video_times[row])[:12]
                        and row not in self._video_refined_times and not self._jump_drafts):
                    self._video_refined_cuts.pop(row, None)
                    cut = self._original_audio_cuts[row]
                    if row == initial_row:
                        try:
                            cut = self._reference_audio_cut(row, self._original_video_times[row])
                        except (ValueError, TypeError, IndexError):
                            pass
                    audio_item.setText(format_time(cut)[:12])
                    continue
                video_time = self._video_refined_times.get(row, _parse_time_text(text))
                if video_time is None:
                    self._video_refined_cuts.pop(row, None)
                    audio_item.setText("")
                    continue
                self._video_refined_times[row] = video_time
                try:
                    cut = self._reference_audio_cut(row, video_time)
                except (ValueError, TypeError, IndexError):
                    self._video_refined_cuts.pop(row, None)
                    audio_item.setText("")
                    continue
                self._video_refined_cuts[row] = cut
                audio_item.setText(format_time(cut)[:12])
        finally:
            self._formatting = False

    def _reference_audio_cut(self, row, video_time):
        if callable(self._to_audio_cut):
            cut = float(self._to_audio_cut(self, row, video_time))
        else:
            base = self._original_video_times[row] - self._original_audio_cuts[row]
            cut = video_time - base
        return 0.0 if row in getattr(self, "_manual_break_rows", ()) and abs(cut) < 1e-9 else cut

    def get_point_selection(self, row: int) -> dict:
        """Lê uma linha inclusive quando ela ainda não está marcada."""
        item = self.table.item(row, 1)
        original = format_time(self._original_audio_cuts[row])[:12]
        edited = item.text().strip() != original
        rows = self._selected_jump_rows() | {row}
        jump = self._effective_jumps(rows)[row]
        return {
            "index": row,
            "audio_cut": self._video_refined_cuts.get(row, _parse_time_text(item.text()) if edited else None),
            "jump": jump if abs(jump - self._original_jumps[row]) > 1e-9 else None,
            "loop": self.table.item(row, 4).checkState() == Qt.CheckState.Checked,
            "_video_refined": row in self._video_refined_cuts,
        }

    def _selected_jump_rows(self):
        return {row for row in range(self.table.rowCount())
                if self.table.item(row, 0).checkState() == Qt.CheckState.Checked}

    def _effective_jumps(self, rows, *, drafts=None, original_jumps=None):
        """Recalcula saltos preservando também os atrasos finais manuais."""
        if not self._allow_manual_jump:
            return {row: self._original_jumps[row] for row in rows}
        original_level = 0.
        level = self._initial_sync[1] if getattr(self, "_initial_sync", None) else 0.
        jumps = {}
        drafts = self._jump_drafts if drafts is None else drafts
        original_jumps = self._original_jumps if original_jumps is None else original_jumps
        for row in sorted(rows):
            original_level += original_jumps[row]
            target_level = drafts.get(row, original_level)
            jump = target_level - level
            if abs(jump) < 1e-9:
                jump = 0.0
            jumps[row] = jump
            level += jump
        return jumps

    def _refresh_jump_cells(self):
        if not self._allow_manual_jump:
            return
        selected = self._selected_jump_rows()
        self._jump_drafts = {row: value for row, value in self._jump_drafts.items() if row in selected}
        jumps = self._effective_jumps(selected)
        formatting = self._formatting
        self._formatting = True
        try:
            for row in range(self.table.rowCount()):
                jump = jumps.get(row, self._opening_jump(row))
                item = self.table.item(row, 3)
                flags = Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable
                if row in selected:
                    flags |= Qt.ItemFlag.ItemIsEditable
                item.setFlags(flags)
                item.setText(f"{format_milliseconds(jump * 1000, always_sign=True)} ms")
                self._check_item_color(item)
                loop = self.table.item(row, 4)
                cut = self._video_refined_cuts.get(row, self._original_audio_cuts[row])
                loop_available = jump > 0 and not (row in getattr(self, "_manual_break_rows", ()) and cut <= 0)
                if loop_available:
                    loop.setFlags(Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsUserCheckable)
                    loop.setText("")
                else:
                    loop.setCheckState(Qt.CheckState.Unchecked)
                    loop.setFlags(Qt.ItemFlag.NoItemFlags)
                    loop.setText("-")
                loop.setToolTip(_tr_temporal(
                    "temporal_sel_loop_tooltip" if loop_available else "temporal_sel_loop_indisponivel",
                    "Loop só pode ser usado quando a correção adiciona tempo ao áudio."))
        finally:
            self._formatting = formatting

    def _jump_drafts_for_value(self, row, value, jumps):
        if value is None or not math.isfinite(value) or 1e-9 < abs(value) < 0.001 - 1e-9:
            raise ValueError(preview_text("jump_invalid"))
        drafts = dict(self._jump_drafts)
        if abs(value - jumps[row]) < 1e-9:
            return drafts
        drafts.pop(row, None)
        if abs(value - self._effective_jumps(jumps, drafts=drafts)[row]) > 1e-9:
            before = sum(jump for point, jump in jumps.items() if point < row)
            if getattr(self, "_initial_sync", None):
                before += self._initial_sync[1]
            drafts[row] = before + value
        return drafts

    def _edit_jump(self, item, *, exact_value=None):
        row = item.row()
        previous = dict(self._jump_drafts)
        previous_cuts = dict(self._video_refined_cuts)
        previous_times = dict(self._video_refined_times)
        previous_loops = [self.table.item(i, 4).checkState() for i in range(self.table.rowCount())]
        try:
            selected = self._selected_jump_rows()
            if row not in selected:
                raise ValueError(preview_text("jump_invalid"))
            jumps = self._effective_jumps(selected)
            current = jumps[row]
            displayed = f"{format_milliseconds(current * 1000, always_sign=True)} ms"
            value = exact_value
            if value is None:
                value = current if item.text().strip() == displayed else _parse_jump_text(item.text())
            if value is None or not math.isfinite(value):
                raise ValueError(preview_text("jump_invalid"))
            if abs(value - current) < 1e-9:
                self._refresh_jump_cells()
                return
            self._jump_drafts = self._jump_drafts_for_value(row, value, jumps)
            self._refresh_jump_cells()
            self._refresh_video_cuts()
            error = self._jump_plan_error()
            if error:
                raise ValueError(error)
        except (ValueError, TypeError, IndexError) as error:
            self._jump_drafts = previous
            self._video_refined_cuts = previous_cuts
            self._video_refined_times = previous_times
            self._refresh_jump_cells()
            self._refresh_video_cuts()
            self._formatting = True
            try:
                for i, state in enumerate(previous_loops):
                    self.table.item(i, 4).setCheckState(state)
            finally:
                self._formatting = False
            self._avisar(str(error))

    def _jump_plan_error(self):
        if self._jump_drafts and any(
                not math.isfinite(jump) or 1e-9 < abs(jump) < 0.001 - 1e-9
                for jump in self._effective_jumps(self._selected_jump_rows()).values()):
            return preview_text("jump_invalid")
        if callable(self._validate_jumps):
            try:
                return self._validate_jumps(self)
            except (ValueError, TypeError, IndexError) as error:
                return str(error)
        return None

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and not self._embedded:
            from ui.dialogs.analysis_close import confirm_analysis_escape
            confirm_analysis_escape(self, self, event)
            return
        super().keyPressEvent(event)

    def done(self, result):
        if result == QDialog.DialogCode.Accepted and self.analysis_panel is not None:
            # As mesmas validações de accept() precedem este sinal. A janela
            # permanece aberta para progresso, cancelamento e nova revisão.
            self.correctionsConfirmed.emit()
            return
        preview = self._video_refinement
        if preview is not None:
            preview.reject()
            self._video_refinement = None
        super().done(result)

    @staticmethod
    def _auto_format_time(texto: str) -> str:
        digits = re.sub(r"\D", "", texto or "")[:9]
        if not digits:
            return ""
        resultado = ""
        limites = (2, 2, 2, 3)
        separadores = (":", ":", ".")
        pos = 0
        for i, tam in enumerate(limites):
            if pos >= len(digits):
                break
            resultado += digits[pos:pos + tam]
            pos += tam
            if pos < len(digits):
                resultado += separadores[i]
        return resultado

    def _on_cell_changed(self, item):
        if self._formatting:
            return
        if item is not None and item.column() == 0:
            self._atualizar_botao_marcacao()
            self._refresh_jump_cells()
            self._refresh_video_cuts()
            return
        if item is None or item.column() not in (2, 3):
            return
        if item.column() == 3:
            if self._allow_manual_jump:
                self._edit_jump(item)
                return
            self._check_item_color(item)
            self._refresh_video_cuts()
            return
        if item.row() in self._video_refined_times:
            if item.text().strip() != format_time(self._video_refined_times[item.row()])[:12]:
                self._video_refined_cuts.pop(item.row(), None)
                self._video_refined_times.pop(item.row(), None)
        self._formatting = True
        formatado = self._auto_format_time(item.text())
        if formatado != item.text():
            item.setText(formatado)
        self._formatting = False
        self._refresh_video_cuts()
        self._check_item_color(item)

    def _check_item_color(self, item):
        if item is None or item.column() not in (2, 3):
            return
        row = item.row()
        if row >= self.table.rowCount():
            return
        if item.column() == 3:
            selected = self._selected_jump_rows()
            value = self._effective_jumps(selected).get(row, self._opening_jump(row))
            previous_edits = sorted(point for point in self._jump_drafts if point < row and point in selected)
            self._style_correction(
                item, value, self._opening_jump(row), manual=row in self._jump_drafts,
                source=previous_edits[-1] + 1 if previous_edits else None,
                hint=preview_text("jump_edit_tip") if self._allow_manual_jump else
                     preview_text("correction_column_tip"))
            return
        original_text = (
            f"{format_time(self._original_video_times[row])[:12]}"
            if item.column() == 2 else f"{format_milliseconds(self._original_jumps[row] * 1000, always_sign=True)} ms"
        )
        modified_color = QColor("#005999" if item.column() == 2 and not self._is_dark else "#f1c40f")
        if item.column() == 2 and row in self._video_refined_cuts:
            item.setForeground(modified_color)
            item.setToolTip(preview_text("manual_tooltip", time=format_time(self._video_refined_times[row])))
        elif item.text().strip() != original_text:
            item.setForeground(modified_color)
            tooltip = (
                _tr_temporal("temporal_sel_tooltip_detectado", "Detectado pela análise: {v}")
                if item.column() == 2 else preview_text("jump_detected_tip", v="{v}")
            )
            item.setToolTip(tooltip.format(v=original_text))
        else:
            if self._default_fg is not None:
                item.setForeground(self._default_fg)
            if item.column() == 2:
                item.setToolTip("")
            elif self._allow_manual_jump:
                item.setToolTip(preview_text("jump_edit_tip"))

    def _opening_jump(self, row):
        return self._original_jumps[row]

    def _style_correction(self, item, value, opening, *, manual=False, source=None, hint=""):
        """Destaca diferenças visíveis na correção ou no deslocamento em ms."""
        changed = (round((value - opening) * 1000) != 0
                   or round(value * 1000) != round(opening * 1000))
        palette = obter_paleta_destaque_correcao(self._is_dark)
        item.setBackground(QBrush(QColor(palette["background"])) if changed else QBrush())
        item.setForeground(QBrush(QColor(palette["foreground"])) if changed else self._default_fg)
        if changed:
            if manual:
                description = preview_text("correction_manual_tip")
            elif source is not None:
                description = preview_text("correction_auto_source_tip", checkpoint=source)
            else:
                description = preview_text("correction_auto_tip")
            opening_text = f"{format_milliseconds(opening * 1000, always_sign=True)} ms"
            item.setToolTip(description + "\n" + preview_text(
                "correction_opening_tip", v=opening_text) + "\n" + hint)
        else:
            item.setToolTip(hint)

    def _set_all(self, state):
        with self._review_edit():
            for row in range(self.table.rowCount()):
                item = self.table.item(row, 0)
                if item:
                    item.setCheckState(state)
            self._atualizar_botao_marcacao()

    def _todos_pontos_marcados(self) -> bool:
        checks = [
            self.table.item(row, 0)
            for row in range(self.table.rowCount())
        ]
        checks = [item for item in checks if item is not None]
        return bool(checks) and all(
            item.checkState() == Qt.CheckState.Checked
            for item in checks
        )

    def _atualizar_botao_marcacao(self):
        if not hasattr(self, "btn_toggle_all"):
            return
        key, fallback = (
            ("temporal_sel_desmarcar_todos", "Desmarcar todos")
            if self._todos_pontos_marcados()
            else ("temporal_sel_marcar_todos", "Marcar todos")
        )
        self.btn_toggle_all.setText(_tr_temporal(key, fallback))

    def _alternar_marcacao(self):
        state = (
            Qt.CheckState.Unchecked
            if self._todos_pontos_marcados()
            else Qt.CheckState.Checked
        )
        self._set_all(state)

    def _restore_point_values(self, row):
        self._jump_drafts.pop(row, None)
        self._video_refined_cuts.pop(row, None)
        self._video_refined_times.pop(row, None)
        item = self.table.item(row, 1)
        if item and row < len(self._original_audio_cuts):
            item.setText(f"{format_time(self._original_audio_cuts[row])[:12]}")
        guide_item = self.table.item(row, 2)
        guide_item.setText(format_time(self._original_video_times[row])[:12])
        if self._allow_manual_jump:
            jump_item = self.table.item(row, 3)
            if jump_item and row < len(self._original_jumps):
                jump_item.setText(
                    f"{format_milliseconds(self._original_jumps[row] * 1000, always_sign=True)} ms")

    def _restore_point(self, row):
        if not 0 <= row < self.table.rowCount():
            return
        self._formatting = True
        try:
            self._restore_point_values(row)
            self._check_item_color(self.table.item(row, 2))
            self._check_item_color(self.table.item(row, 3))
        finally:
            self._formatting = False

        self._refresh_jump_cells()
        self._refresh_video_cuts()
        self._record_review_state()

    def _restore_times(self):
        self._jump_drafts.clear()
        self._formatting = True
        self._video_refined_cuts.clear()
        self._video_refined_times.clear()
        for row in range(self.table.rowCount()):
            self._restore_point_values(row)
        self._formatting = False
        self._refresh_jump_cells()
        self._refresh_video_cuts()
        for row in range(self.table.rowCount()):
            self._check_item_color(self.table.item(row, 2))
            self._check_item_color(self.table.item(row, 3))
        self._record_review_state()

    def _avisar(self, texto: str):
        msg = analysis_message_box(self, self.window())
        msg.setIcon(QMessageBox.Icon.Warning)
        msg.setWindowTitle(tr("popup_aviso"))
        msg.setText(texto)
        msg.setStandardButtons(QMessageBox.StandardButton.Ok)
        msg.exec()

    def accept(self):
        if not self._review_enabled:
            return
        self._refresh_video_cuts()
        error = self._jump_plan_error()
        if error:
            self._avisar(error)
            return
        manual_rows = getattr(self, "_manual_break_rows", ())
        checked_rows = [row for row, jump in sorted(self._effective_jumps(self._selected_jump_rows()).items())
                        if row not in manual_rows or jump != 0.]
        prev_t = None
        for row in checked_rows:
            guide_item = self.table.item(row, 2)
            video_time = _parse_time_text(guide_item.text())
            if video_time is None:
                self._avisar(_tr_temporal("temporal_sel_erro_formato", "Tempo inválido na linha {n}: '{v}'.")
                             .format(n=row + 1, v=guide_item.text()))
                return
            video_time = self._video_refined_times.get(row, video_time)
            if self._guide_dur > 0 and not 0.0 <= video_time <= self._guide_dur:
                self._avisar(_tr_temporal("temporal_sel_erro_limite", "O tempo da linha {n} está fora da duração do arquivo ({v}).")
                             .format(n=row + 1, v=format_time(self._guide_dur)[:12]))
                return
            item = self.table.item(row, 1)
            texto = item.text() if item else ""
            t = _parse_time_text(texto)
            if t is None:
                self._avisar(_tr_temporal(
                    "temporal_sel_erro_formato",
                    "Tempo inválido na linha {n}: '{v}'.\nUse HH:MM:SS.mmm, MM:SS.mmm ou segundos."
                ).format(n=row + 1, v=texto))
                return
            audio_cut = self._video_refined_cuts.get(row, t)
            manual = row in getattr(self, "_manual_break_rows", ())
            initial_break = manual and audio_cut <= 0
            if self._dubbed_dur > 0 and (audio_cut > self._dubbed_dur or audio_cut < 0 and not manual):
                self._avisar(_tr_temporal(
                    "temporal_sel_erro_limite",
                    "O tempo da linha {n} está fora da duração do arquivo ({v})."
                ).format(n=row + 1, v=format_time(self._dubbed_dur)[:12]))
                return
            if prev_t is not None and not initial_break and t <= prev_t + 1.0:
                self._avisar(_tr_temporal(
                    "temporal_sel_erro_ordem",
                    "Os tempos marcados devem estar em ordem crescente e com pelo menos 1s de distância (linha {n})."
                ).format(n=row + 1))
                return
            if not initial_break:
                prev_t = t
            if row in self._video_refined_cuts and callable(self._validate_cut):
                try:
                    error = self._validate_cut(self, row, self._video_refined_cuts[row])
                except (ValueError, TypeError, IndexError) as exc:
                    error = str(exc)
                if error:
                    self._avisar(error)
                    return
            if self._allow_manual_jump:
                jump_item = self.table.item(row, 3)
                jump = _parse_jump_text(jump_item.text() if jump_item else "")
                if jump is None or not math.isfinite(jump):
                    self._avisar(
                        "Correção inválida na linha {n}: '{v}'. Use milissegundos, por exemplo {exemplo} ms."
                        .format(n=row + 1, v=jump_item.text() if jump_item else "",
                                exemplo=format_milliseconds(-1200))
                    )
                    return
        super().accept()

    def get_selected(self) -> list:
        return [self.get_point_selection(row) for row in sorted(self._selected_jump_rows())]
