"""Offline streaming recognition. Only stable wake-word requests become tasks."""
import re
import threading
from pathlib import Path
from .voice import map_command

MODEL_DIR = Path(__file__).resolve().parent.parent / "asr"
WAKE = re.compile(r"^(小飞助手|小飞|电脑助手)[，,、：:。！! ]*(.+)$")
SCROLL = re.compile(r"^(?:帮我|请)?(?:把这个页面)?(?:向|往)(上|下)(?:滚动|滚|滑动|滑|翻)(?:一下|一点)?$")


def route(text, final=True):
    phrase = text.strip(" \t\r\n，。！？!,?.")
    if phrase in {"小飞", "小飞助手", "电脑助手"}:
        return None
    command = map_command(phrase)
    if command in {"stop", "pause"}:
        return command, phrase
    early = WAKE.fullmatch(phrase)
    if early and map_command(early[2]) in {"stop", "pause"}:
        return map_command(early[2]), early[2]
    if not final:
        return None
    if command:
        return command, phrase
    match = WAKE.fullmatch(phrase)
    if not match:
        return None
    task = match[2].strip(" ，,、：:。！!")
    task = re.sub(r"^(?:改成|改为|换成|改一下)[ ，,、：:]*", "", task)
    if not task or len(task) > 500:
        return None
    return map_command(task) or "task", task


def shortcut(task):
    task = task.strip(" \t\r\n。.!！")
    keys = {"下一页": ["pagedown"], "上一页": ["pageup"], "全选": ["ctrl", "a"],
            "查找": ["ctrl", "f"], "放大": ["ctrl", "plus"], "缩小": ["ctrl", "minus"],
            "恢复缩放": ["ctrl", "0"]}
    if task in keys:
        return dict(type="key", keys=keys[task])
    match = SCROLL.fullmatch(task)
    if match:
        return dict(type="scroll", x=500, y=500, direction="up" if match[1]=="上" else "down", amount=3)
    return None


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
        rule2_min_trailing_silence=0.82, rule3_min_utterance_length=35,
        decoding_method="modified_beam_search", max_active_paths=4, hotwords_score=3.2,
    )


class Decoder:
    def __init__(self, recognizer, command, partial):
        self.r = recognizer
        self.stream = recognizer.create_stream()
        self.command = command
        self.partial = partial
        self.previous = ""
        self.interrupted = False

    def feed(self, block, rate):
        s, r = self.stream, self.r
        s.accept_waveform(rate, block)
        while r.is_ready(s):
            r.decode_stream(s)
            phrase = r.get_result(s).strip()
            final = r.is_endpoint(s)
            if phrase and (phrase != self.previous or final):
                result = route(phrase, final)
                if phrase != self.previous and (phrase.startswith(("小飞", "电脑助手")) or result):
                    self.partial(phrase)
                self.previous = phrase
                if result and (not self.interrupted or
                               (self.interrupted == "pause" and result[0] == "stop")):
                    self.command(*result)
                    self.interrupted = result[0]
            if final:
                self.stream = r.create_stream()
                self.previous = ""
                self.interrupted = False
                return


class LiveListener:
    """A stopped generation cannot publish a late recognition into a new session."""
    def __init__(self, on_command, on_status=None):
        self.on_command, self.on_status = on_command, on_status
        self._stop = threading.Event()
        self._stop.set()
        self._lock = threading.Lock()
        self._net = None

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
        with self._lock:
            try:
                if cancel.is_set():
                    return
                import sounddevice as sd
                if self._net is None:
                    self._net = build_recognizer()
                if cancel.is_set():
                    return
                rate = int(sd.query_devices(kind="input")["default_samplerate"])
                def decoder():
                    return Decoder(self._net, command, lambda text: notify("partial", text))
                engine = decoder()
                frames = max(1, rate//25)
                with sd.InputStream(samplerate=rate, channels=1, dtype="float32",
                                    blocksize=frames, latency="low") as inp:
                    notify("ready", "监听中")
                    while not cancel.is_set():
                        data, lost = inp.read(frames)
                        if lost:
                            engine = decoder()
                            continue
                        if not cancel.is_set():
                            engine.feed(data[:, 0].copy(), rate)
            except Exception as exc:
                notify("error", f"请检查语音包、默认麦克风和权限：{exc}")
            finally:
                cancel.set()
