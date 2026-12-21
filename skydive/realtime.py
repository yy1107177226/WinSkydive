"""Latest-frame mailbox. No background uploads, no persistent screenshots."""
import base64
import io
from pathlib import Path
import subprocess
import threading
import time

from PIL import Image, ImageChops


def thumbnail(jpeg):
    with Image.open(io.BytesIO(jpeg)) as image:
        image.draft("L", (128, 72))
        return image.convert("L").resize((128, 72))


def changed(a, b):
    return sum(ImageChops.difference(a, b).histogram()[14:]) >= 12


class Frames:
    def __init__(self, agent):
        self.agent = agent
        self.closed = threading.Event()
        self.ready = threading.Condition()
        self.latest = self.before = None
        self.latest_done = 0.0
        self.current_ctx = None
        self.after = time.monotonic()
        self.wake = threading.Event()
        self.active = threading.Event()
        self.active.set()
        threading.Thread(target=self.produce, daemon=True).start()

    def produce(self):
        from .desktop import capture_primary_jpeg
        video = None
        if (self.agent.capture_jpeg is capture_primary_jpeg
                and not getattr(self.agent.client, "controls_only", False)):
            try:
                from .video import DesktopVideo
                video = DesktopVideo(self.agent.context, self.agent.token.is_set,
                                     self.agent.is_paused).start()
            except Exception:
                self.agent._emit("status", "实时采集不可用，已回退主屏截图。")
        try:
            self._produce(video)
        finally:
            if video:
                video.close()

    def _produce(self, video):
        a = self.agent
        last_capture = 0
        while not self.closed.is_set() and not a.token.is_set():
            if self.active.is_set() and not a.is_paused():
                stamp = time.monotonic()
                generation = a._generation
                try:
                    ctx = a.context()
                    data = video.jpeg(ctx, after=max(self.after, last_capture)) if video else None
                    last_capture = time.monotonic()
                    if data is None:
                        data = a.capture_jpeg()
                    sample = thumbnail(data)
                    if a.context() != ctx:
                        data = None
                except Exception:
                    data = None
                if data and not a.is_paused() and generation == a._generation:
                    with self.ready:
                        self.latest = stamp, generation, ctx, data, sample
                        self.latest_done = time.monotonic()
                        self.ready.notify_all()
                wait = 0.03 if self.before is not None else 0.05
            else:
                wait = 0.12
            self.wake.wait(wait)
            self.wake.clear()

    def next(self, ctx, generation):
        self.active.set()
        self.wake.set()
        deadline = time.monotonic() + 2
        last = None
        last_stamp = -1
        seen = False
        with self.ready:
            while time.monotonic() < deadline:
                if self.agent.token.is_set() or self.agent._generation != generation:
                    return None
                if self.latest:
                    stamp, gen, target, data, sample = self.latest
                    if (stamp != last_stamp and stamp >= self.after and gen == generation
                            and time.monotonic() - stamp < max(0.45, self.latest_done - stamp + 0.15)):
                        if (self.before is None or stamp - self.after > 0.25 or
                                (seen and not changed(last, sample))):
                            self.current = sample
                            self.current_ctx = target
                            self.before = None
                            self.active.clear()
                            return data
                        seen |= changed(self.before, sample)
                        last = sample
                        last_stamp = stamp
                self.ready.wait(0.025)
        raise RuntimeError("未能取得当前窗口的新画面")

    def acted(self):
        self.after = time.monotonic()
        self.before = self.current
        self.active.set()
        self.wake.set()


class Snapshot(dict):
    tab = document = ""


def read_uia(ctx, web=False):
    exe = Path(__file__).resolve().parents[1] / ".venv/controls.exe"
    hwnd, pid, width, height = ctx[:4]
    command = [exe, str(hwnd)] + (["web"] if web else [])
    if web and not exe.exists():
        return Snapshot()
    result = subprocess.run(command, capture_output=True, check=True, timeout=1.6,
                            creationflags=subprocess.CREATE_NO_WINDOW)
    items = Snapshot()
    for line in result.stdout.decode("ascii").splitlines():
        if line.startswith("@"):
            items.tab, items.document = line[1:].split("\t")
            continue
        uid, x, y, role, label = line.split("\t")
        x, y = int(x), int(y)
        if 0 <= x < width and 0 <= y < height:
            items["U"+str(len(items))] = dict(uid=uid, name=base64.b64decode(label).decode(),
                role=role.split(".")[-1], x=round(x*1000/(width-1)), y=round(y*1000/(height-1)))
    return items


class Targets:
    def __init__(self, ctx, browser):
        self.ready = threading.Event()
        self.ctx, self.browser = ctx, browser
        self.snapshot = None
        self.items = {}
        def scan():
            try:
                if browser:
                    self.snapshot = read_uia(ctx, web=True)
                    self.items = self.snapshot
                else:
                    self.items = read_uia(ctx)
            except Exception:
                self.items = {}
            finally:
                self.ready.set()
        threading.Thread(target=scan, daemon=True).start()

    def public(self, stop):
        deadline = time.monotonic() + (1.7 if self.browser else 0.85)
        while not self.ready.wait(0.02):
            if stop() or time.monotonic() > deadline:
                return {}
        if self.browser and self.snapshot is not None:
            self.browser.accept(self.snapshot)
        return {key: {k: row[k] for k in ("name", "role")} for key, row in self.items.items()}

    def resolve(self, action, offered):
        if not isinstance(action, dict) or "target" not in action:
            return action, None
        key = action["target"]
        if (not isinstance(key, str) or key not in offered or
                action != {"type": "click", "target": key}):
            raise ValueError("只能单击本步列出的控件")
        row = self.items[key]
        return dict(type="click", x=row["x"], y=row["y"], button="left", clicks=1), row

    def verify(self, row):
        if self.browser:
            return self.browser.verify(self.ctx, self.snapshot, row)
        if row not in read_uia(self.ctx).values():
            raise RuntimeError("控件已移动或消失，已阻止旧点击")
