"""Floating translucent task card rendered with per-pixel alpha.

The card surface is a native Win32 layered window updated with
UpdateLayeredWindow, so the rounded corners and white glass fills blend
smoothly against any desktop background. A small borderless Tk toplevel is
parked inside the card's input field for real text entry and IME support.
"""
import ctypes
import itertools
import os
import time
import tkinter as tk
from ctypes import wintypes

from PIL import Image, ImageChops, ImageDraw, ImageFont

CARD_W, CARD_H = 680, 90
CARD_RECT = (10, 8, 670, 80)
CARD_RADIUS = 28
FIELD_RECT = (86, 25, 472, 63)
FIELD_RADIUS = 14
FIELD_WINDOW_RECT = (92, 30, 374, 28)
FIELD_WINDOW_EXEC_WIDTH = 292
ABORT_RECT = (394, 32, 70, 24)
ABORT_RADIUS = 12
BTN_RECTS = {
    "start": (484, 28, 66, 32),
    "stop": (484, 28, 66, 32),
    "settings": (560, 28, 54, 32),
    "close": (622, 28, 32, 32),
}
BUTTON_RADIUS = 16
TASK_STATE_LABELS = {
    "draft": "待执行",
    "running": "执行中",
    "paused": "已暂停",
    "stopping": "停止中",
}

CARD_ALPHA = 211
HISTORY_H = 122
PILL_ALPHA = 250

CARD_BORDER = (185, 204, 236)
FIELD_BORDER = (196, 211, 238)
RUNNING_FIELD_BORDER = (118, 158, 240)
OVERLAY_FIELD = "#FFFFFF"
OVERLAY_HINT = "#657490"
OVERLAY_LABEL = "#43526C"
OVERLAY_ACCENT_LIGHT = "#2563EB"
OVERLAY_SUCCESS = "#10B981"
OVERLAY_WARN = "#DE9A1F"
OVERLAY_ERROR = "#E5484D"
OVERLAY_IDLE = "#9DACC4"

_SS = 4
_class_seq = itertools.count(1)

_WM_DESTROY = 0x0002
_WM_MOUSEMOVE = 0x0200
_WM_LBUTTONDOWN = 0x0201
_WM_LBUTTONUP = 0x0202
_WM_LBUTTONDBLCLK = 0x0203
_WM_SETCURSOR = 0x0020
_WM_MOUSELEAVE = 0x02A3
_WM_CAPTURECHANGED = 0x0215

_TME_LEAVE = 0x00000002
_IDC_ARROW = 32512
_IDC_HAND = 32649
_IDC_SIZEALL = 32646
_HWND_TOPMOST = wintypes.HWND(-1)
_SWP_NOSIZE = 0x0001
_SWP_NOACTIVATE = 0x0010
_WS_POPUP = 0x80000000
_WS_EX_LAYERED = 0x00080000
_WS_EX_TOOLWINDOW = 0x00000080
_WS_EX_TOPMOST = 0x00000008
_WS_EX_NOACTIVATE = 0x08000000
_ULW_ALPHA = 0x00000002
_SW_SHOWNOACTIVATE = 4


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD),
    ]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [
        ("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte),
    ]


class _TRACKMOUSEEVENT(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.DWORD), ("dwFlags", wintypes.DWORD),
        ("hwndTrack", wintypes.HWND), ("dwHoverTime", wintypes.DWORD),
    ]


_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [
        ("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC),
        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
        ("hIcon", wintypes.HICON), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HICON),
    ]


def _in_rect(rect, x, y):
    rx, ry, rw, rh = rect
    return rx <= x < rx + rw and ry <= y < ry + rh


def _hex_rgb(color):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


_FONTS = {}


def _font(file_name, pixel_size):
    key = (file_name, pixel_size)
    if key not in _FONTS:
        path = os.path.join(os.environ.get("WINDIR", r"C:\Windows"), "Fonts", file_name)
        try:
            _FONTS[key] = ImageFont.truetype(path, pixel_size)
        except OSError:
            _FONTS[key] = ImageFont.load_default()
    return _FONTS[key]


