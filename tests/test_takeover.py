import threading
import unittest
from unittest.mock import Mock, patch

from skydive import desktop
from skydive.app import SkydiveApp
from skydive.agent import Agent
from skydive.takeover import Takeover, _Input


class TakeoverTests(unittest.TestCase):
    def setUp(self):
        self.approving = False
        self.monitor = Takeover(Mock(), lambda: self.approving)
        self.packet = _Input()
        self.mouse = self.packet.data.mouse

    def test_mouse_noise_click_and_scroll(self):
        self.mouse.x = 2
        self.assertFalse(self.monitor._physical(self.packet))
        self.mouse.y = -6
        self.assertTrue(self.monitor._physical(self.packet))
        self.mouse.x = self.mouse.y = 0
        for button in (1, 4, 16, 0x400, 0x800):
            self.mouse.buttons = button
            self.assertTrue(self.monitor._physical(self.packet))
        self.approving = True
        self.assertFalse(self.monitor._physical(self.packet))
        self.approving = False
        self.mouse.buttons = 2
        self.assertFalse(self.monitor._physical(self.packet))

    def test_submit_key_up_is_ignored_but_new_press_stops(self):
        self.packet.header.kind = 1
        self.packet.data.keyboard.flags = 1
        self.assertFalse(self.monitor._physical(self.packet))
        self.packet.data.keyboard.flags = 0
        self.assertTrue(self.monitor._physical(self.packet))
        self.monitor.close()
        self.assertFalse(self.monitor._physical(self.packet))

    def test_agent_input_tag_and_mouse_jitter_are_ignored(self):
        self.mouse.extra = desktop.INPUT_TAG
        self.mouse.buttons = 1
        self.assertFalse(self.monitor._physical(self.packet))
        self.mouse.extra = self.mouse.buttons = 0
        for delta in [2, -2] * 10:
            self.mouse.x = delta
            self.assertFalse(self.monitor._physical(self.packet))
        self.packet.header.kind = 1
        self.packet.data.keyboard.extra = desktop.INPUT_TAG
        self.assertFalse(self.monitor._physical(self.packet))
        self.packet.data.keyboard.extra = 0
        self.assertTrue(self.monitor._physical(self.packet))

    def test_absolute_pointer_uses_displacement(self):
        self.mouse.flags = 1
        self.mouse.x = 32000
        self.assertFalse(self.monitor._physical(self.packet))
        self.mouse.x += 400
        self.assertTrue(self.monitor._physical(self.packet))

    def test_stop_invalidates_queued_voice_and_ignores_stale_owner(self):
        app = SkydiveApp.__new__(SkydiveApp)
        app._stop_lock = threading.Lock()
        app._approval = None
        app._interrupt = 5
        app._pending_voice = "pending"
        agent = app.agent = Agent(None, "test", None, Mock(), None)
        with patch.object(Takeover, "start", return_value=True):
            self.assertTrue(app._watch_input(agent))
        monitor = app._takeover
        monitor.on_input()
        self.assertTrue(agent.token.is_set())
        self.assertTrue(app._taken_over)
        self.assertIsNone(app._pending_voice)
        self.assertEqual(app._interrupt, 6)
        app.agent = Mock()
        monitor.on_input()
        app.agent.stop.assert_not_called()

    @unittest.skipUnless(desktop.IS_WINDOWS, "Windows Raw Input")
    def test_native_registration_is_released(self):
        for _ in range(2):
            monitor = Takeover(Mock(), lambda: False)
            try:
                self.assertTrue(monitor.start())
            finally:
                monitor.close()
            self.assertFalse(monitor.thread.is_alive())
