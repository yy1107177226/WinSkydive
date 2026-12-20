import unittest
from unittest.mock import Mock, patch

from skydive.card import OverlayCard, HISTORY_H, CARD_W
from skydive.live import shortcut, LiveListener, VoiceRuntime
from skydive.agent import Agent

from skydive.app import SkydiveApp


class VoiceCardTests(unittest.TestCase):
    def setUp(self):
        app = self.app = SkydiveApp.__new__(SkydiveApp)
        app.root, app.card, app.placeholder, app.task_entry = Mock(), Mock(), Mock(), Mock()
        app.voice_active, app.running = True, False
        app.card.task_state = "idle"
        app.root.focus_get.return_value = app.task_entry
        app.task_entry.get.return_value = ""
        app._partial_timer = None
        app._partial_text = ""

    def test_focused_preview_expires(self):
        app = self.app
        app._on_voice_status(("partial", "打开官网"))
        app.placeholder.lift.assert_called_once()
        self.assertEqual(app.placeholder.configure.call_args.kwargs["text"], "打开官网")
        app.root.after.call_args.args[1]()
        app.placeholder.place_forget.assert_called_once()
        app.card.set_voice_phase.assert_called_with("listening")

    def test_typing_hides_preview(self):
        app = self.app
        app.task_entry.get.return_value = "手动输入"
        app._on_voice_status(("partial", "语音"))
        app.placeholder.place_forget.assert_called_once()
        app.placeholder.lift.assert_not_called()

    def test_stopped_meter_ignores_events(self):
        app = self.app
        app._on_voice_status(("level", 3))
        app.voice_active = False
        app._on_voice_status(("level", 4))
        app.card.set_meter.assert_called_once_with(3)

    def test_history_is_bounded_hidden_during_execution_and_cleared(self):
        card = OverlayCard.__new__(OverlayCard)
        card._history, card._cache = [], {}
        card._root, card._present = Mock(), Mock()
        card._destroyed, card._task_state, card._status_color = False, "idle", "#123456"
        card._pulse = 0
        card.set_voice_active(True)
        for phrase in ("第一条", "第二条", "第三条", "长句" * 200):
            card.remember_voice(phrase)
        card.refresh()
        self.assertEqual([r[1] for r in card._history], ["长句" * 200, "第三条", "第二条"])
        self.assertEqual(len(card._history_frame), CARD_W * HISTORY_H * 4)
        self.assertEqual(card.hit_button(36, 44), "history")
        card._toggle_history()
        self.assertIsNone(card._history_frame)
        card._toggle_history()
        self.assertIsNotNone(card._history_frame)
        card._task_state = "running"
        card.refresh()
        self.assertIsNone(card._history_frame)
        card.set_voice_active(False)
        self.assertFalse(card._history)

    def test_card_offset_preserves_button_hit(self):
        card = OverlayCard.__new__(OverlayCard)
        card._history_frame, card._history, card._voice_active = None, [], True
        point = card._coords(((HISTORY_H + 44) << 16) | 516)
        self.assertEqual(card.hit_button(*point), "stop")

    def test_minimize_uses_bound_window_without_model(self):
        screen, events = Mock(), Mock()
        ctx = (101, 202, 1920, 1080)
        agent = Agent(None, "最小化", screen, events, None)
        agent.context = lambda: ctx
        with patch("skydive.agent.minimize_target") as minimize:
            agent.run()
            minimize.assert_called_once_with(ctx)
        screen.assert_not_called()
        self.assertIsNone(shortcut("最小化后打开设置"))

    def test_restart_reuses_weights_but_not_stop_event(self):
        runtime = VoiceRuntime()
        one = LiveListener(Mock(), runtime=runtime)
        two = LiveListener(Mock(), runtime=runtime)
        self.assertIsNot(one._stop, two._stop)
        with patch("skydive.live.build_recognizer") as build:
            with runtime.lock:
                self.assertIs(one.runtime.recognizer(), two.runtime.recognizer())
            build.assert_called_once()

    def test_new_sentence_replaces_only_automatic_text(self):
        app = self.app
        app.task_entry.get.return_value = app._auto_phrase = "上一页"
        app.task_var = Mock()
        app.task_var.set.side_effect = lambda value: setattr(app.task_entry.get, "return_value", value)
        app._on_voice_status(("partial", "打开"))
        app.task_var.set.assert_called_once_with("")
        app.placeholder.lift.assert_called_once()
        app.task_entry.get.return_value = app._auto_phrase = "上一页"
        app._update_placeholder("task", "", "write")
        app._on_voice_status(("partial", "打开设置"))
        app.task_var.set.assert_called_once_with("")

    def test_capture_survives_decoder_stall_and_marks_gaps(self):
        import numpy as np
        from skydive.live import AudioBuffer
        buf = AudioBuffer()
        data = np.zeros((320, 1), dtype="float32")
        status = Mock(input_overflow=False)
        for i in range(20):
            data.fill(i)
            buf.capture(data, 320, None, status)
        for i in range(20):
            samples, lost = buf.read()
            self.assertFalse(lost)
            self.assertEqual(samples[0], i)
        for i in range(33):
            buf.capture(data, 320, None, status)
        self.assertTrue(buf.read()[1])
        self.assertFalse(buf.read()[1])

    def test_consecutive_commands_reuse_stream(self):
        from skydive.live import Decoder
        r, command, preview = Mock(), Mock(), Mock()
        r.is_ready.return_value = True
        r.get_result.side_effect = ["下一页", "上一页"]
        r.is_endpoint.return_value = True
        r.reset.return_value = True
        decoder = Decoder(r, command, preview)
        for _ in range(2):
            decoder.feed([], 16000)
        self.assertEqual([c.args for c in command.call_args_list],
                         [("task", "下一页"), ("task", "上一页")])
        self.assertEqual(r.reset.call_count, 2)
        r.create_stream.assert_called_once()

    def test_audio_gap_discards_fragment_only(self):
        from skydive.live import Decoder
        r, command = Mock(), Mock()
        r.is_ready.return_value = r.is_endpoint.return_value = True
        r.get_result.side_effect = ["关闭标签页", "下一页"]
        decoder = Decoder(r, command, Mock(), discontinuity=True)
        decoder.feed([], 16000)
        command.assert_not_called()
        decoder.feed([], 16000)
        command.assert_called_once_with("task", "下一页")
