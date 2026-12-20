import base64
import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from skydive.model import (
    SYSTEM_PROMPT,
    InvalidModelOutput,
    ModelError,
    OpenAICompatibleClient,
    parse_decision,
)


class ParseDecisionTests(unittest.TestCase):
    def test_parses_plain_and_fenced_json(self):
        action = {"type": "click", "x": 100, "y": 200, "button": "left", "clicks": 1}
        content = json.dumps({"risk": "safe", "risk_reason": "", "done": False, "message": "点一下", "action": action})
        result = parse_decision(content)
        self.assertEqual(result.action, action)
        self.assertFalse(result.done)
        fenced = parse_decision("```json\n" + content + "\n```")
        self.assertEqual(fenced.action, action)

    def test_rejects_invalid_output(self):
        bad_payloads = [
            "not json",
            "[]",
            json.dumps({"risk": "unknown", "done": True, "action": None}),
            json.dumps({"risk": "safe", "done": True, "action": {"type": "wait", "seconds": 1}}),
            json.dumps({"risk": "safe", "done": False, "action": None}),
            json.dumps({"risk": "safe", "done": "false", "action": None}),
        ]
        for payload in bad_payloads:
            with self.subTest(payload=payload):
                with self.assertRaises(InvalidModelOutput):
                    parse_decision(payload)

    def test_accepts_finish_and_null_action(self):
        content = json.dumps({"risk": "safe", "done": True, "message": "完成", "action": None})
        result = parse_decision(content)
        self.assertTrue(result.done)
        self.assertEqual(result.message, "完成")

    def test_prompt_prefers_browser_address_bar_over_run_dialog(self):
        self.assertIn('["ctrl","l"]', SYSTEM_PROMPT)
        self.assertIn("不要用 Win+R", SYSTEM_PROMPT)


class ClientValidationTests(unittest.TestCase):
    def test_requires_configuration(self):
        with self.assertRaises(ValueError):
            OpenAICompatibleClient("", "key", "model")
        with self.assertRaises(ValueError):
            OpenAICompatibleClient("api.example.com/v1", "key", "model")
        with self.assertRaises(ValueError):
            OpenAICompatibleClient("https://api.example.com/v1", "", "model")
        with self.assertRaises(ValueError):
            OpenAICompatibleClient("https://api.example.com/v1", "key", "")

    def test_endpoint_handling(self):
        client = OpenAICompatibleClient("https://api.example.com/v1/", "key", "model")
        self.assertEqual(client.endpoint, "https://api.example.com/v1/chat/completions")
        full = OpenAICompatibleClient("https://api.example.com/v1/chat/completions", "key", "model")
        self.assertEqual(full.endpoint, "https://api.example.com/v1/chat/completions")


class MockServer:
    def __init__(self):
        self.requests = []
        self.responses = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                parent.requests.append({
                    "path": self.path,
                    "auth": self.headers.get("Authorization"),
                    "payload": payload,
                })
                status, body = parent.responses.pop(0)
                encoded = body.encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(encoded)))
                self.end_headers()
                self.wfile.write(encoded)

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.server.server_port}/v1"

    def start(self):
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)


class ClientHttpTests(unittest.TestCase):
    def setUp(self):
        self.mock = MockServer()
        self.mock.start()

    def tearDown(self):
        self.mock.stop()

    def test_sends_instruction_history_and_image(self):
        content = json.dumps({"risk": "safe", "done": True, "message": "好了", "action": None})
        self.mock.responses.append((200, json.dumps({"choices": [{"message": {"content": content}}]})))
        client = OpenAICompatibleClient(self.mock.base_url, "sk-test", "vision-model")
        result = client.decide("打开记事本", [{"decision": {"action": "old"}, "result": "已点击"}], b"\xff\xd8fakejpeg")
        self.assertTrue(result.done)
        request = self.mock.requests[0]
        self.assertEqual(request["path"], "/v1/chat/completions")
        self.assertEqual(request["auth"], "Bearer sk-test")
        payload = request["payload"]
        self.assertEqual(payload["model"], "vision-model")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["messages"][1]["content"], "用户任务：打开记事本")
        self.assertEqual(payload["messages"][2]["role"], "assistant")
        self.assertIn("已点击", payload["messages"][3]["content"])
        content_items = payload["messages"][4]["content"]
        data_url = content_items[1]["image_url"]["url"]
        self.assertTrue(data_url.startswith("data:image/jpeg;base64,"))
        self.assertEqual(base64.b64decode(data_url.split(",", 1)[1]), b"\xff\xd8fakejpeg")

    def test_http_error_is_sanitized(self):
        self.mock.responses.append((401, json.dumps({"error": {"message": "secret echo"}})))
        client = OpenAICompatibleClient(self.mock.base_url, "sk-test", "vision-model")
        with self.assertRaises(ModelError) as ctx:
            client.decide("x", [], b"jpeg")
        self.assertIn("HTTP 401", str(ctx.exception))
        self.assertNotIn("secret echo", str(ctx.exception))

    def test_malformed_envelope_raises_model_error(self):
        self.mock.responses.append((200, json.dumps({"unexpected": True})))
        client = OpenAICompatibleClient(self.mock.base_url, "sk-test", "vision-model")
        with self.assertRaises(ModelError):
            client.decide("x", [], b"jpeg")


if __name__ == "__main__":
    unittest.main()
