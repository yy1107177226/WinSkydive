import ctypes
import io
import os
import queue
import threading
import time
import tkinter as tk
import uuid
from tkinter import messagebox, ttk
from urllib.parse import urlsplit

from PIL import Image, ImageTk

from .agent import Agent
from .browser import Browser, identify
from .card import (
    CARD_H, CARD_W, OverlayCard, OVERLAY_ACCENT_LIGHT, OVERLAY_ERROR, OVERLAY_FIELD,
    OVERLAY_HINT, OVERLAY_IDLE, OVERLAY_SUCCESS, OVERLAY_WARN,
)
from .config import sharing_allowed, remember_sharing, forget_sharing
from .config import clear_api_key, load_api_key, load_config, save_api_key, save_config
from .desktop import StopHotkey, capture_primary_jpeg
from .logbook import append_log, log_path, read_recent_entries
from .model import OpenAICompatibleClient, env_for, origin
from .live import LiveListener as VoiceListener, shortcut
from .desktop import foreground, is_blocked_task
from .guard import current_target, preflight, try_focus

BG = "#12151E"
CARD = "#1B1F2B"
BORDER = "#2E3548"
TEXT = "#ECF0FA"
MUTED = "#93A0BA"
ACCENT = "#4F8CFF"
ACCENT_ACTIVE = "#3D77E8"
PANEL = "#10131C"

LOG_COLORS = {
    "system": "#8d99b3",
    "status": "#8d99b3",
    "user": "#7FB0FF",
    "assistant": "#B9C9F5",
    "action": "#FDBA74",
    "warning": "#F5B84B",
    "error": "#FF7A8A",
    "done": "#45D6A0",
    "stopped": "#9AA6BF",
}

def _hex_to_rgb(color):
    color = color.lstrip("#")
    return tuple(int(color[i:i + 2], 16) for i in (0, 2, 4))


def _colorref(color):
    r, g, b = _hex_to_rgb(color)
    return r | (g << 8) | (b << 16)


def _apply_dark_window(window):
    if os.name != "nt":
        return
    try:
        hwnd = ctypes.windll.user32.GetParent(window.winfo_id()) or window.winfo_id()
        dwm = ctypes.windll.dwmapi
        enabled = ctypes.c_int(1)
        for attr in (20, 19):
            if dwm.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(enabled), ctypes.sizeof(enabled)) == 0:
                break
        corner = ctypes.c_int(2)
        dwm.DwmSetWindowAttribute(hwnd, 33, ctypes.byref(corner), ctypes.sizeof(corner))
        caption = ctypes.c_int(_colorref(BG))
        dwm.DwmSetWindowAttribute(hwnd, 35, ctypes.byref(caption), ctypes.sizeof(caption))
        caption_text = ctypes.c_int(_colorref("#DCE3F5"))
        dwm.DwmSetWindowAttribute(hwnd, 36, ctypes.byref(caption_text), ctypes.sizeof(caption_text))
    except Exception:
        pass


