"""Small, in-memory text summaries shared by ordinary voice and typed tasks."""

import json
import re
from collections import deque

from .desktop import is_blocked_task, is_sensitive_app, needs_sensitive_policy


MAX_TURNS = 8
MAX_CHARS = 1800
NEW_SESSION = {"新建会话", "新对话", "开启新会话"}
FOLLOW_UP = {"继续", "继续吧", "继续任务", "换一个", "再换一个", "刚才那个", "刚刚那个"}

# Inspect the entire turn before shortening it. Never extract text from frames,
# UI trees, typed action payloads or the clipboard to build a summary.
_PRIVATE = re.compile(
    r"密钥|秘钥|令牌|助记词|验证码|身份证|银行卡|手机号|口令|密码|"
    r"api[ _-]?key|access[ _-]?token|authorization|bearer\s|cookie\s*[:=]|"
    r"(?:token|secret|password|passwd)\s*[:=]|sk-[a-z0-9_-]{8,}|"
    r"[a-z0-9_/-]{32,}|[\w.+-]{1,128}@[\w.-]+\.\w+|(?<!\d)\d{11,}(?!\d)|"
    r"https?://\S*[?#@]", re.I,
)
_TRANSIENT = re.compile(
    r"(?<![a-z0-9])U\d+(?![a-z0-9])|(?<![a-z0-9])[xy][\"']?\s*[:=]\s*\d+|"
    r"[（(]\s*\d+\s*[,，]\s*\d+\s*[）)]", re.I,
)


def can_remember(text):
    return bool(text and len(text) <= 8192 and text.strip() and not (
        is_blocked_task(text) or is_sensitive_app(text) or needs_sensitive_policy(text)
        or _PRIVATE.search(text)
    ))


def _shorten(text, limit):
    text = " ".join(_TRANSIENT.sub("…", text).split())
    if len(text) <= limit:
        return text
    tail = limit // 3
    return text[:limit - tail - 1] + "…" + text[-tail:]


class Conversation:
    """Only the Tk thread mutates this buffer. Workers receive a frozen string."""

    def __init__(self):
        self._turns = deque(maxlen=MAX_TURNS)
        self.question = ""

    def __len__(self):
        return len(self._turns)

    def remember(self, instruction, outcome, *, question=False):
        self.question = ""
        if not can_remember(instruction) or not can_remember(outcome):
            return
        if question:
            self.question = _shorten(outcome, 17)
            outcome = "待用户补充：" + outcome
        self._turns.append((_shorten(instruction, 180), _shorten(outcome, 360)))

    def context(self):
        """Prefer recent details and compact older turns without a model call."""
        rows, remaining = [], MAX_CHARS - 2
        for age, (task, outcome) in enumerate(reversed(self._turns)):
            if age >= 2:
                task, outcome = _shorten(task, 56), _shorten(outcome, 88)
            row = json.dumps({"任务": task, "反馈": outcome}, ensure_ascii=False,
                             separators=(",", ":"))
            cost = len(row) + int(bool(rows))
            if cost > remaining:
                break
            rows.append(row)
            remaining -= cost
        return "[" + ",".join(reversed(rows)) + "]" if rows else ""
