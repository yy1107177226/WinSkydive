"""Offline streaming recognition. Any stable utterance becomes a command or task."""
import queue
import re
import threading
from pathlib import Path
from .desktop import resolve_launch
from .navigation import destination
from .voice import map_command

MODEL_DIR = Path(__file__).resolve().parent.parent / "asr"
WAKE_PREFIX = re.compile(r"^(?:小飞助手|小飞|电脑助手)[，,、：:。！! ]*")
SCROLL = re.compile(r"^(?:帮我|请)?(?:把这个页面)?(?:向|往)(上|下)(?:滚动|滚|滑动|滑|翻)(?:一下|一点)?$")
CLICK = re.compile(r"^(?:(?:请|麻烦|帮我|请帮我|麻烦帮我)[，,\s]*)*(?:点击|单击|点一下|点开|点选)(?:一下)?(?:那个|这个)?(?P<name>[^，。.!！?？]{1,30})$")
KEYS = {
    "下一页": ["pagedown"], "翻到下一页": ["pagedown"], "向下翻页": ["pagedown"],
    "往下翻页": ["pagedown"], "上一页": ["pageup"], "翻到上一页": ["pageup"],
    "向上翻页": ["pageup"], "往上翻页": ["pageup"],
    "全选": ["ctrl", "a"], "查找": ["ctrl", "f"], "页面查找": ["ctrl", "f"],
    "放大": ["ctrl", "plus"], "缩小": ["ctrl", "minus"], "恢复缩放": ["ctrl", "0"],
    "后退": ["alt", "left"], "返回上一页": ["alt", "left"], "后退一页": ["alt", "left"],
    "前进": ["alt", "right"], "前进一页": ["alt", "right"],
    "刷新": ["f5"], "刷新页面": ["f5"], "重新加载": ["f5"],
    "新标签页": ["ctrl", "t"], "新建标签页": ["ctrl", "t"], "打开新标签页": ["ctrl", "t"],
    "关闭标签页": ["ctrl", "w"], "关闭当前标签页": ["ctrl", "w"],
    "恢复标签页": ["ctrl", "shift", "t"], "恢复关闭的标签页": ["ctrl", "shift", "t"],
    "下一个标签页": ["ctrl", "tab"], "下一标签页": ["ctrl", "tab"],
    "上一个标签页": ["ctrl", "shift", "tab"], "上一标签页": ["ctrl", "shift", "tab"],
    "地址栏": ["ctrl", "l"], "打开地址栏": ["ctrl", "l"],
    "复制": ["ctrl", "c"], "剪切": ["ctrl", "x"], "粘贴": ["ctrl", "v"],
    "撤销": ["ctrl", "z"], "重做": ["ctrl", "y"],
    "保存": ["ctrl", "s"], "打印": ["ctrl", "p"], "全屏": ["f11"],
}


def route(text, final=True):
    phrase = WAKE_PREFIX.sub("", text.strip(" \t\r\n，。！？!,?.")).strip(" \t\r\n，。！？!,?.")
    if not phrase:
        return None
    command = map_command(phrase)
    if command in {"stop", "pause"}:
        return command, phrase
    if not final:
        return None
    if command:
        return command, phrase
    task = re.sub(r"^(?:改成|改为|换成|改一下)[ ，,、：:]*", "", phrase).strip(" ，,、：:。！!")
    if len(task) < 2 or len(task) > 500:
        return None
    return map_command(task) or "task", task


def shortcut(task):
    task = task.strip(" \t\r\n。.!！")
    if task in {"最小化", "最小化窗口", "最小化当前窗口", "把当前窗口最小化"}:
        return dict(type="minimize")
    if task in KEYS:
        return dict(type="key", keys=KEYS[task])
    match = SCROLL.fullmatch(task)
    if match:
        return dict(type="scroll", x=500, y=500, direction="up" if match[1]=="上" else "down", amount=3)
    url = destination(task)
    if url:
        return dict(type="navigate", url=url)
    return resolve_launch(task)


