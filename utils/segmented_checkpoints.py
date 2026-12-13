"""Adapta o plano da análise segmentada aos checkpoints sem trocar seu motor de correção."""

from copy import deepcopy
import math

from utils import sincronia_trechos as st
from utils.audio_move import limit_initial_move
from utils.segmented_texts import tr


class SegmentedCheckpointPlan:
    def __init__(self, detected, current, selected, cut_overrides=None):
        self.detected = deepcopy(detected)
        self.current = deepcopy(current)
        self.selected = set(selected)
        self.cut_overrides = dict(cut_overrides or {})
        self.reference_start = float(current.get("inicio_ref", 0.0))
        count = len(current["ops"])
        if (len(current["trechos"]) != count + 1
                or len(detected["ops"]) != count
                or len(detected["trechos"]) != count + 1):
            raise ValueError(tr("trechos_plano_invalido"))
        self.initial_delay = float(current["trechos"][0]["nivel"]) + self.reference_start
        self.detected_delays = [float(t.get("nivel_sugerido", t["nivel"])) + self.reference_start
                                for t in detected["trechos"][1:]]
        self.delays = [float(t["nivel"] if row in self.selected else t.get("nivel_sugerido", t["nivel"]))
                       + self.reference_start for row, t in enumerate(current["trechos"][1:])]
        self.detected_times = [float(x) + float(t["nivel"]) + self.reference_start
                               for (x, _), t in zip(detected["ops"], detected["trechos"])]
        # A quebra estimada é uma referência separada da posição do checkpoint.
        self.break_times = [
            (float(t["quebra_detectada"]) + self.reference_start
             if t.get("quebra_detectada") is not None else None)
            for t in detected["trechos"][1:]]
        _, _, applied_levels, _ = st.plano_selecionado(
            current["trechos"], current["ops"], self.selected)
        self.times = [float(self.cut_overrides.get(i, x)) + applied_levels[i] + self.reference_start
                      if i in self.selected else float(x) + current["trechos"][i]["nivel"] + self.reference_start
                      for i, (x, _) in enumerate(current["ops"])]

    def moved_initial_delay(self, initial_move_ms, initial_sync_delta=0.):
        base = self.initial_delay + initial_sync_delta
        return base + limit_initial_move(self.current["dur_dub"], base, initial_move_ms) / 1000

    def context(self, row, delays, times, selected, *, initial_move_ms=0, initial_sync_delta=0.):
        """O detector corta no início da emenda, inclusive nos saltos negativos."""
        before = self.moved_initial_delay(initial_move_ms, initial_sync_delta)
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

    def without_breaks(self, removed):
        retained = [row for row in range(len(self.delays)) if row not in removed]

        def filter_analysis(analysis):
            sections = analysis["trechos"]
            remaining = [sections[0], *(sections[row + 1] for row in retained)]
            operations = []
            for index, row in enumerate(retained):
                before = remaining[index]["nivel"]
                time = analysis["ops"][row][0] + sections[row]["nivel"]
                operations.append((time - before, remaining[index + 1]["nivel"] - before))
            return {**analysis, "ops": operations, "trechos": remaining}

        detected, current = filter_analysis(self.detected), filter_analysis(self.current)
        selected = {index for index, row in enumerate(retained) if row in self.selected}
        _, _, levels, _ = st.plano_selecionado(current["trechos"], current["ops"], selected)
        overrides = {index: self.times[retained[index]] - levels[index] - self.reference_start
                     for index in selected}
        return SegmentedCheckpointPlan(detected, current, selected, overrides)

    def with_manual_breaks(self, entries):
        detected, current = deepcopy(self.detected), deepcopy(self.current)
        selected = set(self.selected)
        overrides = dict(self.cut_overrides)
        for entry in entries:
            row, time, _ = entry[:3]
            for analysis in (detected, current):
                previous = analysis["trechos"][row]
                level = previous["nivel"]
                analysis["ops"].insert(row, (time - self.reference_start - level, 0.))
                analysis["trechos"].insert(row + 1, {"nivel": level, "pts": [], "manual_break": True})
            selected = {point + (point >= row) for point in selected}
            overrides = {point + (point >= row): cut for point, cut in overrides.items()}
        return SegmentedCheckpointPlan(detected, current, selected, overrides)

    def build(self, delays, times, selected, *, initial_move_ms=0, initial_sync_delta=0.):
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
        if initial_sync_delta or (selected and initial_move_ms):
            initial = self.moved_initial_delay(initial_move_ms if selected else 0, initial_sync_delta)
            delta = initial - self.initial_delay
            revised["trechos"][0]["nivel"] = initial - self.reference_start
            if revised["ops"]:
                cut, jump = revised["ops"][0]
                revised["ops"][0] = (cut - delta, jump - delta)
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
                actual_cut = self.context(row, delays, times, selected, initial_move_ms=initial_move_ms,
                                          initial_sync_delta=initial_sync_delta)["cut"]
                if abs(actual_cut - cut) > 1e-9:
                    overrides[row] = actual_cut
        # Usa a validação do próprio detector, sem fallback ou nova detecção.
        st.plano_selecionado(revised["trechos"], revised["ops"], selected,
                            revised["dur_dub"], overrides, inicio_ref=self.reference_start)
        return revised, overrides
