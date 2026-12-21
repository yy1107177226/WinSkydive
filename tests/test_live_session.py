import asyncio
import base64
import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

from skydive.agent import Cancelled
from skydive.app import SkydiveApp
from skydive.gemini_live import LiveAgent, MODEL, TOOL, setup
from skydive.video import DesktopVideo


CTX = (124, 567, 1920, 1080)
KEY = "test-key"
PAGE = json.dumps({"risk": "safe", "action": {"type": "key", "keys": ["pagedown"]}})


def request():
    return {"toolCall": {"functionCalls": [
        {"name": TOOL, "id": "request1", "args": {"decision": PAGE}}
    ]}}


class SessionTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.agent = LiveAgent(KEY, CTX[:2], lambda: CTX, None, Mock(), Mock(return_value=False),
                               False, 8)
        self.now = time.monotonic()
        self.agent.frame = (self.now, CTX, None, b"jpeg")
        self.focus = self.enterContext(patch("skydive.gemini_live.foreground", return_value=CTX[:2]))
        self.execute = self.enterContext(patch("skydive.gemini_live.execute_action"))

    def test_closed_scope(self):
        agent = self.agent
        for words in ("", "输入验证码", "密码"):
            agent._execute(PAGE, agent.frame, words, 0)
        agent._execute(PAGE, (self.now-10, CTX, None, b"jpeg"), "下一页", 0)
        self.execute.assert_not_called()
        self.focus.return_value = (456, 123)
        with self.assertRaises(Cancelled):
            agent._execute(PAGE, agent.frame, "下一页", 0)
        self.assertTrue(agent.token.is_set())
        self.execute.assert_not_called()

    def test_sensitive_enter_requires_review(self):
        enter = json.dumps({"risk":"safe", "action":{"type":"key", "keys":["enter"]}})
        with self.assertRaises(Cancelled):
            self.agent._execute(enter, self.agent.frame, "发消息", 0)
        self.agent.confirm_callback.assert_called_once()
        self.execute.assert_not_called()

    def test_no_duplicate_or_system_keys(self):
        agent = self.agent
        for value in (PAGE, PAGE, PAGE.replace("pagedown", "win")):
            agent._execute(value, agent.frame, "下一页", 0)
        self.execute.assert_called_once()

    async def test_interrupt_drops_old_generation(self):
        frame = self.agent.frame
        await self.agent._receive(None, {"serverContent": {"interrupted": True}})
        self.assertIsNone(self.agent.frame)
        with self.assertRaises(Cancelled):
            self.agent._execute(PAGE, frame, "向下翻页", 0)
        self.execute.assert_not_called()

    async def test_stop_phrase(self):
        with self.assertRaises(Cancelled):
            await self.agent._receive(None, {"serverContent": {"inputTranscription":{"text":"停止"}}})
        self.assertTrue(self.agent.token.is_set())

    def test_overflow(self):
        self.agent._audio_callback(b"data", 320, None, SimpleNamespace(input_overflow=True))
        self.assertTrue(self.agent.token.is_set())
        self.assertTrue(self.agent.audio.empty())

    async def test_partial_caption_is_not_an_instruction(self):
        await self.agent._receive(None, {"serverContent": {
            "interimInputTranscription": {"text": "下一页"}}})
        self.assertFalse(self.agent.transcript)
        self.agent._execute(PAGE, self.agent.frame, self.agent.transcript, 0)
        self.execute.assert_not_called()

    def test_click_outside_target_window_is_blocked(self):
        click = json.dumps({"risk":"safe", "action":{"type":"click", "x":12, "y":12}})
        with patch("skydive.browser.user32") as windows, patch.object(self.agent, "preflight"):
            windows.GetAncestor.return_value = 456
            with self.assertRaises(RuntimeError):
                self.agent._execute(click, self.agent.frame, "点击菜单", 0)
        self.execute.assert_not_called()

    async def test_disconnect_revokes_pending_approval_before_socket_cleanup(self):
        from unittest.mock import AsyncMock
        agent = self.agent
        started = asyncio.Event()
        loop = asyncio.get_running_loop()
        def approve():
            loop.call_soon_threadsafe(started.set)
            return agent.token.wait(2)
        agent.stepwise = True
        agent.confirm_callback = lambda summary: approve()
        async def reply():
            yield '{"setupComplete":{}}'
            yield '{"serverContent":{"inputTranscription":{"text":"下一页"}}}'
            yield json.dumps(request())
            await asyncio.wait_for(started.wait(), 1)
            raise ConnectionError
        ws = AsyncMock()
        replies = reply()
        async def recv():
            return await anext(replies)
        ws.recv.side_effect = recv
        connection = self.enterContext(patch("skydive.gemini_live.connection")).return_value
        connection.__aenter__.return_value = ws
        stopped = []
        connection.__aexit__.side_effect = lambda *args: stopped.append(agent.token.is_set())
        self.enterContext(patch("skydive.gemini_live.DesktopVideo"))
        self.enterContext(patch.object(agent, "_capture", return_value=agent.frame))
        self.enterContext(patch("sounddevice.RawInputStream"))
        with self.assertRaises(ExceptionGroup):
            await agent._supervise()
        self.assertTrue(started.is_set())
        self.assertEqual(stopped, [True])
        self.execute.assert_not_called()

    async def test_loopback_media_tool_feedback_and_stop(self):
        # Real WS framing, synthetic media, mock executor, no cloud traffic.
        from websockets.asyncio.server import serve
        from websockets.asyncio.client import connect
        received = []
        feedback = asyncio.Event()
        async def server(ws):
            received.append(json.loads(await ws.recv()))
            await ws.send('{"setupComplete":{}}')
            sent = False
            async for message in ws:
                item = json.loads(message)
                received.append(item)
                if "video" in item.get("realtimeInput", {}) and not sent:
                    sent = True
                    await ws.send(json.dumps({"serverContent":{"inputTranscription":{"text":"下一页"}}}))
                    await ws.send(json.dumps(request()))
                if "toolResponse" in item:
                    feedback.set()
                    await ws.send('{"serverContent":{"turnComplete":true}}')
                    await ws.wait_closed()
                    return
        async with serve(server, "127.0.0.1", 0) as listener:
            port = listener.sockets[0].getsockname()[1]
            self.enterContext(patch("skydive.gemini_live.connection",
                                    side_effect=lambda key: connect(f"ws://127.0.0.1:{port}", proxy=None)))
            video = self.enterContext(patch("skydive.gemini_live.DesktopVideo")).return_value.start.return_value
            video.closed = False
            video.jpeg.return_value = b"test-only"
            mic = self.enterContext(patch("sounddevice.RawInputStream"))
            mic.return_value.__enter__.return_value.active = True
            self.agent.frame = None
            self.agent._audio_callback(bytes(640), 320, None, SimpleNamespace(input_overflow=False))
            task = asyncio.create_task(self.agent._supervise())
            try:
                await asyncio.wait_for(feedback.wait(), 5)
            finally:
                self.agent.stop()
                await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)
        self.assertEqual(received[0], setup())
        self.assertEqual(received[0]["setup"]["model"], "models/" + MODEL)
        self.assertNotIn(KEY, json.dumps(received))
        media = [item["realtimeInput"] for item in received if "realtimeInput" in item]
        self.assertEqual(sum("video" in m for m in media), 2)
        pcm = next(m["audio"] for m in media if "audio" in m)
        self.assertEqual(base64.b64decode(pcm["data"]), bytes(640))
        self.assertEqual(received[-1]["toolResponse"]["functionResponses"][0]["id"], "request1")
        self.execute.assert_called_once()
        mic.return_value.__exit__.assert_called_once()

    async def test_stop_during_setup(self):
        started = asyncio.Event()
        async def delayed():
            started.set()
            await asyncio.sleep(30)
        self.agent._session = delayed
        task = asyncio.create_task(self.agent._supervise())
        await started.wait()
        self.agent.stop()
        with self.assertRaises(Cancelled):
            await asyncio.wait_for(task, 1)


class VideoTests(unittest.TestCase):
    def test_frame_freshness_and_close(self):
        import numpy as np
        video = DesktopVideo(lambda: CTX, lambda: False)
        now = time.monotonic()
        video.latest = (now, CTX, np.zeros((12, 16, 3), np.uint8))
        self.assertIsNone(video.jpeg(CTX, after=now+1, timeout=0))
        self.assertIsNone(video.jpeg((1,2,3,4), timeout=0))
        self.assertTrue(video.jpeg(CTX, timeout=0).startswith(b"\xff\xd8"))
        video.close()
        self.assertIsNone(video.latest)
        self.assertIsNone(video.jpeg(CTX))

    def test_no_implicit_sharing_from_other_profile(self):
        app = Mock(running=False)
        app.live_key.get.return_value = ""
        with patch.dict("os.environ", {"GEMINI_API_KEY":""}), patch("skydive.app.LiveAgent") as live:
            SkydiveApp._start_live(app)
            live.assert_not_called()
            app.api_key_var.get.assert_not_called()
            app.hide_settings.assert_not_called()
