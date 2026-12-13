"""Windows D3D11 render target for the libmpv 0.42 render API (child only)."""
import ctypes as C

WIDTH, HEIGHT = 960, 540
FRAME_BYTES = WIDTH * HEIGHT * 4


class RenderParam(C.Structure):
    _fields_ = [('type', C.c_int), ('data', C.c_void_p)]


class TextureDesc(C.Structure):
    _fields_ = [(name, C.c_uint) for name in (
        'Width', 'Height', 'MipLevels', 'ArraySize', 'Format', 'SampleCount',
        'SampleQuality', 'Usage', 'BindFlags', 'CPUAccessFlags', 'MiscFlags')]


class Mapped(C.Structure):
    _fields_ = [('data', C.c_void_p), ('pitch', C.c_uint), ('depth_pitch', C.c_uint)]


def ptr(value):
    return C.cast(C.pointer(value), C.c_void_p)


def com(obj, index, restype, *types):
    table = C.cast(obj, C.POINTER(C.POINTER(C.c_void_p))).contents
    return C.WINFUNCTYPE(restype, C.c_void_p, *types)(table[index])


def check(hr):
    if hr < 0:
        raise RuntimeError(f'D3D11 HRESULT 0x{hr & 0xffffffff:08X}')


def release(obj):
    if obj.value:
        com(obj, 2, C.c_ulong)(obj)
        obj.value = None


class Renderer:
    def __init__(self, lib, handle):
        self.lib = lib
        self.device, self.context, self.texture, self.staging, self.render = [C.c_void_p() for _ in range(5)]
        try:
            create = C.WinDLL('d3d11.dll').D3D11CreateDevice
            create.restype = C.c_long
            create.argtypes = [C.c_void_p, C.c_uint, C.c_void_p, C.c_uint,
                               C.c_void_p, C.c_uint, C.c_uint, C.POINTER(C.c_void_p),
                               C.POINTER(C.c_uint), C.POINTER(C.c_void_p)]
            # Hardware driver, BGRA support, SDK version 7.
            check(create(None, 1, None, 0x20, None, 0, 7, C.byref(self.device),
                         None, C.byref(self.context)))
            make = com(self.device, 5, C.c_long, C.POINTER(TextureDesc),
                       C.c_void_p, C.POINTER(C.c_void_p))
            desc = TextureDesc(WIDTH, HEIGHT, 1, 1, 87, 1, 0, 0, 0x20, 0, 0)
            check(make(self.device, C.byref(desc), None, C.byref(self.texture)))
            desc.Usage, desc.BindFlags, desc.CPUAccessFlags = 3, 0, 0x20000
            check(make(self.device, C.byref(desc), None, C.byref(self.staging)))
            name = C.create_string_buffer(b'd3d11')
            # Both backend-specific structs contain exactly one COM pointer.
            params = (RenderParam * 3)(RenderParam(1, C.cast(name, C.c_void_p)),
                                        RenderParam(21, ptr(self.device)), RenderParam(0, None))
            result = lib.mpv_render_context_create(C.byref(self.render), handle, params)
            if result < 0:
                raise RuntimeError(f'libmpv D3D11 render API unavailable ({result}); requires a compatible build')
        except BaseException:
            self.close()
            raise

    def draw(self, force=False):
        flags = self.lib.mpv_render_context_update(self.render)
        if not (flags & 1 or force):
            return False
        block = C.c_int(0)
        params = (RenderParam * 3)(RenderParam(22, ptr(self.texture)),
                                    RenderParam(12, ptr(block)), RenderParam(0, None))
        result = self.lib.mpv_render_context_render(self.render, params)
        if result < 0:
            raise RuntimeError(f'libmpv D3D11 render failed ({result})')
        return True

    def pixels(self):
        com(self.context, 47, None, C.c_void_p, C.c_void_p)(self.context, self.staging, self.texture)
        mapped = Mapped()
        check(com(self.context, 14, C.c_long, C.c_void_p, C.c_uint, C.c_uint, C.c_uint,
                  C.POINTER(Mapped))(self.context, self.staging, 0, 1, 0, C.byref(mapped)))
        try:
            if mapped.pitch == WIDTH * 4:
                return C.string_at(mapped.data, FRAME_BYTES)
            return b''.join(C.string_at(mapped.data + row * mapped.pitch, WIDTH * 4)
                            for row in range(HEIGHT))
        finally:
            com(self.context, 15, None, C.c_void_p, C.c_uint)(self.context, self.staging, 0)

    def close(self):
        if self.render.value:
            self.lib.mpv_render_context_free(self.render)
            self.render.value = None
        for obj in (self.staging, self.texture, self.context, self.device):
            release(obj)
