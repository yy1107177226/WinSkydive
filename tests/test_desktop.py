import queue
import sys
import unittest

from skydive.desktop import (
    IS_WINDOWS,
    StopHotkey,
    STOP_HOTKEY_ID,
    WM_HOTKEY,
    is_blocked_task,
    is_sensitive_app,
    needs_sensitive_policy,
    normalized_to_pixel,
    requires_confirmation,
    risk_reasons,
    validate_action,
)
from skydive.model import ModelResult


def decision(action=None, risk="safe", risk_reason="", done=False):
    return ModelResult(risk, risk_reason, done, "", action, "")


class CoordinateTests(unittest.TestCase):
    def test_corners_and_center(self):
        self.assertEqual(normalized_to_pixel(0, 0, 1920, 1080), (0, 0))
        self.assertEqual(normalized_to_pixel(1000, 1000, 1920, 1080), (1919, 1079))
        self.assertEqual(normalized_to_pixel(500, 500, 1920, 1080), (960, 540))
        self.assertEqual(normalized_to_pixel(500, 500, 1, 1), (0, 0))

    def test_composition_monitor_offsets(self):
        self.assertEqual(normalized_to_pixel(0, 0, 800, 600, left=-800, top=100), (-800, 100))

    def test_invalid_dimensions(self):
        with self.assertRaises(ValueError):
            normalized_to_pixel(500, 500, 0, 0)


class ActionValidationTests(unittest.TestCase):
    def test_valid_actions_are_normalized(self):
        self.assertEqual(validate_action({"type": "click", "x": 1.2, "y": 2.8})["x"], 1.2)
        self.assertEqual(validate_action({"type": "click", "x": 1, "y": 2})["button"], "left")
        self.assertEqual(validate_action({"type": "scroll", "x": 1, "y": 2, "direction": "up", "amount": 10})["amount"], 10)
        self.assertEqual(validate_action({"type": "wait", "seconds": 99})["seconds"], 10.0)
        self.assertEqual(validate_action({"type": "key", "keys": ["Ctrl", "S"]})["keys"], ["ctrl", "s"])
        self.assertEqual(validate_action({"type": "finish", "message": "ok"})["message"], "ok")
        self.assertEqual(validate_action({"type": "type", "text": "a\nb"})["text"], "a\nb")

    def test_rejects_malformed_actions(self):
        bad = [
            {"type": "click", "x": -1, "y": 5},
            {"type": "click", "x": 1001, "y": 5},
            {"type": "click", "x": True, "y": 5},
            {"type": "click", "x": 5, "y": 5, "button": "back"},
            {"type": "click", "x": 5, "y": 5, "clicks": 3},
            {"type": "scroll", "x": 5, "y": 5, "direction": "left", "amount": 1},
            {"type": "scroll", "x": 5, "y": 5, "direction": "up", "amount": 11},
            {"type": "scroll", "x": 5, "y": 5, "direction": "up", "amount": True},
            {"type": "type", "text": ""},
            {"type": "type", "text": "a\x00b"},
            {"type": "type", "text": "x" * 10001},
            {"type": "key", "keys": []},
            {"type": "key", "keys": ["ctrl", "shift", "alt", "tab", "enter"]},
            {"type": "wait", "seconds": 0},
            {"type": "wait", "seconds": float("nan")},
            {"type": "finish", "message": 3},
            {"type": "shell", "command": "whoami"},
            {"type": 3},
            None,
        ]
        for action in bad:
            with self.subTest(action=action):
                with self.assertRaises(ValueError):
                    validate_action(action)


