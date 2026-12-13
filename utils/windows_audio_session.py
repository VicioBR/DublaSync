"""Reativa a sessão de áudio do próprio processo na saída usada pelo player."""

from contextlib import ExitStack
import ctypes as C
import os
import sys
from uuid import UUID


_INTERFACE_PTR = C.POINTER(C.c_void_p)
_DEVICE_ENUMERATOR_CLASS = UUID("bcde0395-e52f-467c-8e3d-c4579291692e")
_DEVICE_ENUMERATOR = UUID("a95664d2-9614-4f35-a746-de8db63617e6")
_SESSION_MANAGER = UUID("77aa99a0-1bd6-484f-8bc7-2c654c9a9b6f")
_SESSION_CONTROL = UUID("bfb7ff88-7239-4fc9-8fa2-07c950be9c6d")
_SESSION_VOLUME = UUID("87ce5498-68d6-44e5-9215-6da47ef883d8")
_CLSCTX_ALL = 23
_COINIT_APARTMENTTHREADED = 2
_RPC_E_CHANGED_MODE = 0x80010106
_ACTIVE = 1


def _guid(value):
    return (C.c_ubyte * 16).from_buffer_copy(value.bytes_le)


def _check_hresult(result):
    if result < 0:
        raise OSError(f"Core Audio HRESULT 0x{result & 0xffffffff:08X}")
    return result


def _com_call(interface, slot, types=(), *args, result_type=C.c_long):
    table = C.cast(interface, C.POINTER(_INTERFACE_PTR)).contents
    method = C.WINFUNCTYPE(result_type, C.c_void_p, *types)(table[slot])
    return _check_hresult(method(interface, *args))


def _get_interface(stack, interface, slot, types=(), *args):
    result = C.c_void_p()
    _com_call(interface, slot, (*types, _INTERFACE_PTR), *args, C.byref(result))
    stack.callback(_com_call, result, 2, result_type=C.c_ulong)  # IUnknown::Release
    return result


def _restore_active_session(stack, session, process_id):
    control = _get_interface(stack, session, 0, (C.c_void_p,), _guid(_SESSION_CONTROL))
    owner = C.c_ulong()
    result = _com_call(control, 14, (C.POINTER(C.c_ulong),), C.byref(owner))  # GetProcessId
    # Um HRESULT positivo identifica uma sessão compartilhada entre processos.
    if result != 0 or owner.value != process_id:
        return False
    state = C.c_int()
    _com_call(session, 3, (C.POINTER(C.c_int),), C.byref(state))  # GetState
    if state.value != _ACTIVE:
        return False
    volume = _get_interface(stack, session, 0, (C.c_void_p,), _guid(_SESSION_VOLUME))
    muted = C.c_int()
    _com_call(volume, 6, (C.POINTER(C.c_int),), C.byref(muted))  # GetMute
    if muted.value:
        _com_call(volume, 5, (C.c_int, C.c_void_p), 0, None)  # SetMute
    return True


def restore_windows_audio_session(device_id: bytes) -> bool:
    """Retorna True quando a sessão ativa do player está pronta para emitir áudio."""
    if sys.platform != "win32" or not device_id:
        return False

    ole = C.windll.ole32
    try:
        with ExitStack() as stack:
            result = ole.CoInitializeEx(None, _COINIT_APARTMENTTHREADED)
            if result & 0xffffffff != _RPC_E_CHANGED_MODE:
                _check_hresult(result)
                stack.callback(ole.CoUninitialize)
            devices = C.c_void_p()
            _check_hresult(ole.CoCreateInstance(
                _guid(_DEVICE_ENUMERATOR_CLASS), None, _CLSCTX_ALL,
                _guid(_DEVICE_ENUMERATOR), C.byref(devices),
            ))
            stack.callback(_com_call, devices, 2, result_type=C.c_ulong)
            device = _get_interface(stack, devices, 5, (C.c_wchar_p,), device_id.decode())  # GetDevice
            manager = _get_interface(
                stack, device, 3, (C.c_void_p, C.c_ulong, C.c_void_p),
                _guid(_SESSION_MANAGER), _CLSCTX_ALL, None,  # IMMDevice::Activate
            )
            sessions = _get_interface(stack, manager, 5)  # GetSessionEnumerator
            count = C.c_int()
            _com_call(sessions, 3, (C.POINTER(C.c_int),), C.byref(count))  # GetCount
            restored = False
            process_id = os.getpid()
            for index in range(count.value):
                # Uma sessão pode desaparecer entre a enumeração e a consulta.
                try:
                    with ExitStack() as session_stack:
                        session = _get_interface(session_stack, sessions, 4, (C.c_int,), index)
                        if _restore_active_session(session_stack, session, process_id):
                            restored = True
                except OSError:
                    continue
            return restored
    except (OSError, UnicodeError):
        # A saída ou o serviço de áudio pode estar sendo reaberto pelo Windows.
        return False