_BUTTON_STYLES = {
    "start": {
        "normal": ((255, 255, 255), (244, 248, 255), (127, 168, 255), "#1D5BD8"),
        "hover": ((255, 255, 255), (234, 242, 255), (94, 147, 255), "#174DBF"),
        "pressed": ((226, 237, 255), (216, 230, 255), (74, 130, 245), "#174DBF"),
    },
    "stop": {
        "normal": ((255, 255, 255), (255, 245, 246), (242, 165, 175), "#D63E4E"),
        "hover": ((255, 255, 255), (255, 236, 239), (233, 134, 147), "#C22F40"),
        "pressed": ((255, 227, 231), (255, 217, 223), (221, 108, 123), "#C22F40"),
    },
    "settings": {
        "normal": ((255, 255, 255), (251, 252, 255), (201, 215, 238), "#394761"),
        "hover": ((255, 255, 255), (240, 245, 254), (185, 203, 234), "#1F2A3D"),
        "pressed": ((233, 240, 251), (226, 235, 249), (168, 188, 223), "#1F2A3D"),
    },
    "close": {
        "normal": ((255, 255, 255), (251, 252, 255), (201, 215, 238), "#6F7C93"),
        "hover": ((255, 244, 245), (255, 234, 237), (243, 188, 196), "#D6455A"),
        "pressed": ((255, 223, 227), (255, 212, 218), (240, 166, 177), "#C22F40"),
    },
    "abort": {
        "normal": ((238, 92, 104), (222, 66, 80), (210, 56, 70), "#FFFFFF"),
        "hover": ((230, 76, 90), (208, 52, 67), (192, 44, 58), "#FFFFFF"),
        "pressed": ((206, 56, 71), (186, 42, 57), (170, 36, 50), "#FFFFFF"),
    },
}


def _draw_pill(image, rect, top, bottom, border, radius=BUTTON_RADIUS):
    x, y, w, h = rect
    s = _SS
    pw, ph = w * s, h * s
    gradient = Image.new("RGBA", (pw, ph), (0, 0, 0, 0))
    gd = ImageDraw.Draw(gradient)
    for yy in range(ph):
        t = yy / max(1, ph - 1)
        rgb = tuple(round(top[i] + (bottom[i] - top[i]) * t) for i in range(3))
        gd.line([(0, yy), (pw, yy)], fill=rgb + (PILL_ALPHA,))
    mask = Image.new("L", (pw, ph), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, pw - 1, ph - 1], radius=radius * s, fill=255)
    pill = Image.composite(gradient, Image.new("RGBA", (pw, ph), (0, 0, 0, 0)), mask)
    image.alpha_composite(pill, (x * s, y * s))
    ImageDraw.Draw(image).rounded_rectangle(
        [x * s, y * s, (x + w) * s - 1, (y + h) * s - 1], radius=radius * s,
        outline=border + (255,), width=s,
    )


def _history_pixels(rows):
    """Render separately so audio meter frames never cache transcript text."""
    s = 2
    image = Image.new("RGBA", (CARD_W*s, HISTORY_H*s))
    draw = ImageDraw.Draw(image)
    top = HISTORY_H - 36 - 27*len(rows)
    draw.rounded_rectangle((86*s, top*s, 472*s, (HISTORY_H-1)*s), radius=16*s,
                           fill=(249, 252, 255, 238), outline=(190, 207, 222, 240), width=s)
    small = _font("msyh.ttc", 11*s)
    normal = _font("msyh.ttc", 13*s)
    draw.text((104*s, (top+16)*s), "最近语音", font=_font("msyhbd.ttc", 11*s),
              fill="#087D72", anchor="lm")
    draw.text((454*s, (top+16)*s), "收起  ×", font=small, fill="#586880", anchor="rm")
    for i, (stamp, phrase) in enumerate(rows):
        y = (top + 41 + 27*i)*s
        draw.text((104*s, y), stamp, font=small, fill="#607489", anchor="lm")
        text = " ".join(phrase.split())
        if normal.getlength(text) > 294*s:
            text = text[:48]
            while text and normal.getlength(text + "…") > 294*s:
                text = text[:-1]
            text += "…"
        draw.text((154*s, y), text, font=normal, anchor="lm",
                  fill="#087D72" if i == 0 else "#364357")
    return image.convert("RGBa").resize((CARD_W, HISTORY_H), Image.Resampling.BOX).tobytes("raw", "BGRa")


