import queue
import re
import threading
import time
from types import SimpleNamespace

from .navigation import navigate
from .live import click_target, shortcut
from .realtime import Frames, Targets
from .sequences import checked_plan, checked_prefix, local_lead, local_plan, plain_query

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
        self.outcome = None
        self.clarification = None
        self.token = StopToken()
        self._stream_failed = None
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
        if kind == "done":
            self.outcome = text
        self.on_event(kind, text, image)

    def _confirm(self, summary):
        if self.confirm_callback is None:
            return False
        return bool(self.confirm_callback(summary))

    def _decide(self, screenshot, controls=None, progress=None):
        """Take a history snapshot and never let a late reply reach the actuator."""
        if not _REQUESTS.acquire(blocking=False):
            raise ModelError("先前的网络请求仍在结束，请稍后重试。")
        out = queue.Queue(maxsize=4)  # at most two previews and the final reply
        generation = self._generation
        failed = threading.Event()
        self._stream_failed = failed if progress else None
        history = list(self.history)
        def request():
            try:
                if not self.token.is_set():
                    kwargs = {} if controls is None else {"controls":controls}
                    if getattr(self.client, "streaming", False) is True:
                        kwargs["cancelled"] = lambda: self.token.is_set() or generation != self._generation
                        if progress:
                            kwargs["progress"] = lambda prefix, count: out.put_nowait((None, (prefix, count)))
                    response = self.client.decide(self.instruction, history, screenshot, **kwargs)
                    out.put((True, response))
            except Exception as exc:
                failed.set()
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
            if ok is None:
                if not failed.is_set() and generation == self._generation:
                    progress(*item)
                continue
            if ok:
                return item
            raise item
        raise Cancelled

    def _checkpoint(self):
        if (self.token.is_set() or self.is_paused() or
                (self._stream_failed and self._stream_failed.is_set()) or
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

    def _execute_plan(self, actions, snapshot, screenshot, generation, *, local=False, offset=0, total=None):
        """Run a prevalidated plan against one window and one browser document."""
        if snapshot is None or not snapshot.tab:
            raise RuntimeError("未能识别标签页，已取消连续操作。")
        self._action_generation = generation
        results = []
        for index in range(offset, len(actions)):
            action = actions[index]
            self._checkpoint()
            if action["type"] == "type":
                if not self.browser.matches_search(snapshot, None):
                    raise RuntimeError("未能核实地址栏焦点，已停止输入。")
            elif action["keys"] in (["enter"], ["return"]):
                if not self.browser.matches_search(snapshot, actions[index-1]["text"]):
                    raise RuntimeError("地址栏或搜索词已变化，未按回车。")
            elif index or not local:
                fresh = self.browser.page()
                if (fresh.tab, fresh.document) != (snapshot.tab, snapshot.document):
                    raise RuntimeError("网页已变化，已停止连续操作。")
            if self.preflight:
                self.preflight(action, screenshot)
            self.browser.check_point(self._snapshot_context, action)
            self._checkpoint()
            summary = execute_action(action, self.instruction, False, None,
                                     sleep=self._pause, checkpoint=self._checkpoint)
            if self.token.is_set():
                raise Cancelled
            results.append(summary)
            self._emit("action", f"连续操作 {index+1}/{total or len(actions)}：{_describe(action)}")
        return "；".join(results)

    def _wait_for_search_navigation(self):
        # After Enter, the same tab normally changes title. Avoid starting a
        # model request on the suggestion popup or racing the new document.
        for _ in range(20):
            if self.token.wait(.03) or self._generation != self._action_generation:
                raise Cancelled
            ctx = self.context()
            if ctx[:4] != self._snapshot_context[:4]:
                raise Cancelled
            if ctx != self._snapshot_context:
                break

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
        if (self.browser and self.context and not self.stepwise
                and not getattr(self.client, "controls_only", False)):
            plan = local_plan(self.instruction)
            if plan:
                if self.max_steps < len(plan):
                    self._emit("stopped", f"连续操作需要 {len(plan)} 步，已超出最大步数。")
                    return
                self._wait_if_paused()
                generation = self._generation
                self._snapshot_context = self.context()
                self._checkpoint()
                snapshot = self.browser.page()
                self._execute_plan(plan, snapshot, None, generation, local=True)
                message = "已向当前浏览器提交搜索" if plan[1]["type"] == "type" else "已执行连续按键"
                self._emit("done", message + "，未调用模型。")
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
        pending_search = None
        after_search = False
        step = 0
        # Plan the deterministic part locally, then show the result to the planner.
        if (self.realtime and self.browser and not self.stepwise and not self.client.controls_only
                and getattr(self.client, "browser_plans", False) is True):
            lead = local_lead(self.instruction)
            if lead and len(lead) < self.max_steps:
                self._snapshot_context = self.context()
                generation = self._generation
                snapshot = self.browser.page()
                self._emit("status", "本机先执行明确的浏览器操作，再交给模型分析新画面。")
                summary = self._execute_plan(lead, snapshot, None, generation, local=True)
                step = len(lead)
                self.history.append({"decision": {"risk":"safe", "actions":lead}, "result":summary})
                if lead[-1].get("keys") == ["enter"]:
                    after_search = True
                    self._wait_for_search_navigation()
        if self.realtime:
            self.frames = Frames(self)
        while step < self.max_steps:
            step += 1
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
                if after_search:
                    if (not targets or targets.snapshot is None or not targets.snapshot.tab
                            or targets.snapshot.tab != self.browser.tab):
                        raise RuntimeError("无法核对搜索后的标签页，已停止操作。")
                    after_search = False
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
            self._emit("screenshot", f"第 {step} 步：画面和控件 {round((captured-started)*1000)} ms", screenshot)
            self._emit("status", f"第 {step} 步：正在请求模型分析屏幕…")

            try:
                if self.frames and self.client.controls_only and not controls:
                    self._emit("error", "未识别到可用控件，请关闭“仅发控件”并使用视觉模型。")
                    return
                streamed, summaries = [], []
                def advance(prefix, total):
                    if step + total - 1 > self.max_steps or len(prefix) != len(streamed) + 1:
                        raise ModelError("连续操作超出剩余步数或顺序错误，已停止。")
                    try:
                        actions = checked_prefix(self.instruction, prefix)
                    except ValueError as exc:
                        raise ModelError("流式动作未通过本机检查，已停止。") from exc
                    if (actions[:-1] != streamed or (previous and previous[0] == screenshot)):
                        raise ModelError("画面未变化或动作重复，已停止。")
                    summaries.append(self._execute_plan(actions, targets.snapshot, screenshot,
                        generation, offset=len(streamed), total=total))
                    streamed.append(actions[-1])
                early = self.browser and targets and not self.stepwise and not self.client.controls_only
                result = self._decide(screenshot, controls, advance if early else None)
                if streamed and (not result.actions or generation != self._generation):
                    raise Cancelled
                timing = getattr(self.client, "phase_times", "")
                suffix = f" · {timing}" if isinstance(timing, str) and timing else ""
                self._emit("status", f"第 {step} 步：模型 {round((self.now()-captured)*1000)} ms{suffix}")
                if self.is_paused() or generation != self._generation:
                    continue
            except Cancelled:
                raise
            except InvalidModelOutput as exc:
                if streamed:
                    self._emit("error", "流式回复无效，已停止剩余操作。")
                    return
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
                    if (result.risk == "safe" and getattr(result, "handoff", False)
                            and result.message.rstrip().endswith(("？", "?"))
                            and not re.search(r"无法|未能|失败|请手动|请登录|请确认", result.message)):
                        self.clarification = result.message
                    self._emit("stopped", result.message or "需要用户接手。")
                else:
                    self._emit("done", "模型反馈（未独立核验）：" + (result.message or "任务结束。"))
                return

            self._wait_if_paused()
            if self.token.is_set():
                self._emit("stopped", "任务已停止。")
                return

            plan = None
            try:
                if result.actions is not None:
                    if (not self.browser or not targets or self.stepwise or self.client.controls_only
                            or result.risk != "safe" or result.handoff):
                        raise ValueError("当前模式仅支持单步操作")
                    plan = checked_plan(self.instruction, result.actions)
                    if streamed and plan[:-1] != streamed:
                        raise ValueError("流式动作前后不一致")
                else:
                    raw, row = targets.resolve(result.action, controls) if targets else (result.action, None)
                    action = validate_action(raw)
                    if (self.frames and self.client.controls_only and not row and
                            action["type"] not in {"wait", "finish"}):
                        raise ValueError("控件模式禁止猜测坐标和键盘输入")
                    description = ("单击控件 " + row["name"]) if row else _describe(action)
            except ValueError as exc:
                if streamed:
                    self._emit("error", "连续操作校验失败，已停止剩余动作。")
                    return
                self._emit("warning", f"模型给出的动作无效，正在重试：{exc}")
                self.history.append({
                    "decision": _raw_decision(result),
                    "result": f"动作参数无效：{exc}。请改用单个 action，不要返回 actions。",
                })
                continue

            if plan:
                if step + len(plan) - 1 > self.max_steps:
                    self._emit("stopped", "剩余步数不足，未执行连续操作。")
                    return
                if previous == (screenshot, plan):
                    self._emit("stopped", "画面未变化，已阻止重复连续操作。")
                    return
                pending_search = None
                previous = screenshot, plan
                summaries.append(self._execute_plan(plan, targets.snapshot, screenshot, generation,
                                                    offset=len(streamed)))
                summary = "；".join(summaries)
                step += len(plan) - 1
                self.history.append({"decision": _raw_decision(result), "result": summary})
                self.history = self.history[-6:]
                if step < self.max_steps and plan[-1].get("keys") in (["enter"], ["return"]):
                    after_search = True
                    self._wait_for_search_navigation()
                self.frames.acted()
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
            verified_search = False
            if (pending_search and generation == pending_search[0] and self.browser and targets
                    and action["type"] == "key" and action["keys"] in (["enter"], ["return"])
                    and result.risk == "safe" and not self.stepwise):
                verified_search = self.browser.matches_search(targets.snapshot, pending_search[1])
            pending_search = None
            confirm, reason = requires_confirmation(policy_text, self.stepwise, result,
                                                    verified_search=verified_search)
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
            # matches_search already checked the tab and document alongside
            # focus. An intervening manual approval needs a fresh snapshot.
            if row or (self.browser and targets and action["type"] not in {"wait", "finish"}
                       and (confirm or not verified_search)):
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
            # Only a successful, low-risk type in this task can authorize the
            # very next bare Enter. Exclude URLs, protocols and command syntax.
            if (self.browser and not confirm and result.risk == "safe" and action["type"] == "type"
                    and plain_query(action["text"])):
                pending_search = generation, action["text"]
            self.history.append({"decision": _raw_decision(result), "result": summary})
            self.history = self.history[-6:]
            if self.frames:
                if verified_search and step < self.max_steps:
                    after_search = True
                    self._wait_for_search_navigation()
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
        **({"actions": result.actions} if result.actions is not None else {"action": result.action}),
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
