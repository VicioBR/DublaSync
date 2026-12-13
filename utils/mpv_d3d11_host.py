"""Isolated Windows libmpv host. No Qt video widgets or Python native callbacks.
A loopback control socket and named anonymous mapping carry metadata and pixels.
Only the child loads native video code. The render thread never waits for client API.
"""
import ctypes as C
import json
import mmap
import socket
import threading
import time

from utils.mpv_d3d11 import FRAME_BYTES, RenderParam, Renderer
from utils.mpv_settings import MPV_CLIENT_OPTIONS, load_mpv_library
from utils.mpv_decoding import DecoderMonitor


class Event(C.Structure):
    _fields_ = [('event_id', C.c_int), ('error', C.c_int), ('reply_userdata', C.c_uint64), ('data', C.c_void_p)]


class EndFile(C.Structure):
    _fields_ = [('reason', C.c_int), ('error', C.c_int)]


def bind(lib):
    for name, result, args in (
        ('mpv_create', C.c_void_p, []), ('mpv_initialize', C.c_int, [C.c_void_p]),
        ('mpv_set_option_string', C.c_int, [C.c_void_p,C.c_char_p,C.c_char_p]),
        ('mpv_set_property_string', C.c_int, [C.c_void_p,C.c_char_p,C.c_char_p]),
        ('mpv_get_property', C.c_int, [C.c_void_p,C.c_char_p,C.c_int,C.c_void_p]),
        ('mpv_get_property_string', C.c_void_p, [C.c_void_p,C.c_char_p]),
        ('mpv_free', None, [C.c_void_p]), ('mpv_command', C.c_int, [C.c_void_p,C.POINTER(C.c_char_p)]),
        ('mpv_wait_event', C.POINTER(Event), [C.c_void_p,C.c_double]),
        ('mpv_terminate_destroy', None, [C.c_void_p]),
        ('mpv_render_context_create', C.c_int, [C.POINTER(C.c_void_p),C.c_void_p,C.POINTER(RenderParam)]),
        ('mpv_render_context_render', C.c_int, [C.c_void_p,C.POINTER(RenderParam)]),
        ('mpv_render_context_update', C.c_uint64, [C.c_void_p]),
        ('mpv_render_context_free', None, [C.c_void_p]),
    ):
        fn = getattr(lib, name); fn.restype, fn.argtypes = result, args


