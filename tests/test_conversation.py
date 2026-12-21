import json
import queue
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from skydive import config
from skydive.agent import Agent
from skydive.app import SkydiveApp
from skydive.conversation import Conversation, MAX_CHARS, MAX_TURNS
from skydive.live import route
from skydive.model import OpenAICompatibleClient, parse_decision


class SummaryTests(unittest.TestCase):
    def test_bound_chronological_and_recent_details(self):
        memory = Conversation()
        self.assertEqual(memory.context(), "")
        for i in range(30):
            memory.remember(f"查找第{i}项", "段落" * 62 + f"结论{i}")
        self.assertEqual(len(memory), MAX_TURNS)
        rows = json.loads(memory.context())
        self.assertEqual(len(rows), MAX_TURNS)
        self.assertNotIn("第21项", memory.context())
        self.assertLess(len(rows[0]["反馈"]), len(rows[-1]["反馈"]))
        self.assertEqual(rows[0]["任务"], "查找第22项")
        self.assertTrue(rows[0]["反馈"].endswith("结论22"))
        self.assertTrue(rows[-1]["反馈"].endswith("结论29"))
        self.assertLessEqual(len(memory.context()), MAX_CHARS)

    def test_budget_includes_json_escapes(self):
        memory = Conversation()
        for i in range(12):
            memory.remember('标题"' * 200 + str(i), '\\' * 1000 + str(i))
        context = memory.context()
        self.assertLessEqual(len(context), MAX_CHARS)
        self.assertTrue(json.loads(context)[-1]["任务"].endswith("11"))

    def test_excludes_sensitive_data_before_shortening(self):
        memory = Conversation()
        for private in ("打开微信", "输入密码", "购物车", "sk-example-test-only", "user@example.test",
                        "请支付", "API Key", "https://example.test/a?q=私人", "手机号", "发布文章"):
            memory.remember(private, "完成")
            memory.remember("找关键字", "内容" * 200 + private + "内容" * 200)
        self.assertEqual(memory.context(), "")
        self.assertFalse(memory.question)

    def test_transient_ui_targets_are_removed(self):
        memory = Conversation()
        memory.remember("打开 ChatGPT 官网", "点选了控件U12并定位到 (455, 731)，x=935 y=155")
        context = memory.context()
        self.assertIn("ChatGPT", context)
        for part in ("U12", "455", "731", "935", "155"):
            self.assertNotIn(part, context)

    def test_config_stores_preference_only(self):
        self.assertTrue(config.sanitize({})["conversation"])
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.json"
            config.save_config({"conversation": False, "history": "不应出现在文件中"}, path)
            self.assertFalse(config.load_config(path)["conversation"])
            self.assertNotIn("不应出现在文件中", path.read_text(encoding="utf-8"))


def var(value):
    variable = Mock()
    variable.get.return_value = value
    variable.set.side_effect = lambda new: setattr(variable.get, "return_value", new)
    return variable


