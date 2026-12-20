import json
import threading
import time
import unittest
from unittest.mock import patch

from skydive.agent import Agent
from skydive.model import InvalidModelOutput, ModelError, parse_decision


def raw_action(action, risk="safe", risk_reason="", message="", done=False):
    return json.dumps({
        "risk": risk,
        "risk_reason": risk_reason,
        "done": done,
        "message": message,
        "action": action,
    }, ensure_ascii=False)


class ScriptedClient:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.calls = 0

    def decide(self, instruction, history, screenshot):
        self.calls += 1
        if not self.outputs:
            raise AssertionError("client called more times than expected")
        item = self.outputs.pop(0)
        if isinstance(item, Exception):
            raise item
        return parse_decision(item)


class RecordingConfirm:
    def __init__(self, answers=None):
        self.answers = list(answers or [])
        self.requests = []

    def __call__(self, summary):
        self.requests.append(summary)
        return self.answers.pop(0) if self.answers else True


class AgentTests(unittest.TestCase):
    def run_agent(self, outputs, instruction="整理当前内容", stepwise=False, confirm=None, max_steps=15,
                  sleep=lambda _s: None, capture=lambda: b"jpeg"):
        events = []
        client = ScriptedClient(outputs)
        agent = Agent(
            client=client,
            instruction=instruction,
            capture_jpeg=capture,
            on_event=lambda kind, text="", image=None: events.append((kind, text, image)),
            confirm_callback=confirm,
            stepwise=stepwise,
            max_steps=max_steps,
            sleep=sleep,
        )
        with patch("skydive.agent.execute_action", side_effect=lambda action, *a, **k: "OK:" + action["type"]) as execute:
            agent.run()
        return events, execute, agent

    def test_click_then_finish(self):
        outputs = [
            raw_action({"type": "click", "x": 100, "y": 200}, message="打开菜单"),
            raw_action(None, message="已经完成", done=True),
        ]
        events, execute, agent = self.run_agent(outputs)
        self.assertEqual(execute.call_count, 1)
        self.assertEqual(execute.call_args[0][0]["type"], "click")
        self.assertIn("done", [e[0] for e in events])
        self.assertEqual(len(agent.history), 1)
        self.assertEqual(agent.history[0]["result"], "OK:click")
        self.assertEqual(agent.history[0]["decision"]["action"]["x"], 100)

    def test_done_first_does_not_execute(self):
        events, execute, _ = self.run_agent([raw_action(None, done=True, message="无需操作")])
        execute.assert_not_called()
        self.assertTrue(any(kind == "done" and "无需操作" in text for kind, text, _ in events))

    def test_high_risk_denied_stops_without_executing(self):
        confirm = RecordingConfirm([False])
        outputs = [raw_action({"type": "click", "x": 10, "y": 10}, risk="high", risk_reason="将删除文件")]
        events, execute, _ = self.run_agent(outputs, confirm=confirm)
        execute.assert_not_called()
        self.assertEqual(len(confirm.requests), 1)
        self.assertIn("将删除文件", confirm.requests[0])
        self.assertTrue(any(kind == "stopped" for kind, _, _ in events))

    def test_high_risk_allowed_executes(self):
        confirm = RecordingConfirm([True])
        outputs = [
            raw_action({"type": "click", "x": 10, "y": 10}, risk="high", risk_reason="将删除文件"),
            raw_action(None, done=True, message="完成"),
        ]
        events, execute, _ = self.run_agent(outputs, confirm=confirm)
        self.assertEqual(execute.call_count, 1)
        self.assertTrue(any(kind == "done" for kind, _, _ in events))

    def test_stepwise_asks_even_for_safe_actions(self):
        confirm = RecordingConfirm([True])
        outputs = [
            raw_action({"type": "click", "x": 10, "y": 10}),
            raw_action(None, done=True),
        ]
        events, execute, _ = self.run_agent(outputs, stepwise=True, confirm=confirm)
        self.assertEqual(len(confirm.requests), 1)
        self.assertIn("逐步确认", confirm.requests[0])
        self.assertEqual(execute.call_count, 1)

    def test_sensitive_app_asks_without_stepwise(self):
        confirm = RecordingConfirm([False])
        outputs = [raw_action({"type": "click", "x": 10, "y": 10})]
        events, execute, _ = self.run_agent(outputs, instruction="打开邮箱回复一封邮件", confirm=confirm)
        execute.assert_not_called()
        self.assertEqual(len(confirm.requests), 1)

    def test_stop_during_confirmation_prevents_execution(self):
        holder = {}

        def confirm(_summary):
            holder["agent"].stop()
            return True

        events = []
        client = ScriptedClient([raw_action({"type": "click", "x": 10, "y": 10})])
        agent = Agent(client, "整理当前内容", lambda: b"jpeg", lambda k, t="", i=None: events.append((k, t, i)),
                      confirm, stepwise=True, sleep=lambda _s: None)
        holder["agent"] = agent
        with patch("skydive.agent.execute_action") as execute:
            agent.run()
        execute.assert_not_called()
        self.assertTrue(any(kind == "stopped" for kind, _, _ in events))

    def test_cancelled_confirmation_stops(self):
        outputs = [raw_action({"type": "click", "x": 10, "y": 10}, risk="high", risk_reason="原因")]
        events, execute, _ = self.run_agent(outputs, confirm=RecordingConfirm([False]))
        execute.assert_not_called()
        self.assertTrue(any(kind == "stopped" and "取消" in text for kind, text, _ in events))

    def test_blocked_task_never_calls_model_or_screen(self):
        events = []
        captured = []
        client = ScriptedClient([])
        agent = Agent(client, "登录网银并转账", lambda: captured.append(1) or b"jpeg",
                      lambda k, t="", i=None: events.append((k, t, i)), None)
        agent.run()
        self.assertEqual(client.calls, 0)
        self.assertEqual(captured, [])
        self.assertTrue(any(kind == "error" for kind, _, _ in events))

    def test_empty_instruction_errors(self):
        events, execute, _ = self.run_agent([], instruction="   ")
        execute.assert_not_called()
        self.assertTrue(any(kind == "error" for kind, _, _ in events))

    def test_invalid_output_retries_then_succeeds(self):
        outputs = [InvalidModelOutput("bad json"), InvalidModelOutput("bad json"), raw_action(None, done=True, message="好了")]
        events, _, agent = self.run_agent(outputs)
        self.assertTrue(any(kind == "warning" for kind, _, _ in events))
        self.assertTrue(any(kind == "done" for kind, _, _ in events))
        self.assertEqual(len(agent.history), 2)
        self.assertIn("不是合法 JSON", agent.history[0]["result"])

    def test_invalid_output_three_times_fails(self):
        outputs = [InvalidModelOutput("bad")] * 3
        events, execute, _ = self.run_agent(outputs)
        execute.assert_not_called()
        self.assertTrue(any(kind == "error" for kind, _, _ in events))

    def test_invalid_action_parameters_are_retried_without_execution(self):
        outputs = [raw_action({"type": "click", "x": 5000, "y": 0}), raw_action(None, done=True)]
        events, execute, agent = self.run_agent(outputs)
        execute.assert_not_called()
        self.assertTrue(any(kind == "warning" for kind, _, _ in events))
        self.assertIn("参数无效", agent.history[0]["result"])
        self.assertTrue(any(kind == "done" for kind, _, _ in events))

    def test_model_error_ends_run(self):
        events, execute, _ = self.run_agent([ModelError("网络失败")])
        execute.assert_not_called()
        self.assertTrue(any(kind == "error" and "网络失败" in text for kind, text, _ in events))

    def test_max_steps_stops(self):
        outputs = [raw_action({"type": "move", "x": 1, "y": 2})] * 3
        events, execute, _ = self.run_agent(outputs, max_steps=3)
        self.assertEqual(execute.call_count, 3)
        self.assertTrue(any(kind == "limit" and "最大步数 3" in text for kind, text, _ in events))
        self.assertTrue(any(kind == "stopped" and "最大步数" in text for kind, text, _ in events))

    def test_screenshot_failure_errors(self):
        def broken_capture():
            raise OSError("no screen")
        events, execute, _ = self.run_agent([], capture=broken_capture)
        execute.assert_not_called()
        self.assertTrue(any(kind == "error" and "无法捕获屏幕" in text for kind, text, _ in events))

    def test_screenshot_is_emitted_for_preview(self):
        events, _, _ = self.run_agent([raw_action(None, done=True)])
        self.assertTrue(any(kind == "screenshot" and image == b"jpeg" for kind, _, image in events))

    def test_pause_blocks_steps_until_resume(self):
        events = []
        client = ScriptedClient([raw_action(None, done=True, message="完成")])
        agent = Agent(client, "整理当前内容", lambda: b"jpeg",
                      lambda k, t="", i=None: events.append((k, t, i)), None, sleep=lambda _s: None)
        agent.pause()
        self.assertTrue(agent.is_paused())
        thread = threading.Thread(target=agent.run, daemon=True)
        thread.start()
        try:
            time.sleep(0.15)
            self.assertEqual(client.calls, 0)
            self.assertTrue(thread.is_alive())
            agent.resume()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(client.calls, 1)
            self.assertTrue(any(kind == "done" for kind, _, _ in events))
        finally:
            agent.stop()
            thread.join(1)

    def test_stop_unblocks_paused_agent(self):
        events = []
        client = ScriptedClient([raw_action(None, done=True)])
        agent = Agent(client, "整理当前内容", lambda: b"jpeg",
                      lambda k, t="", i=None: events.append((k, t, i)), None, sleep=lambda _s: None)
        agent.pause()
        thread = threading.Thread(target=agent.run, daemon=True)
        thread.start()
        try:
            time.sleep(0.1)
            self.assertTrue(thread.is_alive())
            agent.stop()
            thread.join(2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(client.calls, 0)
            self.assertTrue(any(kind == "stopped" for kind, _, _ in events))
        finally:
            agent.stop()
            thread.join(1)

    def test_pause_interrupts_wait_action(self):
        agent = Agent(ScriptedClient([]), "等待", lambda: b"jpeg", lambda *a: None, None, sleep=time.sleep)
        thread = threading.Thread(target=agent._pause, args=(5,), daemon=True)
        thread.start()
        time.sleep(0.05)
        agent.pause()
        time.sleep(0.15)
        self.assertTrue(thread.is_alive())
        agent.stop()
        thread.join(1)
        self.assertFalse(thread.is_alive())


if __name__ == "__main__":
    unittest.main()
