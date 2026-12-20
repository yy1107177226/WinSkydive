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
from skydive.realtime import Targets, changed, thumbnail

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
        self.agent = Agent(self.client, "打开设置", Mock(return_value=jpeg("black")),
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

    def test_moved_control(self):
        agent = self.make()
        with patch("skydive.realtime.read_uia", side_effect=[{"U0":ROW}, {}]), \
                patch("skydive.agent.execute_action") as send:
            agent.run()
        send.assert_not_called()
        self.assertIn("已移动", self.log[-1][1])

    def test_dom_uses_no_mouse(self):
        browser = Mock(owner=CTX[:2])
        browser.scan.return_value = {"D1": dict(name="设置", role="BUTTON", batch="private")}
        agent = self.make("D1", browser)
        with patch("skydive.agent.execute_action") as send:
            agent.run()
        browser.click.assert_called_once()
        send.assert_not_called()
        controls = self.client.decide.call_args.kwargs["controls"]
        self.assertNotIn("batch", controls["D1"])

    def test_dom_failure_no_replay(self):
        browser = Mock(owner=CTX[:2])
        browser.scan.return_value = {"D1": ROW}
        browser.click.side_effect = RuntimeError("expired")
        with patch("skydive.agent.execute_action") as send:
            self.make("D1", browser).run()
        self.assertEqual(self.log[-1][0], "error")
        send.assert_not_called()
        browser.click.assert_called_once()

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
                self.assertGreater(agent.capture_jpeg.call_count,1)
                agent.stop()
                worker.join(0.4)
                self.assertFalse(worker.is_alive())
            finally:
                release.set()
            send.assert_not_called()

    def test_voice_replacement_and_f8(self):
        self.assertEqual(route("小飞，改成下一页"), ("task","下一页"))
        app = SkydiveApp.__new__(SkydiveApp)
        app.agent, app.root, app._log = Mock(), Mock(), Mock()
        app._approval, app._closing = None, False
        app.running = app.voice_active = True
        app.task_var, app.start_task = Mock(), Mock()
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
