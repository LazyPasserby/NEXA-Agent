# -*- coding: utf-8 -*-
"""Stop-speaking: the primary button can interrupt the voice reading a reply."""
from __future__ import annotations

import copy
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import speech
from config import load_config
from engine import EngineReply
from llm import LLMOutcome
from main import Controller, _handle_ui_speak, _tray_speak_label
from personas import line as persona_line
sys.path.insert(0, str(ROOT / "tests"))
from test_followup import FakeListener, FakeSpeaker, FakeTools, FakeUI, ScriptedBrain


class BlockingSpeaker(FakeSpeaker):
    """A speaker whose speak() blocks like real playback until stop() is called."""

    def __init__(self, preset="maohe"):
        super().__init__(preset)
        self.entered = threading.Event()
        self.stopped = threading.Event()
        self.stop_calls = 0
        self.was_interrupted = False

    def speak(self, text):
        self.spoken.append(text)
        self._speaking = True
        self.entered.set()
        self.stopped.wait(5)
        self._speaking = False
        return not self.was_interrupted

    def stop(self):
        self.stop_calls += 1
        if not getattr(self, "_speaking", False):
            return False
        self.was_interrupted = True
        self.stopped.set()
        return True


class ControllerStopSpeakingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "maohe"
        self.cfg["wake_enabled"] = True
        self.tools = FakeTools()
        self.brain = ScriptedBrain()
        self.ui = FakeUI()
        self.speaker = BlockingSpeaker("maohe")
        self.ctrl = Controller(self.cfg, self.ui, self.tools, self.brain, self.speaker)
        self.listener = FakeListener()
        self.ctrl.attach_listener(self.listener)
        self.addCleanup(self.speaker.stopped.set)
        self.addCleanup(lambda: self.ctrl.listen_ducker.close())

    def _speak_in_thread(self, text):
        reply = EngineReply(kind="reply", text=text)
        t = threading.Thread(target=self.ctrl._speak_result, args=(reply,))
        t.start()
        self.assertTrue(self.speaker.entered.wait(3), "speak() was not entered")
        return t

    def test_ui_stop_command_interrupts_reply_but_keeps_text_and_transcript(self):
        t = self._speak_in_thread("很长的一段回答。")
        self.assertTrue(self.ctrl.busy)
        _handle_ui_speak(self.ctrl, "stop_speaking")
        self.assertEqual(self.speaker.stop_calls, 1)
        t.join(3)
        self.assertFalse(t.is_alive())
        self.assertFalse(self.ctrl.busy)
        self.assertEqual(self.ui.reply, "很长的一段回答。")
        self.assertEqual(self.speaker.spoken, ["很长的一段回答。"])
        # Back to passive wake listening, with no second reply produced.
        self.assertEqual(self.ui.status, "standby")
        self.assertTrue(self.ctrl.listening)
        self.assertEqual(self.ctrl.listen_reason, "wake")
        self.assertEqual(len(self.brain.seen), 0)

    def test_stop_keeps_question_and_rearms_followup_or_confirm(self):
        self.ctrl.engine.mode = "confirm"
        self.ctrl.engine.pending = {"tool": "open_app", "args": {"name": "notepad"}, "message": "要打开吗？"}
        self.ctrl.engine.pending_at = time.monotonic()
        t = self._speak_in_thread("这一步需要你确认。")
        self.ctrl.stop_speaking()
        t.join(3)
        self.assertFalse(self.ctrl.busy)
        self.assertEqual(self.ctrl.engine.mode, "confirm")
        self.assertTrue(self.ctrl.engine.pending)
        self.assertTrue(self.ctrl.listening)
        self.assertEqual(self.ctrl.listen_reason, "confirm")
        self.assertEqual(self.ui.status, "confirm")

    def test_global_button_and_tray_label_switch_to_stop_while_busy(self):
        self.assertEqual(_tray_speak_label(self.ctrl), "开始说话")
        t = self._speak_in_thread("我在说话。")
        self.assertEqual(_tray_speak_label(self.ctrl), "停止说话")
        # The global hotkey / double middle-click go through request_button().
        self.ctrl.request_button()
        self.assertEqual(self.speaker.stop_calls, 1)
        self.assertTrue(self.ctrl.control.empty(), "stopping must not queue a new listen")
        t.join(3)
        self.assertEqual(_tray_speak_label(self.ctrl), "开始说话")
        self.assertFalse(self.ctrl.busy)

    def test_request_button_prefers_stopping_a_running_task(self):
        self.ctrl.working = True
        self.ctrl.busy = True
        with patch.object(self.ctrl, "cancel_current") as cancel, patch.object(self.ctrl, "stop_speaking") as stop:
            self.ctrl.request_button()
        cancel.assert_called_once()
        stop.assert_not_called()
        self.assertEqual(_tray_speak_label(self.ctrl), "停止任务")

    def test_stop_when_nothing_is_speaking_is_harmless_and_no_queue_event(self):
        self.ctrl.busy = False
        self.assertFalse(self.ctrl.stop_speaking())
        self.ctrl.speaker = FakeSpeaker("maohe")
        self.ctrl.request_button()
        event, _payload = self.ctrl.control.get_nowait()
        self.assertEqual(event, "button")
        self.ctrl.busy = True  # thinking, not yet speaking
        self.ctrl.request_button()
        self.assertTrue(self.ctrl.control.empty(), "busy must not queue a new listen")
        # Old test doubles without a stop() capability are ignored safely.
        self.assertFalse(self.ctrl.stop_speaking())

    def test_interrupted_preview_still_reports_voice_switched(self):
        self.ctrl.speaker = BlockingSpeaker("maohe")
        self.speaker = self.ctrl.speaker
        self.ctrl.engine.set_persona("miku")
        self.ctrl.speaker.preset = "miku"
        self.speaker.stopped = threading.Event()
        def run():
            self.ctrl._switch_voice("luotianyi")
        t = threading.Thread(target=run)
        t.start()
        self.assertTrue(self.speaker.entered.wait(3))
        self.ctrl.stop_speaking()
        t.join(3)
        self.assertEqual(self.ui.reply, persona_line("luotianyi", "voice_ready"))
        self.assertNotIn("没有播出来", self.ui.reply)
        self.assertFalse(self.ctrl.busy)


