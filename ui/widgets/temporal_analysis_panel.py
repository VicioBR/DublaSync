"""Gráfico da análise e conteúdo informativo exibido em Ajuda."""

from html import escape

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QSizePolicy, QVBoxLayout, QWidget

from ui.widgets.residual_chart import ResidualChartWidget
from ui.widgets.theme_chevron_button import ThemeChevronToolButton
from utils.media_preview_texts import preview_text
from utils.number_format import format_milliseconds
from utils.temporal_threshold import DEFAULT_NEGATIVE_VARIATION_MS, DEFAULT_VARIATION_MS, format_variation_limits
from utils.translation_helpers import tr_or_fallback as _tr_temporal
from utils.translations import get_idioma, tr


class TemporalAnalysisPanel(QWidget):
    layoutChanged = Signal()

    def __init__(self, result, parent=None, is_dark=True):
        super().__init__(parent)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        self.btn_chart = self._toggle_button(_tr_temporal(
            "temporal3_titulo_grafico", "Gráfico de sincronização"), True)
        layout.addWidget(self.btn_chart, 0, Qt.AlignmentFlag.AlignLeft)
        self.chart_body = QWidget()
        chart_layout = QVBoxLayout(self.chart_body)
        chart_layout.setContentsMargins(0, 0, 0, 0)
        # O componente, os dados e as interações são os mesmos da janela antiga.
        self.chart = ResidualChartWidget(self.chart_body, is_dark)
        self.chart.set_caption(_tr_temporal(
            "temporal3_subtitulo_grafico", "Sincronia medida ao longo do vídeo"))
        self.chart.setMinimumSize(560, 260)
        self.chart.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.chart.set_data(result.get("anchors", []), result.get("slope", 0.0),
                            result.get("intercept", 0.0), result.get("scale", 1.0))
        chart_layout.addWidget(self.chart)
        layout.addWidget(self.chart_body)
        self.btn_chart.toggled.connect(
            lambda expanded: self._toggle_section(self.btn_chart, self.chart_body, expanded))
        separator = "," if get_idioma() in {"pt", "es"} else "."
        self._explanation_text = tr("temporal3_explicacao").format(limite=format_variation_limits(
            result.get("min_variation", DEFAULT_VARIATION_MS / 1000.0),
            result.get("min_negative_variation", result.get("min_variation", DEFAULT_NEGATIVE_VARIATION_MS / 1000.0)),
            separator))
        self._metrics_text = _tr_temporal(
            "temporal3_det_linha",
            "score {score} | âncoras {ancoras} | resíduo {residuo} | escala {escala} | confiança {conf}"
        ).format(score=f"{result.get('score', 0.0):.1f}",
                 ancoras=f"{result.get('good', 0)}/{result.get('total', 0)}",
                 residuo=f"{format_milliseconds(result.get('residual_ms', 0.0), decimals=1)} ms",
                 escala=f"{result.get('scale', 1.0):.6f}", conf=result.get("confidence", "-"))
        self.set_theme(is_dark)

    def help_text(self):
        return (f"<h3>{escape(preview_text('analysis_details'))}</h3>"
                f"<p>{self._explanation_text}</p><p>{escape(self._metrics_text)}</p>")

    def _toggle_button(self, text, expanded):
        button = ThemeChevronToolButton()
        button.setText(text)
        button.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        button.setCheckable(True)
        button.setChecked(expanded)
        button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        return button

    def _toggle_section(self, button, body, expanded):
        body.setVisible(expanded)
        button.setArrowType(Qt.ArrowType.DownArrow if expanded else Qt.ArrowType.RightArrow)
        self.layoutChanged.emit()

    def set_theme(self, is_dark):
        self.chart.is_dark = bool(is_dark)
        self.chart.update()
