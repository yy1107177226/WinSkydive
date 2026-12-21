"""Task-scoped notification of physical input. Never interpret or store key values."""
import ctypes
import threading
import time
from ctypes import wintypes as w

from . import desktop


class _Device(ctypes.Structure):
    _fields_ = [("page", w.USHORT), ("usage", w.USHORT), ("flags", w.DWORD), ("target", w.HWND)]


class _Header(ctypes.Structure):
    _fields_ = [("kind", w.DWORD), ("size", w.DWORD), ("device", w.HANDLE), ("param", w.WPARAM)]


class _Mouse(ctypes.Structure):
    _fields_ = [("flags", w.USHORT), ("buttons", w.ULONG), ("raw", w.ULONG),
                ("x", w.LONG), ("y", w.LONG), ("extra", w.ULONG)]


class _KeyboardFlags(ctypes.Structure):
    _fields_ = [("_unused", w.USHORT), ("flags", w.USHORT),
                ("_padding", ctypes.c_byte * 8), ("extra", w.ULONG)]


class _Payload(ctypes.Union):
    _fields_ = [("mouse", _Mouse), ("keyboard", _KeyboardFlags)]


class _Input(ctypes.Structure):
    _fields_ = [("header", _Header), ("data", _Payload)]


class Takeover:
    """A message-only window receives hardware input independently of Tk.

    The per-process tag distinguishes our own SendInput operations.
    There is no keyboard hook, key mapping, input suppression or event log.
    """
    def __init__(self, on_input, approving):
        self.on_input = on_input
        self.approving = approving
        self.ready = threading.Event()
        self.closed = threading.Event()
        self.thread = None
        self.tid = 0
        self.active = False
        self.dx = self.dy = self.last_move = 0
        self.absolute = None

    def start(self):
        if not desktop.IS_WINDOWS:
            return False
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self.ready.wait(1) and self.active

    def close(self):
        self.closed.set()
        if self.tid:
            desktop.user32.PostThreadMessageW(self.tid, desktop.WM_QUIT, 0, 0)
        if self.thread:
            self.thread.join(timeout=.5)

    def _physical(self, packet):
        if self.closed.is_set():
            return False
        if packet.header.kind == 1:
            # Ignore release of the Enter key that submitted the task.
            return (packet.data.keyboard.extra != desktop.INPUT_TAG
                    and not (packet.data.keyboard.flags & 1))
        if packet.header.kind != 0:
            return False
        if self.approving():
            # Moving to, scrolling through or clicking the inline approval must work.
            self.dx = self.dy = 0
            self.absolute = None
            return False
        mouse = packet.data.mouse
        if mouse.extra == desktop.INPUT_TAG:
            return False
        if mouse.buttons & 0x0D55:  # downs and wheels; do not cancel on release
            return True
        if mouse.flags & 1:
            # Absolute tablet events report position, not distance.
            if self.absolute is None:
                self.absolute = (mouse.x, mouse.y)
            return max(abs(mouse.x-self.absolute[0]), abs(mouse.y-self.absolute[1])) >= 150
        now = time.monotonic()
        if now - self.last_move > .15:
            self.dx = self.dy = 0
        self.last_move = now
        self.dx += mouse.x
        self.dy += mouse.y
        return abs(self.dx) + abs(self.dy) >= 8

    def _run(self):
        api = ctypes.WinDLL("user32", use_last_error=True)
        api.CreateWindowExW.argtypes = [w.DWORD, w.LPCWSTR, w.LPCWSTR, w.DWORD,
            ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.HWND, w.HMENU, w.HINSTANCE, ctypes.c_void_p]
        api.CreateWindowExW.restype = w.HWND
        api.DestroyWindow.argtypes = [w.HWND]
        api.RegisterRawInputDevices.argtypes = [ctypes.POINTER(_Device), w.UINT, w.UINT]
        api.GetRawInputData.argtypes = [w.HANDLE, w.UINT, ctypes.c_void_p, ctypes.POINTER(w.UINT), w.UINT]
        api.DispatchMessageW.argtypes = [ctypes.POINTER(desktop.MSG)]
        api.DispatchMessageW.restype = w.LPARAM
        self.tid = desktop.kernel32.GetCurrentThreadId()
        window = api.CreateWindowExW(0, "STATIC", "", 0, 0, 0, 0, 0, w.HWND(-3), None, None, None)

        def register(flags, hwnd):
            devices = (_Device * 2)(_Device(1, 2, flags, hwnd), _Device(1, 6, flags, hwnd))
            return api.RegisterRawInputDevices(devices, 2, ctypes.sizeof(_Device))

        try:
            if not window or not register(0x100, window):  # RIDEV_INPUTSINK
                return
            self.active = True
            self.ready.set()
            msg = desktop.MSG()
            while not self.closed.is_set():
                if desktop.user32.GetMessageW(ctypes.byref(msg), None, 0, 0) <= 0:
                    break
                if msg.message == 0xFF:  # WM_INPUT
                    packet = _Input()
                    size = w.UINT(ctypes.sizeof(packet))
                    read = api.GetRawInputData(msg.lParam, 0x10000003, ctypes.byref(packet),
                                               ctypes.byref(size), ctypes.sizeof(_Header))
                    if read < ctypes.sizeof(_Header) or self._physical(packet):
                        break
                api.DispatchMessageW(ctypes.byref(msg))
        finally:
            if self.active:
                if not self.closed.is_set():
                    self.on_input()
                register(1, None)  # RIDEV_REMOVE
            self.active = False
            self.ready.set()
            self.tid = 0
            if window:
                api.DestroyWindow(window)
