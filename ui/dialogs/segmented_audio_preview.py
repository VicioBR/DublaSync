"""Prévia segmentada com os controles e a reprodução compartilhados."""

from ui.dialogs.temporal_audio_preview import TemporalVideoRefinementDialog
from workers.segmented_audio_preview_worker import SegmentedAudioPreviewWorker


class SegmentedVideoRefinementDialog(TemporalVideoRefinementDialog):
    PREVIEW_WORKER = SegmentedAudioPreviewWorker
    PREVIEW_DIRECTORY_PREFIX = "dublasync_segmented_preview_"

    def _dubbed_waveform_offset(self):
        # A waveform usa o relógio do contêiner; o motor usa o início da faixa.
        return super()._dubbed_waveform_offset() - getattr(self._review_dialog, "_dubbed_start", 0.)
