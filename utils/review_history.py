"""Histórico limitado e validação dos ajustes de checkpoints em memória."""

from copy import deepcopy
import math

from utils.review_texts import review_text


def _invalid():
    return ValueError(review_text("invalid"))


def _number(value):
    return type(value) in (int, float) and math.isfinite(value)


def row_map(values, count):
    if not isinstance(values, dict):
        raise _invalid()
    result = {}
    for key, value in values.items():
        if not (type(key) is int or isinstance(key, str) and key.isdecimal()):
            raise _invalid()
        row = int(key)
        if not 0 <= row < count or row in result or not _number(value):
            raise _invalid()
        result[row] = float(value)
    return result


def row_set(values, count):
    if (not isinstance(values, list) or any(type(row) is not int or not 0 <= row < count for row in values)
            or len(set(values)) != len(values)):
        raise _invalid()
    return set(values)


def normalize_review_state(state, count, kind):
    if not isinstance(state, dict):
        raise _invalid()
    result = deepcopy(state)
    for key in ("selected", "loops"):
        result[key] = sorted(row_set(state.get(key), count))
    times = state.get("video_times")
    if not isinstance(times, list) or len(times) != count or any(not isinstance(v, str) or len(v) > 40 for v in times):
        raise _invalid()
    for key in ("jump_drafts", "video_refined_times", "video_refined_cuts"):
        result[key] = row_map(state.get(key), count)
    previews = state.get("audio_previews", {})
    if not isinstance(previews, dict):
        raise _invalid()
    row_map({row: 0 for row in previews}, count)
    for preview in previews.values():
        if (not isinstance(preview, dict) or not isinstance(preview.get("plan"), dict)
                or not _number(preview["plan"].get("center"))
                or not _number(preview.get("start")) or not _number(preview.get("end"))
                or not 0 <= preview["start"] < preview["end"]):
            raise _invalid()
    result["audio_previews"] = {int(row): deepcopy(preview) for row, preview in previews.items()}
    if kind == "breaks":
        for key in ("delay_values", "correction_drafts"):
            result[key] = row_map(state.get(key), count)
        if len(result["delay_values"]) != count:
            raise _invalid()
        result["reviewed_rows"] = sorted(row_set(state.get("reviewed_rows"), count))
        result["manual_audio_rows"] = sorted(row_set(state.get("manual_audio_rows", []), count))
        modes = state.get("fill_modes", {row: "loop" for row in result["loops"]})
        if (not isinstance(modes, dict) or any(
                not isinstance(mode, str) or mode not in {"auto", "silencio", "loop"}
                for mode in modes.values())):
            raise _invalid()
        row_map({row: 0 for row in modes}, count)
        result["fill_modes"] = {int(row): mode for row, mode in modes.items()}
    return result


class ReviewHistory:
    """Snapshots independentes; uma nova edição elimina somente os refazeres."""

    def __init__(self, state, limit=100):
        self.limit = max(2, limit)
        self.states = [deepcopy(state)]
        self.index = 0

    def push(self, state):
        if state == self.states[self.index]:
            return
        self.states[self.index + 1:] = [deepcopy(state)]
        if len(self.states) > self.limit:
            self.states.pop(0)
        self.index = len(self.states) - 1

    def move(self, step):
        target = self.index + step
        if not 0 <= target < len(self.states):
            return None
        self.index = target
        return deepcopy(self.states[target])