class ConversationFlowTests(unittest.TestCase):
    def setUp(self):
        app = self.app = SkydiveApp.__new__(SkydiveApp)
        app.profiles, app.active_index = [{"id": "a"}, {"id": "b"}], 0
        app.base_url_var = var("https://example.test/v1")
        app.model_var, app.api_key_var = var("test"), var("fake")
        app.conversation_enabled, app.controls_only, app.stepwise_var = var(True), var(False), var(False)
        app.voice_active, app.voice_auto = True, var(True)
        app.task_entry = app.task_var = var("")
        app.agent = app._approval = app._pending_voice = app._takeover = app._turn_session = None
        app._last_terminal = None
        app._stop_lock, app._interrupt = threading.Lock(), 0
        app.running = app._taken_over = app._closing = app._discard_events = False
        app._max_steps, app.events = 15, queue.Queue()
        app._conversation_scope = app._memory_scope()
        app.conversation = Conversation()
        app._layout_conversation = Mock()
        app._watch_input = Mock(return_value=True)
        app._log, app._set_status, app._set_status_color = Mock(), Mock(), Mock()
        app.preview_label, app.log_text, app.card = Mock(), Mock(), Mock()
        app.card.task_state = "idle"
        app._submit_warning = Mock()

    def begin(self, instruction, *, local=False):
        app = self.app
        client = None if local else OpenAICompatibleClient("https://example.test/v1", "fake", "test")
        app.task_var.set(instruction)
        with patch("skydive.app.threading.Thread"):
            app._begin_task(instruction, client, None, None, None, app._interrupt)
        return app.agent

    def complete(self, instruction, reply, **kwargs):
        agent = self.begin(instruction, **kwargs)
        agent._emit("done", reply)
        self.app._on_finished()
        return agent

    def test_local_then_model_with_only_finished_summary(self):
        self.complete("打开 ChatGPT 官网", "已核对浏览器当前页面地址。", local=True)
        agent = self.begin("总结这个页面")
        self.assertIn("ChatGPT 官网", agent.client.conversation)
        self.assertEqual(agent.history, [])
        agent.history.append({"decision": {"action": {"type": "type", "text": "旧输入"}}, "result": "旧动作"})
        agent._emit("screenshot", "旧画面", b"private")
        agent._emit("done", "第一项是蓝色")
        self.app._on_finished()
        next_agent = self.begin("换一个")
        self.assertIn("第一项是蓝色", next_agent.client.conversation)
        self.assertNotIn("第一项是蓝色", agent.client.conversation)
        for value in ("旧输入", "旧动作", "旧画面", "private"):
            self.assertNotIn(value, next_agent.client.conversation)

    def test_stopped_cancelled_and_takeover_do_not_commit(self):
        app = self.app
        for reason in ("stopped", "error", "cancelled", "takeover"):
            agent = self.begin("请找一首歌")
            if reason in ("stopped", "error"):
                agent._emit(reason, "未完成")
            else:
                agent._emit("done", "迟到的成功消息")
                if reason == "cancelled":
                    agent.stop()
                else:
                    app._taken_over = True
            app._on_finished()
            self.assertFalse(app.conversation)

    def test_reset_inflight_discards_old_turn_and_pending_voice(self):
        app = self.app
        self.complete("读页面", "已阅读")
        agent = self.begin("继续")
        app._pending_voice = ("task", "过时任务", app._interrupt)
        app.new_session()
        self.assertIsNone(app._pending_voice)
        self.assertTrue(agent.token.is_set())
        app._handle_event("screenshot", "已失效", b"late")
        agent._emit("done", "不应回写")
        app._on_finished()
        self.assertIsNone(app._last_preview)
        self.assertFalse(app.conversation)
        self.assertEqual(self.begin("下一个新任务").client.conversation, "")

    def test_change_scope_discards_even_if_switched_back(self):
        app = self.app
        for variable, value in ((app.base_url_var, "https://example.test/other"),
                                (app.model_var, "different"), (app.api_key_var, "another"),
                                (app.controls_only, True), (app.conversation_enabled, False)):
            app.conversation.remember("上一轮", "任务完成")
            old = variable.get()
            app._sync_conversation()
            self.assertTrue(app.conversation)
            variable.set(value)
            app._sync_conversation()
            variable.set(old)
            app._sync_conversation()
            self.assertFalse(app.conversation)
        app.conversation.remember("同服务不同账号", "已完成")
        app.active_index = 1
        app._sync_conversation()
        self.assertFalse(app.conversation)

    def test_disabled_or_sensitive_turn_has_no_history(self):
        app = self.app
        app.conversation.remember("打开第一项", "已打开")
        self.assertFalse(self.complete("浏览购物车", "已查看").client.conversation)
        app.conversation_enabled.set(False)
        app._sync_conversation()
        self.complete("列出三种颜色", "红绿蓝")
        self.assertFalse(self.begin("总结现在的内容").client.conversation)
        self.assertFalse(app.conversation)

    def test_revoking_sharing_discards_history_and_invalidates_delayed_start(self):
        app = self.app
        self.complete("总结文档", "发现三条结论")
        epoch = app._interrupt
        with patch("skydive.app.forget_sharing"), patch.object(app, "_refresh_sharing"):
            app._forget_sharing()
        self.assertFalse(app.conversation)
        with patch("skydive.app.threading.Thread") as thread:
            app._begin_task("换一个", Mock(), None, None, None, epoch)
            thread.assert_not_called()

    def test_model_and_handoff_text_are_not_written_to_logs(self):
        app = self.app
        app._insert_log_line = Mock()
        with patch("skydive.app.append_log") as append:
            for tag in ("user", "assistant", "action", "done", "stopped"):
                SkydiveApp._log(app, tag, "不应被保存的内容")
                append.assert_called_with(tag, "内容仅在当前会话显示")

    def test_voice_resume_routes_to_follow_up_only_when_idle(self):
        app = self.app
        app.start_task, app.resume_task = Mock(), Mock()
        app._handle_voice_command(route("继续"))
        app.start_task.assert_called_once()
        self.assertEqual(app.task_var.get(), "继续")
        app.running, app.agent = True, Mock()
        app.agent.is_paused.return_value = True
        app._handle_voice_command(route("继续"))
        app.resume_task.assert_called_once()
        app.start_task.assert_called_once()

    def test_voice_reset_and_empty_context_do_not_call_model(self):
        app = self.app
        app.conversation.remember("上一轮", "任务完成")
        with patch("skydive.app.OpenAICompatibleClient") as client:
            app._handle_voice_command(route("新建会话"))
            self.assertFalse(app.conversation)
            self.assertEqual(app.task_var.get(), "")
            app._handle_voice_command(route("继续"))
            app._submit_warning.assert_called_once()
            client.assert_not_called()

    def test_new_draft_survives_completion(self):
        app = self.app
        previous = self.begin("上一轮")
        app.task_var.set("新输入")
        previous._emit("done", "已完成")
        app._on_finished()
        self.assertEqual(app.task_var.get(), "新输入")

    def test_model_question_is_context_not_a_success(self):
        app = self.app
        model = Mock()
        model.decide.return_value = parse_decision(json.dumps({
            "done": True, "risk": "safe", "action": None, "handoff": True,
            "message": "选择蓝色还是绿色？",
        }))
        agent = app.agent = Agent(model, "选个颜色", lambda: b"sample", Mock(), None)
        app._turn_session = app.conversation
        agent.run()
        self.assertIsNone(agent.outcome)
        app._on_finished()
        self.assertEqual(app.conversation.question, "选择蓝色还是绿色？")
        answer = self.complete("绿色", "已选择绿色")
        self.assertIn("待用户补充：选择蓝色还是绿色？", answer.client.conversation)
        self.assertFalse(app.conversation.question)