class RiskTests(unittest.TestCase):
    def test_normal_task_needs_no_confirmation(self):
        action = validate_action({"type": "click", "x": 100, "y": 100})
        should_confirm, reason = requires_confirmation("在记事本里输入今天的计划", False, decision(action))
        self.assertFalse(should_confirm)
        self.assertEqual(reason, "")

    def test_stepwise_always_confirms(self):
        action = validate_action({"type": "click", "x": 100, "y": 100})
        should_confirm, reason = requires_confirmation("打开记事本", True, decision(action))
        self.assertTrue(should_confirm)
        self.assertIn("逐步确认", reason)

    def test_model_high_risk_confirms(self):
        action = validate_action({"type": "click", "x": 100, "y": 100})
        result = decision(action, risk="high", risk_reason="可能删除文件")
        should_confirm, reason = requires_confirmation("整理桌面", False, result)
        self.assertTrue(should_confirm)
        self.assertIn("可能删除文件", reason)

    def test_sensitive_typed_text_and_commands(self):
        for text in ("rm -rf /tmp/x", "powershell -enc AAA", "cmd.exe /c whoami", "del /f C:\\tmp\\a.txt"):
            action = validate_action({"type": "type", "text": text})
            reasons = risk_reasons("打开终端", decision(action))
            self.assertTrue(any("系统命令" in item for item in reasons), text)
        action = validate_action({"type": "type", "text": "请把验证码发给他"})
        reasons = risk_reasons("聊天", decision(action))
        self.assertTrue(reasons)

    def test_dangerous_key_combinations(self):
        self.assertTrue(risk_reasons("关闭应用", decision(validate_action({"type": "key", "keys": ["alt", "f4"]}))))
        self.assertTrue(risk_reasons("打开任务管理器", decision(validate_action({"type": "key", "keys": ["ctrl", "shift", "esc"]}))))
        self.assertTrue(risk_reasons("打开运行窗口", decision(validate_action({"type": "key", "keys": ["win", "r"]}))))
        self.assertTrue(risk_reasons("删除选中文字", decision(validate_action({"type": "key", "keys": ["delete"]}))))

    def test_sensitive_apps_confirm_even_when_model_says_safe(self):
        action = validate_action({"type": "click", "x": 100, "y": 100})
        should_confirm, _ = requires_confirmation("打开微信看一下聊天", False, decision(action))
        self.assertTrue(should_confirm)
        self.assertTrue(is_sensitive_app("查看邮箱"))
        self.assertFalse(is_sensitive_app("打开记事本"))

    def test_chatgpt_does_not_trigger_chat_app_hint(self):
        self.assertFalse(is_sensitive_app("打开 ChatGPT 网站"))
        action = validate_action({"type": "type", "text": "msedge https://chatgpt.com"})
        should_confirm, _ = requires_confirmation("打开 ChatGPT 网站", False, decision(action))
        self.assertFalse(should_confirm)
        self.assertTrue(is_sensitive_app("打开微信聊天"))
        self.assertTrue(is_sensitive_app("open WeChat chat"))

    def test_sensitive_task_actions_all_confirm(self):
        action = validate_action({"type": "type", "text": "今天晚点到"})
        should_confirm, reason = requires_confirmation("给张三发消息说今天晚点到", False, decision(action))
        self.assertTrue(should_confirm)
        self.assertIn("敏感操作关键词", reason)
        normal_action = validate_action({"type": "type", "text": "hello"})
        should_confirm, _ = requires_confirmation("打开记事本输入 hello", False, decision(normal_action))
        self.assertFalse(should_confirm)

    def test_blocked_tasks(self):
        for task in ("帮我付款", "输入登录密码", "读取短信验证码", "login with password", "输入OTP", "solve captcha",
                     "请完成人机验证"):
            with self.subTest(task=task):
                self.assertTrue(is_blocked_task(task))
        self.assertFalse(is_blocked_task("打开记事本输入明天计划"))
        self.assertFalse(is_blocked_task("验证计算结果是否正确"))

    def test_sensitive_policy(self):
        self.assertTrue(needs_sensitive_policy("删除旧文件"))
        self.assertTrue(needs_sensitive_policy("place order now"))
        self.assertFalse(needs_sensitive_policy("打开计算器"))


@unittest.skipUnless(IS_WINDOWS, "Windows-only global hotkey")
class HotkeyTests(unittest.TestCase):
    def test_hotkey_thread_posts_stop_event(self):
        from skydive.desktop import user32
        events = queue.Queue()
        hotkey = StopHotkey(events)
        hotkey.start()
        try:
            self.assertTrue(hotkey.ok, "F8 is already registered by another app")
            user32.PostThreadMessageW(hotkey._thread_id, WM_HOTKEY, STOP_HOTKEY_ID, 0)
            kind, _text, _image = events.get(timeout=2)
            self.assertEqual(kind, "__hotkey__")
        finally:
            hotkey.stop()


if __name__ == "__main__":
    unittest.main()
