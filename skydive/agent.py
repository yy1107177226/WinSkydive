import queue
import re
import threading
import time
from types import SimpleNamespace

from .navigation import navigate
from .live import click_target, shortcut
from .realtime import Frames, Targets

from .desktop import (
    execute_action,
    execute_launch,
    minimize_target,
    is_blocked_task,
    requires_confirmation,
    validate_action,
)
from .model import InvalidModelOutput, ModelError


# Bound stale transports even when the HTTP library cannot cancel a socket read.
_REQUESTS = threading.BoundedSemaphore(2)


class Cancelled(Exception):
    pass


class StopToken:
    def __init__(self):
        self.event = threading.Event()

    def stop(self):
        self.event.set()

    def is_set(self):
        return self.event.is_set()

    def wait(self, seconds):
        return self.event.wait(seconds)


class Agent:
    def __init__(self, client, instruction, capture_jpeg, on_event, confirm_callback,
                 stepwise=False, max_steps=15, sleep=time.sleep, now=time.monotonic,
                 context=None, preflight=None, realtime=False, browser=None):
        self.realtime, self.browser = realtime, browser
        self.frames = None
        self.context = context
        self.preflight = preflight
        self._generation = 0
        self._action_generation = None
        self.authorize_model = None
        self.client = client
        self.instruction = (instruction or "").strip()
        self.capture_jpeg = capture_jpeg
        self.on_event = on_event
        self.confirm_callback = confirm_callback
        self.stepwise = stepwise
        self.max_steps = max_steps
        self.sleep = sleep
        self.now = now
        self.history = []
        self.token = StopToken()
        self._resume_event = threading.Event()
        self._resume_event.set()

    def stop(self):
        self.token.stop()
        self._resume_event.set()

    def pause(self):
        if not self.token.is_set():
            self._generation += 1
            self._resume_event.clear()

    def resume(self):
        self._resume_event.set()

    def is_paused(self):
        return not self._resume_event.is_set()

    def _wait_if_paused(self):
        while not self._resume_event.is_set() and not self.token.is_set():
            self._resume_event.wait(0.05)

    def _emit(self, kind, text="", image=None):
        self.on_event(kind, text, image)

    def _confirm(self, summary):
        if self.confirm_callback is None:
            return False
        return bool(self.confirm_callback(summary))

    def _decide(self, screenshot, controls=None):
        """Take a history snapshot and never let a late reply reach the actuator."""
        if not _REQUESTS.acquire(blocking=False):
            raise ModelError("先前的网络请求仍在结束，请稍后重试。")
        out = queue.Queue(maxsize=1)
        history = list(self.history)
        def request():
            try:
                if not self.token.is_set():
                    kwargs = {} if controls is None else {"controls":controls}
                    response = self.client.decide(self.instruction, history, screenshot, **kwargs)
                    out.put((True, response))
            except Exception as exc:
                out.put((False, exc))
            finally:
                _REQUESTS.release()
        threading.Thread(target=request, daemon=True).start()
        deadline = time.monotonic() + 35
        while not self.token.is_set():
            if time.monotonic() > deadline:
                raise ModelError("等待模型超过 35 秒，已丢弃本次操作。")
            try:
                ok, item = out.get(timeout=0.025)
            except queue.Empty:
                continue
            if self.token.is_set():
                break
            if ok:
                return item
            raise item
        raise Cancelled

    def _checkpoint(self):
        if (self.token.is_set() or self.is_paused() or
                self._action_generation is not None and self._generation != self._action_generation):
            raise Cancelled
        if self.context and self.context() != self._snapshot_context:
            raise Cancelled

    def _local(self, action):
        self._wait_if_paused()
        self._snapshot_context = self.context() if self.context else None
        self._action_generation = self._generation
        if self.browser and action["type"] == "scroll":
            action = self.browser.scroll_center(self._snapshot_context, action)
        self._checkpoint()
        if action["type"] == "minimize":
            minimize_target(self._snapshot_context)
            self._emit("done", "已向当前窗口发送最小化请求。")
            return
        if action["type"] == "navigate":
            self._emit("status", "已请求默认浏览器打开网址，正在核对页面地址…")
            if navigate(action["url"], self.token):
                self._emit("done", "已核对浏览器当前页面地址。")
            elif self.token.is_set():
                raise Cancelled
            else:
                self._emit("stopped", "已请求打开网址，未能核实页面地址，请查看浏览器。")
            return
        if action["type"] == "launch":
            summary = execute_launch(action)
            self._emit("action", "本机：" + summary)
            self._emit("done", "本机操作完成，未调用模型。")
            return
        confirm, reason = requires_confirmation(self.instruction, self.stepwise,
            SimpleNamespace(action=action, risk="safe", risk_reason=""))
        if confirm and not self._confirm(reason + "\n" + _describe(action)):
            raise Cancelled
        self._checkpoint()
        if self.preflight:
            self.preflight(action, None)
        if self.browser:
            self.browser.check_point(self._snapshot_context, action)
        self._checkpoint()
        summary = execute_action(action, self.instruction, self.stepwise, None,
                                 sleep=self._pause, checkpoint=self._checkpoint)
        self._emit("action", "本机：" + summary)
        self._emit("done", "本机操作完成，未调用模型。")

    def _local_click(self, target_name):
        if not self.context:
            return False
        self._wait_if_paused()
        self._snapshot_context = self.context()
        self._action_generation = self._generation
        targets = Targets(self._snapshot_context, self.browser)
        try:
            offered = targets.public(lambda: self.token.is_set())
        except Exception:
            return False
        wanted = target_name.strip().casefold()
        clickable = {"Button", "Hyperlink", "CheckBox", "MenuItem", "TabItem", "RadioButton"}
        rows = [(key, row) for key, row in targets.items.items()
                if key in offered and row["role"] in clickable and row["name"].strip().casefold() == wanted]
        if len(rows) != 1:
            return False
        key, row = rows[0]
        raw, row = targets.resolve({"type": "click", "target": key}, offered)
        action = validate_action(raw)
        confirm, reason = requires_confirmation(self.instruction + " " + row["name"],
            self.stepwise, SimpleNamespace(action=action, risk="safe", risk_reason=""))
        if confirm and not self._confirm(reason + "\n单击控件 " + row["name"]):
            raise Cancelled
        self._checkpoint()
        targets.verify(row)
        if self.preflight:
            self.preflight(action, None)
        if self.browser:
            self.browser.check_point(self._snapshot_context, action)
        self._checkpoint()
        summary = execute_action(action, self.instruction, self.stepwise, None,
                                 sleep=self._pause, checkpoint=self._checkpoint)
        self._emit("action", "本机：" + summary)
        self._emit("done", "本机操作完成，未调用模型。")
        return True

    def run(self):
        try:
            self._run()
        except Cancelled:
            self._emit("stopped", "已停止或前台窗口发生变化，未继续操作。")
        except Exception as exc:
            self._emit("error", f"任务已中止：{exc}")
        finally:
            if self.frames:
                self.frames.closed.set()
                self.frames.wake.set()

    def _run(self):
        if not self.instruction:
            self._emit("error", "请输入任务指令。")
            return
        if is_blocked_task(self.instruction):
            self._emit("error", "出于安全考虑，密码、验证码、支付或直接网银类任务不会自动执行，请自行操作。")
            return
        direct = shortcut(self.instruction)
        if direct:
            self._local(direct)
            return
        target_name = click_target(self.instruction)
        if target_name and self._local_click(target_name):
            return
        if self.client is None:
            self._emit("error", "未找到唯一的同名可点击控件，且模型客户端未配置。" if target_name
                       else "模型客户端未配置。")
            return

        if self.authorize_model and not self.authorize_model():
            return
        pinned = self.context()[:2] if self.realtime and self.context else None
        invalid_streak = 0
        previous = None
        if self.realtime:
            self.frames = Frames(self)
        for step in range(1, self.max_steps + 1):
            self._wait_if_paused()
            if self.token.is_set():
                self._emit("stopped", "任务已停止。")
                return
            try:
                self._action_generation = None
                generation = self._generation
                self._snapshot_context = self.context() if self.context else None
                if pinned and self._snapshot_context[:2] != pinned:
                    raise Cancelled
                started = self.now()
                targets = Targets(self._snapshot_context, self.browser) if self.frames else None
                screenshot = (self.frames.next(self._snapshot_context, generation)
                              if self.frames else self.capture_jpeg())
                if self.frames and self.frames.current_ctx and self.frames.current_ctx != self._snapshot_context:
                    raise Cancelled
                controls = targets.public(lambda: self.token.is_set() or generation != self._generation) if targets else None
                captured = self.now()
            except Cancelled:
                raise
            except Exception as exc:
                self._emit("error", f"无法捕获屏幕：{exc}")
                return
            if self.token.is_set():
                raise Cancelled
            if self.is_paused() or generation != self._generation:
                continue
            if self.context and self.context() != self._snapshot_context:
                raise Cancelled
            self._emit("screenshot", f"第 {step} 步：截图 {round((captured-started)*1000)} ms", screenshot)
            self._emit("status", f"第 {step} 步：正在请求模型分析屏幕…")

            try:
                if self.frames and self.client.controls_only and not controls:
                    self._emit("error", "未识别到可用控件，请关闭“仅发控件”并使用视觉模型。")
                    return
                result = self._decide(screenshot, controls)
                self._emit("status", f"第 {step} 步：模型 {round((self.now()-captured)*1000)} ms")
                if self.is_paused() or generation != self._generation:
                    continue
            except Cancelled:
                raise
            except InvalidModelOutput as exc:
                invalid_streak += 1
                if invalid_streak >= 3:
                    self._emit("error", f"模型连续返回无效结果：{exc}")
                    return
                self._emit("warning", f"模型返回无效结果，正在重试：{exc}")
                self.history.append({
                    "decision": {"error": "invalid output"},
                    "result": "上次返回不是合法 JSON，请严格按格式重新返回一个 JSON 对象。",
                })
                continue
            except ModelError as exc:
                self._emit("error", str(exc))
                return
            except Exception as exc:
                self._emit("error", f"模型请求失败：{exc}")
                return
            invalid_streak = 0
            if self.token.is_set():
                self._emit("stopped", "任务已停止。")
                return

            if generation != self._generation:
                continue
            if self.browser:
                self._checkpoint()
            if result.message:
                self._emit("assistant", result.message)

            if result.done or (result.action or {}).get("type") == "finish":
                result.message = result.message or (result.action or {}).get("message", "")
                if getattr(result, "handoff", False) or re.search(
                        r"无法|未能|失败|需要你|请您|请手动|请先|请提供|请打开|请登录|请确认", result.message or ""):
                    self._emit("stopped", result.message or "需要用户接手。")
                else:
                    self._emit("done", "模型反馈（未独立核验）：" + (result.message or "任务结束。"))
                return

            self._wait_if_paused()
            if self.token.is_set():
                self._emit("stopped", "任务已停止。")
                return

            try:
                raw, row = targets.resolve(result.action, controls) if targets else (result.action, None)
                action = validate_action(raw)
                if (self.frames and self.client.controls_only and not row and
                        action["type"] not in {"wait", "finish"}):
                    raise ValueError("控件模式禁止猜测坐标和键盘输入")
                description = ("单击控件 " + row["name"]) if row else _describe(action)
            except ValueError as exc:
                self._emit("warning", f"模型给出的动作无效，正在重试：{exc}")
                self.history.append({
                    "decision": _raw_decision(result),
                    "result": f"动作参数无效：{exc}。请重新返回合法动作。",
                })
                continue

            signature = (screenshot, result.action if row else action)
            if action["type"] in {"click", "key", "type"} and previous == signature:
                self._emit("stopped", "画面未变化，已阻止重复点击或输入。请核对目标。")
                return
            if generation != self._generation:
                continue
            if not row:
                result.action = action
            policy_text = self.instruction + (" " + row["name"] if row else "")
            confirm, reason = requires_confirmation(policy_text, self.stepwise, result)
            if confirm:
                if not self._confirm(f"{reason}\n\n即将执行：{description}"):
                    self._emit("stopped", "用户取消了该操作，任务停止。")
                    return

            self._wait_if_paused()
            if self.token.is_set():
                self._emit("stopped", "任务已停止。")
                return

            if generation != self._generation:
                continue
            self._checkpoint()
            if row or (self.browser and targets and action["type"] not in {"wait", "finish"}):
                targets.verify(row)
            if self.preflight:
                self.preflight(action, screenshot)
            if self.browser:
                self.browser.check_point(self._snapshot_context, action)
            self._checkpoint()
            if generation != self._generation:
                continue
            self._action_generation = generation
            previous = signature
            try:
                summary = execute_action(action, self.instruction, self.stepwise, None,
                                         sleep=self._pause, checkpoint=self._checkpoint)
                if self.token.is_set():
                    raise Cancelled
            except Cancelled:
                raise
            except Exception as exc:
                self._emit("error", f"执行动作失败：{exc}")
                return

            self._emit("action", "执行：" + description)
            self.history.append({"decision": _raw_decision(result), "result": summary})
            self.history = self.history[-6:]
            if self.frames:
                self.frames.acted()
            elif self.sleep is time.sleep:
                self._interruptible_wait(0 if action["type"] == "wait" else 0.18)
            else:
                self.sleep(0.05)

        self._emit("limit", f"已达到最大步数 {self.max_steps}，任务已自动停止。")
        self._emit("stopped", f"已达到最大步数 {self.max_steps}，任务停止。")

    def _pause(self, seconds):
        if self.sleep is not time.sleep:
            self.sleep(seconds)
            return
        remaining = seconds
        while remaining > 0 and not self.token.is_set():
            self._wait_if_paused()
            if self.token.is_set():
                return
            started = self.now()
            if self.token.wait(min(0.05, remaining)):
                return
            if self._resume_event.is_set():
                remaining -= self.now() - started

    def _interruptible_wait(self, seconds):
        end = self.now() + seconds
        while self.now() < end:
            if self.token.wait(min(0.05, max(0.0, end - self.now()))):
                return


def _raw_decision(result):
    return {
        "risk": result.risk,
        "risk_reason": result.risk_reason,
        "done": result.done,
        "message": result.message,
        "action": result.action,
    }


def _describe(action):
    kind = action["type"]
    if kind == "click":
        button = {"left": "左键", "right": "右键", "middle": "中键"}[action["button"]]
        return f"{button}点击 ({int(action['x'])},{int(action['y'])})" + (" ×2" if action["clicks"] == 2 else "")
    if kind == "move":
        return f"移动鼠标到 ({int(action['x'])},{int(action['y'])})"
    if kind == "scroll":
        return f"在 ({int(action['x'])},{int(action['y'])}) 向{action['direction']}滚动 {action['amount']} 格"
    if kind == "type":
        text = action["text"].replace("\n", "\\n")
        return f"输入文字：{text[:80]}" + ("…" if len(text) > 80 else "")
    if kind == "key":
        return "按键：" + "+".join(action["keys"])
    if kind == "wait":
        return f"等待 {action['seconds']:.1f} 秒"
    if kind == "finish":
        return "结束任务：" + action.get("message", "")
    return str(action)
