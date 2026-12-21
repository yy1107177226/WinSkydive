import json
import unittest
from unittest.mock import Mock, patch

from skydive.agent import Agent
from skydive.app import SkydiveApp
from skydive.browser import Browser
from skydive.model import InvalidModelOutput, parse_decision
from skydive.realtime import Snapshot
from skydive.sequences import checked_plan, local_plan


CTX = (11, 22, 1920, 1080, "Edge")
SEARCH = [{"type": "key", "keys": ["ctrl", "l"]},
          {"type": "type", "text": "扫雷小游戏 在线玩"},
          {"type": "key", "keys": ["enter"]}]


def decision(**fields):
    return parse_decision(json.dumps({"risk": "safe", **fields}))


class PlanTests(unittest.TestCase):
    def setUp(self):
        self.snap = Snapshot()
        self.snap.tab, self.snap.document = "t", "d"
        self.browser = Browser(CTX[:2], "Edge")
        self.browser.page = Mock(return_value=self.snap)
        self.browser.matches_search = Mock(return_value=True)
        self.client = Mock(controls_only=False)
        self.client.decide.side_effect = [decision(actions=SEARCH), decision(done=True)]
        self.events = []
        self.agent = Agent(self.client, "搜索扫雷小游戏 在线玩", Mock(),
                           lambda *args: self.events.append(args), Mock(return_value=False),
                           context=Mock(return_value=CTX), realtime=True, browser=self.browser)
        self.agent.authorize_model = Mock(return_value=True)
        self.send = self.enterContext(patch("skydive.agent.execute_action", return_value="ok"))
        self.frames = self.enterContext(patch("skydive.agent.Frames")).return_value
        self.frames.current_ctx = CTX
        self.frames.next.return_value = b"jpeg"
        self.enterContext(patch("skydive.realtime.read_uia", return_value=self.snap))

    def test_simple_search_is_local_even_without_key(self):
        self.agent.client = None
        self.agent.run()
        self.assertEqual(self.events[-1][0], "done", self.events)
        self.assertEqual([call.args[0] for call in self.send.call_args_list], SEARCH)
        self.agent.capture_jpeg.assert_not_called()
        self.agent.authorize_model.assert_not_called()
        self.agent.confirm_callback.assert_not_called()
        self.assertEqual([c.args[1] for c in self.browser.matches_search.call_args_list],
                         [None, "扫雷小游戏 在线玩"])

    def test_app_does_not_authorize_upload_for_local_plan(self):
        app = Mock()
        self.agent.authorize_model = None
        with patch("skydive.app.foreground", return_value=CTX[:2]):
            SkydiveApp._run_agent(app, self.agent, CTX[:2])
        app._authorize_model.assert_not_called()
        self.client.decide.assert_not_called()
        self.assertEqual(self.send.call_count, 3)

    def test_compound_plan_one_request_then_observe(self):
        self.agent.instruction = "搜索扫雷小游戏然后整理结果"
        self.agent.run()
        self.assertEqual(self.events[-1][0], "done", self.events)
        self.assertEqual(self.send.call_count, 3)
        self.assertEqual(self.client.decide.call_count, 2)
        self.assertEqual(self.frames.next.call_count, 2)
        self.frames.acted.assert_called_once()
        self.assertEqual(self.client.decide.call_args.args[1][0]["decision"]["actions"], SEARCH)
        self.agent.authorize_model.assert_called_once()

    def test_local_repeats(self):
        self.agent.instruction = "向下翻三页"
        self.agent.run()
        self.assertEqual([c.args[0]["keys"] for c in self.send.call_args_list], [["pagedown"]]*3)
        self.assertEqual(len(local_plan("缩小两次")), 2)
        self.assertIsNone(local_plan("放大二十次"))
        self.client.decide.assert_not_called()

    def test_no_forced_local_search(self):
        for text in ("搜索支付订单", "搜索结果", "搜索一下天气然后打开第一个",
                     "搜索https://example.com", "搜索今天的新闻并总结", "查找页面"):
            with self.subTest(text=text):
                self.assertIsNone(local_plan(text))

    def test_no_partial_execution_on_bad_plan(self):
        self.agent.instruction = "帮我找扫雷"
        self.client.decide.side_effect = [
            decision(actions=SEARCH[:2] + [dict(type="key", keys=["ctrl", "v"])]),
            decision(done=True)]
        self.agent.run()
        self.send.assert_not_called()
        self.assertEqual(self.client.decide.call_count, 2)
        self.assertIn("单个 action", self.agent.history[0]["result"])

    def test_plan_step_budget(self):
        self.agent.instruction = "帮我找扫雷"
        self.agent.max_steps = 2
        self.agent.run()
        self.send.assert_not_called()
        self.assertEqual(self.events[-1][0], "stopped")

    def test_changed_text_never_submits(self):
        self.browser.matches_search.side_effect = [True, False]
        self.agent.run()
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("未按回车", self.events[-1][1])

    def test_focus_loss_before_type(self):
        self.browser.matches_search.return_value = False
        self.agent.run()
        self.send.assert_called_once()
        self.assertIn("焦点", self.events[-1][1])

    def test_interrupt_drops_remaining_actions(self):
        self.send.side_effect = lambda *a, **kw: self.agent.stop()
        self.agent.run()
        self.send.assert_called_once()
        self.assertEqual(self.events[-1][0], "stopped")

    def test_pause_resume_discards_old_actions(self):
        def pause(*args, **kwargs):
            self.agent.pause()
            self.agent.resume()
            return "ok"
        self.send.side_effect = pause
        self.agent.run()
        self.send.assert_called_once()
        self.assertEqual(self.events[-1][0], "stopped")

    def test_changed_page_stops_repeated_keys(self):
        self.agent.instruction = "放大两次"
        self.browser.page.side_effect = [self.snap, Snapshot()]
        self.agent.run()
        self.send.assert_called_once()
        self.assertIn("网页已变化", self.events[-1][1])

    def test_changed_window_stops_before_type(self):
        self.send.side_effect = lambda *a, **kw: setattr(self.agent.context, "return_value", (33, 44)) or "ok"
        self.agent.run()
        self.send.assert_called_once()
        self.assertEqual(self.events[-1][0], "stopped")

    def test_navigation_refreshes_title_but_keeps_tab_pinned(self):
        self.agent.instruction = "查找扫雷游戏并列出结果"
        def execute(action, *args, **kwargs):
            if action.get("keys") == ["enter"]:
                updated = (*CTX[:4], "搜索结果")
                self.agent.context.return_value = updated
                self.frames.current_ctx = updated
            return "ok"
        self.send.side_effect = execute
        self.agent.run()
        self.assertEqual(self.events[-1][0], "done", self.events)
        self.assertEqual(self.client.decide.call_count, 2)

    def test_stepwise_uses_single_actions(self):
        self.agent.stepwise = True
        self.agent.run()
        self.send.assert_not_called()
        self.assertIn("单步", self.agent.history[0]["result"])

    def test_controls_only_cannot_use_a_plan(self):
        self.client.controls_only = True
        self.snap["U0"] = dict(role="Button", name="Test")
        self.agent.run()
        self.send.assert_not_called()
        self.assertIn("单步", self.agent.history[0]["result"])

    def test_reject_ambiguous_plans(self):
        for fields in (dict(action=SEARCH[0]), dict(handoff=True), dict(risk="high"), dict(done=True)):
            with self.assertRaises(InvalidModelOutput):
                decision(actions=SEARCH, **fields)
        for actions in ([], SEARCH[:1], SEARCH * 2, [SEARCH[0], None]):
            with self.assertRaises(InvalidModelOutput):
                decision(actions=actions)
        for text in ("付款", "发送", "abc\n", "javascript:alert(1)", "example.com"):
            with self.assertRaises(ValueError):
                checked_plan("查询", [SEARCH[0], dict(type="type", text=text), SEARCH[2]])
