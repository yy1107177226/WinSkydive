import unittest

from skydive.voice import map_command


class VoiceCommandTests(unittest.TestCase):
    def test_chinese_voice_commands(self):
        self.assertEqual(map_command("暂停"), "pause")
        self.assertEqual(map_command("暂停一下。"), "pause")
        self.assertEqual(map_command("继续"), "resume")
        self.assertEqual(map_command("恢复任务！"), "resume")
        self.assertEqual(map_command("停止"), "stop")
        self.assertEqual(map_command("结束任务"), "stop")
        self.assertEqual(map_command(" 暂 停 "), "pause")

    def test_unknown_phrase_is_ignored(self):
        self.assertIsNone(map_command("打开浏览器"))
        self.assertIsNone(map_command(""))
        self.assertIsNone(map_command(None))


if __name__ == "__main__":
    unittest.main()