class Host:
    def __init__(self, sock, memory, library, file, force_cpu=False):
        self.sock, self.memory, self.file = sock, memory, file
        self.force_cpu = bool(force_cpu)
        self.decoder = DecoderMonitor()
        self.lib = load_mpv_library(library); bind(self.lib)
        self.handle = self.lib.mpv_create()
        if not self.handle:
            raise RuntimeError('mpv_create failed')
        self.stop = threading.Event()
        self.render_ready = threading.Event()
        self.capture = threading.Event()
        self.captured = threading.Event()
        self.force = threading.Event()
        self.serial = 0
        self.captured_serial = 0
        self.error = None
        self.token, self.ready_token, self.started_token = 0, -1, None
        self.restart_serial = 0
        self.loaded = False
        self.pause = True
        self.track = 0
        self.deferred = None
        self.thread = None

    def send(self, **message):
        self.sock.sendall(json.dumps(message, allow_nan=False).encode() + b'\n')

    def check(self, result):
        if result < 0:
            raise RuntimeError(f'libmpv error {result}')

    def prop(self, name, value):
        self.check(self.lib.mpv_set_property_string(self.handle, name.encode(), str(value).encode()))

    def value(self, name, kind=C.c_int):
        value = kind()
        result = self.lib.mpv_get_property(self.handle, name.encode(), 5 if kind is C.c_double else 3, C.byref(value))
        return value.value if result >= 0 else None

    def string(self, name):
        address = self.lib.mpv_get_property_string(self.handle, name.encode("ascii"))
        if not address:
            return None
        try:
            return C.string_at(address).decode("utf-8", "replace")
        finally:
            self.lib.mpv_free(address)

    def update_decoder(self):
        self.decoder.poll(lambda: self.string("hwdec-current"),
                          lambda method: self.send(event="decoder", method=method))

    def command(self, *values):
        args = (C.c_char_p * (len(values)+1))(*(str(v).encode('utf-8') for v in values), None)
        self.check(self.lib.mpv_command(self.handle, args))

    def render_loop(self):
        renderer = None
        try:
            renderer = Renderer(self.lib, self.handle)
            self.render_ready.set()
            while not self.stop.is_set():
                force = self.force.is_set()
                if force:
                    self.force.clear()
                if renderer.draw(force):
                    self.serial += 1
                if self.capture.is_set():
                    self.capture.clear()
                    # Capture only the latest completed render, never an older queued frame.
                    if self.serial != self.captured_serial:
                        self.memory.seek(0)
                        self.memory.write(renderer.pixels())
                        self.captured_serial = self.serial
                    self.captured.set()
                self.stop.wait(.005)
        except BaseException as error:
            self.error = str(error)
            self.render_ready.set(); self.captured.set()
        finally:
            if renderer is not None:
                renderer.close()

    def start(self):
        options = dict(MPV_CLIENT_OPTIONS)
        # The automatic decoder is independent of the D3D11 renderer.
        # A replacement host can retry once with software only.
        if self.force_cpu:
            options["hwdec"] = "no"
        # No user scripts or bundled Lua scripts are needed for a silent video preview.
        for name, value in options.items():
            self.check(self.lib.mpv_set_option_string(self.handle, name.encode(), value.encode()))
        # Built-in scripts vary across builds. An absent optional option is
        # harmless, unlike a failure of a required client option above.
        for name in ('load-scripts', 'load-stats-overlay', 'load-console', 'load-auto-profiles',
                     'load-commands', 'load-select', 'load-context-menu', 'load-positioning'):
            self.lib.mpv_set_option_string(self.handle, name.encode(), b'no')
        self.check(self.lib.mpv_initialize(self.handle))
        self.thread = threading.Thread(target=self.render_loop, daemon=True)
        self.thread.start()
        if not self.render_ready.wait(10) or self.error:
            raise RuntimeError(self.error or 'D3D11 renderer startup timeout')
        self.send(event='renderer', backend='d3d11')
        self.command('loadfile', self.file, 'replace')

    def apply_track(self):
        address = self.lib.mpv_get_property_string(self.handle, b'track-list')
        if not address:
            raise RuntimeError('track-list unavailable')
        try:
            tracks = json.loads(C.string_at(address))
        finally:
            self.lib.mpv_free(address)
        videos = [t for t in tracks if t.get('type') == 'video']
        self.prop('vid', videos[self.track]['id'])

    def poll(self):
        for _ in range(256):
            event = self.lib.mpv_wait_event(self.handle, 0).contents
            if event.event_id == 0:
                break
            if event.event_id == 8:
                self.loaded = True
                self.apply_track()
                self.send(event='loaded')
                if self.deferred is not None:
                    target, token, exact = self.deferred; self.deferred = None
                    self.seek(target, token, exact)
                self.prop('pause', 'yes' if self.pause else 'no')
            elif event.event_id == 20:
                self.started_token = self.token
            elif event.event_id == 21 and (self.token == 0 or self.started_token == self.token):
                self.ready_token = self.token
                self.restart_serial = self.serial
                self.force.set()
            elif event.event_id == 7 and event.data:
                end = C.cast(event.data, C.POINTER(EndFile)).contents
                if end.reason == 4:
                    raise RuntimeError(f'mpv end-file error {end.error}')
            elif event.event_id == 1:
                raise RuntimeError('mpv shutdown')

    def seek(self, target, token, exact):
        if not self.loaded:
            self.deferred = (target, token, exact); return
        self.poll()
        self.token, self.ready_token, self.started_token = token, -1, None
        self.command('seek', f'{max(0., target):.9f}', 'absolute+exact' if exact else 'absolute+keyframes')

    def sample(self, request):
        self.poll()
        before = self.value('time-pos', C.c_double)
        self.captured.clear(); self.capture.set()
        if not self.captured.wait(5) or self.error:
            raise RuntimeError(self.error or 'D3D11 frame capture timeout')
        after = self.value('time-pos', C.c_double)
        paused = bool(self.value('pause'))
        seeking = self.value('seeking')
        serial = self.captured_serial
        # Paused exact samples must be stable across the GPU readback and belong
        # to the active seek after PLAYBACK_RESTART; do not manufacture a PTS.
        valid = (self.ready_token == self.token == request['token'] and serial > self.restart_serial
                 and seeking == 0 and after is not None and (not paused or before == after))
        self.send(event='sample', token=request['token'], serial=serial,
                  pts=after if valid else None, paused=paused, seeking=not valid,
                  ready_token=self.ready_token, eof=bool(self.value('eof-reached')),
                  cache_paused=bool(self.value('paused-for-cache')))

    def dispatch(self, message):
        op = message['op']
        if op == 'seek': self.seek(float(message['target']), int(message['token']), bool(message['exact']))
        elif op == 'pause':
            pause = bool(message['paused'])
            if pause != self.pause:
                self.pause = pause
                if self.loaded: self.prop('pause', 'yes' if pause else 'no')
        elif op == 'track':
            index = int(message['index'])
            if index != self.track:
                self.track = index
                if self.loaded: self.apply_track()
        elif op == 'sample': self.sample(message)
        elif op == 'close': return False
        else: raise ValueError('invalid operation')
        return True

    def run(self):
        self.start()
        self.sock.settimeout(.02)
        buffer = b''
        while True:
            if self.error: raise RuntimeError(self.error)
            self.poll()
            if self.loaded:
                self.update_decoder()
            try: data = self.sock.recv(65536)
            except socket.timeout: continue
            if not data: return
            buffer += data
            if len(buffer) > 65536: raise ValueError('control buffer limit')
            while b'\n' in buffer:
                line, buffer = buffer.split(b'\n', 1)
                if not self.dispatch(json.loads(line)): return

    def close(self):
        self.stop.set()
        if self.thread is not None:
            self.thread.join(timeout=2)
            if self.thread.is_alive():
                # Never destroy a core that still owns a renderer. Parent watchdog
                # kills this isolated process if native teardown is blocked.
                return
        self.lib.mpv_terminate_destroy(self.handle)


def main(args):
    port, token, tag, library, file, *mode = args
    force_cpu = mode == ["software"]
    if mode and not force_cpu:
        raise ValueError("invalid decoder mode")
    with socket.create_connection(('127.0.0.1', int(port)), timeout=5) as sock:
        sock.sendall(json.dumps({'event':'hello','token':token}).encode()+b'\n')
        with mmap.mmap(-1, FRAME_BYTES, tagname=tag) as memory:
            host = None
            try:
                host = Host(sock, memory, library, file, force_cpu=force_cpu)
                host.run()
                return 0
            except Exception as error:
                try: sock.sendall(json.dumps({'event':'error','error':str(error)}).encode()+b'\n')
                except OSError: pass
                return 1
            finally:
                if host is not None: host.close()
