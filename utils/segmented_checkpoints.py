"""Adapta o plano da análise segmentada aos checkpoints sem trocar seu motor de correção."""

from copy import deepcopy
import math

from utils import sincronia_trechos as st
from utils.segmented_texts import tr


class SegmentedCheckpointPlan:
    def __init__(self, detected, current, selected, cut_overrides=None):
        self.detected = deepcopy(detected)
        self.current = deepcopy(current)
        self.selected = set(selected)
        self.reference_start = float(current.get("inicio_ref", 0.0))
        count = len(current["ops"])
        if (len(current["trechos"]) != count + 1
                or len(detected["ops"]) != count
                or len(detected["trechos"]) != count + 1):
            raise ValueError(tr("trechos_plano_invalido"))
        self.initial_delay = float(current["trechos"][0]["nivel"]) + self.reference_start
        self.detected_delays = [float(t["nivel"]) + self.reference_start
                                for t in detected["trechos"][1:]]
        self.delays = [float(t["nivel"]) + self.reference_start
                       for t in current["trechos"][1:]]
        self.detected_times = [float(x) + float(t["nivel"]) + self.reference_start
                               for (x, _), t in zip(detected["ops"], detected["trechos"])]
        # A navegação usa a quebra estimada; os tempos das emendas acima
        # continuam sendo usados na correção e na restauração do plano.
        self.break_times = [
            (float(t["quebra_detectada"]) + self.reference_start
             if t.get("quebra_detectada") is not None else None)
            for t in detected["trechos"][1:]]
        _, _, applied_levels, _ = st.plano_selecionado(
            current["trechos"], current["ops"], self.selected)
        overrides = cut_overrides or {}
        self.times = [float(overrides.get(i, x)) + applied_levels[i] + self.reference_start
                      if i in self.selected else float(x) + current["trechos"][i]["nivel"] + self.reference_start
                      for i, (x, _) in enumerate(current["ops"])]

    def context(self, row, delays, times, selected):
        """O detector corta no início da emenda, inclusive nos saltos negativos."""
        before = self.initial_delay
        for i in range(row):
            if i in selected:
                before = delays[i]
        after = delays[row]
        return {"base": before, "after": after, "jump": after - before,
                "cut": times[row] - before}

    def transitions(self):
        return [dict(time=time, **{key: context[key] for key in ("jump", "cut")})
                for row, time in enumerate(self.times)
                for context in [self.context(row, self.delays, self.times, self.selected)]]

    def build(self, delays, times, selected):
        """Preserva os níveis dos demais trechos; recalcula os deltas vizinhos."""
        count = len(self.current["ops"])
        selected = set(selected)
        if (len(delays) != count or len(times) != count
                or not selected.issubset(range(count))
                or not all(math.isfinite(value) for value in [*delays, *times])):
            raise ValueError(tr("segmentada_checkpoints_valor_invalido"))
        if any(not 0.0 <= time <= self.current["dur"] + self.reference_start for time in times):
            raise ValueError(tr("segmentada_checkpoints_tempo_invalido"))
        if any(right <= left for left, right in zip(times, times[1:])):
            raise ValueError(tr("trechos_plano_invalido"))
        revised = deepcopy(self.current)
        for row, delay in enumerate(delays):
            level = delay - self.reference_start
            delta = revised["trechos"][row + 1]["nivel"] - level
            if abs(delta) > 1e-9:
                revised["trechos"], revised["ops"] = st.ajustar_trecho(
                    revised["trechos"], revised["ops"], row + 1, delta)
            if abs(delay - self.detected_delays[row]) <= 1e-9:
                # Restaurar recupera também o diagnóstico original do trecho.
                for key in ("olho", "erro_ms"):
                    revised["trechos"][row + 1].pop(key, None)
                    if key in self.detected["trechos"][row + 1]:
                        revised["trechos"][row + 1][key] = self.detected["trechos"][row + 1][key]
        overrides = {}
        for row, time in enumerate(times):
            before = revised["trechos"][row]["nivel"] + self.reference_start
            original_cut, jump = revised["ops"][row]
            cut = time - before
            if abs(cut - original_cut) <= 1e-9:
                cut = original_cut
            revised["ops"][row] = (cut, jump)
            if row in selected:
                actual_cut = self.context(row, delays, times, selected)["cut"]
                if abs(actual_cut - cut) > 1e-9:
                    overrides[row] = actual_cut
        # Usa a validação do próprio detector, sem fallback ou nova detecção.
        st.plano_selecionado(revised["trechos"], revised["ops"], selected,
                            revised["dur_dub"], overrides)
        return revised, overrides
