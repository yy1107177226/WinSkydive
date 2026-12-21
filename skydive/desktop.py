import ctypes
import io
import math
import os
import re
import sys
import shutil
import threading
import time
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from PIL import ImageGrab

IS_WINDOWS = sys.platform == "win32"
INPUT_TAG = int.from_bytes(os.urandom(4), "little") or 1

if IS_WINDOWS:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    try:
        # Per-monitor v2 avoids blurry or mis-scaled screenshots and coordinates on high-DPI displays.
        ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
    except (AttributeError, OSError):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except (AttributeError, OSError):
            pass

    SM_XVIRTUALSCREEN = 76
    SM_YVIRTUALSCREEN = 77
    SM_CXVIRTUALSCREEN = 78
    SM_CYVIRTUALSCREEN = 79

    INPUT_MOUSE = 0
    INPUT_KEYBOARD = 1
    KEYEVENTF_KEYUP = 0x0002
    KEYEVENTF_UNICODE = 0x0004
    KEYEVENTF_EXTENDEDKEY = 0x0001
    MOUSEEVENTF_LEFTDOWN = 0x0002
    MOUSEEVENTF_LEFTUP = 0x0004
    MOUSEEVENTF_RIGHTDOWN = 0x0008
    MOUSEEVENTF_RIGHTUP = 0x0010
    MOUSEEVENTF_MIDDLEDOWN = 0x0020
    MOUSEEVENTF_MIDDLEUP = 0x0040
    MOUSEEVENTF_WHEEL = 0x0800

    ULONG_PTR = wintypes.WPARAM

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class INPUT_UNION(ctypes.Union):
        _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("union",)
        _fields_ = [("type", wintypes.DWORD), ("union", INPUT_UNION)]

    user32.SendInput.argtypes = (wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int)
    user32.SendInput.restype = wintypes.UINT

    class MSG(ctypes.Structure):
        _fields_ = [
            ("hwnd", wintypes.HWND),
            ("message", wintypes.UINT),
            ("wParam", wintypes.WPARAM),
            ("lParam", wintypes.LPARAM),
            ("time", wintypes.DWORD),
            ("pt", wintypes.POINT),
            ("lPrivate", wintypes.DWORD),
        ]

    user32.GetForegroundWindow.restype = wintypes.HWND
    user32.GetDesktopWindow.restype = wintypes.HWND
    user32.GetShellWindow.restype = wintypes.HWND
    user32.ShowWindowAsync.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.ShowWindowAsync.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = (wintypes.HWND, ctypes.POINTER(wintypes.DWORD))
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    user32.SetForegroundWindow.argtypes = (wintypes.HWND,)
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.WindowFromPoint.argtypes = [wintypes.POINT]
    user32.WindowFromPoint.restype = wintypes.HWND
    user32.VkKeyScanW.argtypes = [wintypes.WCHAR]
    user32.VkKeyScanW.restype = ctypes.c_short
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetCurrentThreadId.restype = wintypes.DWORD
    user32.RegisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT)
    user32.RegisterHotKey.restype = wintypes.BOOL
    user32.UnregisterHotKey.argtypes = (wintypes.HWND, ctypes.c_int)
    user32.GetMessageW.argtypes = (ctypes.POINTER(MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT)
    user32.GetMessageW.restype = ctypes.c_int
    user32.PostThreadMessageW.argtypes = (wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    user32.PostThreadMessageW.restype = wintypes.BOOL


STOP_HOTKEY_ID = 0x534B
VK_F8 = 0x77
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012


class StopHotkey:
    """Listens for a global F8 in its own message-loop thread and posts to the UI queue."""

    def __init__(self, events, on_stop=None):
        self.on_stop = on_stop
        self.events = events
        self.ok = False
        self._thread_id = 0
        self._thread = None
        self._ready = threading.Event()

    def start(self):
        if not IS_WINDOWS:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        self._ready.wait(2)

    def _run(self):
        self._thread_id = kernel32.GetCurrentThreadId()
        self.ok = bool(user32.RegisterHotKey(None, STOP_HOTKEY_ID, 0, VK_F8))
        self._ready.set()
        if not self.ok:
            return
        message = MSG()
        try:
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == WM_HOTKEY and message.wParam == STOP_HOTKEY_ID:
                    if self.on_stop:
                        self.on_stop()  # Only set a thread-safe stop flag, never call Tk here.
                    self.events.put(("__hotkey__", "", None))
        finally:
            user32.UnregisterHotKey(None, STOP_HOTKEY_ID)

    def stop(self):
        if not IS_WINDOWS or not self._thread_id:
            return
        user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)
        if self._thread is not None:
            self._thread.join(timeout=0.5)


NAMED_VK = {
    "ctrl": 0x11,
    "control": 0x11,
    "shift": 0x10,
    "alt": 0x12,
    "win": 0x5B,
    "enter": 0x0D,
    "return": 0x0D,
    "esc": 0x1B,
    "escape": 0x1B,
    "tab": 0x09,
    "backspace": 0x08,
    "delete": 0x2E,
    "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "up": 0x26,
    "down": 0x28,
    "left": 0x25,
    "right": 0x27,
    "space": 0x20,
    "capslock": 0x14,
    "printscreen": 0x2C,
    **{f"f{i}": 0x6F + i for i in range(1, 13)},
}

KEY_ALIASES = {"plus": "+", "minus": "-", "comma": ",", "period": ".", "slash": "/"}

EXTENDED_KEYS = {
    0x21, 0x22, 0x23, 0x24, 0x25, 0x26, 0x27, 0x28, 0x2C, 0x2D, 0x2E, 0x5B, 0x5C, 0x5D,
}

HIGH_RISK_COMPOUNDS = {
    "rm -rf",
    "del /f",
    "del /q",
    "del /s",
    "rd /s",
    "rmdir /s",
    "format c:",
    "shutdown /s",
    "shutdown /r",
    "reg delete",
    "reg add",
    "cipher /w",
    "bcdedit",
    "diskpart",
    "vssadmin delete",
    "powershell",
    "cmd.exe",
    "cmd /c",
    "taskkill",
    "net user",
    "net localgroup",
    "sc delete",
    "takeown",
    "icacls",
    "wmic",
    "mshta",
    "rundll32",
    "regsvr32",
    "certutil",
    "remove-item",
    "invoke-expression",
    "invoke-webrequest",
    "set-executionpolicy",
    "start-process",
}

RISK_KEYWORDS = (
    "删除", "删掉", "清空", "格式化", "卸载", "重置", "恢复出厂", "关机", "重启", "注销",
    "支付", "付款", "转账", "汇款", "下单", "购买", "买入", "卖出", "提现", "充值", "红包",
    "发送", "发给", "发消息", "私信", "回消息", "回邮件", "回复邮件", "发布", "群发",
    "提交订单", "确认订单", "确认支付", "确认付款",
    "密码", "口令", "验证码", "授权", "隐私", "身份证", "银行卡", "信用卡", "安全设置",
    "防火墙", "杀毒", "注册表", "远程桌面", "修改权限", "管理员", "绑定", "解绑",
    "subscribe", "purchase", "buy now", "place order", "checkout", "pay", "payment", "transfer",
    "delete", "remove", "erase", "format", "uninstall", "reset", "shutdown", "restart", "reboot",
    "send", "submit", "publish", "post", "password", "passcode", "verification code", "otp",
    "credit card", "bank", "wallet", "permission", "registry", "administrator", "private",
)

SENSITIVE_APP_HINTS = (
    "购物车", "订单", "收银", "结算", "邮箱", "邮件", "聊天", "微信", "wechat", "qq",
    "支付宝", "alipay", "网银", "银行", "支付", "付款", "钱包", "wallet",
    "购物", "商城", "购买", "checkout", "pay", "bank", "mail", "chat",
)

BLOCKED_APP_PATTERNS = (
    "打开浏览器并访问银行", "登录网银", "网上银行", "微信支付", "支付宝", "付款", "转账",
    "人机验证", "滑块验证", "安全验证",
)


@dataclass(frozen=True)
class ScreenMetrics:
    left: int
    top: int
    width: int
    height: int

    @property
    def primary(self):
        if IS_WINDOWS:
            return type(self)(0, 0, user32.GetSystemMetrics(0), user32.GetSystemMetrics(1))
        return type(self)(0, 0, self.width, self.height)


_LAUNCH_VERB = re.compile(
    r"^(?:(?:请|麻烦|帮我|请帮我|麻烦帮我|你可以|能不能)[，,\s]*)*"
    r"(?:打开|启动|运行)(?:一下)?(?P<name>.+?)[。.!！?？]*$"
)
_LAUNCH_SKIP = ("卸载", "uninstall", "帮助", "help", "readme", "manual", "手册", "说明",
                "更新", "update", "升级", "upgrade", "error", "reporter", "recovery",
                "release notes", "配置", "诊断", "command", "powershell", "cmd",
                "registry", "注册表", "task scheduler", "event viewer")
_LAUNCH_ALIASES = {
    "浏览器": ("Microsoft Edge", "Google Chrome", "msedge.exe", "chrome.exe"),
    "默认浏览器": ("Microsoft Edge", "Google Chrome", "msedge.exe", "chrome.exe"),
    "edge": ("Microsoft Edge", "msedge.exe"),
    "microsoftedge": ("Microsoft Edge", "msedge.exe"),
    "微软浏览器": ("Microsoft Edge", "msedge.exe"),
    "chrome": ("Google Chrome", "chrome.exe"),
    "googlechrome": ("Google Chrome", "chrome.exe"),
    "谷歌浏览器": ("Google Chrome", "chrome.exe"),
    "记事本": ("Notepad", "记事本", "notepad.exe"),
    "notepad": ("Notepad", "notepad.exe"),
    "计算器": ("Calculator", "计算器", "calc.exe"),
    "calculator": ("Calculator", "calc.exe"),
    "设置": ("ms-settings:",),
    "windows设置": ("ms-settings:",),
    "系统设置": ("ms-settings:",),
    "资源管理器": ("文件资源管理器", "File Explorer", "explorer.exe"),
    "文件资源管理器": ("文件资源管理器", "File Explorer", "explorer.exe"),
    "我的电脑": ("此电脑", "explorer.exe"),
    "此电脑": ("此电脑", "explorer.exe"),
    "画图": ("画图", "Paint", "mspaint.exe"),
    "微信": ("微信",),
    "企业微信": ("企业微信",),
    "抖音": ("抖音",),
    "qq": ("QQ",),
    "网易云": ("网易云音乐",),
    "剪映": ("剪映专业版",),
    "网盘": ("百度网盘",),
}


def _clean_name(value):
    return re.sub(r"[\s\-_()（）【】\[\]·]+", "", (value or "").casefold())


@lru_cache(maxsize=1)
def _launch_links():
    if not IS_WINDOWS:
        return {}
    roots = []
    for base, tail in ((os.environ.get("APPDATA"), r"Microsoft\Windows\Start Menu\Programs"),
                       (os.environ.get("ProgramData"), r"Microsoft\Windows\Start Menu\Programs"),
                       (Path.home(), "Desktop"),
                       (os.environ.get("PUBLIC"), "Desktop")):
        if base:
            root = Path(base) / tail
            if root.is_dir():
                roots.append(root)
    skipped_dirs = {"startup", "administrative tools", "system tools", "accessibility"}
    links = {}
    for root in roots:
        try:
            paths = list(root.rglob("*.lnk"))
        except OSError:
            continue
        for path in paths:
            try:
                parents = {part.casefold() for part in path.relative_to(root).parts[:-1]}
            except ValueError:
                continue
            if parents & skipped_dirs:
                continue
            stem = path.stem.strip()
            cleaned = _clean_name(stem)
            if len(cleaned) < 2 or len(cleaned) > 40:
                continue
            low = stem.casefold()
            if cleaned == "run" or any(word.casefold() in low for word in _LAUNCH_SKIP):
                continue
            links.setdefault(cleaned, str(path))
    return links


def _link_for(term):
    key = _clean_name(term)
    links = _launch_links()
    if key in links:
        return links[key], Path(links[key]).stem
    return None


def _find_exe(name):
    found = shutil.which(name)
    if found:
        return found
    windir = Path(os.environ.get("WINDIR", r"C:\Windows"))
    fixed = {
        "notepad.exe": windir / "System32" / "notepad.exe",
        "calc.exe": windir / "System32" / "calc.exe",
        "mspaint.exe": windir / "System32" / "mspaint.exe",
        "explorer.exe": windir / "explorer.exe",
    }
    if name in fixed and fixed[name].is_file():
        return str(fixed[name])
    if name == "msedge.exe":
        bases = (os.environ.get("ProgramFiles(x86)"), os.environ.get("ProgramFiles"),
                 os.environ.get("LOCALAPPDATA"))
        leaf = r"Microsoft\Edge\Application\msedge.exe"
    elif name == "chrome.exe":
        bases = (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("LOCALAPPDATA"))
        leaf = r"Google\Chrome\Application\chrome.exe"
    else:
        return None
    for base in bases:
        if base:
            path = Path(base) / leaf
            if path.is_file():
                return str(path)
    return None


def resolve_launch(text):
    """Resolve a small spoken launch command to a Start Menu shortcut or system executable."""
    if not IS_WINDOWS:
        return None
    cleaned = (text or "").strip(' \t\r\n，,。.!！?？')
    match = _LAUNCH_VERB.fullmatch(cleaned)
    if not match:
        return None
    name = re.sub(r"(?:一下|吧)$", "", match.group("name").strip(' \t\r\n，,。.!！?？')).strip()
    if len(name) < 2 or len(name) > 30 or ".." in name or any(ch in name for ch in '\\/:*?"<>|'):
        return None
    key = _clean_name(name)
    if not key:
        return None
    candidates = _LAUNCH_ALIASES.get(key, (name,))
    for candidate in candidates:
        if candidate.startswith("ms-settings:"):
            return {"type": "launch", "target": candidate, "name": "Windows 设置"}
        if candidate.casefold().endswith(".exe"):
            path = _find_exe(candidate)
            if path:
                return {"type": "launch", "target": path, "name": name}
            continue
        found = _link_for(candidate)
        if found:
            path, display = found
            return {"type": "launch", "target": path, "name": display}
    return None


def execute_launch(action):
    target = action.get("target") if isinstance(action, dict) else None
    if not isinstance(target, str) or not target or len(target) > 512:
        raise ValueError("启动目标无效")
    if target.startswith("ms-settings:"):
        pass
    elif target.lower().endswith((".lnk", ".exe")):
        if not os.path.isfile(target):
            raise RuntimeError("应用或快捷方式不存在")
    else:
        raise ValueError("不支持的启动目标")
    if not IS_WINDOWS:
        raise RuntimeError("启动应用仅支持 Windows")
    starter = getattr(os, "startfile", None)
    if starter is None:
        raise RuntimeError("启动应用仅支持 Windows")
    starter(target)
    name = action.get("name") or os.path.splitext(os.path.basename(target))[0]
    return "已打开 " + name


def validate_action(action):
    if not isinstance(action, dict):
        raise ValueError("action 必须是对象")
    kind = action.get("type")
    if not isinstance(kind, str):
        raise ValueError("缺少 action.type")

    def coord(name, default=None):
        value = action.get(name, default)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{name} 必须是数字")
        if not math.isfinite(value) or not 0 <= value <= 1000:
            raise ValueError(f"{name} 必须在 0-1000 之间")
        return float(value)

    if kind == "click":
        result = {"type": "click", "x": coord("x"), "y": coord("y"),
                  "button": action.get("button", "left"), "clicks": action.get("clicks", 1)}
        if not isinstance(result["button"], str) or result["button"] not in {"left", "right", "middle"}:
            raise ValueError("click.button 只能是 left、right 或 middle")
        if isinstance(result["clicks"], bool) or not isinstance(result["clicks"], int) or result["clicks"] not in {1, 2}:
            raise ValueError("click.clicks 只能是 1 或 2")
        return result
    if kind == "move":
        return {"type": "move", "x": coord("x"), "y": coord("y")}
    if kind == "scroll":
        result = {"type": "scroll", "x": coord("x"), "y": coord("y"),
                  "direction": action.get("direction", "down"), "amount": action.get("amount", 3)}
        if not isinstance(result["direction"], str) or result["direction"] not in {"up", "down"}:
            raise ValueError("scroll.direction 只能是 up 或 down")
        if isinstance(result["amount"], bool) or not isinstance(result["amount"], int) or not 1 <= result["amount"] <= 10:
            raise ValueError("scroll.amount 必须是 1-10 的整数")
        return result
    if kind == "type":
        text = action.get("text")
        if not isinstance(text, str) or not text:
            raise ValueError("type.text 必须是非空字符串")
        if len(text) > 10000:
            raise ValueError("单次输入不能超过 10000 个字符")
        if any(ord(ch) < 32 and ch not in "\t\r\n" for ch in text):
            raise ValueError("type.text 包含不支持的控制字符")
        return {"type": "type", "text": text}
    if kind == "key":
        keys = action.get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 4:
            raise ValueError("key.keys 必须是 1-4 个键名")
        normalized = []
        for key in keys:
            if not isinstance(key, str):
                raise ValueError("key.keys 里必须都是字符串")
            normalized.append(key.strip().lower())
        if any(not key for key in normalized):
            raise ValueError("key.keys 不能包含空值")
        return {"type": "key", "keys": normalized}
    if kind == "wait":
        seconds = action.get("seconds", 1)
        if isinstance(seconds, bool) or not isinstance(seconds, (int, float)) or not math.isfinite(seconds) or seconds <= 0:
            raise ValueError("wait.seconds 必须是正数")
        return {"type": "wait", "seconds": min(float(seconds), 10.0)}
    if kind == "finish":
        message = action.get("message", "")
        if not isinstance(message, str):
            raise ValueError("finish.message 必须是字符串")
        return {"type": "finish", "message": message}
    raise ValueError(f"不支持的动作类型：{kind}")


def risk_reasons(task_text, result, *, verified_search=False):
    text = (task_text or "").lower()
    reasons = []
    if result.risk == "high":
        reasons.append(result.risk_reason or "模型将该操作标记为高风险")
    action = result.action or {}
    if action.get("type") == "type":
        typed = action.get("text", "").lower()
        if any(c in typed for c in "\r\n\t"):
            reasons.append("换行或制表符可能提交内容或转移焦点")
        if any(word in typed for word in RISK_KEYWORDS):
            reasons.append("输入内容涉及敏感操作关键词")
        if any(word in typed for word in HIGH_RISK_COMPOUNDS):
            reasons.append("输入内容可能执行系统命令或修改系统设置")
    if action.get("type") == "key":
        keys = {k.strip().lower() for k in action.get("keys", [])}
        if keys.intersection({"return", "enter"}) and not (
                verified_search and action["keys"] in (["enter"], ["return"])):
            reasons.append("回车可能提交内容，请核对目标")
        if keys.intersection({"ctrl", "control"}) and "v" in keys:
            reasons.append("粘贴前请核对目标窗口和内容")
        if "delete" in keys or "del" in keys:
            reasons.append("Delete 键可能删除选中内容")
        if "win" in keys:
            reasons.append("Win 组合键可能打开系统级功能")
        if {"alt", "f4"} <= keys:
            reasons.append("Alt+F4 可能关闭应用或导致未保存数据丢失")
        if {"ctrl", "shift", "esc"} <= keys:
            reasons.append("Ctrl+Shift+Esc 会打开任务管理器")
        if {"ctrl", "alt", "delete"} <= keys:
            reasons.append("Ctrl+Alt+Delete 会打开系统安全界面")
    if action.get("type") == "click":
        if any(word in text for word in RISK_KEYWORDS):
            reasons.append("点击操作发生在需要谨慎确认的任务中")
    return list(dict.fromkeys(reasons))


def needs_sensitive_policy(task_text):
    text = (task_text or "").lower()
    return any(word in text for word in RISK_KEYWORDS)


def is_blocked_task(task_text):
    text = (task_text or "").lower()
    if any(pattern in text for pattern in BLOCKED_APP_PATTERNS):
        return True
    return any(word in text for word in ("密码", "验证码", "payment", "password", "otp", "captcha"))


def _contains_keyword(task_text, keywords):
    text = (task_text or "").lower()
    for word in keywords:
        if word.isascii():
            # Require whole-word matches so names like ChatGPT do not trigger "chat".
            if re.search(rf"(?<![a-z0-9]){re.escape(word)}(?![a-z0-9])", text):
                return True
        elif word in text:
            return True
    return False


def is_sensitive_app(task_text):
    return _contains_keyword(task_text, SENSITIVE_APP_HINTS)


def requires_confirmation(task_text, stepwise, result, *, verified_search=False):
    if stepwise:
        return True, "已开启逐步确认"
    if is_sensitive_app(task_text):
        return True, "该任务涉及敏感应用，需要确认"
    if needs_sensitive_policy(task_text):
        return True, "任务包含付款、删除、发送等敏感操作关键词，需要确认"
    reasons = risk_reasons(task_text, result, verified_search=verified_search)
    if reasons:
        return True, "；".join(reasons)
    return False, ""


def normalized_to_pixel(nx, ny, width, height, left=0, top=0):
    if width <= 0 or height <= 0:
        raise ValueError("屏幕尺寸无效")
    x = int(round(float(nx) / 1000.0 * (width - 1))) if width > 1 else 0
    y = int(round(float(ny) / 1000.0 * (height - 1))) if height > 1 else 0
    x = max(0, min(width - 1, x))
    y = max(0, min(height - 1, y))
    return left + x, top + y


def capture_primary_jpeg(max_width=1280, quality=75):
    if IS_WINDOWS:
        width = user32.GetSystemMetrics(0)
        height = user32.GetSystemMetrics(1)
        if width <= 0 or height <= 0:
            raise RuntimeError("无法获取主显示器尺寸")
        bbox = (0, 0, width, height)
    else:
        bbox = None
    image = ImageGrab.grab(bbox=bbox, all_screens=False).convert("RGB")
    if image.width > max_width:
        new_height = max(1, int(round(image.height * max_width / image.width)))
        image = image.resize((max_width, new_height))
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def screen_metrics():
    if IS_WINDOWS:
        return ScreenMetrics(
            user32.GetSystemMetrics(SM_XVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_YVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_CXVIRTUALSCREEN),
            user32.GetSystemMetrics(SM_CYVIRTUALSCREEN),
        )
    return ScreenMetrics(0, 0, 1920, 1080)


def _send_inputs(inputs):
    array = (INPUT * len(inputs))(*inputs)
    sent = user32.SendInput(len(inputs), array, ctypes.sizeof(INPUT))
    if sent != len(inputs):
        raise OSError(ctypes.get_last_error(), "SendInput 执行失败，可能被系统拦截")


def _mouse_input(flags, dx=0, dy=0, data=0):
    return INPUT(type=INPUT_MOUSE, mi=MOUSEINPUT(dx, dy, data, flags, 0, INPUT_TAG))


def _key_input(vk=0, scan=0, flags=0):
    return INPUT(type=INPUT_KEYBOARD, ki=KEYBDINPUT(vk, scan, flags, 0, INPUT_TAG))


def _move_cursor(x, y):
    if not user32.SetCursorPos(int(x), int(y)):
        raise OSError(ctypes.get_last_error(), "无法移动鼠标")


def _resolve_key(key):
    """Return (virtual_key, needs_shift)."""
    if not isinstance(key, str) or not key:
        raise ValueError("空键名")
    key = key.strip().lower()
    if key in NAMED_VK:
        return NAMED_VK[key], False
    key = KEY_ALIASES.get(key, key)
    if len(key) == 1:
        code = user32.VkKeyScanW(ctypes.c_wchar(key))
        if code == -1:
            raise ValueError(f"无法映射按键：{key}")
        return code & 0xFF, bool((code >> 8) & 1)
    raise ValueError(f"不支持的键名：{key}")


def window_pid(hwnd):
    pid = wintypes.DWORD()
    if hwnd:
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def foreground():
    hwnd = user32.GetForegroundWindow()
    return hwnd, window_pid(hwnd)


def minimize_target(target):
    if not target or not target[0] or not target[1] or target[1] == os.getpid():
        raise RuntimeError("没有可最小化的目标窗口。")
    hwnd = target[0]
    if hwnd in (user32.GetDesktopWindow(), user32.GetShellWindow()) or foreground() != target[:2]:
        raise RuntimeError("当前窗口已变化或无法最小化。")
    if not user32.ShowWindowAsync(wintypes.HWND(hwnd), 6):  # SW_MINIMIZE
        raise RuntimeError("窗口未接受最小化请求。")


def own_target(pt):
    return window_pid(user32.WindowFromPoint(wintypes.POINT(*pt))) == os.getpid()


def action_allowed(action):
    if action["type"] in {"click", "move", "scroll"}:
        m = screen_metrics().primary
        if own_target(normalized_to_pixel(action["x"], action["y"], m.width, m.height)):
            raise RuntimeError("操作落在助手自身，请移开浮窗。")


def execute_action(action, instruction, stepwise, confirm_callback, sleep=time.sleep, checkpoint=None):
    check = checkpoint or (lambda: None)
    check()
    action = validate_action(action)
    kind = action["type"]
    if kind == "finish":
        return "任务结束：" + (action.get("message") or "")
    if kind == "wait":
        seconds = action["seconds"]
        if sleep is time.sleep:
            _interruptible_sleep(seconds)
        else:
            sleep(seconds)
        return f"等待 {seconds:.1f} 秒"
    if kind == "click":
        metrics = screen_metrics().primary
        px, py = normalized_to_pixel(action["x"], action["y"], metrics.width, metrics.height)
        summary = f"在 ({int(action['x'])},{int(action['y'])}) 以 {action['button']} 键点击 {action['clicks']} 次"
        if confirm_callback and not confirm_callback(summary):
            raise PermissionError("操作未获确认")
        check()
        if not IS_WINDOWS:
            raise RuntimeError("输入执行仅支持 Windows")
        _move_cursor(px, py)
        if action["button"] == "left":
            down, up = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP
        elif action["button"] == "right":
            down, up = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
        else:
            down, up = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
        for index in range(action["clicks"]):
            check()
            _send_inputs([_mouse_input(down), _mouse_input(up)])
            if index + 1 < action["clicks"]:
                sleep(0.08)
        return summary
    if kind == "move":
        metrics = screen_metrics().primary
        px, py = normalized_to_pixel(action["x"], action["y"], metrics.width, metrics.height)
        summary = f"移动鼠标到 ({int(action['x'])},{int(action['y'])})"
        if confirm_callback and not confirm_callback(summary):
            raise PermissionError("操作未获确认")
        check()
        if not IS_WINDOWS:
            raise RuntimeError("输入执行仅支持 Windows")
        _move_cursor(px, py)
        return summary
    if kind == "scroll":
        metrics = screen_metrics().primary
        px, py = normalized_to_pixel(action["x"], action["y"], metrics.width, metrics.height)
        summary = f"在 ({int(action['x'])},{int(action['y'])}) 向{action['direction']}滚动 {action['amount']} 格"
        if confirm_callback and not confirm_callback(summary):
            raise PermissionError("操作未获确认")
        check()
        if not IS_WINDOWS:
            raise RuntimeError("输入执行仅支持 Windows")
        _move_cursor(px, py)
        signed = 120 * action["amount"]
        if action["direction"] == "down":
            signed = -signed
        check()
        _send_inputs([_mouse_input(MOUSEEVENTF_WHEEL, data=signed & 0xFFFFFFFF)])
        return summary
    if kind == "type":
        text = action["text"]
        summary = "输入文字：" + (text if len(text) <= 80 else text[:77] + "...")
        if confirm_callback and not confirm_callback(summary):
            raise PermissionError("操作未获确认")
        check()
        if not IS_WINDOWS:
            raise RuntimeError("输入执行仅支持 Windows")
        sleep(0.05)
        for char in text.replace("\r\n", "\n").replace("\r", "\n"):
            check()
            if char in "\n\t":
                key = 0x0D if char == "\n" else 0x09
                _send_inputs([_key_input(vk=key), _key_input(vk=key, flags=KEYEVENTF_KEYUP)])
                continue
            units = char.encode("utf-16-le")
            events = []
            for offset in range(0, len(units), 2):
                unit = int.from_bytes(units[offset:offset + 2], "little")
                events.extend([_key_input(scan=unit, flags=KEYEVENTF_UNICODE),
                               _key_input(scan=unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)])
            _send_inputs(events)
        return summary
    if kind == "key":
        keys = action["keys"]
        resolved = [(_resolve_key(key), key) for key in keys]
        summary = "按键组合：" + "+".join(keys)
        if confirm_callback and not confirm_callback(summary):
            raise PermissionError("操作未获确认")
        check()
        if not IS_WINDOWS:
            raise RuntimeError("输入执行仅支持 Windows")
        has_shift = any(vk == NAMED_VK["shift"] for (vk, _shift), _name in resolved)
        add_shift = any(shift for (_vk, shift), _name in resolved) and not has_shift
        events = []
        if add_shift:
            events.append(_key_input(vk=NAMED_VK["shift"]))
        for (vk, _shift), _name in resolved:
            flags = KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_KEYS else 0
            events.append(_key_input(vk=vk, flags=flags))
        for (vk, _shift), _name in reversed(resolved):
            flags = KEYEVENTF_KEYUP | (KEYEVENTF_EXTENDEDKEY if vk in EXTENDED_KEYS else 0)
            events.append(_key_input(vk=vk, flags=flags))
        if add_shift:
            events.append(_key_input(vk=NAMED_VK["shift"], flags=KEYEVENTF_KEYUP))
        check()
        _send_inputs(events)
        return summary
    raise ValueError(f"不支持的动作：{kind}")


def _interruptible_sleep(seconds):
    end = time.monotonic() + seconds
    while time.monotonic() < end:
        time.sleep(min(0.05, max(0.0, end - time.monotonic())))
