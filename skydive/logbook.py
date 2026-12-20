import os
import re
import time
from pathlib import Path

from .config import config_dir

MAX_LOG_BYTES = 2 * 1024 * 1024
DEFAULT_TAIL_LINES = 300

_ENTRY_PATTERN = re.compile(r"^\[(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})\] \[([a-z_]+)\] (.*)$")


def log_dir():
    return config_dir() / "logs"


def log_path():
    return log_dir() / "skydive.log"


def _backup_path(path):
    return path.with_name(path.name + ".1")


def _single_line(text):
    return str(text).replace("\r\n", "\\n").replace("\r", "\\n").replace("\n", "\\n")


def append_log(tag, message, timestamp=None):
    path = log_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        if path.exists() and path.stat().st_size >= MAX_LOG_BYTES:
            os.replace(path, _backup_path(path))
    except OSError:
        pass
    stamp = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(timestamp))
    safe_tag = tag if isinstance(tag, str) and tag else "system"
    line = f"[{stamp}] [{safe_tag}] {_single_line(message)}\n"
    with path.open("a", encoding="utf-8") as handle:
        handle.write(line)


def parse_line(line):
    match = _ENTRY_PATTERN.match(line)
    if not match:
        return "system", line
    stamp, tag, message = match.groups()
    return tag, f"[{stamp}] {message}"


def read_recent_entries(limit=DEFAULT_TAIL_LINES, path=None):
    path = Path(path) if path else log_path()
    files = []
    backup = _backup_path(path)
    if backup.exists():
        files.append(backup)
    if path.exists():
        files.append(path)
    lines = []
    for item in files:
        try:
            lines.extend(item.read_text(encoding="utf-8", errors="replace").splitlines())
        except OSError:
            continue
    if limit > 0:
        lines = lines[-limit:]
    return [parse_line(line) for line in lines]
