"""Local navigation for explicit public HTTPS destinations only."""
import os
import re
import subprocess
from pathlib import Path
from urllib.parse import urlsplit

from .browser import Browser
from .desktop import foreground

SITES = {"chatgpt":"chatgpt.com", "openai":"openai.com", "github":"github.com",
         "百度":"www.baidu.com", "谷歌":"www.google.com", "deepseek":"www.deepseek.com"}


def destination(text):
    match = re.fullmatch(r"(?:请)?(?:帮我)?(?:打开|访问|进入|前往)\s*(.+)", text.strip())
    if not match:
        return None
    raw = match[1].strip()
    name = re.sub(r"(?:的)?(?:官方网站|官网|网站|首页)$", "", re.sub(r"\s+", "",raw.lower()))
    if name in SITES:
        return "https://" + SITES[name] + "/"
    if not re.fullmatch(r"(?:https://)?(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}(?:/[a-z0-9._~/-]*)?", raw, re.I):
        return None
    url = raw if raw.lower().startswith("https://") else "https://" + raw
    if urlsplit(url).hostname.endswith((".local",".internal",".exe",".lnk",".bat",".cmd",".ps1")):
        return None
    return url


def matches(expected, actual):
    try:
        a, b = urlsplit(expected), urlsplit(actual)
        return (b.scheme == "https" and b.hostname == a.hostname and b.port in (None,443)
                and b.username is None and (a.path.rstrip("/") == b.path.rstrip("/")))
    except ValueError:
        return False


def current_url():
    browser = Browser.current()
    if not browser:
        return ""
    exe = Path(__file__).resolve().parents[1] / ".venv/controls.exe"
    try:
        result = subprocess.run([exe,str(browser.owner[0]),"url"],capture_output=True,
            timeout=1,check=True,creationflags=subprocess.CREATE_NO_WINDOW)
        if foreground() == browser.owner:
            return result.stdout.decode("utf8").strip()
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass
    return ""


def navigate(url, token):
    if token.is_set():
        return False
    os.startfile(url)
    # Navigation is dispatched once. Never type into an unverified window.
    for _ in range(9):
        if token.wait(0.35):
            return False
        if matches(url, current_url()):
            return not token.is_set()
    return False
