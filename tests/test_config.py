import base64
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skydive.config import (
    DEFAULTS,
    _dpapi_transform,
    clear_api_key,
    config_path,
    credentials_path,
    load_api_key,
    load_config,
    sanitize,
    save_api_key,
    save_config,
)


class ConfigTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"APPDATA": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_missing_file_returns_defaults(self):
        self.assertEqual(load_config(), DEFAULTS)
        self.assertEqual(config_path().parent, Path(self.tmp.name) / "WinSkydive")

    def test_save_round_trip_without_api_key(self):
        clean = save_config({
            "base_url": " https://example.test/v1 ",
            "model": " vision-1 ",
            "max_steps": 999,
            "stepwise": True,
            "api_key": "sk-must-not-be-written",
            "OPENAI_API_KEY": "sk-also-not",
        })
        self.assertEqual(clean["base_url"], "https://example.test/v1")
        self.assertEqual(clean["model"], "vision-1")
        self.assertEqual(clean["max_steps"], 50)
        self.assertTrue(clean["stepwise"])
        raw = config_path().read_text(encoding="utf-8")
        self.assertNotIn("sk-must-not-be-written", raw)
        self.assertNotIn("sk-also-not", raw)
        stored = json.loads(raw)
        self.assertNotIn("api_key", stored)
        self.assertEqual(load_config(), clean)

    def test_invalid_values_are_sanitized(self):
        result = sanitize({
            "base_url": "   ",
            "model": 5,
            "max_steps": 0,
            "stepwise": "yes",
            "api_key": "secret",
        })
        self.assertEqual(result["base_url"], DEFAULTS["base_url"])
        self.assertEqual(result["model"], DEFAULTS["model"])
        self.assertEqual(result["max_steps"], 1)
        self.assertFalse(result["stepwise"])
        self.assertNotIn("api_key", result)
        self.assertEqual(sanitize("bad"), DEFAULTS)

    def test_corrupt_file_falls_back_to_defaults(self):
        path = config_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_config(), DEFAULTS)

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI only")
    def test_api_key_is_encrypted_and_round_trips(self):
        save_api_key(" sk-dpapi-test-secret ")
        stored = credentials_path().read_text(encoding="utf-8")
        self.assertNotIn("sk-dpapi-test-secret", stored)
        self.assertEqual(load_api_key(), "sk-dpapi-test-secret")
        saved_config = config_path().read_text(encoding="utf-8") if config_path().exists() else ""
        self.assertNotIn("sk-dpapi-test-secret", saved_config)
        clear_api_key()
        self.assertEqual(load_api_key(), "")

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI only")
    def test_invalid_credentials_return_empty(self):
        path = credentials_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        self.assertEqual(load_api_key(), "")
        path.write_text(json.dumps({"api_keys_protected": "not-base64!"}), encoding="utf-8")
        self.assertEqual(load_api_key(), "")
        save_api_key("sk-valid-key")
        stored = json.loads(path.read_text(encoding="utf-8"))
        stored["api_keys_protected"] = "AAAA"
        path.write_text(json.dumps(stored), encoding="utf-8")
        self.assertEqual(load_api_key(), "")

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI only")
    def test_profile_keys_are_kept_separately(self):
        save_api_key("sk-one", "profile-a")
        save_api_key("sk-two", "profile-b")
        self.assertEqual(load_api_key("profile-a"), "sk-one")
        self.assertEqual(load_api_key("profile-b"), "sk-two")
        clear_api_key("profile-a")
        self.assertEqual(load_api_key("profile-a"), "")
        self.assertEqual(load_api_key("profile-b"), "sk-two")

    @unittest.skipUnless(sys.platform == "win32", "Windows DPAPI only")
    def test_legacy_single_key_maps_to_default_profile(self):
        token = base64.b64encode(_dpapi_transform(b"sk-legacy", True)).decode("ascii")
        path = credentials_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"api_key_protected": token}), encoding="utf-8")
        self.assertEqual(load_api_key("default"), "sk-legacy")
        save_api_key("sk-new", "other")
        self.assertEqual(load_api_key("default"), "sk-legacy")
        self.assertEqual(load_api_key("other"), "sk-new")

    def test_profiles_round_trip_with_active_selection(self):
        clean = save_config({
            "profiles": [
                {"id": "a", "base_url": "https://api.deepseek.com", "model": "deepseek-flash", "remember_key": True},
                {"id": "b", "base_url": "https://api.openai.com/v1", "model": "gpt-4.1-mini", "remember_key": False},
            ],
            "active_profile": "b",
            "max_steps": 20,
            "stepwise": True,
        })
        self.assertEqual(clean["base_url"], "https://api.openai.com/v1")
        self.assertEqual(clean["model"], "gpt-4.1-mini")
        self.assertFalse(clean["remember_key"])
        self.assertEqual(clean["active_profile"], "b")
        loaded = load_config()
        self.assertEqual([item["id"] for item in loaded["profiles"]], ["a", "b"])
        self.assertEqual(loaded, clean)


if __name__ == "__main__":
    unittest.main()