def click_target(task):
    task = (task or "").strip(" \t\r\n。.!！?？")
    match = CLICK.fullmatch(task)
    if not match:
        return None
    name = re.sub(r"(?:按钮|链接|选项|标签)$", "", match.group("name").strip())
    name = name.strip(" \t“”\"'「」『』《》")
    return name or None


def build_recognizer():
    import sherpa_onnx
    files = {name: str(MODEL_DIR / filename) for name, filename in {
        "encoder": "encoder.int8.onnx", "decoder": "decoder.onnx",
        "joiner": "joiner.int8.onnx", "tokens": "tokens.txt", "hotwords_file": "commands.txt",
    }.items()}
    if not all(Path(f).is_file() for f in files.values()):
        raise FileNotFoundError("缺少离线语音包，请完整解压 asr 文件夹")
    return sherpa_onnx.OnlineRecognizer.from_transducer(
        **files, num_threads=2, enable_endpoint_detection=True,
        rule2_min_trailing_silence=0.52, rule3_min_utterance_length=35,
        decoding_method="modified_beam_search", max_active_paths=4, hotwords_score=3.2,
    )


class Decoder:
    def __init__(self, recognizer, command, partial, *, discontinuity=False):
        self.r = recognizer
        self.stream = recognizer.create_stream()
        self.command = command
        self.partial = partial
        self.previous = ""
        self.interrupted = False
        self.discontinuity = discontinuity

    def feed(self, block, rate, *, padding=False):
        s, r = self.stream, self.r
        s.accept_waveform(rate, block)
        while r.is_ready(s):
            r.decode_stream(s)
            phrase = r.get_result(s).strip()
            final = r.is_endpoint(s)
            if phrase and (phrase != self.previous or final):
                result = route(phrase, final)
                # Never execute the tail of an interrupted command as a new task.
                if self.discontinuity and result and result[0] not in ("stop", "pause"):
                    result = None
                if not self.discontinuity and phrase != self.previous and not result and not final:
                    self.partial(phrase)
                self.previous = phrase
                if result and (not self.interrupted or
                               (self.interrupted == "pause" and result[0] == "stop")):
                    self.command(*result)
                    self.interrupted = result[0]
            if final:
                # 2.0.4 returns None on success. Preserve real lookahead, but
                # never carry artificial padding into the next utterance.
                if padding or r.reset(s) is False:
                    self.stream = r.create_stream()
                self.previous = ""
                self.interrupted = False
                self.discontinuity = False
                return True
        return False


class QuietTail:
    """Accelerate endpoint detection only after clear speech then quiet."""
    def __init__(self, rate):
        import numpy as np
        self.rate = rate
        self.lead_in = np.zeros(round(rate * .56), dtype="float32")
        self.silence = self.lead_in[:round(rate * .16)]
        self.reset()

    def reset(self):
        self.voiced = self.quiet = 0

    def observe(self, rms, frames):
        if rms >= .005:
            self.voiced += frames
        self.quiet = self.quiet + frames if rms < .0015 else 0
        if self.quiet < self.rate * .52:
            return False
        ready = self.voiced >= self.rate * .08
        self.reset()
        return ready

    def flush(self, engine, cancel):
        # Supply lookahead one model chunk at a time. Never promote a partial
        # to a command. The recognizer must still confirm an endpoint.
        for _ in range(8):
            if cancel.is_set():
                return
            if engine.feed(self.silence, self.rate, padding=True):
                # Restore roughly the quiet interval as clean context. No
                # microphone samples are replayed or skipped between commands.
                if not cancel.is_set():
                    engine.feed(self.lead_in, self.rate)
                return