class SkydiveApp:
    def __init__(self, root):
        self.root = root
        self.root.title("WinSkydive 预览版")
        self.root.configure(bg=BG)

        self.events = queue.Queue()
        self.agent = None
        self.running = False
        self._paused = False
        self._status_before_pause = ""
        self._closing = False
        self._previous_window = None
        self._voice_generation = 0
        self._interrupt = 0
        self._stop_lock = threading.Lock()
        self._pending_voice = None
        self.controls_only = tk.BooleanVar(value=False)
        self.browser_status = tk.StringVar(value="浏览器自动识别")
        self._loaded_origin = None
        self._approval = None
        self.voice_auto = tk.BooleanVar(value=False)
        self._preview_image = None
        self._last_preview = None
        self._last_terminal = None
        self._log_write_warned = False
        self._max_steps = 15
        self.profiles = []
        self.active_index = -1

        self.base_url_var = tk.StringVar()
        self.model_var = tk.StringVar()
        self.api_key_var = tk.StringVar()
        self.stepwise_var = tk.BooleanVar(value=False)
        self.remember_key_var = tk.BooleanVar(value=True)
        self.max_steps_var = tk.StringVar(value="15")
        self.profile_var = tk.StringVar()
        self.status_var = tk.StringVar(value="就绪，等待任务。")
        self.voice_active = False
        self.voice_var = tk.StringVar(value="语音控制：未开启，点击“开始”开启监听")

        self._configure_style()
        self._build_ui()
        self.base_url_var.trace_add("write", self._origin_changed)
        self._load_settings()
        self._restore_log_history()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # Global F8 works while other apps own the keyboard; the Tk binding is a fallback.
        self._hotkey = StopHotkey(self.events, self._fast_stop)
        self._hotkey.start()
        if not self._hotkey.ok:
            self._log("warning", "全局 F8 不可用，执行中请使用浮窗的中止按钮。")
        self.voice = self._new_voice()
        self.root.bind_all("<KeyPress-F8>", self._on_stop_key)
        self.root.after(30, self._poll_events)
        self._log("system", "就绪。输入任务按回车开始，执行中可点“中止”或按 F8 停止；点“开始”后说“小飞，向下滚动”或“小飞，任务内容”；“暂停 / 继续 / 停止”不需要唤醒词；模型配置在“设置”中。")
        if not (self._env_key() or self.api_key_var.get()):
            self._log("system", "当前未检测到 API Key。请在“设置”中填写；勾选“记住 API Key”会用 Windows 当前用户加密保存。")

    def _configure_style(self):
        self.root.option_add("*TCombobox*Listbox.background", PANEL)
        self.root.option_add("*TCombobox*Listbox.foreground", TEXT)
        self.root.option_add("*TCombobox*Listbox.selectBackground", ACCENT)
        self.root.option_add("*TCombobox*Listbox.selectForeground", "white")
        style = ttk.Style(self.root)
        try:
            style.theme_use("clam")
        except tk.TclError:
            pass
        style.configure("TFrame", background=BG)
        style.configure("Card.TFrame", background=CARD)
        style.configure("TLabel", background=BG, foreground=TEXT, font=("Microsoft YaHei UI", 10))
        style.configure("Muted.TLabel", background=BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("Card.TLabel", background=CARD, foreground=TEXT, font=("Microsoft YaHei UI", 10))
        style.configure("CardMuted.TLabel", background=CARD, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("Title.TLabel", background=BG, foreground=TEXT, font=("Microsoft YaHei UI", 19, "bold"))
        style.configure("Subtitle.TLabel", background=BG, foreground=MUTED, font=("Microsoft YaHei UI", 9))
        style.configure("Status.TLabel", background=CARD, foreground=TEXT, font=("Microsoft YaHei UI", 10, "bold"))
        style.configure("Accent.TButton", background=ACCENT, foreground="white", borderwidth=0,
                        focusthickness=0, padding=(12, 6), font=("Microsoft YaHei UI", 10, "bold"))
        style.map("Accent.TButton",
                  background=[("disabled", "#2A3145"), ("active", ACCENT_ACTIVE)],
                  foreground=[("disabled", "#6B7690"), ("active", "white")])
        style.configure("Secondary.TButton", background="#232939", foreground=TEXT, borderwidth=0,
                        focusthickness=0, padding=(10, 6), font=("Microsoft YaHei UI", 10))
        style.map("Secondary.TButton",
                  background=[("disabled", "#1B1F2C"), ("active", "#2C3348")],
                  foreground=[("disabled", "#58627A"), ("active", "white")])
        style.configure("Save.TButton", background="#252B3C", foreground=TEXT, borderwidth=0,
                        padding=(8, 5), font=("Microsoft YaHei UI", 9))
        style.map("Save.TButton", background=[("active", "#303850")])
        style.configure("TEntry", fieldbackground=PANEL, foreground=TEXT, insertcolor=TEXT,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, padding=6)
        style.configure("TSpinbox", fieldbackground=PANEL, foreground=TEXT, insertcolor=TEXT,
                        bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER, arrowcolor=TEXT, padding=4)
        style.map("TSpinbox", fieldbackground=[("readonly", PANEL)], foreground=[("readonly", TEXT)],
                  arrowcolor=[("active", TEXT)])
        style.configure("Card.TCheckbutton", background=CARD, foreground=MUTED, font=("Microsoft YaHei UI", 9),
                        focuscolor=CARD)
        style.map("Card.TCheckbutton", background=[("active", CARD)],
                  foreground=[("active", TEXT)], indicatorcolor=[("selected", ACCENT), ("!selected", PANEL)])
        style.configure("TCombobox", fieldbackground=PANEL, background=PANEL, foreground=TEXT,
                        arrowcolor=TEXT, bordercolor=BORDER, lightcolor=BORDER, darkcolor=BORDER,
                        padding=(6, 4))
        style.map("TCombobox",
                  fieldbackground=[("readonly", PANEL)],
                  foreground=[("readonly", TEXT)],
                  selectbackground=[("readonly", PANEL)],
                  selectforeground=[("readonly", TEXT)],
                  background=[("readonly", PANEL), ("active", PANEL)],
                  arrowcolor=[("active", TEXT)])
        style.configure("Dark.Vertical.TScrollbar", background="#2A3145", troughcolor=PANEL,
                        bordercolor=PANEL, darkcolor="#2A3145", lightcolor="#2A3145",
                        arrowcolor=MUTED, relief="flat", gripcount=0, arrowsize=12)
        style.map("Dark.Vertical.TScrollbar",
                  background=[("pressed", "#3D4A6B"), ("active", "#353F5A")],
                  arrowcolor=[("active", TEXT), ("pressed", TEXT)])

    def _build_ui(self):
        self.root.withdraw()
        screen_w = self.root.winfo_screenwidth()
        screen_h = self.root.winfo_screenheight()
        pos_x = max(0, (screen_w - CARD_W) // 2)
        pos_y = max(0, screen_h - CARD_H - 70)
        self.card = OverlayCard(
            self.root, pos_x, pos_y,
            on_start=self.toggle_voice,
            on_stop=self.toggle_voice,
            on_settings=self.open_settings,
            on_close=self._on_close,
            on_focus_field=self._focus_task_entry,
            on_abort=self.stop_task,
        )
        field = self.card.field_window
        self.task_var = tk.StringVar(master=self.root)
        self.task_entry = tk.Entry(
            field, textvariable=self.task_var, bg=OVERLAY_FIELD, fg="#1B2434",
            insertbackground=OVERLAY_ACCENT_LIGHT, relief="flat", bd=0, highlightthickness=0,
            font=("Microsoft YaHei UI", 11), selectbackground="#BFD7FF", selectforeground="#102040",
        )
        self.task_entry.place(x=6, y=1, width=362, height=26)
        self.task_entry.bind("<Return>", lambda _e: self.start_task())
        self.task_entry.bind("<FocusIn>", self._update_placeholder)
        self.task_entry.bind("<FocusOut>", self._update_placeholder)
        self.task_var.trace_add("write", self._update_placeholder)

        self.placeholder = tk.Label(
            field, text="输入任务，按回车开始…", bg=OVERLAY_FIELD, fg=OVERLAY_HINT,
            font=("Microsoft YaHei UI", 10), cursor="xterm",
        )
        self.placeholder.bind("<Button-1>", lambda _e: self._focus_task_entry())
        field.bind("<Button-1>", lambda _e: self._focus_task_entry())
        self._update_placeholder()
        self._build_settings_window()
        self._refresh_title()

    def _focus_task_entry(self):
        if self._approval is not None:
            return
        try:
            self.card.field_window.focus_force()
            self.task_entry.focus_set()
        except tk.TclError:
            pass

    def _dialog_parent(self):
        win = getattr(self, "settings_window", None)
        if win is not None:
            try:
                if win.winfo_viewable():
                    return win
            except tk.TclError:
                pass
        return self.card.field_window

    def _update_placeholder(self, *_args):
        if not hasattr(self, "placeholder"):
            return
        state = self.card.task_state if hasattr(self, "card") else "idle"
        hints = {
            "idle": "说「小飞，向下滚动」或输入任务…" if self.voice_active else "输入任务，按回车开始…",
            "running": "正在执行任务，可点“中止任务”取消…",
            "paused": "任务已暂停，可点“中止任务”取消…",
            "stopping": "正在停止任务…",
        }
        self.placeholder.configure(text=hints.get(state, hints["idle"]))
        try:
            focused = self.root.focus_get() is self.task_entry
        except (KeyError, tk.TclError):
            focused = False
        if self.task_entry.get() or focused:
            self.placeholder.place_forget()
        else:
            self.placeholder.place(x=8, y=4)
            self.placeholder.lift()

    def _set_task_state(self, state):
        self.card.set_task_state(state)
        self.task_entry.place_configure(width=max(120, self.card.field_width - 12))
        self._update_placeholder()

    def _build_settings_window(self):
        win = tk.Toplevel(self.root)
        self.settings_window = win
        win.title("WinSkydive 预览版 · 设置")
        screen_w = win.winfo_screenwidth()
        screen_height = win.winfo_screenheight()
        win_w = 880
        win_h = min(820, max(640, screen_height - 140))
        win.geometry(f"{win_w}x{win_h}+{max(0, (screen_w - win_w) // 2)}+{max(0, (screen_height - win_h) // 2)}")
        win.minsize(820, 640)
        win.configure(bg=BG)
        win.attributes("-topmost", True)
        win.resizable(True, True)
        win.protocol("WM_DELETE_WINDOW", self.hide_settings)
        win.withdraw()

        header = ttk.Frame(win, padding=(24, 14, 24, 4))
        header.pack(fill="x")
        header_row = ttk.Frame(header)
        header_row.pack(fill="x")
        ttk.Label(header_row, text="设置", style="Title.TLabel").pack(side="left")
        ttk.Button(header_row, text="关闭", style="Secondary.TButton", command=self.hide_settings).pack(side="right")
        ttk.Label(header, text="本机语音 · 唤醒词「小飞」 · F8 中止执行", style="Subtitle.TLabel").pack(
            anchor="w", pady=(2, 0))
        ttk.Separator(win, orient="horizontal").pack(fill="x", pady=(4, 10))

        footer = ttk.Frame(win, padding=(24, 0, 24, 12))
        # Pack the footer before the expandable body so it stays visible when the window is short.
        footer.pack(side="bottom", fill="x")
        ttk.Button(footer, text="撤销发送授权", command=self._forget_sharing,
                   style="Secondary.TButton").pack(side="right", padx=(8, 0))
        ttk.Label(footer,
                  text="隐私提醒：模型任务发送指令、控件名和近期动作，默认也发送主屏截图。请勿在含密码、验证码、支付信息的页面启用。",
                  style="Muted.TLabel", wraplength=635, justify="left").pack(anchor="w")

        main = ttk.Frame(win, padding=(24, 0, 24, 10))
        main.pack(fill="both", expand=True)
        main.columnconfigure(0, weight=1)
        main.columnconfigure(1, weight=0)
        main.rowconfigure(1, weight=1)

        log_frame = ttk.Frame(main, style="Card.TFrame", padding=10)
        log_frame.grid(row=1, column=0, sticky="nsew", padx=(0, 10))
        log_frame.rowconfigure(1, weight=1)
        log_frame.columnconfigure(0, weight=1)
        log_header = ttk.Frame(log_frame, style="Card.TFrame")
        log_header.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 6))
        ttk.Label(log_header, text="执行记录（正文仅本次可见）", style="Card.TLabel").pack(side="left")
        ttk.Button(log_header, text="打开日志", style="Save.TButton", command=self.open_log_file).pack(side="right")
        self.log_text = tk.Text(log_frame, height=12, wrap="word", bg=PANEL, fg=TEXT, relief="flat",
                                highlightthickness=0, font=("Microsoft YaHei UI", 9), padx=10, pady=8,
                                state="disabled")
        self.log_text.grid(row=1, column=0, sticky="nsew")
        scroll = ttk.Scrollbar(log_frame, orient="vertical", command=self.log_text.yview,
                               style="Dark.Vertical.TScrollbar")
        scroll.grid(row=1, column=1, sticky="ns")
        self.log_text.configure(yscrollcommand=scroll.set)
        for tag, color in LOG_COLORS.items():
            self.log_text.tag_configure(tag, foreground=color)

        preview_frame = ttk.Frame(main, style="Card.TFrame", padding=10)
        preview_frame.grid(row=1, column=1, sticky="nsew")
        preview_frame.rowconfigure(1, weight=1)
        preview_frame.columnconfigure(0, weight=1)
        ttk.Label(preview_frame, text="模型看到的屏幕（主显示器）", style="Card.TLabel").grid(
            row=0, column=0, sticky="w", pady=(0, 6))
        self.preview_label = tk.Label(preview_frame, text="等待截图…", bg=PANEL, fg=MUTED,
                                      font=("Microsoft YaHei UI", 9), width=38, height=15, relief="flat")
        self.preview_label.grid(row=1, column=0, sticky="nsew")

        settings_card = ttk.Frame(main, style="Card.TFrame", padding=12)
        settings_card.grid(row=0, column=0, columnspan=2, sticky="ew", pady=(0, 10))
        settings_card.columnconfigure(1, weight=1)
        settings_card.columnconfigure(3, weight=1)
        settings_header = ttk.Frame(settings_card, style="Card.TFrame")
        settings_header.grid(row=0, column=0, columnspan=4, sticky="ew", pady=(0, 8))
        ttk.Label(settings_header, text="模型接口（OpenAI 兼容）", style="Card.TLabel").pack(side="left")
        profile_bar = ttk.Frame(settings_header, style="Card.TFrame")
        profile_bar.pack(side="right")
        ttk.Label(profile_bar, text="已保存配置", style="CardMuted.TLabel").pack(side="left", padx=(0, 6))
        self.profile_combobox = ttk.Combobox(profile_bar, state="readonly", width=28, textvariable=self.profile_var)
        self.profile_combobox.pack(side="left")
        self.profile_combobox.bind("<<ComboboxSelected>>", self._on_profile_selected)
        self.delete_profile_button = ttk.Button(profile_bar, text="删除", style="Save.TButton",
                                                command=self.delete_profile)
        self.delete_profile_button.pack(side="left", padx=(6, 0))
        ttk.Label(settings_card, text="Base URL", style="CardMuted.TLabel").grid(
            row=1, column=0, sticky="w", padx=(0, 6))
        ttk.Entry(settings_card, textvariable=self.base_url_var).grid(row=1, column=1, sticky="ew", padx=(0, 12))
        ttk.Label(settings_card, text="模型", style="CardMuted.TLabel").grid(row=1, column=2, sticky="w", padx=(0, 6))
        ttk.Entry(settings_card, textvariable=self.model_var).grid(row=1, column=3, sticky="ew")
        ttk.Label(settings_card, text="API Key", style="CardMuted.TLabel").grid(
            row=2, column=0, sticky="w", pady=(8, 0), padx=(0, 6))
        ttk.Entry(settings_card, textvariable=self.api_key_var, show="•").grid(
            row=2, column=1, sticky="ew", pady=(8, 0), padx=(0, 12))
        key_row = ttk.Frame(settings_card, style="Card.TFrame")
        key_row.grid(row=2, column=2, columnspan=2, sticky="w", pady=(8, 0))
        ttk.Checkbutton(key_row, text="记住 API Key（本机加密）", style="Card.TCheckbutton",
                        variable=self.remember_key_var).pack(side="left")
        ttk.Button(key_row, text="保存设置", style="Save.TButton", command=self.save_settings).pack(
            side="left", padx=(8, 0))
        steps_row = ttk.Frame(settings_card, style="Card.TFrame")
        steps_row.grid(row=3, column=0, columnspan=4, sticky="w", pady=(8, 0))
        ttk.Label(steps_row, text="最大步数", style="CardMuted.TLabel").pack(side="left", padx=(0, 6))
        self.max_steps_spin = ttk.Spinbox(steps_row, from_=1, to=50, width=5, textvariable=self.max_steps_var)
        self.max_steps_spin.pack(side="left")
        ttk.Label(steps_row, text="1–50 步，到上限自动停止", style="CardMuted.TLabel").pack(
            side="left", padx=(8, 0))
        ttk.Checkbutton(steps_row, text="每步在浮窗确认", style="Card.TCheckbutton",
                        variable=self.stepwise_var).pack(side="left", padx=(20, 0))
        ttk.Checkbutton(steps_row, text="仅发控件", style="Card.TCheckbutton",
                        variable=self.controls_only).pack(side="left", padx=8)
        ttk.Label(steps_row, textvariable=self.browser_status, style="CardMuted.TLabel").pack(side="left")
        voice_row = ttk.Frame(settings_card, style="Card.TFrame")
        voice_row.grid(row=4, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        ttk.Checkbutton(voice_row, text="唤醒后自动提交模型任务（本次）", style="Card.TCheckbutton",
                        variable=self.voice_auto).pack(side="left")
        ttk.Label(voice_row, text="默认只填入指令，按回车提交。滚动、翻页和缩放在本机执行。",
                  style="CardMuted.TLabel").pack(side="left", padx=(12, 0))
        win.update_idletasks()
        _apply_dark_window(win)

    def _forget_sharing(self):
        try:
            forget_sharing()
            self._log("system", "已撤销授权，下次使用模型时在浮窗内确认。")
        except OSError:
            self._log("warning", "撤销失败，请检查配置目录权限。")

    def open_settings(self):
        if self.running:
            self.stop_task()
        self.settings_window.deiconify()
        if self._last_preview:
            self._show_preview(self._last_preview)
        self.settings_window.lift()
        self.settings_window.focus_force()
        _apply_dark_window(self.settings_window)

    def hide_settings(self):
        self.settings_window.withdraw()

    def _load_settings(self):
        cfg = load_config()
        self.profiles = [dict(item) for item in cfg["profiles"]]
        if not self.profiles:
            self.profiles = [{
                "id": "default",
                "base_url": cfg["base_url"],
                "model": cfg["model"],
                "remember_key": bool(cfg["remember_key"]),
            }]
        self.active_index = next(
            (index for index, item in enumerate(self.profiles) if item["id"] == cfg["active_profile"]),
            0,
        )
        # The previous preview silently enabled stepwise confirmation by default.
        self.stepwise_var.set(bool(cfg.get("inline_review") and cfg["stepwise"]))
        self.controls_only.set(bool(cfg.get("controls_only")))
        self._max_steps = cfg["max_steps"]
        self.max_steps_var.set(str(self._max_steps))
        self._refresh_profile_selector()
        self._apply_profile(self.active_index)

    def _env_key(self):
        name = env_for(self.base_url_var.get())
        return os.environ.get(name, "") if name else ""

    def _origin_changed(self, *_):
        target = origin(self.base_url_var.get())
        if target is None or target != self._loaded_origin:
            self.api_key_var.set("")
            self.voice_auto.set(False)
        self._loaded_origin = target


    def _read_max_steps(self):
        raw = self.max_steps_var.get().strip()
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if not 1 <= value <= 50:
            messagebox.showwarning("最大步数无效", "最大步数必须是 1 到 50 之间的整数。", parent=self._dialog_parent())
            return None
        self.max_steps_var.set(str(value))
        self._max_steps = value
        return value

    def _profile_label(self, profile):
        host = urlsplit(profile["base_url"]).netloc or profile["base_url"]
        return f"{profile['model']} · {host}"

    def _refresh_profile_selector(self):
        labels = []
        counts = {}
        for profile in self.profiles:
            base = self._profile_label(profile)
            counts[base] = counts.get(base, 0) + 1
            labels.append(base if counts[base] == 1 else f"{base} ({counts[base]})")
        self.profile_combobox.configure(values=labels)
        if 0 <= self.active_index < len(labels):
            self.profile_combobox.current(self.active_index)
            self.profile_var.set(labels[self.active_index])
        else:
            self.profile_var.set("")
        self.delete_profile_button.configure(state="normal" if len(self.profiles) > 1 else "disabled")

    def _apply_profile(self, index):
        if not 0 <= index < len(self.profiles):
            return
        self.active_index = index
        profile = self.profiles[index]
        self.base_url_var.set(profile["base_url"])
        self.model_var.set(profile["model"])
        self.remember_key_var.set(bool(profile["remember_key"]))
        self.voice_auto.set(False)
        self.api_key_var.set((load_api_key(profile["id"]) if profile["remember_key"] else "") or self._env_key())
        self.profile_combobox.current(index)
        self.profile_var.set(self.profile_combobox.get())

    def _on_profile_selected(self, _event=None):
        index = self.profile_combobox.current()
        if index < 0 or index == self.active_index:
            return
        self._apply_profile(index)
        profile = self.profiles[index]
        payload = {
            "base_url": profile["base_url"],
            "model": profile["model"],
            "stepwise": bool(self.stepwise_var.get()),
            "inline_review": True,
            "controls_only": bool(self.controls_only.get()),
            "max_steps": self._max_steps,
            "remember_key": bool(profile["remember_key"]),
            "active_profile": profile["id"],
            "profiles": self.profiles,
        }
        try:
            clean = save_config(payload)
            self.profiles = [dict(item) for item in clean["profiles"]]
            self.active_index = next(
                (i for i, item in enumerate(self.profiles) if item["id"] == clean["active_profile"]),
                0,
            )
            self._refresh_profile_selector()
        except OSError as exc:
            self._log("warning", f"切换配置时保存失败：{exc}")
        self._log("system", f"已切换到配置：{self.profile_combobox.get()}")

    def _store_key_preference(self, api_key, profile_id):
        if not self.remember_key_var.get():
            try:
                clear_api_key(profile_id)
            except OSError:
                pass
            return "仅本次运行（未落盘）"
        if not api_key:
            clear_api_key(profile_id)
            return "未填写"
        try:
            save_api_key(api_key, profile_id)
        except OSError as exc:
            self._log("warning", f"API Key 加密保存失败：{exc}")
            return "保存失败，仅本次运行有效"
        return "已用 Windows 当前用户加密保存"

    def _persist_current_profile(self, api_key):
        if not self.profiles or not 0 <= self.active_index < len(self.profiles):
            self.profiles = [{
                "id": "default",
                "base_url": self.base_url_var.get().strip() or "https://api.openai.com/v1",
                "model": self.model_var.get().strip() or "gpt-4.1-mini",
                "remember_key": True,
            }]
            self.active_index = 0
        current = self.profiles[self.active_index]
        base_url = self.base_url_var.get().strip() or current["base_url"]
        model = self.model_var.get().strip() or current["model"]
        if (base_url, model) != (current["base_url"], current["model"]):
            match = next(
                (index for index, item in enumerate(self.profiles)
                 if item["id"] != current["id"]
                 and (item["base_url"], item["model"]) == (base_url, model)),
                None,
            )
            if match is None:
                self.profiles.append({
                    "id": uuid.uuid4().hex,
                    "base_url": base_url,
                    "model": model,
                    "remember_key": True,
                })
                self.active_index = len(self.profiles) - 1
            else:
                self.active_index = match
        active = self.profiles[self.active_index]
        active["remember_key"] = bool(self.remember_key_var.get())
        key_state = self._store_key_preference(api_key, active["id"])
        payload = {
            "base_url": active["base_url"],
            "model": active["model"],
            "stepwise": bool(self.stepwise_var.get()),
            "inline_review": True,
            "controls_only": bool(self.controls_only.get()),
            "max_steps": self._max_steps,
            "remember_key": active["remember_key"],
            "active_profile": active["id"],
            "profiles": self.profiles,
        }
        clean = save_config(payload)
        self.base_url_var.set(clean["base_url"])
        self.model_var.set(clean["model"])
        self.profiles = [dict(item) for item in clean["profiles"]]
        self.active_index = next(
            (index for index, item in enumerate(self.profiles) if item["id"] == clean["active_profile"]),
            0,
        )
        self._refresh_profile_selector()
        return clean, key_state

    def save_settings(self):
        if self._read_max_steps() is None:
            return
        api_key = self.api_key_var.get().strip() or self._env_key()
        try:
            _, key_state = self._persist_current_profile(api_key)
        except OSError as exc:
            self._log("warning", f"设置保存失败：{exc}")
            return
        self._log("system", f"设置已保存到本地；API Key：{key_state}。")

    def delete_profile(self):
        if len(self.profiles) <= 1 or not 0 <= self.active_index < len(self.profiles):
            return
        profile = self.profiles[self.active_index]
        label = self.profile_combobox.get() or self._profile_label(profile)
        if not messagebox.askyesno(
            "删除配置",
            f"确定删除配置「{label}」吗？\n\n对应的已保存 API Key 也会一并删除。",
            parent=self._dialog_parent(), icon="warning",
        ):
            return
        try:
            clear_api_key(profile["id"])
        except OSError as exc:
            self._log("warning", f"删除已保存 API Key 失败：{exc}")
        del self.profiles[self.active_index]
        self.active_index = min(self.active_index, len(self.profiles) - 1)
        self._refresh_profile_selector()
        self._apply_profile(self.active_index)
        try:
            self._persist_current_profile(self.api_key_var.get().strip() or self._env_key())
            self._log("system", f"已删除配置「{label}」。")
        except OSError as exc:
            self._log("warning", f"保存配置失败：{exc}")

    def _insert_log_line(self, line, tag):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", line, tag if tag in LOG_COLORS else "")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _restore_log_history(self):
        for tag, line in read_recent_entries():
            self._insert_log_line(line + "\n", tag)

    def _log(self, tag, message):
        stamp = time.strftime("%H:%M:%S")
        self._insert_log_line(f"[{stamp}] {message}\n", tag)
        try:
            # Never persist transcripts, input values, model text or remote error bodies.
            if tag in {"user", "assistant", "action", "done", "error", "warning"} or message.startswith("语音指令"):
                append_log(tag, "内容仅在当前会话显示")
            else:
                append_log(tag, message)
        except OSError as exc:
            if not self._log_write_warned:
                self._log_write_warned = True
                self._insert_log_line(f"[{stamp}] 提示：执行日志写入失败：{exc}\n", "warning")

    def open_log_file(self):
        path = log_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch(exist_ok=True)
            os.startfile(str(path))
        except OSError as exc:
            self._log("warning", f"无法打开日志文件：{exc}")

    def _set_status(self, text):
        self.status_var.set(text)
        self._refresh_title()

    def _refresh_title(self):
        status = (self.status_var.get() or "").strip()
        if len(status) > 34:
            status = status[:33] + "…"
        parts = ["WinSkydive"]
        if status:
            parts.append(status)
        voice = self.voice_var.get() or ""
        if self.voice_active and "监听中" in voice:
            parts.append("语音监听中")
        elif self.voice_active and "不可用" in voice:
            parts.append("语音不可用")
        self.root.title(" · ".join(parts))

    def _set_status_color(self, color):
        if hasattr(self, "card"):
            self.card.set_status_color(color)

    def _set_running(self, running):
        self.running = running
        self._paused = False
        self._status_before_pause = ""
        if hasattr(self, "card"):
            self._set_task_state("running" if running else "idle")

    def _fast_stop(self):
        with self._stop_lock:
            self._interrupt += 1
            self._pending_voice = None
            agent = self.agent
            if agent is not None:
                agent.stop()
            return self._interrupt

    def start_task(self):
        epoch = self._interrupt
        if self.running or self._approval:
            return
        instruction = self.task_entry.get().strip()
        if not instruction:
            messagebox.showinfo("缺少任务指令", "请先输入你想让电脑完成的任务。", parent=self._dialog_parent())
            return
        if self._read_max_steps() is None:
            return
        if is_blocked_task(instruction):
            self._set_status_color(OVERLAY_ERROR)
            self._log("warning", "已阻止敏感任务，请手动处理。")
            return
        client = None
        if not shortcut(instruction):
            api_key = self.api_key_var.get().strip() or self._env_key()
            try:
                client = OpenAICompatibleClient(self.base_url_var.get(), api_key, self.model_var.get())
                client.controls_only = self.controls_only.get()
            except ValueError as exc:
                messagebox.showwarning("接口设置不完整", str(exc), parent=self._dialog_parent())
                return
        if self.settings_window.winfo_viewable():
            self.hide_settings()
        if not try_focus(self._previous_window):
            self._set_status_color(OVERLAY_ERROR)
            self._log("warning", "未找到可用的前台应用。请点击目标窗口，再下达指令。")
            return
        browser = Browser.current()
        context = browser.bind(current_target) if browser else current_target
        try:
            initial = context() if browser else None
        except RuntimeError:
            self._log("warning", "浏览器前台已改变，请重新提交。")
            return
        if epoch != self._interrupt:
            return

        if browser:
            try:
                if context() != initial:
                    raise RuntimeError()
            except RuntimeError:
                self._log("warning", "浏览器目标已变化，请重新提交。")
                return
            self._log("status", f"使用当前 {browser.name} 标签页，沿用已有登录状态。")
        self._last_terminal = None
        self._log("user", "任务：" + instruction)
        self._set_status("准备开始…")
        self._set_status_color(ACCENT)
        self._set_running(True)
        self.agent = Agent(
            client=client,
            instruction=instruction,
            capture_jpeg=capture_primary_jpeg,
            context=context,
            preflight=preflight, realtime=True, browser=browser,
            on_event=lambda kind, text="", image=None: self.events.put((kind, text, image)),
            confirm_callback=self._request_confirmation,
            stepwise=bool(self.stepwise_var.get()) and client is not None,
            max_steps=self._max_steps,
        )
        if epoch != self._interrupt:
            self.agent.stop()
        thread = threading.Thread(target=self._run_agent, args=(self.agent, foreground()), daemon=True)
        thread.start()

    def _run_agent(self, agent, target):
        try:
            client = agent.client
            if client and not sharing_allowed(client.endpoint, client.controls_only):
                scope = "指令和控件" if client.controls_only else "主屏截图和控件"
                endpoint = client.endpoint
                label = "DeepSeek" if endpoint == "https://api.deepseek.com/chat/completions" else endpoint
                if (foreground() != target or not self._request_confirmation(
                        f"发{scope}至 {label}", sharing=True)):
                    self.events.put(("stopped", "未授权发送，任务已停止。", None))
                    return
                if agent.token.is_set() or foreground() != target:
                    return
                try:
                    remember_sharing(endpoint, client.controls_only)
                except OSError:
                    self.events.put(("warning", "授权无法保存，仅本次生效。", None))
            if agent.token.is_set() or foreground() != target:
                self.events.put(("stopped", "目标窗口已变化，已停止。", None))
                return
            agent.run()
        except Exception as exc:
            self.events.put(("error", f"运行异常：{exc}", None))
        finally:
            self.events.put(("__finished__", "", None))

    def _request_confirmation(self, summary, sharing=False):
        owner = self.agent
        if not owner or owner.token.is_set():
            return False
        answered = threading.Event()
        holder = dict(owner=owner, sharing=sharing, target=foreground())
        self.events.put(("__confirm__", (summary, answered, holder), None))
        while not answered.wait(0.05):
            if self._closing or self.agent is not owner or owner.token.is_set():
                return False
        return bool(holder.get("approved"))

    def stop_task(self):
        self._fast_stop()
        if self.agent is not None:
            if self.running:
                self._log("stopped", "已请求停止，等待当前步骤收尾…")
                self._set_status("正在停止…")
                self._set_status_color(OVERLAY_IDLE)
                if self.card.task_state in ("running", "paused"):
                    self._set_task_state("stopping")

    def pause_task(self):
        if not self.running or self.agent is None or self.agent.is_paused() or self.agent.token.is_set():
            return
        self._status_before_pause = self.status_var.get()
        self.agent.pause()
        self._paused = True
        self._set_status("已暂停，当前动作完成后停住。")
        self._set_status_color(OVERLAY_WARN)
        self._set_task_state("paused")
        self._log("status", "任务已暂停。")

    def resume_task(self):
        if not self.running or self.agent is None or not self.agent.is_paused() or self.agent.token.is_set():
            return
        self.agent.resume()
        self._paused = False
        self._set_status(self._status_before_pause or "正在继续执行…")
        self._set_status_color(ACCENT)
        self._set_task_state("running")
        self._status_before_pause = ""
        self._log("status", "任务已继续。")

    def toggle_voice(self):
        if self.voice_active:
            self.stop_voice()
        else:
            self.start_voice()

    def _new_voice(self):
        generation = self._voice_generation
        def command(action, phrase):
            if generation != self._voice_generation:
                return
            epoch = self._fast_stop() if action in ("stop", "task") else self._interrupt
            self.events.put(("__voice__", (action, phrase, epoch), generation))
        def status(state, detail):
            self.events.put(("__voice_status__", (state, detail), generation))
        return VoiceListener(on_command=command, on_status=status)

    def start_voice(self):
        if self.voice_active:
            return
        self.voice_active = True
        self._update_placeholder()
        self.voice_var.set("语音控制：正在启动…")
        self.placeholder.configure(text="加载本地语音模型…")
        self.card.set_voice_active(True)
        self._refresh_title()
        self._log("system", "语音控制已开启，正在启动监听…")
        self.voice.start()

    def stop_voice(self):
        if not self.voice_active:
            return
        self._pending_voice = None
        self.voice_active = False
        self._voice_generation += 1
        self.voice.stop()
        self.voice = self._new_voice()
        self._update_placeholder()
        self.voice_var.set("语音控制：已关闭，点击“开始”开启监听")
        self.card.set_voice_active(False)
        self._refresh_title()
        self.voice_auto.set(False)
        self._log("system", "语音控制已关闭。")

    def _handle_voice_command(self, payload):
        action, phrase = payload[:2]
        if len(payload) > 2 and payload[2] != self._interrupt:
            return
        if not self.voice_active:
            return
        if action == "task":
            if self.running or isinstance(self._approval, tk.Frame):
                if self.agent:
                    self.agent.stop()
                self._pending_voice = (action, phrase, self._interrupt)
                self._log("status", "已中断旧任务，等待切换指令。")
                self.root.after(25, self._drain_voice)
                return
            self.task_var.set(phrase)
            if shortcut(phrase) or self.voice_auto.get():
                self.start_task()
            else:
                self._set_status("已听写，核对后按回车执行。")
                self._log("status", "已听写到浮窗，尚未上传截图。")
            return
        self._log("system", f"语音指令：{phrase}")
        if not self.running or self.agent is None:
            self._log("status", "当前没有运行中的任务。")
            return
        if action == "pause":
            self.pause_task()
        elif action == "resume":
            if self.agent.is_paused():
                self.resume_task()
            else:
                self._log("status", "当前未暂停。")
        elif action == "stop":
            self.stop_task()

    def _drain_voice(self):
        if not self._pending_voice or self._closing:
            return
        if self.running or self._approval:
            self.root.after(25, self._drain_voice)
            return
        pending, self._pending_voice = self._pending_voice, None
        if pending:
            self._handle_voice_command(pending)

    def _on_voice_status(self, payload):
        state, detail = payload
        if state == "partial":
            # Show partials only in the placeholder; never overwrite a typed task.
            if self.voice_active and not self.running and not self.task_var.get():
                self.placeholder.configure(text="听到 · " + detail[-24:])
            return
        if state == "ready":
            if not self.voice_active:
                return
            self.voice_var.set("语音控制：监听中 · 小飞 + 任务")
            self._refresh_title()
            self._log("system", "语音控制已就绪。")
            self._update_placeholder()
        else:
            if not self.voice_active:
                return
            self.stop_voice()
            self.voice_var.set("语音控制：不可用，请用按钮或 F8")
            self.card.set_voice_active(False)
            self._refresh_title()
            self._log("warning", "语音控制不可用：" + (detail or "未知错误"))
            self._set_status_color(OVERLAY_ERROR)
            messagebox.showwarning("语音没有启动", detail or "请检查麦克风和离线语音包。", parent=self._dialog_parent())

    def _on_stop_key(self, _event):
        self.stop_task()
        return "break"

    def _poll_events(self):
        if not self.running:
            hwnd, pid = foreground()
            if hwnd and pid and pid != os.getpid():
                if self._previous_window != (hwnd, pid):
                    self._previous_window = hwnd, pid
                    name = identify(hwnd, pid)
                    self.browser_status.set(f"当前 {name}" if name else "浏览器自动识别")
        try:
            while True:
                kind, text, image = self.events.get_nowait()
                if kind in ("__voice__", "__voice_status__") and image != self._voice_generation:
                    continue
                if kind == "__hotkey__":
                    if self.running and self.agent and self.agent.token.is_set():
                        self._set_status("正在停止…")
                elif kind == "__finished__":
                    self._on_finished()
                elif kind == "__voice__":
                    self._handle_voice_command(text)
                elif kind == "__voice_status__":
                    self._on_voice_status(text)
                elif kind == "__confirm__":
                    summary, answered, holder = text
                    if self._closing or (self.agent is not None and self.agent.token.is_set()):
                        holder["approved"] = False
                        answered.set()
                        continue
                    self._confirm_step(summary, answered, holder)
                else:
                    self._handle_event(kind, text, image)
        except queue.Empty:
            pass
        finally:
            if not self._closing:
                self.root.after(30, self._poll_events)

    def _confirm_step(self, summary, answered, holder):
        # Use the existing 28px input strip. No new windows, grabs or focus requests.
        owner, previous = holder["owner"], holder["target"]
        if self.agent is not owner or owner.token.is_set() or self._approval or foreground() != previous:
            answered.set()
            return
        bar = self._approval = tk.Frame(self.card.field_window, bg=OVERLAY_FIELD)
        bar.place(x=0, y=0, relwidth=1, height=28)
        bar.lift()
        def answer(ok=False):
            if self._approval is not bar:
                return
            self._approval = None
            bar.destroy()
            self._set_status_color(ACCENT)
            holder["approved"] = bool(ok and self.agent is owner and not owner.token.is_set()
                and not owner.is_paused() and try_focus(previous) and foreground() == previous)
            answered.set()

        def watch():
            if self._approval is not bar:
                return
            if self._closing or self.agent is not owner or owner.token.is_set() or answered.is_set():
                answer()
            else:
                bar.after(35, watch)

        sharing = holder["sharing"]
        text = summary if sharing else summary.split("\n\n即将执行：", 1)[-1].strip()
        self._log("warning", summary)
        self._set_status("请在浮窗内核对，按 F8 可中止。")
        self._set_status_color(OVERLAY_WARN)
        button = tk.Button(bar, text="允许并记住" if sharing else "确认执行",
                           bg="#175ACC", fg="white", relief="flat", bd=0,
                           font=("Microsoft YaHei UI", 9), padx=5, takefocus=False,
                           command=lambda: answer(True))
        button.pack(side="right", fill="y")
        # Long descriptions can be reviewed without moving the target window.
        line = tk.Entry(bar, relief="flat", bd=0, highlightthickness=0, takefocus=False,
                        font=("Microsoft YaHei UI", 9), readonlybackground=OVERLAY_FIELD,
                        fg="#8A4200")
        line.insert(0, " ".join(text.splitlines()))
        line.configure(state="readonly")
        line.pack(side="left", fill="both", expand=True, padx=3)
        line.bind("<MouseWheel>", lambda e: line.xview_scroll(-3 if e.delta > 0 else 3, "units"))
        line.bind("<Escape>", lambda e: answer())
        watch()

    def _handle_event(self, kind, text, image):
        paused = self.running and self.agent is not None and self.agent.is_paused()
        stopping = self.running and self.agent is not None and self.agent.token.is_set()
        if kind == "status":
            self._log("status", text)
            if paused:
                self._status_before_pause = text
            elif not stopping:
                self._set_status(text)
        elif kind == "screenshot":
            self._log("status", text)
            self._last_preview = image
            if self.settings_window.winfo_viewable():
                self._show_preview(image)
        elif kind == "assistant":
            self._log("assistant", "模型：" + text)
        elif kind == "action":
            self._log("action", text)
            if paused:
                self._status_before_pause = text
            elif not stopping:
                self._set_status(text)
        elif kind == "warning":
            self._log("warning", "提示：" + text)
            if paused:
                self._status_before_pause = text
            elif not stopping:
                self._set_status(text)
        elif kind == "limit":
            self._log("warning", "提示：" + text)
            self._set_status(text)
        elif kind == "error":
            self._log("error", "错误：" + text)
            self._last_terminal = ("错误：" + text, True)
        elif kind == "done":
            self._log("done", "完成：" + text)
            self._last_terminal = ("完成：" + text, False)
        elif kind == "stopped":
            self._log("stopped", text)
            self._last_terminal = (text, False)

    def _show_preview(self, image_bytes):
        if not image_bytes:
            return
        try:
            image = Image.open(io.BytesIO(image_bytes)).convert("RGB")
            image.thumbnail((360, 280))
            self._preview_image = ImageTk.PhotoImage(image)
            self.preview_label.configure(image=self._preview_image, text="", width=0, height=0)
        except Exception:
            # Preview is best-effort; model execution is unaffected.
            pass

    def _on_finished(self):
        self._set_running(False)
        self.agent = None
        if self._last_terminal:
            status, is_error = self._last_terminal
            self._set_status(status)
            if status.startswith("完成"):
                self._set_status_color(OVERLAY_SUCCESS)
            elif is_error:
                self._set_status_color(OVERLAY_ERROR)
            else:
                self._set_status_color(OVERLAY_IDLE)
        else:
            self._set_status("任务已结束。")
            self._set_status_color(OVERLAY_IDLE)

    def _on_close(self):
        if self.running:
            if not messagebox.askyesno("退出", "任务仍在运行，确定停止并退出？", parent=self._dialog_parent(), icon="warning"):
                return
        self._closing = True
        if self.agent is not None:
            self.agent.stop()
        self.voice_active = False
        self.voice.stop()
        self._hotkey.stop()
        if getattr(self, "card", None) is not None:
            self.card.destroy()
        self.root.destroy()


def main():
    root = tk.Tk()
    SkydiveApp(root)
    root.mainloop()