def _render_premultiplied(state):
    voice_active, hover, pressed, status_color, task_state, pulse, *voice = state
    phase, level = voice or ("listening", 0)
    listening = voice_active and task_state == "idle"
    s = _SS
    width, height = CARD_W * s, CARD_H * s
    image = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(image)

    x0, y0, x1, y1 = CARD_RECT
    draw.rounded_rectangle(
        [x0 * s, y0 * s, x1 * s - 1, y1 * s - 1], radius=CARD_RADIUS * s,
        fill=(255, 255, 255, CARD_ALPHA), outline=CARD_BORDER + (255,), width=s,
    )
    fx0, fy0, fx1, fy1 = FIELD_RECT
    field_border = RUNNING_FIELD_BORDER if task_state in ("running", "paused", "draft") else FIELD_BORDER
    draw.rounded_rectangle(
        [fx0 * s, fy0 * s, fx1 * s - 1, fy1 * s - 1], radius=FIELD_RADIUS * s,
        fill=(255, 255, 255, 255), outline=field_border + (255,), width=s,
    )

    dot = _hex_rgb(status_color)
    if listening:
        ink = "#087D72" if phase != "loading" else OVERLAY_LABEL
        for i, scale in enumerate((1, 2, 3, 2, 1)):
            x = 23 + 4 * i
            h = 1.5 + scale * level * .65
            draw.rounded_rectangle((x*s, (44-h)*s, (x+2.5)*s, (44+h)*s),
                                   radius=s, fill=_hex_rgb(ink) + (255,))
    elif task_state == "running":
        cx, cy = 32, 44
        radius = (4.2, 5.3, 6.1, 5.3)[pulse % 4]
        draw.ellipse([(cx - radius) * s, (cy - radius) * s, (cx + radius) * s, (cy + radius) * s],
                     fill=dot + (255,))
    else:
        draw.ellipse([27 * s, 39 * s, 37 * s - 1, 49 * s - 1], fill=dot + (255,))
    if listening:
        label = {"loading": "启动中", "listening": "监听中", "partial": "识别中"}[phase]
        if hover == "history":
            label = "历史"
        draw.text((47*s, 44*s), label, font=_font("msyhbd.ttc", 11*s),
                  fill=_hex_rgb(ink) + (255,), anchor="lm")
    elif task_state in TASK_STATE_LABELS:
        label_color = {"running": OVERLAY_ACCENT_LIGHT, "draft": OVERLAY_ACCENT_LIGHT, "paused": "#B7791F"}.get(task_state, OVERLAY_LABEL)
        draw.text((47 * s, 44 * s), TASK_STATE_LABELS[task_state], font=_font("msyhbd.ttc", round(11 * s)),
                  fill=_hex_rgb(label_color) + (255,), anchor="lm")
    else:
        draw.text((48 * s, 44 * s), "任务", font=_font("msyh.ttc", round(12 * s)),
                  fill=_hex_rgb(OVERLAY_LABEL) + (255,), anchor="lm")

    def button_variant(style_key, name):
        styles = _BUTTON_STYLES[style_key]
        active = pressed if pressed == hover else None
        if active == name and "pressed" in styles:
            return styles["pressed"]
        if hover == name and "hover" in styles:
            return styles["hover"]
        return styles["normal"]

    action_name = "stop" if voice_active else "start"
    action_rect = BTN_RECTS[action_name]
    top, bottom, border, fg = button_variant(action_name, action_name)
    _draw_pill(image, action_rect, top, bottom, border)
    top, bottom, border, fg_settings = button_variant("settings", "settings")
    _draw_pill(image, BTN_RECTS["settings"], top, bottom, border)
    top, bottom, border, fg_close = button_variant("close", "close")
    _draw_pill(image, BTN_RECTS["close"], top, bottom, border)
    fg_abort = None
    if task_state in ("running", "paused"):
        top, bottom, border, fg_abort = button_variant("abort", "abort")
        _draw_pill(image, ABORT_RECT, top, bottom, border, radius=ABORT_RADIUS)

    draw = ImageDraw.Draw(image)
    bold = _font("msyhbd.ttc", round(13 * s))
    label = "停止监听" if voice_active else "开始"
    ax, ay, aw, ah = action_rect
    draw.text(((ax + aw / 2) * s, (ay + ah / 2) * s - s), label, font=_font("msyhbd.ttc", 12*s) if voice_active else bold,
              fill=_hex_rgb(fg) + (255,), anchor="mm")
    sx, sy, sw, sh = BTN_RECTS["settings"]
    draw.text(((sx + sw / 2) * s, (sy + sh / 2) * s - s), "设置", font=bold,
              fill=_hex_rgb(fg_settings) + (255,), anchor="mm")
    cx, cy, cw, ch = BTN_RECTS["close"]
    draw.text(((cx + cw / 2) * s, (cy + ch / 2) * s - s), "×", font=_font("msyh.ttc", round(17 * s)),
              fill=_hex_rgb(fg_close) + (255,), anchor="mm")
    if fg_abort is not None:
        bx, by, bw, bh = ABORT_RECT
        draw.text(((bx + bw / 2) * s, (by + bh / 2) * s - s), "中止任务", font=_font("msyhbd.ttc", round(12 * s)),
                  fill=_hex_rgb(fg_abort) + (255,), anchor="mm")

    r, g, b, a = image.split()
    r = ImageChops.multiply(r, a).resize((CARD_W, CARD_H), Image.BOX)
    g = ImageChops.multiply(g, a).resize((CARD_W, CARD_H), Image.BOX)
    b = ImageChops.multiply(b, a).resize((CARD_W, CARD_H), Image.BOX)
    a = a.resize((CARD_W, CARD_H), Image.BOX)
    return Image.merge("RGBA", (r, g, b, a)).tobytes("raw", "BGRA")


