import unittest
from unittest.mock import Mock, mock_open, patch

from skydive import local_model
from skydive.local_model import LocalModelError, LocalServer


class LocalModelTests(unittest.TestCase):
    def test_unavailable_assets_are_reported(self):
        server = LocalServer()
        with patch.object(local_model, "available", return_value=False):
            with self.assertRaises(LocalModelError):
                server.start()

    def test_healthy_external_server_is_reused_and_warmed(self):
        server = LocalServer()
        with patch.object(local_model, "available", return_value=True), \
                patch.object(local_model, "healthy", return_value=True), \
                patch.object(local_model, "_warmup") as warmup, \
                patch.object(local_model.subprocess, "Popen") as popen:
            self.assertFalse(server.start())
        warmup.assert_called_once_with()
        popen.assert_not_called()

    def test_process_launch_warmup_and_stop(self):
        proc = Mock()
        proc.poll.return_value = None
        popen = Mock(return_value=proc)
        with patch.object(local_model, "available", return_value=True), \
                patch.object(local_model, "healthy", side_effect=[False, True]), \
                patch.object(local_model, "_warmup") as warmup, \
                patch.object(local_model.subprocess, "Popen", popen), \
                patch("builtins.open", mock_open()):
            server = LocalServer()
            self.assertTrue(server.start())
            self.assertTrue(server.started_by_us())
            server.stop()
        command = popen.call_args.args[0]
        self.assertIn("llama-server.exe", command[0])
        self.assertIn("--mmproj", command)
        self.assertIn("127.0.0.1", command)
        self.assertEqual(command[command.index("--port") + 1], str(local_model.PORT))
        warmup.assert_called_once_with()
        proc.terminate.assert_called_once_with()
        self.assertFalse(server.started_by_us())


if __name__ == "__main__":
    unittest.main()
