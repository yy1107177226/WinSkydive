import queue
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from skydive import config
from skydive.app import SkydiveApp
from skydive.desktop import requires_confirmation


class InlineTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        directory = patch.object(config, "config_dir", return_value=Path(folder.name))
        directory.start()
        self.addCleanup(directory.stop)
        self.target = (101, 202)
        active = patch("skydive.app.foreground", return_value=self.target)
        self.foreground = active.start()
        self.addCleanup(active.stop)
        self.app = SkydiveApp.__new__(SkydiveApp)
        self.app.events = queue.Queue()
        self.app._request_confirmation = Mock(return_value=True)
        self.agent = Mock()
        self.agent.client.endpoint = "https://api.deepseek.com/chat/completions"
        self.agent.client.controls_only = False
        self.agent.token.is_set.return_value = False

    def test_remember_only_exact_endpoint_and_scope(self):
        with patch("skydive.app.messagebox.askyesno", side_effect=AssertionError):
            for _ in range(2):
                self.app._run_agent(self.agent, self.target)
            self.app._request_confirmation.assert_called_once()
            self.assertEqual(self.agent.run.call_count, 2)
            self.assertFalse(config.sharing_allowed(self.agent.client.endpoint, True))
            self.assertFalse(config.sharing_allowed("https://other.example", False))
            config.forget_sharing()
            self.assertFalse(config.sharing_allowed(self.agent.client.endpoint, False))

    def test_denied_before_capture(self):
        self.app._request_confirmation.return_value = False
        self.app._run_agent(self.agent, self.target)
        self.agent.run.assert_not_called()
        self.assertFalse(config.sharing_allowed(self.agent.client.endpoint, False))

    def test_cancelled_approval_never_persists(self):
        self.agent.token.is_set.return_value = True
        self.app._run_agent(self.agent, self.target)
        self.agent.run.assert_not_called()
        self.assertFalse(config.sharing_allowed(self.agent.client.endpoint, False))

    def test_old_default_and_new_preference(self):
        app = self.app
        app.stepwise_var, app.controls_only, app.max_steps_var = Mock(), Mock(), Mock()
        app._apply_profile, app._refresh_profile_selector = Mock(), Mock()
        for explicit in (False, True):
            config.save_config(dict(stepwise=True, inline_review=explicit, controls_only=True))
            app._load_settings()
            app.stepwise_var.set.assert_called_with(explicit)
            app.controls_only.set.assert_called_with(True)

    def test_safe_click_and_sensitive_click(self):
        result = Mock(risk="safe", action={"type":"click","x":500,"y":12})
        self.assertFalse(requires_confirmation("打开chatgpt官网",False,result)[0])
        self.assertTrue(requires_confirmation("删除文件",False,result)[0])

