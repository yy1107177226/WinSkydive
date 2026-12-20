import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from skydive import logbook
from skydive.logbook import append_log, log_path, parse_line, read_recent_entries


class LogbookTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.env = patch.dict(os.environ, {"APPDATA": self.tmp.name})
        self.env.start()
        self.addCleanup(self.env.stop)

    def test_append_and_read_entries(self):
        append_log("user", "任务：打开记事本")
        append_log("error", "第一行\n第二行")
        path = log_path()
        self.assertEqual(path.parent, Path(self.tmp.name) / "WinSkydive" / "logs")
        raw = path.read_text(encoding="utf-8")
        self.assertIn("[user] 任务：打开记事本", raw)
        self.assertIn("第一行\\n第二行", raw)
        entries = read_recent_entries()
        self.assertEqual(len(entries), 2)
        self.assertEqual(entries[0][0], "user")
        self.assertTrue(entries[0][1].endswith("任务：打开记事本"))
        self.assertEqual(entries[1][0], "error")
        self.assertTrue(entries[1][1].endswith("第一行\\n第二行"))

    def test_tail_limit_returns_latest_entries(self):
        for index in range(5):
            append_log("action", f"第{index}步")
        entries = read_recent_entries(limit=2)
        self.assertEqual(len(entries), 2)
        self.assertIn("第3步", entries[0][1])
        self.assertIn("第4步", entries[1][1])

    def test_rotation_keeps_previous_entries(self):
        with patch.object(logbook, "MAX_LOG_BYTES", 1):
            append_log("user", "旧日志")
            append_log("user", "新日志")
        backup = log_path().with_name(log_path().name + ".1")
        self.assertTrue(backup.exists())
        entries = read_recent_entries()
        self.assertEqual(len(entries), 2)
        self.assertIn("旧日志", entries[0][1])
        self.assertIn("新日志", entries[1][1])

    def test_missing_file_and_unparsed_line(self):
        self.assertEqual(read_recent_entries(), [])
        self.assertEqual(parse_line("plain line"), ("system", "plain line"))


if __name__ == "__main__":
    unittest.main()
