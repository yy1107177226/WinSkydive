"""Bind an interaction to a foreground browser. No profile or cookie access."""
import ctypes
from ctypes import wintypes
import os
from pathlib import Path
import subprocess

from .desktop import foreground, normalized_to_pixel, user32

NAMES = {"msedge.exe": "Edge", "chrome.exe": "Chrome", "firefox.exe": "Firefox",
         "ego.exe": "Ego", "brave.exe": "Brave", "vivaldi.exe": "Vivaldi", "opera.exe": "Opera",
         "360se.exe": "360 极速浏览器", "360chrome.exe": "360 极速浏览器",
         "qqbrowser.exe": "QQ 浏览器", "browser.exe": "Chromium"}

if os.name == "nt":
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel.QueryFullProcessImageNameW.argtypes = (wintypes.HANDLE, wintypes.DWORD,
        wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD))
    user32.GetAncestor.argtypes = (wintypes.HWND, wintypes.UINT)
    user32.GetAncestor.restype = wintypes.HWND
    user32.GetWindowRect.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.RECT))
    for func in (user32.GetWindowTextW, user32.GetClassNameW):
        func.argtypes = (wintypes.HWND, wintypes.LPWSTR, ctypes.c_int)


def identify(hwnd, pid):
    if not hwnd or not pid or os.name != "nt":
        return None
    cls = ctypes.create_unicode_buffer(128)
    user32.GetClassNameW(hwnd, cls, len(cls))
    if not cls.value.startswith(("Chrome_WidgetWin_", "MozillaWindowClass")):
        return None
    handle = kernel.OpenProcess(0x1000, False, pid)
    if not handle:
        return None
    try:
        path = ctypes.create_unicode_buffer(2048)
        length = wintypes.DWORD(len(path))
        if kernel.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(length)):
            return NAMES.get(os.path.basename(path.value).lower())
    finally:
        kernel.CloseHandle(handle)
    return None


def title(hwnd):
    buf = ctypes.create_unicode_buffer(1024)
    user32.GetWindowTextW(hwnd, buf, len(buf))
    return buf.value


def check_window_point(owner, ctx, action):
    if action["type"] not in ("click", "move", "scroll"):
        return
    point = normalized_to_pixel(action["x"], action["y"], *ctx[2:4])
    child = user32.WindowFromPoint(wintypes.POINT(*point))
    if not child or user32.GetAncestor(child, 2) != owner[0]:
        raise RuntimeError("目标不在当前窗口内或已被遮挡，已取消操作。")


class Browser:
    def __init__(self, owner, name):
        self.owner, self.name = owner, name
        self.tab = None

    @classmethod
    def current(cls):
        owner = foreground()
        name = identify(*owner)
        return cls(owner, name) if name else None

    def bind(self, context):
        def current():
            ctx = context()
            if ctx[:2] != self.owner:
                raise RuntimeError("浏览器窗口已切换，已取消旧操作。")
            return (*ctx, title(ctx[0]))
        return current

    def scroll_center(self, ctx, action):
        rect = wintypes.RECT()
        if not user32.GetWindowRect(self.owner[0], ctypes.byref(rect)):
            raise RuntimeError("无法确定浏览器位置。")
        w, h = ctx[2:4]
        left, right = max(0, rect.left), min(w, rect.right)
        top, bottom = max(0, rect.top), min(h, rect.bottom)
        if right-left < 80 or bottom-top < 180:
            raise RuntimeError("请将浏览器移到主屏幕。")
        return dict(action, x=round(500*(left+right)/(w-1)),
                    y=round(1000*(top+0.6*(bottom-top))/(h-1)))

    def check_point(self, ctx, action):
        check_window_point(self.owner, ctx, action)

    def accept(self, snapshot):
        if self.tab and self.tab != snapshot.tab:
            raise RuntimeError("标签页已切换，任务已停止。")
        if snapshot.tab:
            self.tab = snapshot.tab

    def _probe(self, mode, query=""):
        if foreground() != self.owner:
            return None
        exe = Path(__file__).resolve().parents[1] / ".venv/controls.exe"
        try:
            result = subprocess.run([exe, str(self.owner[0]), mode],
                input=query.encode("utf8"), capture_output=True, check=True,
                timeout=1.2, creationflags=subprocess.CREATE_NO_WINDOW)
            prefix, identity = result.stdout.decode("ascii").rstrip("\r\n").split("@")
            tab, document = identity.split("\t")
        except (OSError, subprocess.SubprocessError, ValueError):
            return None
        if prefix == mode.upper() and tab and foreground() == self.owner:
            return tab, document
        return None

    def page(self):
        from .realtime import Snapshot
        identity = self._probe("page")
        if not identity:
            raise RuntimeError("无法核对当前浏览器标签页，未继续操作。")
        snapshot = Snapshot()
        snapshot.tab, snapshot.document = identity
        self.accept(snapshot)
        return snapshot

    def matches_search(self, snapshot, query):
        """None checks focus before typing. A string requires exact equality."""
        if not self.tab or snapshot is None or snapshot.tab != self.tab:
            return False
        identity = self._probe("address") if query is None else self._probe("search", query)
        return identity == (snapshot.tab, snapshot.document)

    def verify(self, ctx, original, row):
        from .realtime import read_uia
        if original is None:
            raise RuntimeError("页面识别超时，请重新下达指令。")
        if not original.tab and not original.document and row is None:
            return
        fresh = read_uia(ctx, web=True)
        if (original.tab, original.document) != (fresh.tab, fresh.document):
            raise RuntimeError("当前网页已变化，已取消旧操作。")
        if row and row not in fresh.values():
            raise RuntimeError("网页控件已移动或消失，未执行点击。")
