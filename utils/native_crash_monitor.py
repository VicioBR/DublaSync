"""Captura Windows x64 fora do processo que falhou, sem callbacks Python nele.

Usa DebugActiveProcess e MiniDumpWriteDump do Windows. Não modifica o registro,
não trata exceções da aplicação e não monitora os subprocessos de mídia.
"""

from __future__ import annotations

import ctypes as C
import datetime
import json
import os
from pathlib import Path
import platform
import subprocess
import sys
from time import monotonic, sleep


DWORD = C.c_uint32
PTR = C.c_void_p
DBG_CONTINUE = 0x00010002
DBG_EXCEPTION_NOT_HANDLED = 0x80010001


class ExceptionRecord(C.Structure):
    _fields_ = [("code", DWORD), ("flags", DWORD), ("nested", PTR), ("address", PTR),
                ("count", DWORD), ("information", C.c_size_t * 15)]


class ExceptionInfo(C.Structure):
    _fields_ = [("record", ExceptionRecord), ("first_chance", DWORD)]


class ProcessInfo(C.Structure):
    _fields_ = [("file", PTR), ("process", PTR), ("thread", PTR), ("base", PTR),
                ("offset", DWORD), ("size", DWORD), ("local", PTR), ("start", PTR),
                ("name", PTR), ("unicode", C.c_uint16)]


class EventData(C.Union):
    _fields_ = [("exception", ExceptionInfo), ("process", ProcessInfo), ("file", PTR),
                ("exit_code", DWORD)]


class DebugEvent(C.Structure):
    _fields_ = [("code", DWORD), ("pid", DWORD), ("tid", DWORD), ("data", EventData)]


class MemoryInfo(C.Structure):
    _fields_ = [("base", PTR), ("allocation", PTR), ("allocation_protect", DWORD),
                ("partition", C.c_uint16), ("size", C.c_size_t),
                ("state", DWORD), ("protect", DWORD), ("type", DWORD)]


class ExceptionPointers(C.Structure):
    _fields_ = [("record", PTR), ("context", PTR)]


class DumpException(C.Structure):
    # minidumpapiset.h é delimitado por pshpack4.h / poppack.h.
    _pack_ = 4
    _fields_ = [("tid", DWORD), ("pointers", PTR), ("client_pointers", C.c_int32)]


