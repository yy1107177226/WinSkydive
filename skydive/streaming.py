"""Bounded Chat Completions SSE reader. Only complete numbered records can advance."""
import json
import time

from .transport import BODY_LIMIT


STREAM_PROMPT = """
单步操作和任务结束仍返回一个 JSON 对象。仅以下浏览器连续动作可以改用逐行 JSON，每行是独立指令，不加代码块。
同方向翻页或缩放可重复 2-3 次，keys 只用 ["pagedown"]、["pageup"]、["ctrl","plus"] 或 ["ctrl","minus"]。
地址栏搜索普通关键词按此示例输出，每行末尾换行，seq 从 1 起，total 为实际总数：
{"seq":1,"total":3,"risk":"safe","action":{"type":"key","keys":["ctrl","l"]}}
{"seq":2,"total":3,"risk":"safe","action":{"type":"type","text":"搜索词"}}
{"seq":3,"total":3,"risk":"safe","action":{"type":"key","keys":["enter"]}}
只填不提交时 total 为 2。禁止把点击、网址、表单、敏感操作放入连续指令。不得在连续指令后附加其他内容。
"""


class StreamError(ValueError):
    pass


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise StreamError("指令字段重复")
    return result


class DecisionStream:
    def __init__(self, progress=None, cancelled=None):
        self.progress = progress
        self.cancelled = cancelled
        self.actions = []
        self.total = None
        self.first_ms = None
        self.started = time.monotonic()
        self.pending = ""
        self.single = False

    def _record(self, line):
        if not line.strip():
            return
        try:
            data = json.loads(line, object_pairs_hook=_unique)
        except json.JSONDecodeError:
            if self.actions:
                raise StreamError("连续指令格式错误") from None
            self.single = True  # A pretty-printed single JSON document.
            return
        if not self.actions and isinstance(data, dict) and not ({"seq", "total"} & data.keys()):
            self.single = True
            return
        if (not self.progress or not isinstance(data, dict)
                or set(data) != {"seq", "total", "risk", "action"}
                or data["risk"] != "safe" or not isinstance(data["action"], dict)
                or type(data["seq"]) is not int or type(data["total"]) is not int
                or data["seq"] != len(self.actions) + 1
                or data["total"] not in (2, 3) or data["seq"] > data["total"]
                or self.total not in (None, data["total"])):
            raise StreamError("连续指令不完整、重复或顺序错误")
        self.total = data["total"]
        self.actions.append(data["action"])
        # Hold the final command (including Enter) until the stream is closed.
        if len(self.actions) < self.total:
            self.progress(list(self.actions), self.total)

    def read(self, response):
        pieces = []
        remaining = BODY_LIMIT
        finished = False
        while True:
            line = response.readline(remaining + 1)
            remaining -= len(line)
            if remaining < 0 or not line:
                raise StreamError("响应过大或连接提前结束")
            if self.cancelled and self.cancelled():
                raise StreamError("本次决策已取消")
            line = line.strip()
            if not line or line.startswith((b":", b"event:", b"id:", b"retry:")):
                continue
            if not line.startswith(b"data:"):
                raise StreamError("无效 SSE 事件")
            raw = line[5:].strip()
            if raw == b"[DONE]":
                break
            packet = json.loads(raw)
            if "error" in packet:
                raise StreamError("服务中断")
            choices = packet["choices"]
            if not choices and "usage" in packet:
                continue
            if len(choices) != 1 or finished or choices[0].get("index", 0) != 0:
                raise StreamError("回复有歧义")
            choice = choices[0]
            delta = choice.get("delta", {})
            if choice.get("finish_reason") not in (None, "stop") or any(
                    delta.get(k) for k in ("refusal", "tool_calls", "function_call")):
                raise StreamError("模型未正常完成回复")
            finished = choice.get("finish_reason") == "stop"
            part = delta.get("content") or ""
            if not part:
                continue
            if not isinstance(part, str):
                raise StreamError("无效的流式内容")
            if self.first_ms is None:
                self.first_ms = round((time.monotonic() - self.started) * 1000)
            pieces.append(part)
            if self.progress and not self.single:
                self.pending += part
                while "\n" in self.pending and not self.single:
                    record, self.pending = self.pending.split("\n", 1)
                    self._record(record)
        if not finished:
            raise StreamError("没有收到正常结束标记")
        if self.progress and not self.single:
            self._record(self.pending)
        if not self.actions:
            return "".join(pieces)
        if len(self.actions) != self.total:
            raise StreamError("动作数量不足")
        return json.dumps({"risk": "safe", "actions": self.actions}, ensure_ascii=False)
