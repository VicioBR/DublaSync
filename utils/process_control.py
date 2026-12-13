"""Encerramento previsível de processos externos usados pelos workers."""

from __future__ import annotations

import subprocess
import os
import threading
import time
from collections import deque
from contextlib import contextmanager
from contextvars import ContextVar
from utils.crash_journal import diagnostic_command, record_event


_cancellation_check = ContextVar("dublasync_process_cancellation", default=None)


def process_creationflags():
    """Oculta o console dos processos auxiliares no Windows."""
    return subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0


@contextmanager
def process_cancellation(cancel_check):
    """Propaga o cancelamento aos processos auxiliares do worker atual."""
    token = _cancellation_check.set(cancel_check)
    try:
        yield
    finally:
        _cancellation_check.reset(token)


@contextmanager
def monitor_process(process, cancel_check=None):
    """Interrompe leituras bloqueadas de pipes quando a operação é cancelada."""
    check = cancel_check or _cancellation_check.get()
    if check is None:
        yield process
        return
    if check():
        terminate_process(process)
        raise InterruptedError()
    stopped = threading.Event()

    def watch():
        while not stopped.wait(0.05):
            if check():
                terminate_process(process)
                return

    watcher = threading.Thread(target=watch, name="DublaSyncProcessMonitor", daemon=True)
    watcher.start()
    try:
        yield process
        if check():
            raise InterruptedError()
    finally:
        stopped.set()
        watcher.join(timeout=0.1)


@diagnostic_command
def run_cancellable(args, *, cancel_check=None, timeout=None, check=False,
                    capture_output=False, input=None, on_started=None, **kwargs):
    """Equivalente a subprocess.run, com cancelamento durante communicate."""
    cancellation = cancel_check or _cancellation_check.get()
    if cancellation is None and on_started is None:
        return subprocess.run(args, timeout=timeout, check=check,
                              capture_output=capture_output, input=input, **kwargs)
    if cancellation is not None and cancellation():
        raise InterruptedError()
    if capture_output:
        if kwargs.get("stdout") is not None or kwargs.get("stderr") is not None:
            raise ValueError("capture_output não pode ser combinado com stdout/stderr.")
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    if input is not None:
        if kwargs.get("stdin") is not None:
            raise ValueError("input não pode ser combinado com stdin.")
        kwargs["stdin"] = subprocess.PIPE
    process = subprocess.Popen(args, **kwargs)
    record_event("process.started", pid=process.pid, command=args)
    started = time.monotonic()
    try:
        if on_started is not None:
            on_started(process)
        while True:
            if cancellation is not None and cancellation():
                raise InterruptedError()
            elapsed = time.monotonic() - started
            if timeout is not None and elapsed >= timeout:
                raise subprocess.TimeoutExpired(args, timeout)
            interval = min(0.1, timeout - elapsed) if timeout is not None else 0.1
            try:
                stdout, stderr = process.communicate(input=input, timeout=interval)
                break
            except subprocess.TimeoutExpired:
                input = None
        if cancellation is not None and cancellation():
            raise InterruptedError()
        result = subprocess.CompletedProcess(args, process.returncode, stdout, stderr)
        if check:
            result.check_returncode()
        return result
    finally:
        terminate_process(process)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


@diagnostic_command
def run_streaming(args, on_line, *, cancel_check=None, on_started=None,
                  tail_lines=200, creationflags=None):
    """Executa um processo textual, notificando progresso sem bloquear o cancelamento.

    O chamador interpreta as linhas e os códigos de retorno de cada ferramenta.
    Saídas binárias de prévias continuam usando seu leitor com memória limitada.
    """
    check = cancel_check or _cancellation_check.get()
    if check is not None and check():
        raise InterruptedError()
    process = subprocess.Popen(
        args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        encoding="utf-8", errors="replace",
        creationflags=process_creationflags() if creationflags is None else creationflags,
    )
    tail = deque(maxlen=tail_lines)
    record_event("process.started", pid=process.pid, command=args)
    try:
        if on_started is not None:
            on_started(process)
        with monitor_process(process, check):
            for line in process.stdout:
                if check is not None and check():
                    raise InterruptedError()
                if line.strip():
                    tail.append(line.strip())
                on_line(line)
            process.wait()
        return subprocess.CompletedProcess(args, process.returncode, "\n".join(tail), None)
    finally:
        terminate_process(process)
        for pipe in (process.stdin, process.stdout, process.stderr):
            if pipe is not None:
                pipe.close()


def terminate_process(process: subprocess.Popen | None, timeout: float = 2.0) -> None:
    """Solicita encerramento e força a parada se o processo não responder."""

    if process is None or process.poll() is not None:
        return
    record_event("process.terminate", pid=process.pid, timeout=timeout)
    try:
        process.terminate()
        process.wait(timeout=timeout)
        return
    except (OSError, subprocess.TimeoutExpired):
        pass
    try:
        process.kill()
        process.wait(timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        pass


def terminate_process_async(process: subprocess.Popen | None, timeout: float = 2.0) -> None:
    """Encerra sem bloquear a thread da interface."""

    if process is None or process.poll() is not None:
        return
    threading.Thread(
        target=terminate_process,
        args=(process, timeout),
        name="DublaSyncProcessTerminator",
        daemon=True,
    ).start()
