"""Planos neutros para revisão manual, sem reutilizar evidência inconclusiva."""
import math


def usable_durations(reference, dubbing):
    return all(type(value) in (int, float) and math.isfinite(value) and value > 0
               for value in (reference, dubbing))


def temporal_manual_result():
    # ok significa que o plano manual pode ser editado, não alinhamento confirmado.
    return {"ok": True, "alignment_inconclusive": True, "manual_review": True,
            "first_offset": 0., "first_offset_uncertain": True,
            "anchors": [], "transitions": [], "cuts": [], "cuts_ok": False,
            "confidence": "-", "scale": 1., "slope": 0., "intercept": 0.}


def segmented_manual_result(reference, dubbing, reference_start=0., dubbed_start=0.):
    if not usable_durations(reference, dubbing):
        raise ValueError("Invalid media duration")
    # O nível é relativo à origem da faixa; o atraso efetivo inicial é zero.
    return {"manual_review": True, "trechos": [{"nivel": -reference_start, "pts": [],
             "inicio_ref": reference_start, "inicio_dub": dubbed_start}],
            "ops": [], "dur": reference, "dur_dub": dubbing, "descartes": 0,
            "inicio_ref": reference_start, "inicio_dub": dubbed_start,
            "diagnostico": {}, "pontos": [], "pontos_validos": []}
