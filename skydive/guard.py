"""Reject stale click coordinates and input directed at the assistant."""
import io
import os
from PIL import Image, ImageChops, ImageStat
from .desktop import (action_allowed, capture_primary_jpeg, foreground,
                      normalized_to_pixel, screen_metrics, user32, window_pid)


def current_target():
    hwnd, pid = foreground()
    if not hwnd or not pid or pid == os.getpid():
        raise RuntimeError("请先切回要操作的窗口，避免输入到助手中。")
    metrics = screen_metrics().primary
    return hwnd, pid, metrics.width, metrics.height


def try_focus(last):
    hwnd, pid = foreground()
    if hwnd and pid and pid != os.getpid():
        return True
    if not last or window_pid(last[0]) != last[1] or not last[1] or last[1] == os.getpid():
        return False
    return bool(user32.SetForegroundWindow(last[0])) and foreground() == last


def unchanged(before, now, action):
    with Image.open(io.BytesIO(before)) as a, Image.open(io.BytesIO(now)) as b:
        if a.size != b.size:
            return False
        x, y = normalized_to_pixel(action["x"], action["y"], *a.size)
        box = max(0, x-28), max(0, y-18), min(a.width, x+29), min(a.height, y+19)
        diff = ImageChops.difference(a.crop(box).convert("RGB"), b.crop(box).convert("RGB"))
        return max(ImageStat.Stat(diff).mean) <= 12


def preflight(action, jpeg):
    action_allowed(action)
    if action["type"] == "click" and jpeg and not unchanged(jpeg, capture_primary_jpeg(), action):
        raise RuntimeError("画面已变化，已取消旧位置的点击。请核对后重试。")
