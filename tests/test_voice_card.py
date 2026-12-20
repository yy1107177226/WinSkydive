import unittest
from unittest.mock import Mock, patch

from skydive.card import OverlayCard, HISTORY_H, CARD_W
from skydive.live import shortcut, LiveListener, VoiceRuntime, QuietTail, Decoder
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

    def test_warm_up_only_loads_weights_and_retries_after_failure(self):
        runtime = VoiceRuntime()
        net = Mock()
        with patch("skydive.live.build_recognizer", side_effect=[RuntimeError(), net]) as build:
            runtime.warm_up()
            with runtime.lock:
                self.assertIs(runtime.recognizer(), net)
                runtime.warm_up()  # Listener already holds the lock.
            runtime.warm_up()
            self.assertEqual(build.call_count, 2)
            net.create_stream.assert_not_called()

    def test_fast_endpoint_toggle_is_shared_with_listener(self):
        app = self.app
        app._voice_runtime = VoiceRuntime()
        app._voice_generation = 0
        listener = app._new_voice()
        app.fast_endpoint = Mock()
        for enabled in (False, True):
            app.fast_endpoint.get.return_value = enabled
            app._toggle_endpoint()
            self.assertEqual(listener.runtime.fast_endpoint.is_set(), enabled)

    def test_quiet_tail_waits_for_speech_and_unbroken_silence(self):
        for rate in (16000, 44100, 48000):
            tail = QuietTail(rate)
            def feed(rms, count):
                return [tail.observe(rms, rate // 50) for _ in range(count)]
            self.assertFalse(any(feed(0, 80) + feed(.02, 1) + feed(0, 30)))
            self.assertFalse(any(feed(.01, 5) + feed(0, 25) + feed(.003, 1)))
            self.assertEqual(feed(0, 60), [False]*25 + [True] + [False]*34)
            feed(.01, 8)
            tail.reset()
            self.assertFalse(any(feed(0, 30)))

    def test_quiet_tail_bounded_and_cancellable(self):
        engine, cancel = Mock(), Mock()
        cancel.is_set.return_value = False
        engine.feed.return_value = False
        tail = QuietTail(16000)
        tail.flush(engine, cancel)
        self.assertEqual(engine.feed.call_count, 8)
        cancel.is_set.return_value = True
        tail.flush(engine, cancel)
        self.assertEqual(engine.feed.call_count, 8)

    def test_padding_waits_for_model_endpoint_and_discards_fake_lookahead(self):
        net, command, cancel = Mock(), Mock(), Mock()
        cancel.is_set.return_value = False
        net.is_ready.side_effect = [True, False, True] + [False]*8
        net.get_result.side_effect = ["打开", "打开设置"]
        net.is_endpoint.side_effect = [False, True]
        engine = Decoder(net, command, Mock())
        QuietTail(16000).flush(engine, cancel)
        command.assert_called_once_with("task", "打开设置")
        self.assertEqual(net.create_stream.call_count, 2)
        net.reset.assert_not_called()

    def test_dictation_shortcut_needs_enter(self):
        app = Mock(voice_active=True, running=False)
        app.voice_auto.get.return_value = False
        with patch("skydive.app.foreground", return_value=(0, 0)):
            SkydiveApp._handle_voice_command(app, ("task", "下一页"))
        app.start_task.assert_not_called()
        app._set_task_state.assert_called_once_with("draft")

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
        r.reset.return_value = None  # sherpa-onnx 2.0.4 Python binding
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
