import io
import json
import threading
import unittest
from unittest.mock import Mock, patch

from skydive.agent import Agent
from skydive.browser import Browser
from skydive.model import OpenAICompatibleClient
from skydive.realtime import Snapshot
from skydive.sequences import local_lead
from skydive.streaming import DecisionStream, StreamError


CTX = (11, 22, 1920, 1080, "test")
SEARCH = [dict(type="key", keys=["ctrl", "l"]), dict(type="type", text="蓝色"),
          dict(type="key", keys=["enter"])]


def event(text="", finish=None):
    choice = dict(index=0, delta=dict(content=text), finish_reason=finish)
    return b"data: " + json.dumps({"choices": [choice]}, ensure_ascii=False).encode() + b"\n\n"


def record(action, seq, total=3):
    return json.dumps(dict(seq=seq, total=total, risk="safe", action=action),
                      ensure_ascii=False) + "\n"


END = event(finish="stop") + b"data: [DONE]\n\n"


class StreamTests(unittest.TestCase):
    def test_split_records_and_unicode(self):
        progress = Mock()
        text = "".join(record(a, n) for n, a in enumerate(SEARCH, 1))
        body = b": ping\n\n" + b"".join(event(text[i:i+5]) for i in range(0, len(text), 5)) + END
        result = DecisionStream(progress).read(io.BytesIO(body))
        self.assertEqual(json.loads(result)["actions"], SEARCH)
        self.assertEqual([c.args[0] for c in progress.call_args_list], [SEARCH[:1], SEARCH[:2]])

    def test_invalid_sequences_do_not_release_final_action(self):
        first = event(record(SEARCH[0], 1))
        for body in (first, first + END, first + first + END, first + event(record(SEARCH[2], 3)) + END,
                     first + event(finish="length") + END, first + b"data: [DONE]\n\n",
                     first + event(record(SEARCH[1], 2, 2)) + END):
            progress = Mock()
            with self.assertRaises(StreamError):
                DecisionStream(progress).read(io.BytesIO(body))
            progress.assert_called_once_with(SEARCH[:1], 3)

    def test_pretty_printed_single_response_and_cancel(self):
        callback = Mock()
        text = json.dumps({"done":True, "risk":"safe"}, indent=2)
        self.assertEqual(DecisionStream(callback).read(io.BytesIO(event(text) + END)), text)
        callback.assert_not_called()
        with self.assertRaises(StreamError):
            DecisionStream(callback, lambda: True).read(io.BytesIO(event(text) + END))

    def test_local_lead_requires_unambiguous_instruction(self):
        self.assertEqual(local_lead("搜索蓝色，然后总结结果"), SEARCH)
        self.assertEqual(len(local_lead("向上翻两页接着帮我分析")), 2)
        for task in ("搜索蓝色然后点击链接", "搜索蓝色然后不要总结", "搜索蓝色然后总结密码",
                     "搜索天气然后告诉我并删除", "在这里查找蓝色然后总结"):
            self.assertIsNone(local_lead(task))


