"""Task-scoped DXGI desktop duplication. Only the latest resized frame survives."""
import threading
import time

from .desktop import user32


class DesktopVideo:
    def __init__(self, context, stopped, paused=lambda: False):
        self.context, self.stopped, self.paused = context, stopped, paused
        self.ready = threading.Condition()
        self.control = self.latest = None
        self.closed = False
        self.next_sample = 0
        self.busy_until = 0
        self.count = 0
        self.exit = threading.Event()

    def start(self):
        import cv2
        from windows_capture import DxgiDuplicationSession
        # A library monitor index isn't guaranteed to select the primary
        # monitor on a multi-monitor system. Never guess the sharing scope.
        if user32.GetSystemMetrics(80) != 1:
            raise RuntimeError("实时视频暂只支持单显示器")
        self.control = threading.Thread(target=self._read, args=(DxgiDuplicationSession,), daemon=True)
        self.control.start()
        return self

    def _read(self, factory):
        import cv2
        import numpy as np
        try:
            session = factory()
            previous = None
            # Map scRGB half-float bit patterns to sRGB once, not once per pixel.
            linear = np.arange(65536, dtype=np.uint16).view(np.float16).astype(np.float32)
            linear = np.clip(np.nan_to_num(linear), 0, 1)
            lut = (255 * np.where(linear <= .0031308, linear * 12.92,
                                  1.055 * linear ** (1/2.4) - .055)).round().astype(np.uint8)
            while not self.closed and not self.stopped():
                if self.paused():
                    self.exit.wait(.05)
                    continue
                if self.exit.wait(max(0, self.next_sample - time.monotonic())):
                    break
                now = time.monotonic()
                self.next_sample = now + .0334
                if user32.GetSystemMetrics(80) != 1:
                    break
                ctx = self.context()
                frame = session.acquire_frame(12)
                if frame is None:
                    continue
                if ctx[2:4] != (frame.width, frame.height):
                    break
                width = min(frame.width, 1280)
                size = (width, round(frame.height * width / frame.width))
                if frame.color_format == "rgba16f":
                    # Convert before downsampling to preserve thin strokes for
                    # OCR and consistency with the independent GDI click check.
                    raw = frame.to_numpy().view(np.uint16)
                    pixels = cv2.cvtColor(cv2.LUT(raw, lut), cv2.COLOR_RGBA2BGR)
                    del raw
                else:
                    pixels = frame.to_bgr()
                pixels = cv2.resize(pixels, size, interpolation=cv2.INTER_AREA)
                del frame
                sample = cv2.resize(pixels, (128, 72), interpolation=cv2.INTER_AREA)
                if previous is None or (cv2.absdiff(sample, previous) >= 14).sum() >= 12:
                    self.busy_until = now + .45
                previous = sample
                self.next_sample = now + (.0334 if now < self.busy_until else .18)
                if ctx != self.context():
                    continue
                with self.ready:
                    if not self.closed:
                        self.latest = now, ctx, pixels
                        self.count += 1
                        self.ready.notify_all()
        except Exception:
            # Loss of display or foreground invalidates the last frame.
            pass
        finally:
            self._clear()

    def jpeg(self, ctx, after=0, timeout=.35):
        import cv2
        deadline = time.monotonic() + timeout
        with self.ready:
            self.next_sample = 0
            while not self.closed and not self.stopped() and not self.paused():
                if self.latest:
                    stamp, owner, pixels = self.latest
                    if owner == ctx and stamp >= after and time.monotonic() - stamp < .45:
                        break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return None
                self.ready.wait(min(.03, remaining))
            else:
                return None
        ok, encoded = cv2.imencode(".jpg", pixels, [cv2.IMWRITE_JPEG_QUALITY, 75])
        return encoded.tobytes() if ok and not self.stopped() and ctx == self.context() else None

    def _clear(self):
        with self.ready:
            self.closed = True
            self.latest = None
            self.ready.notify_all()

    def close(self):
        self._clear()
        self.exit.set()
        control, self.control = self.control, None
        if control:
            control.join(timeout=.5)
