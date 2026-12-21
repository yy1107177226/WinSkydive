import io
import json
import threading
import unittest
import urllib.request
from http.client import HTTPResponse
from unittest.mock import Mock, patch

from skydive.model import ModelError, OpenAICompatibleClient
from skydive.transport import BODY_LIMIT, IdleHTTPS


def response(body=None, status=200, headers=b"", declared=None):
    if body is None:
        body = json.dumps({"choices": [{"message": {"content": '{"done":true}'}}]}).encode()
    length = len(body) if declared is None else declared
    wire = (f"HTTP/1.1 {status} Test\r\nContent-Length: {length}\r\n".encode()
            + headers + b"\r\n" + body)
    sock = Mock()
    sock.makefile.return_value = io.BytesIO(wire)
    reply = HTTPResponse(sock)
    reply.begin()
    return reply


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.pool = IdleHTTPS()
        self.enterContext(patch("skydive.transport._idle", self.pool))
        self.enterContext(patch("urllib.request.getproxies", return_value={}))
        self.enterContext(patch("urllib.request.proxy_bypass", return_value=False))
        self.factory = self.enterContext(patch("skydive.transport.http.client.HTTPSConnection"))
        self.ready = self.enterContext(patch("skydive.transport.select.select", return_value=([], [], [])))
        self.connections = []

        def create(*args, **kwargs):
            conn = Mock()
            conn.sock.pending.return_value = 0
            conn.getresponse.side_effect = response
            self.connections.append(conn)
            return conn
        self.factory.side_effect = create

    def tearDown(self):
        if self.pool.slot:
            self.pool._expire(self.pool.slot[1])

    def call(self, base="https://model.test/v1", key="test"):
        client = OpenAICompatibleClient(base, key, "test-model")
        self.assertTrue(client.decide("test", [], b"test").done)
        return client.phase_times

    def test_reuse_with_same_endpoint_and_proxy(self):
        with patch("urllib.request.getproxies", return_value={"https":"http://proxy.test:8080"}):
            self.assertIn("建连", self.call())
            self.assertIn("复用连接", self.call())
        self.assertEqual(len(self.connections), 1)
        first = self.connections[0]
        first.connect.assert_called_once()
        first.set_tunnel.assert_called_once_with("model.test")
        self.assertEqual(first.request.call_count, 2)
        self.assertEqual(first.request.call_args.args[1], "/v1/chat/completions")
        self.call()
        self.assertEqual(len(self.connections), 2)
        first.close.assert_called_once()

    def test_separate_accounts_paths_hosts_and_unavailable_sockets(self):
        self.call()
        self.call(key="other")
        self.call("https://model.test/v2", key="other")
        self.call("https://second.test/v2", key="other")
        self.ready.return_value = ([1], [], [])
        self.call("https://second.test/v2", key="other")
        self.assertEqual(len(self.connections), 5)

    def test_failed_post_is_not_replayed(self):
        self.call()
        conn = self.connections[0]
        conn.request.side_effect = ConnectionResetError()
        with self.assertRaises(ModelError):
            self.call()
        self.assertEqual(conn.request.call_count, 2)
        self.assertEqual(len(self.connections), 1)
        self.assertIsNone(self.pool.slot)
        conn.close.assert_called_once()

    def test_https_sse_progress_and_reuse(self):
        self.call()
        client = OpenAICompatibleClient("https://model.test/v1", "test", "gpt-6.1-terra")
        client.browser_plans = True
        action = {"type":"key", "keys":["pagedown"]}
        lines = []
        for i in (1, 2):
            text = json.dumps(dict(seq=i, total=2, risk="safe", action=action)) + "\n"
            choice = {"delta":{"content":text}, "finish_reason":"stop" if i == 2 else None}
            lines.append(b"data: " + json.dumps({"choices":[choice]}).encode() + b"\r\n\r\n")
        body = b"".join(lines) + b"data: [DONE]\r\n\r\n"
        conn = self.connections[0]
        conn.getresponse.side_effect = [response(body, headers=b"Content-Type: text/event-stream; charset=utf-8\r\n"),
                                        response()]
        progress = Mock()
        self.assertEqual(client.decide("test", [], b"jpeg", progress=progress).actions, [action]*2)
        progress.assert_called_once_with([action], 2)
        self.assertIn("首段内容", client.phase_times)
        self.assertTrue(client.decide("test", [], b"jpeg").done)
        self.assertEqual(len(self.connections), 1)

    def test_reject_redirect_error_and_incomplete_or_oversized_bodies(self):
        for reply in [response(status=307, headers=b"Location: https://elsewhere.test\r\n"),
                      response(b"private", 401), response(declared=10000),
                      response(b"x" * (BODY_LIMIT+1))]:
            self.call()
            conn = self.connections[-1]
            conn.getresponse.side_effect = [reply]
            with self.assertRaises(ModelError) as exc:
                self.call()
            self.assertNotIn("private", str(exc.exception))
            self.assertIsNone(self.pool.slot)
            conn.close.assert_called_once()

    def test_idle_timeout_and_exclusive_checkout(self):
        self.pool.lifetime = .03
        closed = threading.Event()
        conn = Mock()
        conn.close.side_effect = closed.set
        self.pool.put("idle", conn)
        self.assertTrue(closed.wait(1))
        self.assertIsNone(self.pool.slot)
        self.pool.lifetime = 30
        self.call()
        key = self.pool.slot[0]
        self.assertIs(self.pool.take(key), self.connections[-1])
        self.assertIsNone(self.pool.take(key))
