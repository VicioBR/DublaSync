"""Mantém QThreads vivos até terminarem, sem esperar na thread da interface."""

from PySide6.QtCore import QCoreApplication, QTimer


_RETIRED_WORKERS = set()


def retiring_workers_pending():
    return bool(_RETIRED_WORKERS)


def retire_worker(worker, *, cancel=False, on_finished=None,
                  retained_workers=None, poll_interval_ms=25):
    if worker is None:
        return
    if cancel:
        worker.cancel()
    if worker in _RETIRED_WORKERS:
        return

    if retained_workers is not None and worker not in retained_workers:
        retained_workers.append(worker)

    def release():
        _RETIRED_WORKERS.discard(worker)
        if retained_workers is not None and worker in retained_workers:
            retained_workers.remove(worker)
        try:
            if on_finished is not None:
                on_finished()
        finally:
            worker.deleteLater()

    if not worker.isRunning():
        release()
        return
    _RETIRED_WORKERS.add(worker)
    timer = QTimer(QCoreApplication.instance())

    def poll():
        if not worker.isRunning():
            timer.stop()
            try:
                release()
            finally:
                timer.deleteLater()

    timer.timeout.connect(poll)
    timer.start(poll_interval_ms)