class SpeakerStopTests(unittest.TestCase):
    """Real Speaker.speak() with fake audio backends to test interruption mechanics."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.cfg = {"active_voice": "maohe", "tts": {"engine": "edge", "volume_guard": {"enabled": False}}}
        self.wav = Path(self.tmp.name) / "s.wav"
        with wave.open(str(self.wav), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(8000)
            wf.writeframes(b"\x00\x01" * 8000)

    def _speaker(self):
        sp = speech.Speaker(self.cfg, cache_dir=Path(self.tmp.name))
        self.addCleanup(sp.close)
        return sp

    def test_stop_aborts_stream_and_reports_interrupted(self):
        sp = self._speaker()
        aborted = []
        closed = []

        class FakeStream:
            active = True
            def abort(self, ignore_errors=False):
                aborted.append(True)
                self.active = False
            def close(self, ignore_errors=False):
                closed.append(True)

        def fake_play(data, sr, device=None, blocking=True):
            pass

        with patch.object(sp, "synthesize", return_value=self.wav), \
             patch.object(speech.sd, "play", side_effect=fake_play), \
             patch.object(speech.sd, "get_stream", return_value=FakeStream()):
            result = {}
            t = threading.Thread(target=lambda: result.setdefault("ok", sp.speak("这是一句很长很长的话。")))
            t.start()
            deadline = time.monotonic() + 3
            while not aborted and time.monotonic() < deadline:
                sp.stop()
                time.sleep(0.02)
            t.join(3)
        self.assertFalse(t.is_alive())
        self.assertTrue(aborted, "stream.abort() was never called")
        self.assertTrue(closed)
        self.assertEqual(result.get("ok"), False)
        self.assertTrue(sp.was_interrupted)
        self.assertFalse(sp.is_speaking)
        # A late stop when idle changes nothing.
        self.assertFalse(sp.stop())

    def test_normal_finish_is_not_interrupted(self):
        sp = self._speaker()

        class FakeStream:
            active = False
            def abort(self, ignore_errors=False):
                raise AssertionError("must not abort a finished stream")
            def close(self, ignore_errors=False):
                pass

        with patch.object(sp, "synthesize", return_value=self.wav), \
             patch.object(speech.sd, "play"), \
             patch.object(speech.sd, "get_stream", return_value=FakeStream()):
            ok = sp.speak("一句正常读完的话。")
        self.assertTrue(ok)
        self.assertFalse(sp.was_interrupted)
        self.assertFalse(sp.is_speaking)

    def test_stop_during_synthesis_skips_playback(self):
        sp = self._speaker()
        played = []
        started = threading.Event()
        def slow_synth(text):
            started.set()
            time.sleep(0.4)
            return self.wav
        with patch.object(sp, "synthesize", side_effect=slow_synth), \
             patch.object(speech.sd, "play", side_effect=lambda *a, **k: played.append(a)):
            result = {}
            t = threading.Thread(target=lambda: result.setdefault("ok", sp.speak("还没播放就被停下的话。")))
            t.start()
            self.assertTrue(started.wait(3))
            self.assertTrue(sp.stop())
            t.join(3)
        self.assertEqual(played, [], "no playback may start after stop")
        self.assertFalse(result.get("ok"))
        self.assertTrue(sp.was_interrupted)

    def test_sapi_fallback_is_interrupted_asynchronously(self):
        sp = self._speaker()
        calls = []

        class FakeVoice:
            def Speak(self, text, flags):
                calls.append((text, flags))
            def GetVoices(self):
                raise RuntimeError("no voices")
            def WaitUntilDone(self, ms):
                return False

        fake = type("win32com", (), {"client": type("c", (), {"Dispatch": staticmethod(lambda name: FakeVoice())})})
        with patch.dict(sys.modules, {"win32com": fake, "win32com.client": fake.client}):
            with patch.object(sp, "synthesize", side_effect=speech.SapiFallback("一句话。")):
                result = {}
                t = threading.Thread(target=lambda: result.setdefault("ok", sp.speak("一句话。")))
                t.start()
                deadline = time.monotonic() + 3
                while not sp.stop() and time.monotonic() < deadline:
                    time.sleep(0.01)
                t.join(3)
        self.assertFalse(t.is_alive())
        self.assertIn(("一句话。", 1), calls)  # async start
        self.assertIn(("", 3), calls)        # purge
        self.assertFalse(result.get("ok"))
        self.assertTrue(sp.was_interrupted)


if __name__ == "__main__":
    unittest.main()
