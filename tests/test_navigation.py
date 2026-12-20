import unittest
from unittest.mock import Mock, patch
from skydive.agent import Agent, StopToken
from skydive.live import shortcut
from skydive.navigation import destination, matches, navigate
from skydive.model import parse_decision


class Navigation(unittest.TestCase):
    def test_routes(self):
        for text in ("打开 ChatGPT 官网","打开ChatGPT官网","请帮我进入 chat gpt 的官方网站"):
            self.assertEqual(shortcut(text)["url"],"https://chatgpt.com/")
        self.assertEqual(destination("访问 https://github.com/openai"), "https://github.com/openai")
        for text in ("打开 file:///test","打开 javascript:foo","打开 https://a.com@b.com","打开记事本","打开 ChatGPT 官网并发送消息"):
            self.assertIsNone(destination(text))

    def test_exact(self):
        url = "https://chatgpt.com/"
        self.assertTrue(matches(url, "https://chatgpt.com"))
        for bad in ("http://chatgpt.com", "https://chatgpt.com.example.org", "https://chatgpt.com:444", "https://chatgpt.com/login",""):
            self.assertFalse(matches(url,bad))

    def test_retry_checks_only(self):
        token = Mock()
        token.is_set.return_value = token.wait.return_value = False
        with patch("skydive.navigation.os.startfile") as launch, patch(
            "skydive.navigation.current_url",side_effect=["","","https://chatgpt.com"]):
            self.assertTrue(navigate("https://chatgpt.com/",token))
            launch.assert_called_once()

    def test_unverified_not_done(self):
        for ok in (False,True):
            screen, log = Mock(),Mock()
            with patch("skydive.agent.navigate", return_value=ok):
                Agent(None,"打开 ChatGPT 官网",screen,log,None).run()
            self.assertEqual(log.call_args.args[0], "done" if ok else "stopped")
            screen.assert_not_called()

    def test_cancelled(self):
        token = StopToken()
        token.stop()
        with patch("skydive.navigation.os.startfile") as launch:
            self.assertFalse(navigate("https://chatgpt.com/",token))
            launch.assert_not_called()

    def test_click_fallback_and_handoff(self):
        client,log = Mock(),Mock()
        client.decide.return_value = parse_decision('{"done":true,"handoff":true,"message":"登录后继续"}')
        for allowed in (False,True):
            agent = Agent(client,"点击设置",lambda:b"frame",log,None)
            agent.authorize_model = Mock(return_value=allowed)
            with patch.object(agent,"_local_click",return_value=False):
                agent.run()
            agent.authorize_model.assert_called_once()
            self.assertEqual(client.decide.call_count,int(allowed))
        self.assertEqual(log.call_args.args[0],"stopped")