if os.name == "nt":
    _user32 = ctypes.windll.user32
    _gdi32 = ctypes.windll.gdi32
    _kernel32 = ctypes.windll.kernel32

    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    _user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    _user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    _user32.SetCapture.argtypes = [wintypes.HWND]
    _user32.SetCapture.restype = wintypes.HWND
    _user32.ReleaseCapture.argtypes = []
    _user32.LoadCursorW.argtypes = [wintypes.HINSTANCE, ctypes.c_void_p]
    _user32.LoadCursorW.restype = wintypes.HANDLE
    _user32.SetCursor.argtypes = [wintypes.HANDLE]
    _user32.TrackMouseEvent.argtypes = [ctypes.POINTER(_TRACKMOUSEEVENT)]
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.UpdateLayeredWindow.argtypes = [
        wintypes.HWND, wintypes.HDC, ctypes.c_void_p, ctypes.c_void_p,
        wintypes.HDC, ctypes.c_void_p, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD,
    ]
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.CreateDIBSection.argtypes = [
        wintypes.HDC, ctypes.c_void_p, wintypes.UINT, ctypes.POINTER(ctypes.c_void_p),
        wintypes.HANDLE, wintypes.DWORD,
    ]
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HINSTANCE


class OverlayCard:
    def __init__(self, tk_root, x, y, on_start, on_stop, on_settings, on_close, on_focus_field, on_abort):
        if os.name != "nt":
            raise RuntimeError("OverlayCard requires Windows")
        self._root = tk_root
        self._callbacks = {
            "start": on_start, "stop": on_stop, "settings": on_settings, "close": on_close, "abort": on_abort,
        }
        self._on_focus_field = on_focus_field
        self.x, self.y = int(x), int(y)
        self.width, self.height = CARD_W, CARD_H
        self._voice_active = False
        self._voice_phase, self._level = "loading", 0
        self._task_state = "idle"
        self._pulse = 0
        self._status_color = OVERLAY_IDLE
        self._hover = None
        self._pressed = None
        self._dragging = False
        self._tracking_leave = False
        self._drag_start_cursor = (0, 0)
        self._drag_start_window = (self.x, self.y)
        self._cache = {}
        self._history = []
        self._history_until = 0
        self._history_frame = None
        self._callbacks["history"] = self._toggle_history
        self._pending = []
        self._destroyed = False
        self._mem_dc = None
        self._dib = None
        self._bits = None
        self._screen_dc = None
        self._field_hwnd = None

        fx, fy, fw, fh = FIELD_WINDOW_RECT
        self._field_size = [fw, fh]
        self.field_window = tk.Toplevel(tk_root)
        self.field_window.overrideredirect(True)
        self.field_window.configure(bg=OVERLAY_FIELD)
        self.field_window.attributes("-topmost", True)
        self.field_window.geometry(f"{fw}x{fh}+{self.x + fx}+{self.y + fy}")

        self._cursors = {
            "arrow": _user32.LoadCursorW(None, ctypes.c_void_p(_IDC_ARROW)),
            "hand": _user32.LoadCursorW(None, ctypes.c_void_p(_IDC_HAND)),
            "move": _user32.LoadCursorW(None, ctypes.c_void_p(_IDC_SIZEALL)),
        }
        self._hwnd = self._create_window()
        self._init_backbuffer()
        self.refresh()
        self._root.update_idletasks()
        try:
            self._field_hwnd = int(self.field_window.wm_frame(), 16)
        except (tk.TclError, ValueError):
            self._field_hwnd = None
        self._raise_field()
        self._drain_id = self._root.after(25, self._drain_events)

    def _drain_events(self):
        if self._destroyed:
            return
        if self._history_frame and time.monotonic() >= self._history_until:
            self._history_frame = None
            self.refresh()
        pending, self._pending = self._pending, []
        for callback in pending:
            try:
                callback()
            except Exception:
                pass
        if self._task_state == "running":
            phase = int(time.monotonic() * 4) % 4
            if phase != self._pulse:
                self._pulse = phase
                self.refresh()
        elif self._pulse:
            self._pulse = 0
            self.refresh()
        try:
            self._drain_id = self._root.after(25, self._drain_events)
        except tk.TclError:
            pass

    # ---- native window ----
    def _create_window(self):
        class_name = f"WinSkydiveCard{os.getpid()}_{next(_class_seq)}"
        self._wndproc = _WNDPROC(self._handle_message)
        wc = _WNDCLASSEXW()
        wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
        wc.style = 0
        wc.lpfnWndProc = self._wndproc
        wc.cbClsExtra = 0
        wc.cbWndExtra = 0
        wc.hInstance = _kernel32.GetModuleHandleW(None)
        wc.hIcon = None
        wc.hCursor = self._cursors["arrow"]
        wc.hbrBackground = None
        wc.lpszMenuName = None
        wc.lpszClassName = class_name
        wc.hIconSm = None
        atom = _user32.RegisterClassExW(ctypes.byref(wc))
        if not atom:
            raise ctypes.WinError(ctypes.get_last_error())
        ex_style = _WS_EX_LAYERED | _WS_EX_TOPMOST | _WS_EX_TOOLWINDOW | _WS_EX_NOACTIVATE
        hwnd = _user32.CreateWindowExW(
            ex_style, class_name, "WinSkydive", _WS_POPUP,
            self.x, self.y - HISTORY_H, CARD_W, CARD_H + HISTORY_H, None, None, wc.hInstance, None,
        )
        if not hwnd:
            raise ctypes.WinError(ctypes.get_last_error())
        return hwnd

    def _init_backbuffer(self):
        self._screen_dc = _user32.GetDC(None)
        self._mem_dc = _gdi32.CreateCompatibleDC(self._screen_dc)
        bmi = _BITMAPINFOHEADER()
        bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.biWidth = CARD_W
        bmi.biHeight = -(CARD_H + HISTORY_H)
        bmi.biPlanes = 1
        bmi.biBitCount = 32
        bmi.biCompression = 0
        bits = ctypes.c_void_p()
        self._dib = _gdi32.CreateDIBSection(
            self._screen_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0,
        )
        self._bits = bits
        if not self._dib:
            raise ctypes.WinError(ctypes.get_last_error())
        self._old_bitmap = _gdi32.SelectObject(self._mem_dc, self._dib)

    def _present(self, premultiplied_bytes):
        offset = CARD_W * HISTORY_H * 4
        if self._history_frame:
            ctypes.memmove(self._bits, self._history_frame, offset)
        else:
            ctypes.memset(self._bits, 0, offset)
        ctypes.memmove(self._bits.value + offset, premultiplied_bytes, len(premultiplied_bytes))
        src = wintypes.POINT(0, 0)
        size = wintypes.SIZE(CARD_W, CARD_H + HISTORY_H)
        blend = _BLENDFUNCTION(0, 0, 255, 1)
        ok = _user32.UpdateLayeredWindow(
            self._hwnd, self._screen_dc, None, ctypes.byref(size),
            self._mem_dc, ctypes.byref(src), 0, ctypes.byref(blend), _ULW_ALPHA,
        )
        if not self._shown:
            _user32.ShowWindow(self._hwnd, _SW_SHOWNOACTIVATE)
            self._shown = True
            _user32.SetWindowPos(
                self._hwnd, _HWND_TOPMOST, self.x, self.y - HISTORY_H, 0, 0,
                _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
            if ok:
                _user32.UpdateLayeredWindow(
                    self._hwnd, self._screen_dc, None, ctypes.byref(size),
                    self._mem_dc, ctypes.byref(src), 0, ctypes.byref(blend), _ULW_ALPHA,
                )

    _shown = False

    def _raise_field(self):
        if self._field_hwnd:
            fx, fy, _, fh = FIELD_WINDOW_RECT
            fw = self._field_size[0]
            _user32.SetWindowPos(
                self._field_hwnd, _HWND_TOPMOST, self.x + fx, self.y + fy, fw, fh, _SWP_NOACTIVATE,
            )

    # ---- state ----
    @property
    def visible_action(self):
        return "stop" if self._voice_active else "start"

    @property
    def task_state(self):
        return self._task_state

    @property
    def abort_visible(self):
        return self._task_state in ("running", "paused")

    @property
    def field_width(self):
        return self._field_size[0]

    def remember_voice(self, phrase):
        self._history.insert(0, (time.strftime("%H:%M"), phrase))
        del self._history[3:]
        self._history_until = time.monotonic() + 6
        self._history_frame = None
        self._root.after_idle(self.refresh)

    def _toggle_history(self):
        self._history_until = 0 if self._history_frame else time.monotonic() + 15
        self.refresh()

    def clear_history(self):
        self._history.clear()
        self._history_until = 0
        self._history_frame = None
        self.refresh()

    def set_voice_active(self, active):
        if not active:
            self._history.clear()
            self._history_until = 0
        self._voice_active = bool(active)
        self._voice_phase, self._level = "loading", 0
        self._hover = None
        self._pressed = None
        self.refresh()

    def set_meter(self, level):
        self._level = level
        if self._voice_active and self._task_state == "idle":
            self.refresh()

    def set_voice_phase(self, phase):
        if phase != self._voice_phase:
            self._voice_phase = phase
            self.refresh()

    def set_task_state(self, state):
        if state not in ("idle", "draft", "running", "paused", "stopping"):
            raise ValueError(state)
        if state == self._task_state:
            return
        self._task_state = state
        self._pulse = 0
        self._hover = None
        self._pressed = None
        width = FIELD_WINDOW_EXEC_WIDTH if state in ("running", "paused", "stopping") else FIELD_WINDOW_RECT[2]
        self._set_field_width(width)
        self.refresh()

    def _set_field_width(self, width):
        self._field_size[0] = width
        fx, fy, _, fh = FIELD_WINDOW_RECT
        try:
            self.field_window.geometry(f"{width}x{fh}+{self.x + fx}+{self.y + fy}")
        except tk.TclError:
            pass
        if self._field_hwnd:
            _user32.SetWindowPos(
                self._field_hwnd, _HWND_TOPMOST, self.x + fx, self.y + fy, width, fh, _SWP_NOACTIVATE,
            )

    def set_status_color(self, color):
        self._status_color = color
        if not (self._voice_active and self._task_state == "idle"):
            self.refresh()

    def refresh(self):
        if self._destroyed:
            return
        if (self._history and self._task_state in ("idle", "draft")
                and time.monotonic() < self._history_until):
            if self._history_frame is None:
                self._history_frame = _history_pixels(self._history)
        else:
            self._history_frame = None
        pressed = self._pressed if self._pressed == self._hover else None
        pulse = self._pulse if self._task_state == "running" else 0
        key = (self._voice_active, self._hover, pressed, self._status_color, self._task_state, pulse)
        if self._voice_active and self._task_state == "idle":
            # The meter replaces the status dot, so its color is irrelevant here.
            key = (*key[:3], OVERLAY_IDLE, *key[4:], self._voice_phase, self._level)
        frame = self._cache.get(key)
        if frame is None:
            frame = _render_premultiplied(key)
            if len(self._cache) > 48:
                self._cache.clear()
            self._cache[key] = frame
        self._present(frame)

    def hit_button(self, x, y):
        if (self._history_frame and y < 0) or (
                self._history and self._task_state in ("idle", "draft")
                and _in_rect((18, 28, 65, 32), x, y)):
            return "history"
        if not self._voice_active:
            if _in_rect(BTN_RECTS["start"], x, y):
                return "start"
        elif _in_rect(BTN_RECTS["stop"], x, y):
            return "stop"
        if self.abort_visible and _in_rect(ABORT_RECT, x, y):
            return "abort"
        if _in_rect(BTN_RECTS["settings"], x, y):
            return "settings"
        if _in_rect(BTN_RECTS["close"], x, y):
            return "close"
        return None

    def get_position(self):
        return self.x, self.y

    def _schedule(self, callback):
        self._pending.append(callback)

    # ---- mouse handling ----
    def _handle_message(self, hwnd, msg, wparam, lparam):
        try:
            if msg == _WM_MOUSEMOVE:
                self._on_mouse_move(lparam)
            elif msg in (_WM_LBUTTONDOWN, _WM_LBUTTONDBLCLK):
                self._on_lbutton_down(lparam)
            elif msg == _WM_LBUTTONUP:
                self._on_lbutton_up(lparam)
            elif msg == _WM_MOUSELEAVE:
                self._tracking_leave = False
                if not self._dragging and not self._pressed and self._hover is not None:
                    self._hover = None
                    self.refresh()
            elif msg == _WM_SETCURSOR:
                if (lparam & 0xFFFF) == 1:
                    self._apply_cursor()
                    return 1
            elif msg == _WM_CAPTURECHANGED:
                changed = False
                if self._dragging:
                    self._dragging = False
                    changed = True
                if self._pressed:
                    self._pressed = None
                    changed = True
                if changed:
                    self.refresh()
            elif msg == _WM_DESTROY:
                return 0
        except Exception:
            pass
        return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)

    @staticmethod
    def _coords(lparam):
        return ctypes.c_short(lparam & 0xFFFF).value, ctypes.c_short((lparam >> 16) & 0xFFFF).value - HISTORY_H

    def _on_mouse_move(self, lparam):
        if self._dragging:
            point = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(point))
            dx = point.x - self._drag_start_cursor[0]
            dy = point.y - self._drag_start_cursor[1]
            self.x = self._drag_start_window[0] + dx
            self.y = self._drag_start_window[1] + dy
            _user32.SetWindowPos(
                self._hwnd, _HWND_TOPMOST, self.x, self.y - HISTORY_H, 0, 0, _SWP_NOSIZE | _SWP_NOACTIVATE,
            )
            self._raise_field()
            return
        x, y = self._coords(lparam)
        hover = self.hit_button(x, y)
        if hover != self._hover:
            self._hover = hover
            self.refresh()
        if not self._tracking_leave:
            track = _TRACKMOUSEEVENT()
            track.cbSize = ctypes.sizeof(_TRACKMOUSEEVENT)
            track.dwFlags = _TME_LEAVE
            track.hwndTrack = self._hwnd
            track.dwHoverTime = 0
            if _user32.TrackMouseEvent(ctypes.byref(track)):
                self._tracking_leave = True

    def _on_lbutton_down(self, lparam):
        x, y = self._coords(lparam)
        button = self.hit_button(x, y)
        if button is not None:
            self._pressed = button
            self._hover = button
            _user32.SetCapture(self._hwnd)
            self.refresh()
            return
        if _in_rect(FIELD_RECT, x, y):
            self._schedule(self._on_focus_field)
            return
        point = wintypes.POINT()
        _user32.GetCursorPos(ctypes.byref(point))
        rect = wintypes.RECT()
        _user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
        self._dragging = True
        self._drag_start_cursor = (point.x, point.y)
        self._drag_start_window = (rect.left, rect.top + HISTORY_H)
        _user32.SetCapture(self._hwnd)

    def _on_lbutton_up(self, lparam):
        was_dragging = self._dragging
        self._dragging = False
        pressed = self._pressed
        self._pressed = None
        _user32.ReleaseCapture()
        if was_dragging:
            self.refresh()
            return
        if pressed is not None:
            x, y = self._coords(lparam)
            button = self.hit_button(x, y)
            self._hover = button
            self.refresh()
            if button == pressed and pressed in self._callbacks:
                self._schedule(self._callbacks[pressed])

    def _apply_cursor(self):
        if self._dragging:
            cursor = self._cursors["move"]
        else:
            point = wintypes.POINT()
            _user32.GetCursorPos(ctypes.byref(point))
            rect = wintypes.RECT()
            _user32.GetWindowRect(self._hwnd, ctypes.byref(rect))
            x, y = point.x - rect.left, point.y - rect.top - HISTORY_H
            button = self.hit_button(x, y)
            if button is not None:
                cursor = self._cursors["hand"]
            elif _in_rect(CARD_RECT, x, y) or _in_rect(FIELD_RECT, x, y):
                cursor = self._cursors["move"]
            else:
                cursor = self._cursors["arrow"]
        _user32.SetCursor(cursor)

    # ---- teardown ----
    def destroy(self):
        self._destroyed = True
        try:
            self._root.after_cancel(self._drain_id)
        except (tk.TclError, ValueError):
            pass
        if self._hwnd:
            _user32.DestroyWindow(self._hwnd)
            self._hwnd = None
        try:
            self.field_window.destroy()
        except tk.TclError:
            pass
        if self._mem_dc:
            _gdi32.SelectObject(self._mem_dc, self._old_bitmap)
            _gdi32.DeleteObject(self._dib)
            _gdi32.DeleteDC(self._mem_dc)
            self._mem_dc = None
        if self._screen_dc:
            _user32.ReleaseDC(None, self._screen_dc)
            self._screen_dc = None
