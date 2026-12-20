import io
import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch
from PIL import Image, ImageDraw
from skydive import desktop, guard, live, model
from skydive.app import SkydiveApp
from skydive.agent import Agent
from skydive.model import OpenAICompatibleClient as Client


def result(action=None, risk="safe"):
    return model.parse_decision(json.dumps(dict(risk=risk, action=action, done=action is None)))


def agent(decide, **kwargs):
    return Agent(SimpleNamespace(decide=decide), "找设置", lambda: b"frame", Mock(), None,
                 sleep=lambda n: None, **kwargs)


class PreviewTests(unittest.TestCase):
    def test_speech_routes_without_wake_word(self):
        self.assertIsNone(live.route(""))
        self.assertIsNone(live.route("小飞"))
        self.assertIsNone(live.route("嗯"))
        self.assertIsNone(live.route("打开浏览器", False))
        self.assertEqual(live.route("打开浏览器"), ("task", "打开浏览器"))
        self.assertEqual(live.route("点击绿色。"), ("task", "点击绿色"))
        self.assertEqual(live.route("小飞，点击绿色。"), ("task", "点击绿色"))
        self.assertEqual(live.route("电脑助手，向下滚动"), ("task", "向下滚动"))
        self.assertEqual(live.route("改成上一页"), ("task", "上一页"))

    def test_only_stop_and_pause_interrupt_partials(self):
        self.assertIsNone(live.route("继续", False))
        self.assertEqual(live.route("停止", False)[0], "stop")
        self.assertEqual(live.route("暂停", False)[0], "pause")
        self.assertEqual(live.route("继续", True)[0], "resume")

    def test_partial_never_executes_twice(self):
        r = Mock()
        r.is_ready.side_effect = [True, False, True]
        r.get_result.return_value = "停止"
        r.is_endpoint.side_effect = [False, True]
        callback = Mock()
        d = live.Decoder(r, callback, Mock())
        d.feed([], 16000)
        d.feed([], 16000)
        callback.assert_called_once_with("stop", "停止")

    def test_voice_submits_by_default_and_can_dictate_only(self):
        app = Mock(voice_active=True, running=False)
        app.voice_auto.get.return_value = True
        SkydiveApp._handle_voice_command(app, ("task", "打开浏览器"))
        app.task_var.set.assert_called_once_with("打开浏览器")
        app.start_task.assert_called_once()
        app._set_task_state.assert_not_called()
        app.voice_auto.get.return_value = False
        SkydiveApp._handle_voice_command(app, ("task", "在页面找设置"))
        app.task_var.set.assert_called_with("在页面找设置")
        self.assertEqual(app.start_task.call_count, 1)
        app._set_task_state.assert_called_once_with("draft")
        app._focus_task_entry.assert_called_once_with()

    def test_direct_scroll_needs_no_screenshot_or_network(self):
        screen, events = Mock(), Mock()
        a = Agent(None, "向下滚动", screen, events, None)
        with patch("skydive.agent.execute_action", return_value="ok") as send:
            a.run()
        send.assert_called_once()
        self.assertEqual(send.call_args.args[0]["direction"], "down")
        screen.assert_not_called()
        self.assertIsNone(live.shortcut("向下滚动然后提交"))

    def test_local_launch_keys_and_click_phrase(self):
        links = {"microsoftedge": r"C:\Menu\Microsoft Edge.lnk", "抖音": r"C:\Menu\抖音.lnk"}
        with patch.object(desktop, "_launch_links", return_value=links):
            self.assertEqual(live.shortcut("打开浏览器"),
                             {"type": "launch", "target": links["microsoftedge"], "name": "Microsoft Edge"})
            self.assertEqual(live.shortcut("帮我打开抖音。")["target"], links["抖音"])
            self.assertIsNone(live.shortcut("打开C:/Windows/cmd.exe"))
            self.assertIsNone(live.shortcut("打开不存在"))
        self.assertEqual(live.shortcut("刷新"), {"type": "key", "keys": ["f5"]})
        self.assertEqual(live.shortcut("关闭标签页"), {"type": "key", "keys": ["ctrl", "w"]})
        self.assertEqual(live.click_target("点击“设置”按钮"), "设置")
        self.assertIsNone(live.click_target("点击"))
        with patch.object(desktop.os.path, "isfile", return_value=True), \
                patch.object(desktop.os, "startfile", create=True) as start:
            self.assertEqual(desktop.execute_launch(
                {"type": "launch", "target": r"C:\Menu\抖音.lnk", "name": "抖音"}), "已打开 抖音")
        start.assert_called_once_with(r"C:\Menu\抖音.lnk")

    def test_local_unique_control_click_skips_model(self):
        row = dict(uid="abc", role="Button", name="设置", x=640, y=440)
        capture, events, decide = Mock(return_value=b"frame"), Mock(), Mock()
        a = Agent(SimpleNamespace(decide=decide), "点击设置", capture, events, None,
                  context=lambda: (10, 20, 1920, 1080))
        with patch("skydive.realtime.read_uia", return_value={"U0": row}), \
                patch("skydive.agent.execute_action", return_value="ok") as send:
            a.run()
        send.assert_called_once()
        decide.assert_not_called()
        capture.assert_not_called()
        self.assertEqual(events.call_args_list[-1].args[0], "done")

    def test_ambiguous_control_falls_back_to_model(self):
        rows = {"U0": dict(uid="a", role="Button", name="设置", x=640, y=440),
                "U1": dict(uid="b", role="Button", name="设置", x=300, y=200)}
        decide = Mock(return_value=result())
        a = Agent(SimpleNamespace(decide=decide), "点击设置", Mock(return_value=b"frame"), Mock(), None,
                  context=lambda: (10, 20, 1920, 1080))
        with patch("skydive.realtime.read_uia", return_value=rows), \
                patch("skydive.agent.execute_action") as send:
            a.run()
        decide.assert_called_once()
        send.assert_not_called()

    def test_slow_model_cannot_block_stop_or_send_late_action(self):
        entered, release, returned = threading.Event(), threading.Event(), threading.Event()
        def slow(*args):
            entered.set()
            release.wait(3)
            returned.set()
            return result({"type":"click","x":400,"y":500})
        a = agent(slow)
        with patch("skydive.agent.execute_action") as send:
            worker = threading.Thread(target=a.run)
            worker.start()
            try:
                self.assertTrue(entered.wait(1))
                a.stop()
                worker.join(.35)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
                worker.join(2)
            self.assertTrue(returned.wait(1))
            send.assert_not_called()

    def test_context_drift_discards_response(self):
        context = Mock(side_effect=[1, 1, 2])
        a = agent(lambda *args: result({"type":"type","text":"A"}), context=context)
        with patch("skydive.agent.execute_action") as send:
            a.run()
        send.assert_not_called()
        self.assertEqual(a.on_event.call_args.args[0],"stopped")

    def test_pause_resume_requires_new_observation(self):
        def answer(*args):
            if not a.history and a.capture_jpeg.call_count == 1:
                a.pause()
                a.resume()
                return result(dict(type="type", text="stale"))
            return result()
        a = agent(answer)
        a.capture_jpeg = Mock(return_value=b"fake")
        with patch("skydive.agent.execute_action") as send:
            a.run()
        self.assertEqual(a.capture_jpeg.call_count, 2)
        send.assert_not_called()

    def test_fail_closed_when_confirmation_unavailable(self):
        a = agent(lambda *args: result({"type":"key","keys":["enter"]}))
        with patch("skydive.agent.execute_action") as send:
            a.run()
        send.assert_not_called()

    def test_repeated_click_is_blocked(self):
        a=agent(lambda *args:result(dict(type="click", x=55, y=44)))
        with patch("skydive.agent.execute_action", return_value="ok") as send:
            a.run()
        send.assert_called_once()

    def test_dual_display_primary_projection(self):
        for offset in (0, -1920):
            values={0:1920,1:1080,76:offset,77:0,78:3840,79:1080}
            with patch.object(desktop.user32, "GetSystemMetrics", side_effect=values.get):
                m = desktop.screen_metrics().primary
                self.assertEqual(desktop.normalized_to_pixel(500,500,m.width,m.height),(960,540))

    def test_lf_crlf_and_unicode_pairs(self):
        with patch.object(desktop, "_send_inputs") as send:
            desktop.execute_action(dict(type="type",text="A\n😃\r\nB"), "",False,None,sleep=lambda n:None)
            self.assertEqual(send.call_count,5)
            self.assertEqual(len(send.call_args_list[2].args[0]),4)
            self.assertEqual(send.call_args_list[1].args[0][0].ki.wVk,13)

    def test_typing_checks_cancellation_between_characters(self):
        gate=Mock(side_effect=[None,None,None,InterruptedError()])
        with patch.object(desktop, "_send_inputs") as send:
            with self.assertRaises(InterruptedError):
                desktop.execute_action(dict(type="type", text="ABC"),"",False,None,
                                       sleep=lambda n:None, checkpoint=gate)
            send.assert_called_once()

    def test_old_click_location_rechecked(self):
        def jpg(changed):
            b=io.BytesIO()
            im=Image.new("RGB",(200,100),"white")
            if changed:
                ImageDraw.Draw(im).rectangle((70,30,130,70), fill="black")
            im.save(b, "JPEG")
            return b.getvalue()
        point = dict(x=500,y=500)
        self.assertTrue(guard.unchanged(jpg(0),jpg(0),point))
        self.assertFalse(guard.unchanged(jpg(0),jpg(1),point))

    def test_key_is_never_reused_for_another_origin(self):
        self.assertEqual(model.env_for("https://api.deepseek.com/v1"), "DEEPSEEK_API_KEY")
        self.assertEqual(model.env_for("https://api.openai.com/v1"), "OPENAI_API_KEY")
        for target in ("https://other.example/v1","https://api.deepseek.com:9999",
                       "https://api.openai.com.other.example", "http://localhost:11434/v1"):
            self.assertIsNone(model.env_for(target))
        app = Mock(_loaded_origin=model.origin("https://api.openai.com/v1"))
        app.base_url_var.get.return_value = "https://api.deepseek.com"
        SkydiveApp._origin_changed(app)
        app.api_key_var.set.assert_called_once_with("")

    def test_ark_plan_disables_thinking(self):
        client = Client("https://ark.cn-beijing.volces.com/api/plan/v3", "dummy", "Doubao-Seed-2.1-lite")
        fake = Mock()
        fake.read.return_value = json.dumps(
            {"choices": [{"message": {"content": '{"risk":"safe","done":true,"action":null}'}}]}).encode()
        with patch.object(client._opener, "open") as transport:
            transport.return_value.__enter__.return_value = fake
            self.assertTrue(client.decide("ok", [], b"jpeg").done)
            request = transport.call_args.args[0]
            self.assertEqual(json.loads(request.data).get("thinking"), {"type": "disabled"})

    def test_local_no_key_and_remote_https_only(self):
        Client("http://127.0.0.1:11434/v1","","vision")
        for bad in ["http://api.deepseek.com", "https://name@example.org", "https://example.org?key=no"]:
            with self.assertRaises(ValueError):
                Client(bad, "dummy", "vision")

    def test_mock_deepseek_vision_and_compatible_payload(self):
        for url in ("https://api.deepseek.com", "https://custom.example/v1", "http://localhost:11434/v1"):
            client=Client(url, "" if "localhost" in url else "dummy", "deepseek-flash")
            fake = Mock()
            raw = json.dumps({"risk":"safe", "done":True, "action":None})
            fake.read.return_value = json.dumps({"choices":[{"message":{"content":raw}}]}).encode()
            with patch.object(client._opener,"open") as transport:
                transport.return_value.__enter__.return_value = fake
                self.assertTrue(client.decide("ok",[],b"jpeg").done)
                request = transport.call_args.args[0]
                data=json.loads(request.data)
                self.assertEqual("thinking" in data, "deepseek.com" in url)
                self.assertEqual(request.has_header("Authorization"), "localhost" not in url)
                self.assertEqual(data["messages"][-1]["content"][1]["type"], "image_url")

    def test_invalid_lists_cannot_bypass_action_validation(self):
        for item in [dict(type="click",x=1,y=1,button=[]),dict(type="scroll",x=0,y=0,direction=[])]:
            with self.assertRaises(ValueError):
                desktop.validate_action(item)
        with self.assertRaises(model.InvalidModelOutput):
            model.parse_decision('{"risk":[],"done":true,"action":null}')


if __name__ == "__main__":
    unittest.main()
