"""Controle de apresentação dos avisos; não interfere na leitura dos picos."""

import math


class WaveformNotice:
    DELAY = .300
    MIN_VISIBLE = .500

    def __init__(self):
        self.reset()

    def reset(self):
        self.started = None
        self.shown = None
        self.shown_at = None

    def resolve(self, now, requested, *, suppressed=False):
        """Retorna (chave visível, prazo de repintura em ms ou None)."""
        if suppressed or not requested:
            self.reset()
            return "", None
        if self.started is None:
            self.started = now
        if self.shown is None:
            remaining = self.DELAY - (now - self.started)
        elif self.shown != requested:
            remaining = self.MIN_VISIBLE - (now - self.shown_at)
        else:
            return self.shown, None
        if remaining > 1e-9:
            return self.shown or "", max(1, math.ceil(remaining * 1000))
        self.shown = requested
        self.shown_at = now
        return self.shown, None