def _write_json(path, value):
    temporary = path.with_suffix(path.suffix + ".part")
    try:
        temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2), encoding="utf-8")
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def _read_json(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def supported():
    return os.name == "nt" and C.sizeof(PTR) == 8 and platform.machine().lower() in {"amd64", "x86_64"}


class NativeMonitor:
    """Processo auxiliar oculto. Sua falha nunca deve encerrar a aplicação."""

    def __init__(self, capture_path):
        self.path = Path(capture_path)
        self.stop_path = self.path.with_suffix(".stop")
        if getattr(sys, "frozen", False):
            command = [sys.executable, "--native-crash-monitor", str(os.getpid()), str(self.path)]
        else:
            command = [sys.executable, str(Path(__file__).resolve()), str(os.getpid()), str(self.path)]
        self.process = subprocess.Popen(
            command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0)

    def wait_ready(self, timeout=5.):
        deadline = monotonic() + timeout
        while monotonic() < deadline:
            status = _read_json(self.path.with_suffix(".monitor"))
            if status.get("status") == "attached":
                return True
            if status.get("status") == "error" or self.process.poll() is not None:
                return False
            sleep(.02)
        return False

    def close(self):
        self.stop_path.touch()
        try:
            self.process.wait(timeout=2.)
        except subprocess.TimeoutExpired:
            # Não matar o debugger: pode estar terminando uma captura nativa.
            return False
        return True


class WindowsDebugger:
    def __init__(self):
        self.kernel = C.WinDLL("kernel32", use_last_error=True)
        self.dbghelp = C.WinDLL("dbghelp", use_last_error=True)
        self.psapi = C.WinDLL("psapi", use_last_error=True)
        prototypes = {
            "DebugActiveProcess": ([DWORD], C.c_int),
            "DebugActiveProcessStop": ([DWORD], C.c_int),
            "DebugSetProcessKillOnExit": ([C.c_int], C.c_int),
            "WaitForDebugEvent": ([C.POINTER(DebugEvent), DWORD], C.c_int),
            "ContinueDebugEvent": ([DWORD, DWORD, DWORD], C.c_int),
            "CloseHandle": ([PTR], C.c_int),
            "OpenThread": ([DWORD, C.c_int, DWORD], PTR),
            "GetThreadContext": ([PTR, PTR], C.c_int),
            "VirtualQueryEx": ([PTR, PTR, C.POINTER(MemoryInfo), C.c_size_t], C.c_size_t),
        }
        for name, (arguments, result) in prototypes.items():
            function = getattr(self.kernel, name)
            function.argtypes, function.restype = arguments, result
        self.psapi.GetMappedFileNameW.argtypes = [PTR, PTR, C.c_wchar_p, DWORD]
        self.psapi.GetMappedFileNameW.restype = DWORD
        self.dbghelp.MiniDumpWriteDump.argtypes = [PTR, DWORD, PTR, DWORD,
                                                   C.POINTER(DumpException), PTR, PTR]
        self.dbghelp.MiniDumpWriteDump.restype = C.c_int

    def module_at(self, process, address):
        buffer = C.create_unicode_buffer(32768)
        self.psapi.GetMappedFileNameW(process, address, buffer, len(buffer))
        memory = MemoryInfo()
        result = {"module": buffer.value or "não identificado"}
        if self.kernel.VirtualQueryEx(process, address, C.byref(memory), C.sizeof(memory)):
            result.update(module_base=hex(memory.allocation or 0),
                          module_offset=hex(address - (memory.allocation or 0)))
        return result

    def write_dump(self, process, event, path):
        import msvcrt
        # CONTEXT_AMD64 tem 1232 bytes e exige alinhamento de 16 bytes.
        # O monitor só é habilitado em AMD64; outras arquiteturas mantêm o log.
        storage = C.create_string_buffer(1232 + 15)
        context = (C.addressof(storage) + 15) & ~15
        DWORD.from_address(context + 48).value = 0x0010001F  # CONTEXT_ALL
        thread = self.kernel.OpenThread(0x0008 | 0x0040, False, event.tid)
        if not thread:
            raise C.WinError(C.get_last_error())
        try:
            if not self.kernel.GetThreadContext(thread, context):
                raise C.WinError(C.get_last_error())
        finally:
            self.kernel.CloseHandle(thread)
        record = ExceptionRecord.from_buffer_copy(event.data.exception.record)
        record.nested = None  # O registro copiado agora pertence ao monitor.
        pointers = ExceptionPointers(C.addressof(record), context)
        exception = DumpException(event.tid, C.addressof(pointers), False)
        temporary = path.with_suffix(".dmp.part")
        try:
            with temporary.open("wb", buffering=0) as output:
                # Threads, módulos descarregados e dados do processo. Sem copiar
                # o heap inteiro, que pode conter horas de mídia decodificada.
                if not self.dbghelp.MiniDumpWriteDump(
                        process, event.pid, msvcrt.get_osfhandle(output.fileno()), 0x1120,
                        C.byref(exception), None, None):
                    raise C.WinError(C.get_last_error())
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def monitor_process(pid, path):
    """Só captura exceções sem tratamento, após a aplicação ter tido sua chance."""
    path = Path(path)
    status_path, native_path = path.with_suffix(".monitor"), path.with_suffix(".native")
    stop_path = path.with_suffix(".stop")
    debugger = None
    attached = False
    try:
        if not supported():
            raise RuntimeError("Captura .dmp disponível somente no Windows AMD64.")
        if stop_path.exists():
            return
        debugger = WindowsDebugger()
        if not debugger.kernel.DebugActiveProcess(pid):
            raise C.WinError(C.get_last_error())
        attached = True
        if not debugger.kernel.DebugSetProcessKillOnExit(False):
            raise C.WinError(C.get_last_error())
        process = None
        initial_breakpoint = True
        while True:
            if stop_path.exists():
                break
            event = DebugEvent()
            if not debugger.kernel.WaitForDebugEvent(C.byref(event), 250):
                if C.get_last_error() == 121:  # ERROR_SEM_TIMEOUT
                    continue
                raise C.WinError(C.get_last_error())
            continuation = DBG_CONTINUE
            exiting = event.code == 5
            try:
                if event.code == 3:
                    process = event.data.process.process
                    if event.data.process.file:
                        debugger.kernel.CloseHandle(event.data.process.file)
                elif event.code == 6 and event.data.file:
                    debugger.kernel.CloseHandle(event.data.file)
                elif event.code == 1:
                    info = event.data.exception
                    continuation = DBG_EXCEPTION_NOT_HANDLED
                    if initial_breakpoint and info.first_chance and info.record.code == 0x80000003:
                        initial_breakpoint = False
                        continuation = DBG_CONTINUE
                        _write_json(status_path, {"status": "attached", "pid": pid})
                    elif not info.first_chance:
                        address = info.record.address or 0
                        report = {"time": datetime.datetime.now().astimezone().isoformat(),
                                  "exception_code": f"0x{info.record.code:08X}",
                                  "exception_address": hex(address), "thread": event.tid,
                                  **debugger.module_at(process, address)}
                        if info.record.code == 0xC0000005 and info.record.count >= 2:
                            report.update(access={0: "leitura", 1: "escrita", 8: "execução"}.get(
                                info.record.information[0], "desconhecido"),
                                memory_address=hex(info.record.information[1]))
                        _write_json(native_path, dict(report, dump_status="capturando"))
                        try:
                            dump = path.with_suffix(".dmp")
                            debugger.write_dump(process, event, dump)
                            report.update(dump_status="concluído", dump_path=str(dump))
                        except Exception as error:
                            report.update(dump_status="erro", dump_error=str(error))
                        _write_json(native_path, report)
                elif exiting:
                    status = _read_json(status_path)
                    status.update(status="exited", exit_code=f"0x{event.data.exit_code:08X}")
                    _write_json(status_path, status)
            finally:
                # Mesmo se o disco falhar, libere sempre o evento e a aplicação.
                if not debugger.kernel.ContinueDebugEvent(event.pid, event.tid, continuation):
                    raise C.WinError(C.get_last_error())
            if exiting:
                attached = False
                return
    except Exception as error:
        _write_json(status_path, {"status": "error", "error": str(error), "pid": pid})
    finally:
        if attached and debugger is not None:
            debugger.kernel.DebugActiveProcessStop(pid)


def main(arguments=None):
    arguments = sys.argv[1:] if arguments is None else arguments
    if len(arguments) != 2:
        return 2
    monitor_process(int(arguments[0]), Path(arguments[1]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
