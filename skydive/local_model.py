import base64
import io
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

from PIL import Image

HOST = "127.0.0.1"
PORT = 8080
BASE_URL = f"http://{HOST}:{PORT}/v1"
MODEL_ID = "qwen3-vl-2b"
LOCAL_DIR = Path(__file__).resolve().parents[1] / "local_model"
SERVER = LOCAL_DIR / "llama-server.exe"
MODEL = LOCAL_DIR / "Qwen3VL-2B-Instruct-Q4_K_M.gguf"
MMPROJ = LOCAL_DIR / "mmproj-Qwen3VL-2B-Instruct-Q8_0.gguf"
HEALTH_URL = f"http://{HOST}:{PORT}/health"
COMPLETIONS_URL = f"http://{HOST}:{PORT}/v1/chat/completions"


class LocalModelError(RuntimeError):
    pass


def available():
    return SERVER.is_file() and MODEL.is_file() and MMPROJ.is_file()


def healthy(timeout=0.8):
    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=timeout) as resp:
            return resp.status == 200
    except (OSError, urllib.error.URLError, ValueError):
        return False


def _warmup_image():
    image = Image.new("RGB", (1280, 720), (32, 40, 56))
    buffer = io.BytesIO()
    image.save(buffer, "JPEG", quality=75)
    return base64.b64encode(buffer.getvalue()).decode("ascii")


def _warmup(timeout=120):
    payload = {
        "model": MODEL_ID,
        "messages": [
            {"role": "system", "content": '只返回JSON：{"ok":true}'},
            {"role": "user", "content": [
                {"type": "text", "text": "确认本地视觉模型可用。"},
                {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + _warmup_image()}},
            ]},
        ],
        "temperature": 0,
        "max_tokens": 8,
        "response_format": {"type": "json_object"},
    }
    request = urllib.request.Request(
        COMPLETIONS_URL,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as resp:
        if resp.status != 200:
            raise LocalModelError(f"本地模型预热失败：HTTP {resp.status}")
        resp.read(65536)


class LocalServer:
    def __init__(self):
        self._process = None
        self._log_handle = None
        self._lock = threading.RLock()

    def started_by_us(self):
        return self._process is not None and self._process.poll() is None

    def start(self, on_phase=None):
        """Blocking start; returns True if this process owns the server."""
        with self._lock:
            if self._process is not None and self._process.poll() is None:
                if healthy():
                    return True
                raise LocalModelError("本地模型进程仍在启动，请稍候。")
            if not available():
                raise LocalModelError(f"本地模型文件不完整，请检查 {LOCAL_DIR}")
            owns_server = not healthy()
            if owns_server:
                if on_phase:
                    on_phase("正在加载本地快速模型…")
                self._start_process()
            process = self._process
        if owns_server:
            self._wait_ready(process)
        if on_phase:
            on_phase("正在预热本地视觉模型（首次约 15 秒）…")
        try:
            _warmup()
        except Exception as exc:
            if owns_server:
                self.stop()
            if isinstance(exc, LocalModelError):
                raise
            raise LocalModelError(f"本地模型预热失败：{exc}") from exc
        return owns_server

    def _start_process(self):
        command = [
            str(SERVER), "-m", str(MODEL), "--mmproj", str(MMPROJ),
            "--host", HOST, "--port", str(PORT), "-ngl", "99", "-c", "4096",
        ]
        # Windows hides the console window; llama-server loads its DLLs from its own folder.
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        self._close_log()
        try:
            self._log_handle = open(LOCAL_DIR / "server.log", "w", encoding="utf-8", errors="replace")
            self._process = subprocess.Popen(
                command, cwd=str(LOCAL_DIR), stdout=self._log_handle,
                stderr=subprocess.STDOUT, creationflags=flags,
            )
        except OSError as exc:
            self._close_log()
            raise LocalModelError(f"无法启动本地 llama-server：{exc}") from exc

    def _wait_ready(self, process, timeout=90):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if process.poll() is not None:
                detail = self._log_tail()
                self._close_log()
                raise LocalModelError(f"本地 llama-server 启动失败（退出码 {process.returncode}）{detail}")
            if healthy():
                return
            time.sleep(0.4)
        self.stop()
        raise LocalModelError("等待本地 llama-server 启动超时。")

    def _log_tail(self):
        try:
            path = LOCAL_DIR / "server.log"
            if not path.is_file():
                return ""
            text = path.read_text(encoding="utf-8", errors="replace").strip()
            return "：" + text[-240:] if text else ""
        except OSError:
            return ""

    def _close_log(self):
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except OSError:
                pass
            self._log_handle = None

    def stop(self):
        with self._lock:
            process = self._process
            self._process = None
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    try:
                        process.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        pass
            self._close_log()
