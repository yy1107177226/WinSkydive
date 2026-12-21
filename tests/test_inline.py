import json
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

    def test_remember_across_endpoints_modes_and_legacy_file(self):
        deepseek = self.agent.client.endpoint
        terra = "https://runtk.pro/v1/chat/completions"
        path = config.config_dir() / "sharing.json"
        path.write_text(json.dumps(config._sharing_key(deepseek, False)), encoding="utf-8")
        for endpoint, controls in [(deepseek, False), (terra, False), (terra, True),
                                   (deepseek, False), (terra, False), (terra, True)]:
            self.agent.client.endpoint = endpoint
            self.agent.client.controls_only = controls
            self.app._run_agent(self.agent, self.target)
        self.assertEqual(self.app._request_confirmation.call_count, 2)
        self.assertEqual(self.agent.run.call_count, 6)
        self.assertNotIn("runtk", path.read_text(encoding="utf-8"))
        config.forget_sharing(terra, False)
        self.assertFalse(config.sharing_allowed(terra, False))
        self.assertTrue(config.sharing_allowed(terra, True))
        self.assertTrue(config.sharing_allowed(deepseek, False))
        config.forget_sharing()
        self.assertFalse(config.sharing_allowed(terra, True))
        self.assertFalse(config.sharing_allowed(deepseek, False))

    def test_settings_grant_skips_inline_without_expanding_scope(self):
        app = self.app
        app.sharing_label, app.sharing_button, app._log = Mock(), Mock(), Mock()
        app.api_key_var, app.base_url_var, app.model_var, app.controls_only = Mock(), Mock(), Mock(), Mock()
        app.api_key_var.get.return_value = "test-only"
        app.base_url_var.get.return_value = "https://runtk.pro/v1/"
        app.model_var.get.return_value = "gpt-6.1-terra"
        app.controls_only.get.return_value = False
        app.save_settings = Mock(return_value=False)
        self.agent.client.endpoint = endpoint = "https://runtk.pro/v1/chat/completions"
        app._refresh_sharing()
        app._change_sharing()
        self.assertFalse(config.sharing_allowed(endpoint, False))
        app.save_settings.return_value = True
        app._change_sharing()
        app._run_agent(self.agent, self.target)
        app._request_confirmation.assert_not_called()
        self.agent.run.assert_called_once()
        self.assertFalse(config.sharing_allowed(endpoint, True))
        self.assertFalse(config.sharing_allowed(endpoint + "/other", False))
        app._change_sharing()
        self.assertFalse(config.sharing_allowed(endpoint, False))

    def test_corrupt_sharing_file_is_not_consent(self):
        path = config.config_dir() / "sharing.json"
        for data in ("{", "true", "{}", "[null, false, {}, []]", '"*"'):
            path.write_text(data, encoding="utf-8")
            self.assertFalse(config.sharing_allowed(self.agent.client.endpoint, False))

    def test_cancelled_approval_never_persists(self):
        self.agent.token.is_set.return_value = True
        self.app._run_agent(self.agent, self.target)
        self.agent.run.assert_not_called()
        self.assertFalse(config.sharing_allowed(self.agent.client.endpoint, False))

    def test_old_default_and_new_preference(self):
        app = self.app
        app.stepwise_var, app.controls_only, app.max_steps_var = Mock(), Mock(), Mock()
        app.conversation_enabled = Mock()
        app._apply_profile, app._refresh_profile_selector = Mock(), Mock()
        for explicit in (False, True):
            config.save_config(dict(stepwise=True, inline_review=explicit, controls_only=True))
            app._load_settings()
            app.stepwise_var.set.assert_called_with(explicit)
            app.controls_only.set.assert_called_with(True)
            app.conversation_enabled.set.assert_called_with(True)

    def test_safe_click_and_sensitive_click(self):
        result = Mock(risk="safe", action={"type":"click","x":500,"y":12})
        self.assertFalse(requires_confirmation("打开chatgpt官网",False,result)[0])
        self.assertTrue(requires_confirmation("删除文件",False,result)[0])