class AudioBuffer:
    """Bound microphone backlog to 640 ms. Never block the device on decoding."""
    def __init__(self):
        self.blocks = queue.Queue(maxsize=32)
        self.sequence = self.expected = 0

    def capture(self, data, frames, timing, status):
        self.sequence += 1
        block = (self.sequence, bool(status.input_overflow), data[:, 0].copy())
        try:
            self.blocks.put_nowait(block)
        except queue.Full:
            try:
                self.blocks.get_nowait()
            except queue.Empty:
                pass
            self.blocks.put_nowait(block)

    def read(self):
        number, lost, samples = self.blocks.get(timeout=.08)
        gap = lost or number != self.expected + 1
        self.expected = number
        return samples, gap


class VoiceRuntime:
    """Keep model weights between sessions. Each listener owns its own audio stream."""
    def __init__(self):
        self.lock = threading.Lock()
        self._net = None
        self.fast_endpoint = threading.Event()
        self.fast_endpoint.set()

    def warm_up(self):
        """Load weights only. Opening the input device requires Start."""
        if not self.lock.acquire(blocking=False):
            return
        try:
            self.recognizer()
        except Exception:
            # The listener retries and reports errors when voice is requested.
            pass
        finally:
            self.lock.release()

    def recognizer(self):
        # Called under lock, including during stop/start handoff.
        if self._net is None:
            self._net = build_recognizer()
        return self._net


class LiveListener:
    """A stopped generation cannot publish a late recognition into a new session."""
    def __init__(self, on_command, on_status=None, runtime=None):
        self.on_command, self.on_status = on_command, on_status
        self._stop = threading.Event()
        self._stop.set()
        self.runtime = runtime or VoiceRuntime()

    @property
    def running(self):
        return not self._stop.is_set()

    def start(self):
        if self.running:
            return
        cancel = self._stop = threading.Event()
        threading.Thread(target=self._run, args=(cancel,), daemon=True).start()

    def stop(self):
        self._stop.set()

    def _run(self, cancel):
        def notify(state, text):
            if not cancel.is_set() and self.on_status:
                self.on_status(state, text)
        def command(action, text):
            if not cancel.is_set():
                self.on_command(action, text)
        with self.runtime.lock:
            try:
                if cancel.is_set():
                    return
                import sounddevice as sd
                import numpy as np
                net = self.runtime.recognizer()
                if cancel.is_set():
                    return
                rate = int(sd.query_devices(kind="input")["default_samplerate"])
                def decoder(discontinuity=False):
                    return Decoder(net, command, lambda text: notify("partial", text),
                                   discontinuity=discontinuity)
                engine = decoder()
                tail = QuietTail(rate)
                frames = max(1, rate//50)
                audio = AudioBuffer()
                with sd.InputStream(samplerate=rate, channels=1, dtype="float32",
                                    blocksize=frames, latency="low", callback=audio.capture) as inp:
                    notify("ready", "监听中")
                    peak = count = 0
                    last_level = 0
                    while not cancel.is_set():
                        try:
                            samples, lost = audio.read()
                        except queue.Empty:
                            if not inp.active:
                                raise RuntimeError("麦克风音频流已停止")
                            continue
                        if lost:
                            engine = decoder(discontinuity=True)
                            tail.reset()
                            notify("gap", "")
                        if not cancel.is_set():
                            rms = float(np.sqrt(np.mean(samples * samples)))
                            if engine.feed(samples, rate) or not self.runtime.fast_endpoint.is_set():
                                tail.reset()
                            elif tail.observe(rms, len(samples)):
                                tail.flush(engine, cancel)
                            # Send only changes in the meter, at most once per 120 ms.
                            peak = max(peak, rms)
                            count += 1
                            if count == 6:
                                level = sum(peak >= t for t in (.003, .01, .03, .08))
                                if level != last_level:
                                    notify("level", level)
                                    last_level = level
                                peak = count = 0
            except Exception as exc:
                notify("error", f"请检查语音包、默认麦克风和权限：{exc}")
            finally:
                cancel.set()
