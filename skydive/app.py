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
from .gemini_live import LiveAgent
from .takeover import Takeover
from .sequences import local_plan
from .browser import Browser, identify
from .card import (
    CARD_H, CARD_W, OverlayCard, OVERLAY_ACCENT_LIGHT, OVERLAY_ERROR, OVERLAY_FIELD,
    OVERLAY_HINT, OVERLAY_IDLE, OVERLAY_SUCCESS, OVERLAY_WARN,
)
from .config import sharing_allowed, remember_sharing, forget_sharing
from .config import clear_api_key, load_api_key, load_config, save_api_key, save_config
from .conversation import Conversation, FOLLOW_UP, NEW_SESSION, can_remember
from .desktop import StopHotkey, capture_primary_jpeg
from .logbook import append_log, log_path, read_recent_entries
from .model import InvalidModelOutput, ModelError, OpenAICompatibleClient, chat_endpoint, env_for, origin
from .live import LiveListener as VoiceListener, VoiceRuntime, click_target, shortcut
from .local_model import (
    BASE_URL as LOCAL_BASE_URL, MODEL_ID as LOCAL_MODEL_ID, LocalServer,
    available as local_model_available, healthy as local_model_healthy,
)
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
        self.conversation_enabled = tk.BooleanVar(value=True)
        self.conversation = Conversation()
        self._turn_session = None
        self.browser_status = tk.StringVar(value="浏览器自动识别")
        self._loaded_origin = None
        self._approval = None
        self._takeover = None
        self._taken_over = False
        self.voice_auto = tk.BooleanVar(value=True)
        self.fast_endpoint = tk.BooleanVar(value=True)
        self._preview_image = None
        self._last_preview = None
        self._last_terminal = None
        self._discard_events = False
        self._log_write_warned = False
        self._max_steps = 15
        self.profiles = []
        self.active_index = -1

        self.base_url_var = tk.StringVar()
        self.model_var = tk.StringVar()
        self.api_key_var = tk.StringVar()
        self.live_key = tk.StringVar()
        self.live_banner = None
        self.stepwise_var = tk.BooleanVar(value=False)
        self.remember_key_var = tk.BooleanVar(value=True)
        self.max_steps_var = tk.StringVar(value="15")
        self.profile_var = tk.StringVar()
        self.status_var = tk.StringVar(value="就绪，等待任务。")
        self.voice_active = False
        self._partial_text = ""
        self._partial_timer = None
        self._auto_phrase = None
        self.voice_var = tk.StringVar(value="语音控制：未开启，点击“开始”开启监听")
        self.local_model_status = tk.StringVar(value="未启动 · 实验性，2B 定位精度有限")
        self._local_server = LocalServer()
        self._local_starting = False
        self._local_owned = False
        self._local_previous_id = None

        self._configure_style()
        self._build_ui()
        self.base_url_var.trace_add("write", self._origin_changed)
        self.controls_only.trace_add("write", self._refresh_sharing)
        self._load_settings()
        self._conversation_scope = self._memory_scope()
        for var in (self.base_url_var, self.model_var, self.api_key_var,
                    self.controls_only, self.conversation_enabled):
            var.trace_add("write", self._sync_conversation)
        self._layout_conversation()
        self._restore_log_history()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        # Global F8 works while other apps own the keyboard; the Tk binding is a fallback.
        self._hotkey = StopHotkey(self.events, self._fast_stop)
        self._hotkey.start()
        if not self._hotkey.ok:
            self._log("warning", "全局 F8 不可用，执行中请使用浮窗的中止按钮。")
        self._voice_runtime = VoiceRuntime()
        self.voice = self._new_voice()
        threading.Thread(target=self._voice_runtime.warm_up, daemon=True).start()
        self.root.bind_all("<KeyPress-F8>", self._on_stop_key)
        self.root.after(30, self._poll_events)
        self._log("system", "就绪。输入任务按回车开始，执行中可点“中止”或按 F8 停止；点“开始”后直接说话即可执行，无需唤醒词，说“暂停 / 继续 / 停止”控制任务；模型配置在“设置”中。")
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
        self.task_entry.bind("<Return>", self._submit_entry)
        self.task_entry.bind("<KP_Enter>", self._submit_entry)
        self.task_entry.bind("<Control-n>", self.new_session)
        self.task_entry.bind("<FocusIn>", self._update_placeholder)
        self.task_entry.bind("<FocusOut>", self._update_placeholder)
        self.task_var.trace_add("write", self._update_placeholder)
        self.new_session_button = tk.Button(
            field, text="新建会话", command=self.new_session, bg="#ECF3FF", fg="#225ECC",
            activebackground="#DBE9FF", activeforeground="#174BA2", cursor="hand2",
            relief="flat", bd=0, highlightthickness=0, takefocus=False, padx=0, pady=0,
            font=("Microsoft YaHei UI", 9),
        )

        self.placeholder = tk.Label(
            field, text="输入任务，按回车开始…", bg=OVERLAY_FIELD, fg=OVERLAY_HINT,
            font=("Microsoft YaHei UI", 10), cursor="xterm", anchor="w",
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
        if _args and _args[-1] == "write":
            self._auto_phrase = None
        if not hasattr(self, "placeholder"):
            return
        state = self.card.task_state if hasattr(self, "card") else "idle"
        if state == "draft" and not self.task_entry.get().strip():
            self.card.set_task_state("idle")
            state = "idle"
            self._set_status("就绪，等待任务。")
            self._set_status_color(OVERLAY_IDLE)
        hints = {
            "idle": "直接说话下达指令，或输入任务…" if self.voice_active else "输入任务，按回车开始…",
            "draft": "核对后按回车执行，或继续输入…",
            "running": "正在执行任务，可点“中止任务”取消…",
            "paused": "任务已暂停，可点“中止任务”取消…",
            "stopping": "正在停止任务…",
        }
        if getattr(self, "conversation", None):
            hints["idle"] = self.conversation.question or (
                "可以接着说，或输入新任务…" if self.voice_active else "继续提问，或输入新任务…")
        preview = self._partial_text if self.voice_active and state == "idle" else ""
        self.placeholder.configure(text=preview or hints.get(state, hints["idle"]),
                                   fg="#087D72" if preview else OVERLAY_HINT)
        try:
            focused = self.root.focus_get() is self.task_entry
        except (KeyError, tk.TclError):
            focused = False
        if self.task_entry.get() or (focused and not preview):
            self.placeholder.place_forget()
        else:
            self.placeholder.place(x=8, y=4, width=getattr(self, "_entry_width", 362) - 4, anchor="nw")
            self.placeholder.lift()

    def _set_task_state(self, state):
        self.card.set_task_state(state)
        self._layout_conversation()

    def _layout_conversation(self):
        width = self.card.field_width
        visible = self.conversation and self.card.task_state in ("idle", "draft")
        if visible:
            self.new_session_button.place(x=width - 76, y=2, width=73, height=24)
            self.new_session_button.lift()
        else:
            self.new_session_button.place_forget()
        self._entry_width = max(120, width - (86 if visible else 12))
        self.task_entry.place_configure(width=self._entry_width)
        self.conversation_label.configure(text=f"连续会话 · {len(self.conversation)} 轮")
        self._update_placeholder()

    def _memory_scope(self):
        profile = self.profiles[self.active_index]["id"] if 0 <= self.active_index < len(self.profiles) else None
        return (profile, chat_endpoint(self.base_url_var.get()), self.model_var.get().strip(),
                hash(self.api_key_var.get().strip() or self._env_key()), self.controls_only.get(),
                self.conversation_enabled.get())

    def _sync_conversation(self, *_):
        scope = self._memory_scope()
        if scope != self._conversation_scope:
            self._conversation_scope = scope
            self._fast_stop()  # Also invalidate a delayed focus retry using an old client.
            self._reset_conversation()

    def _reset_conversation(self):
        # Replace, don't mutate. A worker finishing after a reset cannot repopulate it.
        self.conversation = Conversation()
        self._turn_session = None
        self.card.clear_history()
        self._layout_conversation()

    def new_session(self, _event=None):
        if self.running:
            self._discard_events = True
            self.stop_task()
        else:
            self._fast_stop()
        self._clear_partial()
        self._reset_conversation()
        notice = getattr(self, "_notice", None)
        if notice is not None and notice.winfo_exists():
            notice.destroy()
        self.task_var.set("")
        self._last_terminal = None
        self._last_preview = self._preview_image = None
        self.preview_label.configure(image="", text="等待截图…", width=38, height=15)
        self.log_text.configure(state="normal")
        self.log_text.delete("1.0", "end")
        self.log_text.configure(state="disabled")
        self._log("system", "已新建会话。")
        self._set_status("已新建会话。")
        self._set_status_color(OVERLAY_IDLE)
        return "break"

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
        ttk.Button(header_row, text="新建会话", style="Secondary.TButton",
                   command=self.new_session).pack(side="right", padx=(8, 12))
        self.conversation_label = tk.Checkbutton(
            header_row, variable=self.conversation_enabled, bg=BG, fg=TEXT, selectcolor=PANEL,
            activebackground=BG, activeforeground=TEXT, font=("Microsoft YaHei UI", 10),
            highlightthickness=0, cursor="hand2",
        )
        self.conversation_label.pack(side="right")
        ttk.Label(header, text="本机语音 · 点击开始后直接说话 · F8 中止执行", style="Subtitle.TLabel").pack(
            anchor="w", pady=(2, 0))
        ttk.Separator(win, orient="horizontal").pack(fill="x", pady=(4, 10))

        footer = ttk.Frame(win, padding=(24, 0, 24, 12))
        # Pack the footer before the expandable body so it stays visible when the window is short.
        footer.pack(side="bottom", fill="x")
        ttk.Button(footer, text="撤销全部授权", command=self._forget_sharing,
                   style="Secondary.TButton").pack(side="right", padx=(8, 0))
        self.sharing_button = ttk.Button(footer, style="Save.TButton", command=self._change_sharing)
        self.sharing_button.pack(side="right", padx=(8, 0))
        self.sharing_label = ttk.Label(footer, style="Muted.TLabel", wraplength=490, justify="left")
        self.sharing_label.pack(anchor="w")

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
        ttk.Checkbutton(voice_row, text="听写后自动提交（本次）", style="Card.TCheckbutton",
                        variable=self.voice_auto).pack(side="left")
        ttk.Checkbutton(voice_row, text="快速断句（本次）", style="Card.TCheckbutton",
                        variable=self.fast_endpoint, command=self._toggle_endpoint).pack(side="left", padx=8)
        ttk.Label(voice_row, text="长句容易被打断时，关闭快速断句。",
                  style="CardMuted.TLabel").pack(side="left", padx=(12, 0))
        local_row = ttk.Frame(settings_card, style="Card.TFrame")
        local_row.grid(row=5, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        self.local_button = ttk.Button(local_row, text="启动本地快速模型", style="Save.TButton",
                                       command=self.toggle_local_model)
        self.local_button.pack(side="left")
        ttk.Label(local_row, textvariable=self.local_model_status, style="CardMuted.TLabel").pack(
            side="left", padx=(10, 0))
        self.probe_button = ttk.Button(local_row, text="测试视觉", style="Save.TButton",
                                       command=self._test_vision)
        self.probe_button.pack(side="right")
        ttk.Label(local_row, text="只发合成图，不操作电脑", style="CardMuted.TLabel").pack(
            side="right", padx=8)
        live_row = ttk.Frame(settings_card, style="Card.TFrame")
        live_row.grid(row=6, column=0, columnspan=4, sticky="ew", pady=(10, 0))
        ttk.Label(live_row, text="Gemini Live · 实验", style="Card.TLabel").pack(side="left")
        ttk.Entry(live_row, textvariable=self.live_key, show="•", width=22).pack(side="left", padx=8)
        ttk.Label(live_row, text="独立 Gemini Key，不保存", style="CardMuted.TLabel").pack(side="left")
        ttk.Button(live_row, text="向 Google 共享主屏和麦克风并开始", style="Save.TButton",
                   command=self._start_live).pack(side="right")
        ttk.Label(settings_card, text="本次会话持续发送音视频并可操作当前窗口，会产生费用。F8 结束。普通“开始”仍使用本地语音。",
                  style="CardMuted.TLabel").grid(row=7, column=0, columnspan=4, sticky="w", pady=(4, 0))
        win.update_idletasks()
        _apply_dark_window(win)

    def _test_vision(self):
        if self.running or self.probe_button.instate(["disabled"]):
            return
        if self.controls_only.get():
            self._log("warning", "已选择仅发控件，未发送测试图片。")
            return
        try:
            client = OpenAICompatibleClient(self.base_url_var.get(),
                self.api_key_var.get().strip() or self._env_key(), self.model_var.get())
        except ValueError as exc:
            self._log("warning", str(exc))
            return
        label = f"{client.model} · {origin(client.base_url)[1]}"
        self.probe_button.configure(state="disabled", text="测试中…")
        self._log("system", f"测试 {label} 的图片输入和动作格式，仅发送随机色块图和测试指令。")

        def run():
            start = time.monotonic()
            try:
                ok = client.probe_vision()
                detail = "图片定位和动作格式通过" if ok else "接口已响应，但未正确定位色块或动作格式不符"
            except InvalidModelOutput:
                ok, detail = False, "回复不符合动作 JSON 格式"
            except ModelError as exc:
                ok, detail = False, str(exc)
            except Exception:
                ok, detail = False, "请求失败，请检查接口、模型和密钥格式"
            elapsed = time.monotonic() - start
            phases = f" · {client.phase_times}" if client.phase_times else ""
            self.events.put(("__probe__", (ok, f"{label} · {detail} · {elapsed:.2f} 秒{phases}"), None))

        threading.Thread(target=run, daemon=True).start()

    def _start_live(self):
        if self.running:
            return
        key = self.live_key.get().strip() or os.getenv("GEMINI_API_KEY", "").strip()
        if not key or not key.isascii() or any(c.isspace() for c in key):
            self._log("warning", "请在 Gemini Live 一栏填写独立的 Gemini API Key。")
            return
        if self.controls_only.get() or not self.voice_auto.get():
            self._log("warning", "仅发控件或仅听写模式下不启动实时共享。")
            return
        if self._read_max_steps() is None:
            return
        target = self._previous_window
        if not target:
            self._log("warning", "请先点击要操作的窗口，再打开设置。")
            return
        self.stop_voice()
        self.live_key.set("")
        self.hide_settings()
        if not try_focus(target) or foreground() != target:
            self._submit_warning("未切回目标窗口，未开始共享")
            return
        browser = Browser.current()
        context = browser.bind(current_target) if browser else current_target
        agent = LiveAgent(key, target, context, browser,
            lambda kind, text="", image=None: self.events.put((kind, text, image)),
            self._request_confirmation, self.stepwise_var.get(), self._max_steps)
        self._last_terminal = None
        self.agent = agent
        self._set_running(True)
        self.card.set_voice_active(True)
        self.live_banner = tk.Label(self.card.field_window, bg="#FFF1EF", fg="#A72D32",
                                    font=("Microsoft YaHei UI", 9, "bold"), anchor="w",
                                    text="  Gemini Live · 正在连接 · F8 结束")
        self.live_banner.place(x=0, y=0, relwidth=1, height=28)
        self._set_status("Gemini Live · 正在连接")
        self._set_status_color(OVERLAY_ERROR)
        if not self._watch_input(agent):
            return
        def run():
            try:
                agent.run()
            finally:
                self.events.put(("__finished__", "", None))
        threading.Thread(target=run, daemon=True).start()

    def _refresh_sharing(self, *_):
        base = self.base_url_var.get().strip()
        self._granted_scope = None
        if not origin(base):
            self.sharing_label.configure(text="请填写有效的模型接口地址。")
            self.sharing_button.configure(text="保存并授权", state="disabled")
            return
        endpoint = chat_endpoint(base)
        controls = self.controls_only.get()
        allowed = sharing_allowed(endpoint, controls)
        if allowed:
            self._granted_scope = (endpoint, controls)
        scope = "指令、控件名、近期动作" if controls else "主屏截图、指令、控件名、近期动作"
        status = "已授权" if allowed else "未授权"
        self.sharing_label.configure(text=f"{status} · {urlsplit(base).netloc}\n发送{scope}，连续会话还会附上最近任务摘要。")
        self.sharing_button.configure(text="撤销当前授权" if allowed else "保存并授权", state="normal")

    def _change_sharing(self):
        if self._granted_scope is not None:
            self._forget_sharing(*self._granted_scope)
            return
        try:
            client = OpenAICompatibleClient(self.base_url_var.get(),
                self.api_key_var.get().strip() or self._env_key(), self.model_var.get())
        except ValueError as exc:
            self._log("warning", str(exc))
            return
        if not self.save_settings():
            return
        try:
            remember_sharing(client.endpoint, self.controls_only.get())
        except OSError:
            self._log("warning", "设置已保存，但无法保存授权，请检查配置目录权限。")
            return
        self._refresh_sharing()
        self._log("system", "已记住当前接口和发送范围，执行任务时将直接使用。")

    def _forget_sharing(self, endpoint=None, controls_only=False):
        try:
            forget_sharing(endpoint, controls_only)
            if hasattr(self, "conversation"):
                self._fast_stop()
                self._reset_conversation()
            self._refresh_sharing()
            self._log("system", "已撤销当前发送授权。" if endpoint else "已撤销全部发送授权。")
        except OSError:
            self._log("warning", "撤销失败，请检查配置目录权限。")

    def open_settings(self):
        if self.running:
            self.stop_task()
        self._refresh_sharing()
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
        self.conversation_enabled.set(cfg.get("conversation", True))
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
        self._loaded_origin = target
        self._refresh_sharing()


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
            "conversation": self.conversation_enabled.get(),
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
            "conversation": self.conversation_enabled.get(),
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
        return True

    def toggle_local_model(self):
        if self._local_starting:
            return
        if self._local_owned and self._local_server.started_by_us():
            self._stop_local_model()
            return
        if local_model_healthy():
            self._local_owned = self._local_server.started_by_us()
            self._apply_local_profile()
            self.local_button.configure(text="停止本地模型" if self._local_owned else "切换到本地模型")
            self.local_model_status.set("已就绪 · 本机 127.0.0.1:8080")
            self._log("system", "检测到本机已运行的本地模型，已切换到本地配置。")
            return
        if not local_model_available():
            messagebox.showwarning(
                "本地模型不可用",
                "未找到 local_model 目录中的 llama-server 和模型文件。",
                parent=self._dialog_parent(),
            )
            return
        self._local_starting = True
        self.local_button.configure(state="disabled", text="启动中…")
        self.local_model_status.set("正在启动（首次预热约 15–25 秒）…")
        self._log("system", "正在启动本地快速模型 Qwen3-VL-2B（只在本机运行）。")

        def work():
            try:
                owned = self._local_server.start(lambda message: self.events.put(
                    ("__local__", {"state": "phase", "message": message}, None)))
                self.events.put(("__local__", {"state": "ready", "owned": owned}, None))
            except Exception as exc:
                self.events.put(("__local__", {"state": "error", "message": str(exc)}, None))

        threading.Thread(target=work, daemon=True).start()

    def _apply_local_profile(self):
        current = self.profiles[self.active_index] if 0 <= self.active_index < len(self.profiles) else None
        if current and current["base_url"].strip().rstrip("/") != LOCAL_BASE_URL.rstrip("/"):
            self._local_previous_id = current["id"]
        self.base_url_var.set(LOCAL_BASE_URL)
        self.model_var.set(LOCAL_MODEL_ID)
        self.api_key_var.set("")
        self.save_settings()

    def _on_local_event(self, payload):
        state = payload.get("state")
        if state == "phase":
            self.local_model_status.set(payload.get("message", "正在启动…"))
            return
        self._local_starting = False
        if state == "ready":
            self._local_owned = bool(payload.get("owned"))
            self.local_button.configure(
                state="normal", text="停止本地模型" if self._local_owned else "切换到本地模型")
            self._apply_local_profile()
            self.local_model_status.set("已就绪 · 本机 127.0.0.1:8080")
            self._log("system", "本地快速模型已就绪，后续任务只发往本机 llama-server。")
            return
        self._local_owned = self._local_server.started_by_us()
        self.local_button.configure(state="normal", text="启动本地快速模型")
        self.local_model_status.set("启动失败")
        self._log("error", "本地快速模型启动失败：" + payload.get("message", "未知错误"))

    def _stop_local_model(self):
        self._local_server.stop()
        self._local_owned = False
        self._local_starting = False
        self.local_button.configure(state="normal", text="启动本地快速模型")
        self.local_model_status.set("已停止")
        self._log("system", "本地快速模型已停止。")
        if self.base_url_var.get().strip().rstrip("/") != LOCAL_BASE_URL.rstrip("/"):
            return
        index = next((i for i, item in enumerate(self.profiles)
                      if item["id"] == self._local_previous_id
                      and item["base_url"].strip().rstrip("/") != LOCAL_BASE_URL.rstrip("/")), None)
        if index is None:
            index = next((i for i, item in enumerate(self.profiles)
                          if item["base_url"].strip().rstrip("/") != LOCAL_BASE_URL.rstrip("/")), None)
        if index is None:
            return
        self._apply_profile(index)
        try:
            self._persist_current_profile(self.api_key_var.get().strip() or self._env_key())
        except OSError as exc:
            self._log("warning", f"切回配置时保存失败：{exc}")
            return
        self._log("system", "已切回之前的模型配置。")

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
            if tag in {"user", "assistant", "action", "done", "error", "warning", "stopped"} or message.startswith("语音指令"):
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

    def _submit_entry(self, event=None):
        self.start_task()
        return "break"

    def _submit_warning(self, text):
        self._log("warning", text)
        self._set_status(text)
        self._set_status_color(OVERLAY_ERROR)
        notice = tk.Label(self.card.field_window, text=text, bg=OVERLAY_FIELD,
                          fg="#AA3700", font=("Microsoft YaHei UI", 9), anchor="w")
        notice.place(x=4, y=0, relwidth=0.98, height=28)
        notice.bind("<Button-1>", lambda e: notice.destroy())
        notice.after(2600, notice.destroy)
        self._notice = notice

    def start_task(self):
        notice = getattr(self, "_notice", None)
        if notice is not None and notice.winfo_exists():
            notice.destroy()
        if self.running or self._approval:
            return
        instruction = self.task_entry.get().strip()
        if not instruction:
            messagebox.showinfo("缺少任务指令", "请先输入你想让电脑完成的任务。", parent=self._dialog_parent())
            return
        command = instruction.strip(" \t。.!！?？")
        if command in NEW_SESSION:
            self.new_session()
            return
        self._sync_conversation()
        epoch = self._interrupt
        if command in FOLLOW_UP and not self.conversation:
            self._submit_warning("没有可接续的会话，请说清要做的任务。")
            return
        if self._read_max_steps() is None:
            return
        if is_blocked_task(instruction):
            self._set_status_color(OVERLAY_ERROR)
            self._submit_warning("已阻止敏感任务，请手动处理。")
            return
        client = None
        direct = shortcut(instruction)
        if not direct:
            api_key = self.api_key_var.get().strip() or self._env_key()
            try:
                client = OpenAICompatibleClient(self.base_url_var.get(), api_key, self.model_var.get())
                client.controls_only = self.controls_only.get()
            except ValueError as exc:
                if not click_target(instruction) and not (local_plan(instruction)
                        and not self.stepwise_var.get() and not self.controls_only.get()):
                    messagebox.showwarning("接口设置不完整", str(exc), parent=self._dialog_parent())
                    return
        if self.settings_window.winfo_viewable():
            self.hide_settings()
        if direct and direct["type"] in ("navigate", "launch"):
            # These actions never send input to the foreground application.
            self._begin_task(instruction, None, None, None, None, epoch)
            return
        previous = self._previous_window
        if try_focus(previous):
            self._focused_task(instruction, client, epoch)
            return
        self._focus_retry(instruction, client, previous, epoch, 5)

    def _focus_retry(self, instruction, client, previous, epoch, remaining):
        if (self._closing or self.running or epoch != self._interrupt or
                self.task_entry.get().strip() != instruction):
            return
        if previous and foreground() == previous:
            self._focused_task(instruction, client, epoch)
        elif previous and remaining:
            self.root.after(45, self._focus_retry, instruction, client, previous, epoch, remaining-1)
        else:
            self._submit_warning("未能切回目标窗口，请先点击目标应用再提交")

    def _focused_task(self, instruction, client, epoch):
        browser = Browser.current()
        if client is None and not browser and local_plan(instruction):
            self._submit_warning("请先切换到浏览器再执行")
            return
        if client is not None:
            client.browser_plans = bool(browser and not self.stepwise_var.get())
        current = browser.bind(current_target) if browser else current_target
        try:
            initial = current()
        except RuntimeError:
            self._submit_warning("前台窗口已变化，请点击目标应用再提交")
            return
        if browser:
            self._log("status", f"使用当前 {browser.name} 标签页，沿用已有登录状态。")
        def context():
            ctx = current()
            if ctx[:2] != initial[:2]:
                raise RuntimeError("前台窗口已切换，任务已停止。")
            return ctx
        self._begin_task(instruction, client, context, browser, initial[:2], epoch)

    def _begin_task(self, instruction, client, context, browser, target, epoch):
        if self.running or self._closing or epoch != self._interrupt:
            return
        self._turn_session = self.conversation if self.conversation_enabled.get() else None
        if client is not None and self._turn_session and can_remember(instruction):
            client.conversation = self._turn_session.context()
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
        if not self._watch_input(self.agent):
            return
        thread = threading.Thread(target=self._run_agent, args=(self.agent, target), daemon=True)
        thread.start()

    def _watch_input(self, owner):
        self._taken_over = False
        def interrupt():
            with self._stop_lock:
                if self.agent is not owner or owner.token.is_set():
                    return
                self._taken_over = True
                self._interrupt += 1
                self._pending_voice = None
                owner.stop()
        self._takeover = Takeover(interrupt, lambda: self._approval is not None)
        if self._takeover.start():
            return True
        owner.stop()
        self._on_finished()
        self._submit_warning("无法启动人工接管检测，任务已停止")
        return False

    def _authorize_model(self, agent, target):
        client = agent.client
        if client and not sharing_allowed(client.endpoint, client.controls_only):
            scope = "指令和控件" if client.controls_only else "主屏截图和控件"
            if client.conversation:
                scope += "及会话摘要"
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
        return True

    def _run_agent(self, agent, target):
        try:
            if target is None and agent.client is None:
                if agent.token.is_set() or (shortcut(agent.instruction) or {}).get("type") not in ("launch", "navigate"):
                    return
            elif (isinstance(agent.instruction, str) and agent.client and
                  (click_target(agent.instruction) or local_plan(agent.instruction))):
                if foreground() != target or agent.token.is_set():
                    return
                agent.authorize_model = lambda: self._authorize_model(agent, target)
            elif not self._authorize_model(agent, target):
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
        if isinstance(self.agent, LiveAgent):
            self.stop_task()
        elif self.voice_active:
            self.stop_voice()
        else:
            self.start_voice()

    def _toggle_endpoint(self):
        fast = self._voice_runtime.fast_endpoint
        if self.fast_endpoint.get():
            fast.set()
        else:
            fast.clear()

    def _new_voice(self):
        generation = self._voice_generation
        def command(action, phrase):
            if generation != self._voice_generation:
                return
            epoch = self._fast_stop() if action in ("stop", "task") else self._interrupt
            self.events.put(("__voice__", (action, phrase, epoch), generation))
        def status(state, detail):
            self.events.put(("__voice_status__", (state, detail), generation))
        return VoiceListener(on_command=command, on_status=status, runtime=self._voice_runtime)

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
        self._clear_partial()
        self.voice.stop()
        self.voice = self._new_voice()
        self._update_placeholder()
        self.voice_var.set("语音控制：已关闭，点击“开始”开启监听")
        self.card.set_voice_active(False)
        self._refresh_title()
        self._log("system", "语音控制已关闭。")

    def _handle_voice_command(self, payload):
        action, phrase = payload[:2]
        if len(payload) > 2 and payload[2] != self._interrupt:
            return
        if not self.voice_active:
            return
        self._clear_partial()
        if action == "resume" and not self.running and "".join(phrase.split()) in FOLLOW_UP:
            action = "task"
            phrase = "".join(phrase.split())
        if action == "task":
            if self.running or isinstance(self._approval, tk.Frame):
                if self.agent:
                    self.agent.stop()
                self._pending_voice = (action, phrase, self._interrupt)
                self._log("status", "已中断旧任务，等待切换指令。")
                self.root.after(25, self._drain_voice)
                return
            self.task_var.set(phrase)
            if self.voice_auto.get():
                self._auto_phrase = phrase
                self.start_task()
            else:
                hwnd, pid = foreground()
                if hwnd and pid and pid != os.getpid():
                    self._previous_window = (hwnd, pid)
                self._set_task_state("draft")
                self._set_status_color(ACCENT)
                self._set_status("已听写，核对后按回车执行。")
                self._log("status", "已听写到浮窗，按回车执行，尚未上传截图。")
                self._focus_task_entry()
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

    def _clear_partial(self):
        if getattr(self, "_partial_timer", None) is None:
            return
        self.root.after_cancel(self._partial_timer)
        self._partial_timer = None
        self._partial_text = ""
        if self.voice_active:
            self.card.set_voice_phase("listening")
        self._update_placeholder()

    def _on_voice_status(self, payload):
        state, detail = payload
        if not self.voice_active:
            return
        if state == "gap":
            self._clear_partial()
            self._log("warning", "麦克风音频不连续，已重置识别。")
            return
        if state == "level":
            self.card.set_meter(detail)
            return
        if state == "partial":
            if not self.running and self.card.task_state == "idle":
                # A completed voice command must not mask the next live preview.
                previous = getattr(self, "_auto_phrase", None)
                if previous and self.task_entry.get() == previous:
                    self._auto_phrase = None
                    self.task_var.set("")
                self.card.set_voice_phase("partial")
                self._partial_text = ("…" if len(detail) > 21 else "") + detail[-21:]
                self._update_placeholder()
                if self._partial_timer is not None:
                    self.root.after_cancel(self._partial_timer)
                self._partial_timer = self.root.after(1800, self._clear_partial)
            return
        if state == "ready":
            if not self.voice_active:
                return
            self.card.set_voice_phase("listening")
            self.voice_var.set("语音控制：监听中 · 直接说话")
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
                elif kind == "__probe__":
                    ok, detail = text
                    self.probe_button.configure(state="normal", text="测试视觉")
                    self._log("done" if ok else "warning", detail)
                elif kind == "live":
                    if self.live_banner is not None:
                        self.live_banner.configure(text="  共享中 · " + text[-18:])
                elif kind == "__voice__":
                    if self.voice_active and text[2] == self._interrupt and not is_blocked_task(text[1]):
                        self.card.remember_voice(text[1])
                    self._handle_voice_command(text)
                elif kind == "__voice_status__":
                    self._on_voice_status(text)
                elif kind == "__local__":
                    self._on_local_event(text)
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
                self.root.after(12 if self.voice_active else 30, self._poll_events)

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
        text = summary
        if not sharing:
            reason, separator, action = summary.rpartition("\n\n即将执行：")
            if separator:
                text = f"{action.strip()} · {reason.strip()}"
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
        if self._discard_events:
            return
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
            label = text if text.startswith("模型反馈") else "完成：" + text
            self._log("done", label)
            self._last_terminal = (label, False)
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
        if self._takeover:
            self._takeover.close()
            self._takeover = None
        if self._taken_over:
            self._last_terminal = ("已人工接管，剩余动作已取消。", False)
            self._log("stopped", self._last_terminal[0])
        live = isinstance(self.agent, LiveAgent)
        if live:
            self.live_banner.destroy()
            self.live_banner = None
            self.card.set_voice_active(False)
        elif (self.agent and (self.agent.outcome or self.agent.clarification)
              and not self._taken_over and not self.agent.token.is_set()
              and self._turn_session is self.conversation):
            self.conversation.remember(self.agent.instruction, self.agent.outcome or self.agent.clarification,
                                       question=bool(self.agent.clarification))
            if self.task_var.get().strip() == self.agent.instruction:
                self.task_var.set("")
        self._turn_session = None
        self._set_running(False)
        self.agent = None
        if self._discard_events:
            self._discard_events = False
            self._last_terminal = ("已新建会话。", False)
        if self._last_terminal:
            status, is_error = self._last_terminal
            self._set_status(status)
            if status.startswith("完成"):
                self._set_status_color(OVERLAY_SUCCESS)
            elif is_error:
                self._set_status_color(OVERLAY_ERROR)
                if live:
                    self._submit_warning("实时连接失败，请检查 Google 密钥和网络")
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
        if self._takeover:
            self._takeover.close()
        self.voice_active = False
        self.voice.stop()
        self._local_server.stop()
        self._hotkey.stop()
        if getattr(self, "card", None) is not None:
            self.card.destroy()
        self.root.destroy()


def main():
    root = tk.Tk()
    SkydiveApp(root)
    root.mainloop()