class RunningTests(unittest.TestCase):
    def setUp(self):
        self.snap = Snapshot()
        self.snap.tab, self.snap.document = "tab", "doc"
        browser = Browser(CTX[:2], "Edge")
        browser.page = Mock(return_value=self.snap)
        browser.matches_search = Mock(return_value=True)
        self.client = OpenAICompatibleClient("https://model.test/v1", "test", "gpt-6.1-terra")
        self.client.browser_plans = True
        self.events = []
        self.agent = Agent(self.client, "帮我查一下蓝色", Mock(), lambda *args: self.events.append(args),
                           Mock(return_value=False), context=lambda: CTX, realtime=True, browser=browser)
        self.agent._wait_for_search_navigation = Mock()
        self.enterContext(patch("skydive.realtime.read_uia", return_value=self.snap))
        frames = self.enterContext(patch("skydive.agent.Frames")).return_value
        frames.next.return_value = b"jpeg"
        frames.current_ctx = CTX
        self.send = self.enterContext(patch("skydive.agent.execute_action", return_value="ok"))
        self.post = self.enterContext(patch.object(self.client._opener, "open"))

    def response(self, data):
        response = Mock()
        response.__enter__ = Mock(return_value=response)
        response.__exit__ = Mock(return_value=False)
        response.headers.get_content_type.return_value = "text/event-stream"
        response.stream_text = None
        response.readline = io.BytesIO(data).readline
        return response

    def test_interleaved_dispatch_and_final_enter(self):
        signals = [threading.Event(), threading.Event()]
        self.send.side_effect = lambda action, *a, **kw: (
            signals[SEARCH.index(action)].set() if action in SEARCH[:2] else None) or "ok"
        body = b"".join(event(record(a, i)) for i, a in enumerate(SEARCH, 1)) + END
        response = self.response(body)
        read = response.readline
        observations = []
        def delayed(size):
            line = read(size)
            if line == b"\n" and len(observations) < 2:
                observations.append(signals[len(observations)].wait(1))
            if line == b"data: [DONE]\n":
                observations.append(self.send.call_count == 2)
            return line
        response.readline = delayed
        self.post.side_effect = [response, self.response(event('{"done":true}') + END)]
        self.agent.run()
        self.assertEqual(observations, [True, True, True], self.events)
        self.assertEqual([c.args[0] for c in self.send.call_args_list], SEARCH)
        self.assertEqual(self.events[-1][0], "done", self.events)
        self.assertEqual(self.post.call_count, 2)
        self.assertTrue(json.loads(self.post.call_args.args[0].data)["stream"])

    def test_interrupted_stream_does_not_retry_or_submit(self):
        signal = threading.Event()
        self.send.side_effect = lambda *a, **kw: signal.set() or "ok"
        response = self.response(event(record(SEARCH[0], 1)))
        read = response.readline
        def disconnect(size):
            line = read(size)
            if not line:
                signal.wait(1)
            return line
        response.readline = disconnect
        self.post.return_value = response
        self.agent.run()
        self.assertEqual(self.events[-1][0], "error")
        self.send.assert_called_once()
        self.post.assert_called_once()

    def test_manual_stop_discards_queued_actions(self):
        self.send.side_effect = lambda *a, **kw: self.agent.stop() or "ok"
        body = b"".join(event(record(a, i)) for i, a in enumerate(SEARCH, 1)) + END
        self.post.return_value = self.response(body)
        self.agent.run()
        self.send.assert_called_once()
        self.post.assert_called_once()
        self.assertEqual(self.events[-1][0], "stopped")

    def test_block_bad_first_action(self):
        self.post.return_value = self.response(event(record(SEARCH[2], 1)) + event(record(SEARCH[1], 2))
                                                  + event(record(SEARCH[2], 3)) + END)
        self.agent.run()
        self.send.assert_not_called()
        self.post.assert_called_once()

    def test_budget_prevents_dispatch_of_first_line(self):
        self.agent.max_steps = 2
        self.post.return_value = self.response(
            b"".join(event(record(a, i)) for i, a in enumerate(SEARCH, 1)) + END)
        self.agent.run()
        self.send.assert_not_called()
        self.post.assert_called_once()

    def test_bad_terminal_step_is_never_retried(self):
        actions = SEARCH[:2] + [{"type":"key", "keys":["ctrl","v"]}]
        self.post.return_value = self.response(
            b"".join(event(record(a, i)) for i, a in enumerate(actions, 1)) + END)
        self.agent.run()
        self.assertEqual([c.args[0] for c in self.send.call_args_list], SEARCH[:2])
        self.post.assert_called_once()
        self.assertEqual(self.events[-1][0], "error")

    def test_local_prefix_only_one_model_call(self):
        self.agent.instruction = "搜索蓝色，然后总结结果"
        self.post.return_value = self.response(event('{"done":true}') + END)
        self.agent.run()
        self.assertEqual([c.args[0] for c in self.send.call_args_list], SEARCH)
        self.post.assert_called_once()
        messages = json.loads(self.post.call_args.args[0].data)["messages"]
        self.assertEqual(json.loads(messages[2]["content"])["actions"], SEARCH)
        self.assertEqual(self.events[-1][0], "done")
