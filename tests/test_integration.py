import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

from skydive.agent import Agent
from skydive.model import OpenAICompatibleClient


class ModelServer:
    def __init__(self, outputs):
        self.outputs = list(outputs)
        self.requests = []
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                parent.requests.append(json.loads(self.rfile.read(length).decode("utf-8")))
                content = parent.outputs.pop(0)
                body = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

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


class IntegrationTests(unittest.TestCase):
    def test_http_model_drives_agent_loop(self):
        outputs = [
            json.dumps({"risk": "safe", "risk_reason": "", "done": False, "message": "打开计算器",
                        "action": {"type": "click", "x": 500, "y": 500, "button": "left", "clicks": 1}},
                       ensure_ascii=False),
            json.dumps({"risk": "safe", "risk_reason": "", "done": True, "message": "完成", "action": None},
                       ensure_ascii=False),
        ]
        server = ModelServer(outputs)
        server.start()
        self.addCleanup(server.stop)
        client = OpenAICompatibleClient(server.base_url, "sk-test", "mock-vision")
        events = []
        agent = Agent(
            client=client,
            instruction="整理当前内容",
            capture_jpeg=lambda: b"fake-jpeg",
            on_event=lambda kind, text="", image=None: events.append((kind, text, image)),
            confirm_callback=None,
            sleep=lambda _seconds: None,
        )
        with patch("skydive.agent.execute_action", return_value="已点击 (500,500)") as execute:
            agent.run()

        execute.assert_called_once()
        self.assertEqual(execute.call_args[0][0]["type"], "click")
        self.assertEqual(len(server.requests), 2)
        second = server.requests[1]["messages"]
        self.assertIn("已点击 (500,500)", second[-2]["content"])
        self.assertEqual(second[-2]["role"], "user")
        self.assertEqual(second[-1]["content"][0]["type"], "text")
        self.assertTrue(any(kind == "done" for kind, _, _ in events))


if __name__ == "__main__":
    unittest.main()
