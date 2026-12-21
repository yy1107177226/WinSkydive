import io
import json
import threading
import time
import unittest
from unittest.mock import Mock, patch

from PIL import Image

from skydive.agent import Agent
from skydive.app import SkydiveApp
from skydive.live import route
from skydive.model import ModelResult, OpenAICompatibleClient
from skydive.realtime import Snapshot, Targets, changed, thumbnail, read_uia
from skydive.browser import Browser

CTX = (10, 20, 1920, 1080)
ROW = dict(uid="abc", role="Button", name="设置", x=640, y=440)


def jpeg(color):
    buf = io.BytesIO()
    Image.new("RGB", (320, 180), color).save(buf, "JPEG")
    return buf.getvalue()


def answer(key=None):
    return ModelResult("safe", "", key is None, "",
                       dict(type="click", target=key) if key else None, "")


class RealtimeTests(unittest.TestCase):
    def make(self, key="U0", browser=None):
        self.log = []
        self.client = Mock(controls_only=True)
        self.client.decide.side_effect = [answer(key), answer()]
        self.agent = Agent(self.client, "整理页面内容", Mock(return_value=jpeg("black")),
            lambda *event: self.log.append(event), lambda msg: True, stepwise=True,
            context=lambda: CTX, realtime=True, browser=browser, max_steps=2)
        return self.agent

    def test_thumbnail(self):
        a = thumbnail(jpeg("black"))
        self.assertFalse(changed(a, a))
        self.assertTrue(changed(a, thumbnail(jpeg("white"))))

    def test_post_action_frame(self):
        agent = self.make()
        white = jpeg("white")
        def execute(*args, **kwargs):
            agent.capture_jpeg.return_value = white
            return "ok"
        with patch("skydive.realtime.read_uia", return_value={"U0": ROW}), \
                patch("skydive.agent.execute_action", side_effect=execute) as send:
            agent.run()
        self.assertEqual(self.log[-1][0], "done", self.log[-1][:2])
        self.assertEqual(send.call_args.args[0]["x"], 640)
        self.assertEqual(self.client.decide.call_args.args[2], white)
        self.assertTrue(agent.frames.closed.is_set())

    def test_foreground_switch_after_action_stops(self):
        agent = self.make()
        new_ctx = (30, 40, 1920, 1080)
        state = {"ctx": CTX, "timer": None}
        agent.context = lambda: state["ctx"]
        agent.capture_jpeg = Mock(
            side_effect=lambda: jpeg("white" if state["ctx"] == new_ctx else "black"))
        def execute(*args, **kwargs):
            state["timer"] = threading.Timer(0.15, lambda: state.update(ctx=new_ctx))
            state["timer"].start()
            return "ok"
        with patch("skydive.realtime.read_uia", return_value={"U0": ROW}), \
                patch("skydive.agent.execute_action", side_effect=execute) as send:
            agent.run()
        state["timer"].join(1)
        self.assertEqual(self.log[-1][0], "stopped", self.log[-1][:2])
        self.assertEqual(send.call_count, 1)
        self.assertEqual(self.client.decide.call_count, 1)

    def test_browser_task_blocks_foreground_to_other_app(self):
        browser = Browser(CTX[:2], "Edge")
        browser.check_point = Mock()
        agent = self.make(browser=browser)
        new_ctx = (30, 40, 1920, 1080)
        state = {"ctx": CTX, "timer": None}
        agent.context = lambda: state["ctx"]
        agent.capture_jpeg = Mock(
            side_effect=lambda: jpeg("white" if state["ctx"] == new_ctx else "black"))
        def execute(*args, **kwargs):
            state["timer"] = threading.Timer(0.15, lambda: state.update(ctx=new_ctx))
            state["timer"].start()
            return "ok"
        with patch("skydive.realtime.read_uia", return_value=self.web()), \
                patch("skydive.agent.execute_action", side_effect=execute) as send:
            agent.run()
        state["timer"].join(1)
        self.assertEqual(self.log[-1][0], "stopped", self.log[-1][:2])
        self.assertEqual(send.call_count, 1)
        self.assertIs(agent.browser, browser)
        self.assertEqual(self.client.decide.call_count, 1)

    def test_moved_control(self):
        agent = self.make()
        with patch("skydive.realtime.read_uia", side_effect=[{"U0":ROW}, {}]), \
                patch("skydive.agent.execute_action") as send:
            agent.run()
        send.assert_not_called()
        self.assertIn("已移动", self.log[-1][1])

    def web(self, tab="t1", doc="d1"):
        data = Snapshot(U0=ROW)
        data.tab, data.document = tab, doc
        return data

    def test_window_class_and_executable(self):
        from skydive.browser import identify
        def window(hwnd, buf, size):
            buf.value = "Chrome_WidgetWin_1"
        def exe(handle, flags, buf, length):
            buf.value = "C:/Example/Ego.exe"
            return True
        with patch("skydive.browser.user32") as api, patch("skydive.browser.kernel") as kernel:
            api.GetClassNameW.side_effect = window
            kernel.QueryFullProcessImageNameW.side_effect = exe
            self.assertEqual(identify(10,20),"Ego")
            kernel.CloseHandle.assert_called_once()

    def test_no_browser_chrome_disclosure(self):
        snap = self.web()
        with patch("skydive.realtime.read_uia",return_value=snap):
            controls = Targets(CTX,Browser(CTX[:2],"Edge")).public(lambda:False)
        self.assertEqual(controls,{"U0":{"name":"设置","role":"Button"}})

    def search_flow(self, text="扫雷小游戏 在线玩", keys=None, matched=True, risk="safe",
                    stepwise=False, intervening=None):
        browser = Browser(CTX[:2], "Edge")
        browser.matches_search = Mock(return_value=matched)
        agent = self.make(browser=browser)
        agent.stepwise = stepwise
        agent.client.controls_only = False
        agent.confirm_callback = Mock(return_value=True)
        actions = [dict(type="type", text=text)]
        if intervening:
            actions.append(intervening)
        actions.append(dict(type="key", keys=keys or ["enter"]))
        agent.max_steps = len(actions) + 1
        agent.client.decide.side_effect = [
            ModelResult(risk if a["type"] == "key" else "safe", "", False, "", a, "")
            for a in actions] + [answer()]
        with patch("skydive.realtime.read_uia", return_value=self.web()), \
                patch("skydive.agent.execute_action", return_value="ok") as send:
            agent.run()
        self.assertEqual(self.log[-1][0], "done", self.log[-1][:2])
        self.assertEqual(send.call_count, len(actions))
        return agent.confirm_callback, browser.matches_search

    def test_native_search_enter_does_not_prompt(self):
        confirm, check = self.search_flow()
        confirm.assert_not_called()
        check.assert_called_once()
        self.assertEqual(check.call_args.args[1], "扫雷小游戏 在线玩")

    def test_search_focus_or_text_mismatch_prompts(self):
        confirm, check = self.search_flow(matched=False)
        check.assert_called_once()
        confirm.assert_called_once()
        self.assertIn("回车可能提交", confirm.call_args.args[0])

    def test_search_exceptions_never_skip_review(self):
        for case in (dict(keys=["ctrl","enter"]), dict(text="https://example.com"),
                     dict(stepwise=True), dict(risk="high"), dict(text="确认订单"),
                     dict(intervening=dict(type="wait", seconds=.01))):
            with self.subTest(case=case):
                confirm, check = self.search_flow(**case)
                check.assert_not_called()
                self.assertIn("enter", confirm.call_args.args[0])

    def test_search_reader_checks_tab_document_and_fails_closed(self):
        browser = Browser(CTX[:2], "Edge")
        snap = self.web()
        browser.accept(snap)
        with patch("skydive.browser.foreground", return_value=browser.owner), \
                patch("skydive.browser.subprocess.run") as run:
            for output in (b"", b"@t1\td1\n", b"SEARCH@t2\td1\n", b"SEARCH@t1\td2\n"):
                run.return_value.stdout = output
                self.assertFalse(browser.matches_search(snap, "test query"))
            run.return_value.stdout = b"SEARCH@t1\td1\r\n"
            self.assertTrue(browser.matches_search(snap, "test query"))
            self.assertEqual(run.call_args.kwargs["input"], b"test query")
            self.assertNotIn("test query", run.call_args.args[0])
            run.side_effect = OSError()
            self.assertFalse(browser.matches_search(snap, "test query"))

    def test_active_tab(self):
        browser = Browser(CTX[:2], "Edge")
        browser.check_point = Mock()
        agent = self.make(browser=browser)
        with patch("skydive.realtime.read_uia", return_value=self.web()) as reader, \
                patch("skydive.agent.execute_action", return_value="ok") as send:
            agent.run()
        reader.assert_called_with(CTX, web=True)
        send.assert_called_once()
        self.assertEqual(self.client.decide.call_args.kwargs["controls"],
                         {"U0":{"name":"设置", "role":"Button"}})

    def test_web_protocol(self):
        with patch("skydive.realtime.subprocess.run") as run, patch("pathlib.Path.exists",return_value=True):
            run.return_value.stdout = b"@1.2\t3.4\r\n5.6\t960\t540\tControlType.Button\tT0s=\r\n"
            result = read_uia(CTX, web=True)
            self.assertEqual((result.tab,result.document), ("1.2","3.4"))
            self.assertEqual(result["U0"]["name"], "OK")
            self.assertEqual(run.call_args.args[0][-1],"web")

    def test_split_screen_and_occlusion(self):
        def rect(hwnd, output):
            obj = output._obj
            obj.left, obj.top, obj.right, obj.bottom = 0,0,960,1080
            return True
        with patch("skydive.browser.user32") as api:
            api.GetWindowRect.side_effect = rect
            api.GetAncestor.return_value = 99
            b = Browser(CTX[:2], "Chrome")
            action = b.scroll_center(CTX, dict(type="scroll"))
            self.assertEqual(action["x"],250)
            with self.assertRaises(RuntimeError):
                b.check_point(CTX,action)

    def test_switched_tab_or_document(self):
        for fresh in (self.web("t2"), self.web(doc="d2"), Snapshot()):
            agent = self.make(browser=Browser(CTX[:2],"Chrome"))
            with patch("skydive.realtime.read_uia", side_effect=[self.web(), fresh]), \
                    patch("skydive.agent.execute_action") as send:
                agent.run()
            send.assert_not_called()
            self.assertIn("网页已变化", self.log[-1][1])

    def test_foreground_changed(self):
        browser = Browser(CTX[:2], "Firefox")
        with self.assertRaises(RuntimeError):
            browser.bind(lambda:(11,20,1920,1080))()
        with patch("skydive.browser.title", side_effect=["A","B"]):
            pinned = browser.bind(lambda:CTX)
            self.assertNotEqual(pinned(), pinned())

    def test_detect_browser(self):
        with patch("skydive.browser.foreground", return_value=CTX[:2]), \
                patch("skydive.browser.identify", side_effect=["Chrome",None]):
            self.assertEqual(Browser.current().owner, CTX[:2])
            self.assertIsNone(Browser.current())

    def test_block_tab_change_between_steps(self):
        b = Browser(CTX[:2], "Edge")
        b.accept(self.web())
        b.accept(self.web(doc="d2"))
        with self.assertRaises(RuntimeError):
            b.accept(self.web("t2"))

    def test_unknown_or_combined_target(self):
        with patch("skydive.realtime.read_uia", return_value={"U0": ROW}):
            targets = Targets(CTX, None)
            offered = targets.public(lambda:False)
        for action in (dict(type="click",target="U2"),dict(type="click",target="U0",x=1)):
            with self.assertRaises(ValueError):
                targets.resolve(action, offered)

    def test_no_image_in_controls_mode(self):
        c = OpenAICompatibleClient("https://api.deepseek.com", "dummy", "deepseek-flash")
        c.controls_only = True
        with patch.object(c._opener, "open") as post:
            post.return_value.__enter__.return_value.read.return_value = json.dumps(
                {"choices":[{"message":{"content":'{"risk":"safe","done":true,"action":null}'}}]}).encode()
            c.decide("查看", [], jpeg("black"), controls={"U0":{"name":"设置"}})
            payload = post.call_args.args[0].data
            self.assertNotIn(b"image_url",payload)
            self.assertIn(b"U0",payload)

    def test_stop_during_capture_and_inference(self):
        agent = self.make()
        started, release = threading.Event(), threading.Event()
        def slow(*args, **kwargs):
            started.set()
            release.wait(2)
            return answer("U0")
        self.client.decide.side_effect = slow
        with patch("skydive.realtime.read_uia", return_value={"U0":ROW}), \
                patch("skydive.agent.execute_action") as send:
            worker = threading.Thread(target=agent.run)
            worker.start()
            try:
                self.assertTrue(started.wait(1))
                time.sleep(0.22)
                self.assertFalse(agent.frames.active.is_set())
                self.assertGreaterEqual(agent.capture_jpeg.call_count,1)
                agent.stop()
                worker.join(0.4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
            send.assert_not_called()

    def test_voice_replacement_and_f8(self):
        self.assertEqual(route("改成下一页"), ("task","下一页"))
        self.assertEqual(route("小飞，改成下一页"), ("task","下一页"))
        app = SkydiveApp.__new__(SkydiveApp)
        app.agent, app.root, app._log = Mock(), Mock(), Mock()
        app._approval, app._closing = None, False
        app.running = app.voice_active = True
        app.task_var, app.start_task = Mock(), Mock()
        app.voice_auto = Mock()
        app.voice_auto.get.return_value = True
        app._stop_lock = threading.Lock()
        app._interrupt = 3
        app._handle_voice_command(("task","下一页",3))
        app.agent.stop.assert_called()
        app._fast_stop()
        app.running = False
        app._drain_voice()
        app.start_task.assert_not_called()
        app._handle_voice_command(("task","上一页",3))
        app.start_task.assert_not_called()
        app._handle_voice_command(("task","下一页",4))
        app.start_task.assert_called_once()
