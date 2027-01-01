# -*- coding: utf-8 -*-
"""Temporary listening-volume ducking: reversible, bounded, and scoped to active capture."""
from __future__ import annotations

import copy
import sys
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from audio_guard import ListenVolumeDucker, duck_level
from config import load_config
from llm import LLMOutcome
from main import Controller


class FakeVolume:
    def __init__(self, scalar=0.68, muted=False, fail_restore=False):
        self.scalar = float(scalar)
        self.muted = muted
        self.sets = []
        self.fail_restore = fail_restore
        self.fail_next_restore = False

    def GetMasterVolumeLevelScalar(self):
        return self.scalar

    def GetMute(self):
        return self.muted

    def SetMasterVolumeLevelScalar(self, value, _context):
        if self.fail_restore and not self.muted and self.scalar > value + 0.05:
            raise RuntimeError("simulated restore failure")
        if self.fail_next_restore and not self.muted and value > self.scalar + 0.05:
            self.fail_next_restore = False
            raise RuntimeError("simulated one-shot restore failure")
        self.sets.append((self.scalar, value))
        self.scalar = float(value)


class FakeDevice:
    def __init__(self, volume, name="Test Speakers", id="{0.0.0.1}", muted=False):
        self.volume = volume
        self.volume.muted = muted
        self.FriendlyName = name
        self.id = id
        self.EndpointVolume = volume
        self.state = 1


class FakeBackend:
    def __init__(self, device):
        self.device = device
        self.resolved = []

    def resolve_device(self, output_device=None):
        self.resolved.append(output_device)
        return self.device


def make_ducker(scalar=0.68, muted=False, **kw):
    volume = FakeVolume(scalar, muted=muted)
    device = FakeDevice(volume, muted=muted)
    return ListenVolumeDucker(backend=FakeBackend(device), **kw), volume, device


class DuckMathTests(unittest.TestCase):
    def test_gentle_ratio_and_floor(self):
        self.assertAlmostEqual(duck_level(0.68), 0.476)
        self.assertAlmostEqual(duck_level(0.1), 0.08)
        self.assertAlmostEqual(duck_level(0.05), 0.05)
        self.assertEqual(duck_level(0.0), 0.0)

    def test_only_lowers_and_never_invalid_values(self):
        for original in (0.0, 0.01, 0.05, 0.08, 0.1, 0.5, 1.0):
            for factor in (0.0, 0.5, 0.7, 1.0, 1.5, -1.0):
                for floor in (-1.0, 0.0, 0.08, 0.25, 1.0, 2.0):
                    with self.subTest(original=original, factor=factor, floor=floor):
                        value = duck_level(original, factor, floor)
                        self.assertGreaterEqual(value, 0.0)
                        self.assertLessEqual(value, min(1.0, original))
                        if original <= 0.0 or factor >= 1.0:
                            self.assertEqual(value, original)

    def test_config_defaults_override_and_disable(self):
        default = ListenVolumeDucker.from_config({})
        self.assertEqual((default.enabled, default.factor, default.floor), (True, 0.7, 0.08))
        disabled = ListenVolumeDucker.from_config({"listen_duck": {"enabled": False}})
        self.assertFalse(disabled.enabled)
        custom = ListenVolumeDucker.from_config({"tts_output_device": 3, "listen_duck": {"factor": 0.5, "floor": 0.2}})
        self.assertEqual((custom.factor, custom.floor, custom.output_device), (0.5, 0.2, 3))
        for bad in (None, "bad", float("nan"), float("inf"), -2, 5):
            with self.subTest(bad=bad):
                fallback = ListenVolumeDucker.from_config({"listen_duck": {"factor": bad, "floor": bad}})
                self.assertTrue(0.0 <= fallback.factor <= 1.0)
                self.assertTrue(0.0 <= fallback.floor <= 1.0)

    def test_config_template_contains_defaults(self):
        import json
        example = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
        self.assertEqual(example["listen_duck"], {"enabled": True, "factor": 0.7, "floor": 0.08})


class DuckLifecycleTests(unittest.TestCase):
    def test_ducks_once_and_restores_exact_level(self):
        ducker, vol, dev = make_ducker(0.68)
        self.assertFalse(ducker.active)
        self.assertTrue(ducker.duck())
        self.assertAlmostEqual(vol.scalar, 0.476)
        self.assertAlmostEqual(vol.sets[0][0], 0.68)
        self.assertEqual(len(vol.sets), 1)
        self.assertTrue(ducker.active)
        self.assertTrue(ducker.duck())  # idempotent lease, not compound ducking
        self.assertAlmostEqual(vol.scalar, 0.476)
        self.assertEqual(len(vol.sets), 1)
        self.assertTrue(ducker.release())
        self.assertAlmostEqual(vol.scalar, 0.68)
        self.assertEqual(len(vol.sets), 2)
        self.assertFalse(ducker.active)
        self.assertFalse(ducker.release())
        self.assertEqual(len(vol.sets), 2)

    def test_muted_is_not_unmuted_or_turned_down(self):
        ducker, vol, _ = make_ducker(0.68, muted=True)
        self.assertFalse(ducker.duck())
        self.assertEqual(ducker.status, "muted")
        self.assertTrue(vol.GetMute())
        self.assertAlmostEqual(vol.scalar, 0.68)
        self.assertEqual(vol.sets, [])

    def test_mute_or_slider_change_while_ducked_is_not_overwritten(self):
        ducker, vol, _ = make_ducker(0.68)
        ducker.duck()
        vol.scalar = 0.9
        self.assertFalse(ducker.release())  # user moved slider
        self.assertAlmostEqual(vol.scalar, 0.9)
        self.assertEqual(len(vol.sets), 1)
        ducker.duck()
        vol.muted = True
        self.assertFalse(ducker.release())
        self.assertTrue(vol.muted)
        self.assertAlmostEqual(vol.scalar, 0.63)  # next listen begins from user's new 90%

    def test_small_or_high_level_does_not_raise_or_mute(self):
        for scalar in (0.0, 0.05, 0.08, 1.0):
            with self.subTest(scalar=scalar):
                ducker, vol, _ = make_ducker(scalar)
                ducker.duck()
                self.assertAlmostEqual(vol.scalar, duck_level(scalar))
                self.assertLessEqual(vol.scalar, scalar)
                ducker.release()
                self.assertAlmostEqual(vol.scalar, scalar)
                self.assertFalse(vol.muted)

    def test_no_com_access_when_disabled_and_after_close(self):
        ducker, vol, device = make_ducker(0.68, enabled=False)
        backend = ducker._backend
        self.assertFalse(ducker.duck())
        self.assertEqual(backend.resolved, [])
        self.assertEqual(vol.sets, [])
        ducker.enabled = True
        ducker.close()
        self.assertFalse(ducker.duck())
        self.assertEqual(backend.resolved, [])
        self.assertEqual(vol.sets, [])

    def test_close_restores_and_does_not_allow_a_later_duck(self):
        ducker, vol, _ = make_ducker(0.32)
        ducker.duck()
        self.assertTrue(ducker.close())
        self.assertAlmostEqual(vol.scalar, 0.32)
        self.assertFalse(ducker.duck())
        self.assertFalse(vol.muted)

    def test_failed_restore_retains_lease_for_retry(self):
        ducker, vol, _ = make_ducker(0.68)
        ducker.duck()
        vol.fail_next_restore = True
        with self.assertLogs("kurisu.audio_guard", level="WARNING") as logs:
            self.assertFalse(ducker.release())
        self.assertIn("Could not restore listening volume", "\n".join(logs.output))
        self.assertTrue(ducker.active)
        self.assertTrue(ducker.duck())  # not multiple reductions
        self.assertAlmostEqual(vol.scalar, 0.476)
        self.assertTrue(ducker.release())
        self.assertAlmostEqual(vol.scalar, 0.68)

    def test_resolution_error_is_contained_and_recovers_on_later_duck(self):
        ducker, vol, device = make_ducker(0.68)
        original = ducker._backend.resolve_device
        calls = iter([RuntimeError("audio endpoint unavailable"), device])
        def flaky(_):
            item = next(calls)
            if isinstance(item, Exception):
                raise item
            return item
        ducker._backend.resolve_device = flaky
        with self.assertLogs("kurisu.audio_guard", level="WARNING"):
            self.assertFalse(ducker.duck())
        self.assertEqual(ducker.status, "unavailable")
        self.assertEqual(vol.sets, [])
        self.assertTrue(ducker.duck())
        self.assertAlmostEqual(vol.scalar, 0.476)
        ducker._backend.resolve_device = original
        self.assertTrue(ducker.release())
        self.assertAlmostEqual(vol.scalar, 0.68)

    def test_output_switch_does_not_restore_onto_different_device(self):
        ducker, old, _ = make_ducker(0.68)
        other = FakeDevice(FakeVolume(0.68), name="Headphones", id="{0.0.0.2}")
        ducker.duck()
        ducker._backend.device = other
        self.assertFalse(ducker.release())
        self.assertAlmostEqual(other.volume.scalar, 0.68)
        self.assertEqual(other.volume.sets, [])
        self.assertFalse(ducker.active)
        self.assertTrue(ducker.duck())  # still open: can duck the newly selected output
        self.assertAlmostEqual(other.volume.scalar, 0.476)
        self.assertAlmostEqual(old.scalar, 0.476)  # not silently modified on the old device
        self.assertTrue(ducker.release())
        self.assertAlmostEqual(other.volume.scalar, 0.68)
        self.assertAlmostEqual(old.scalar, 0.476)
        ducker.close()
        ducker._backend.device = old
        self.assertAlmostEqual(old.scalar, 0.476)  # closed guard leaves changed device untouched

    def test_same_name_fallback_without_device_ids(self):
        ducker, vol, device = make_ducker(0.68)
        device.id = ""
        ducker.duck()
        self.assertTrue(ducker.release())
        self.assertAlmostEqual(vol.scalar, 0.68)
        ducker.close()

    def test_calls_from_another_thread_restore_and_repeat_safely(self):
        ducker, vol, _ = make_ducker(0.68)
        errors = []
        def restore():
            try:
                ducker.release()
            except Exception as exc:
                errors.append(exc)
        for _ in range(12):
            self.assertTrue(ducker.duck())
            worker = threading.Thread(target=restore)
            worker.start()
            worker.join(2)
            self.assertFalse(worker.is_alive())
            self.assertAlmostEqual(vol.scalar, 0.68)
        self.assertEqual(errors, [])
        ducker.close()

    def test_failed_release_commits_partial_original_level_when_observed(self):
        volume = FakeVolume(0.68)
        device = FakeDevice(volume)
        real_set = volume.SetMasterVolumeLevelScalar
        def partial(value, _context):
            if value == 0.68 and volume.scalar < 0.6:
                volume.scalar = 0.65
                raise RuntimeError("restore interrupted")
            real_set(value, _context)
        volume.SetMasterVolumeLevelScalar = partial
        ducker = ListenVolumeDucker(backend=FakeBackend(device))
        self.assertTrue(ducker.duck())
        with self.assertLogs("kurisu.audio_guard", level="WARNING"):
            self.assertFalse(ducker.release())
        self.assertAlmostEqual(volume.scalar, 0.65)
        self.assertFalse(ducker.active)
        self.assertTrue(ducker.duck())  # new session starts from the user's observed 65%
        self.assertAlmostEqual(volume.scalar, 0.455)
        self.assertTrue(ducker.release())  # this new 0.455 duck is fully restorable to 0.65
        self.assertAlmostEqual(volume.scalar, 0.65)
        self.assertFalse(ducker.release())
        self.assertAlmostEqual(volume.scalar, 0.65)
        ducker.close()


class _UI:
    def __init__(self, events=None):
        self.visible = True
        self.reply = ""
        self.status = None
        self.events = events
    def schedule(self, fn, *args):
        fn(*args)
    def set_status(self, value):
        self.status = value
        if self.events is not None:
            self.events.append(("status", value))
    def set_reply(self, value):
        self.reply = value
    def set_last_user(self, value):
        pass
    def set_voice_preset(self, value):
        pass
    def set_wake_enabled(self, value):
        pass
    def show(self):
        self.visible = True
    def hide(self):
        self.visible = False


class _Brain:
    enabled = True
    prefer_dsh = False
    model_label = "scripted"
    live_steering = True
    def __init__(self, outcomes=None, volume=None, events=None):
        self.outcomes = list(outcomes or [])
        self.seen = []
        self.steer_calls = []
        self.cancel_calls = 0
        self.volume = volume
        self.events = events
    def set_persona(self, persona):
        self.persona = persona
    def chat(self, text, tools=None):
        self.seen.append(text)
        return self.outcomes.pop(0) if self.outcomes else LLMOutcome(reply="好的。")
    def steer(self, text):
        self.steer_calls.append(text)
        return True, "accepted"
    def cancel(self):
        self.cancel_calls += 1


class _Tools:
    def execute(self, name, args, confirmed=False):
        return {"ok": True, "message": "好的，已处理。"}


class _Speaker:
    last_engine = "fake"
    def __init__(self, volume=None):
        self.spoken = []
        self.volume = volume
    def voice_preset(self):
        return "maohe"
    def set_voice(self, persona):
        return True, "ok"
    def speak(self, text):
        if self.volume is not None:
            assert self.volume.scalar > 0.65, "duck must be restored before NEXA speaks"
        self.spoken.append(text)
        return True
    def close(self):
        pass


class _Listener:
    def __init__(self):
        self.enabled = False
        self.raise_on_enable = False
    def enable(self):
        if self.raise_on_enable:
            raise RuntimeError("opening input failed")
        self.enabled = True
    def disable(self):
        self.enabled = False
    def close(self):
        pass


class DuckControllerTests(unittest.TestCase):
    def setUp(self):
        cfg = copy.deepcopy(load_config())
        cfg.update(active_voice="maohe", wake_enabled=True, listen_timeout_sec=12, followup_timeout_sec=30)
        self.cfg = cfg
        self.ducker, self.volume, _ = make_ducker(0.68)
        self.ui = _UI()
        self.brain = _Brain()
        self.speaker = _Speaker(self.volume)
        self.listener = _Listener()
        self.ctrl = Controller(cfg, self.ui, _Tools(), self.brain, self.speaker, listen_ducker=self.ducker)
        self.ctrl.attach_listener(self.listener)

    def tearDown(self):
        self.ctrl.shutdown = True
        self.ducker.close()
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.assertFalse(self.volume.muted)

    def test_passive_wake_window_and_hotkey_without_command_do_not_duck(self):
        self.ctrl.begin()
        self.assertEqual(self.ctrl.listen_reason, "wake")
        self.assertFalse(self.ducker.active)
        self.ctrl.request_button()
        self.ctrl._dispatch("button", ())
        self.assertEqual(self.ctrl.listen_reason, "manual")
        self.assertTrue(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.476)
        self.ctrl._manual_cancel()
        self.assertEqual(self.ctrl.listen_reason, "wake")
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)

    def test_manual_from_idle_ducks_and_after_answer_restores_before_tts(self):
        self.ctrl.begin()
        self.ctrl._toggle_wake(force_off=True)
        self.ctrl._dispatch("button", ())
        self.assertEqual(self.ctrl.listen_reason, "manual")
        self.assertAlmostEqual(self.volume.scalar, 0.476)
        self.assertEqual(self.listener.enabled, True)
        self.brain.outcomes = [LLMOutcome(reply="好的，已经处理。")]
        self.ctrl._on_utterance("整理一下")
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.assertEqual(self.speaker.spoken, ["好的，已经处理。"])
        self.assertFalse(self.ducker.active)
        self.assertEqual(self.brain.seen, ["整理一下"])

    def test_direct_wake_with_command_is_not_ducked_when_model_is_thinking(self):
        self.ctrl.begin()
        self.brain.outcomes = [LLMOutcome(reply="好的，已经处理。")]
        self.ctrl._on_utterance("猫河，打开记事本")
        self.assertEqual(self.speaker.spoken, ["好的，已处理。"])
        self.assertFalse(self.ducker.active)
        self.assertEqual(self.volume.sets, [])  # there was no active-capture duck to restore

    def test_message_starts_with_nothing_to_restore(self):
        for text in ("打开记事本", ""):
            self.ctrl._dispatch("cancel", ())
            self.ctrl._dispatch("button", ())
            self.assertTrue(self.ducker.active, "hotkey starts active capture")
            if text == "":
                self.assertTrue(self.ducker.active)
                self.ctrl._on_utterance(text)
                self.assertTrue(self.ctrl.listening)
                self.ctrl._dispatch("cancel", ())
            else:
                self.ctrl._on_utterance("打开记事本")
            self.assertFalse(self.ducker.active)
            self.assertAlmostEqual(self.volume.scalar, 0.68)

    def test_bare_wake_ducks_followup_only_and_reply_restores(self):
        self.ctrl.begin()
        self.brain.outcomes = [LLMOutcome(reply="我在，请说。")]
        self.ctrl._on_utterance("猫河同学")
        self.assertEqual(self.speaker.spoken[-1], "我在，你说。")
        self.assertEqual(self.ctrl.listen_reason, "followup")
        self.assertTrue(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.476)
        self.brain.volume = self.volume
        self.ctrl._on_utterance("打开记事本")
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.assertEqual(self.ctrl.listen_reason, "wake")

    def test_continuation_ducks_while_answering_and_restores_before_final_reply(self):
        self.ctrl.begin()
        self.brain.outcomes = [LLMOutcome(reply="你想听哪一首？")]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.assertTrue(self.ducker.active)
        self.assertEqual(self.volume.sets[-1][1], 0.476)  # ducked while awaiting the answer
        self.brain.outcomes.append(LLMOutcome(reply="好，已经播放了。"))
        self.ctrl._on_utterance("周杰伦的晴天")
        self.assertEqual(self.speaker.spoken[-1], "好，已经播放了。")
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)

    def test_timeout_restores_before_expiry_reply_and_returns_to_passive_wake(self):
        for reason in ("manual", "followup"):
            with self.subTest(reason=reason):
                self.ctrl.begin()
                self.ctrl.engine.expect_command()
                self.ctrl._arm_listen(reason)
                self.assertTrue(self.ducker.active)
                self.ctrl.armed_at = time.monotonic() - 20
                self.brain.volume = self.volume
                self.ctrl._tick()
                self.assertEqual(self.speaker.spoken[-1], "没听到你说话。想聊了，再叫我一声。")
                self.assertFalse(self.ducker.active)
                self.assertAlmostEqual(self.volume.scalar, 0.68)
                self.assertEqual(self.ctrl.listen_reason, "wake")

    def test_microphone_failure_restores_and_never_leaves_windows_volume_low(self):
        self.ctrl.begin()
        self.ctrl._toggle_wake(force_off=True)
        self.listener.raise_on_enable = True
        self.ctrl._dispatch("button", ())
        self.assertEqual(self.ui.status, "error")
        self.assertFalse(self.ctrl.listening)
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.ctrl._dispatch("error", ("麦克风断开",))
        self.assertAlmostEqual(self.volume.scalar, 0.68)

    def test_steer_wake_is_passive_but_command_capture_is_ducked(self):
        self.ctrl.working = True
        self.ctrl._on_thinking()
        self.assertTrue(self.ctrl._steer_active)
        self.assertFalse(self.ducker.active)
        self.ctrl._handle_steer_utterance("猫河")
        self.assertEqual(self.ctrl.listen_reason, "steer_command")
        self.assertTrue(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.476)
        self.ctrl._handle_steer_utterance("把汇总改成三句话")
        self.assertEqual(self.brain.steer_calls, ["把汇总改成三句话"])
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.ctrl._end_steer_watch()
        self.ctrl.working = False

    def test_steer_timeout_and_finish_restore(self):
        self.ctrl.working = True
        self.ctrl._on_thinking()
        self.ctrl._handle_steer_utterance("猫河")
        self.assertTrue(self.ducker.active)
        self.ctrl._steer_deadline = time.monotonic() - 0.1
        self.ctrl._expire_steer_command()
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.ctrl._handle_steer_utterance("猫河")
        self.assertTrue(self.ducker.active)
        self.ctrl._end_steer_watch()
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.ctrl.working = False

    def test_steer_utterance_whole_command_restores_before_result(self):
        self.ctrl.working = True
        self.ctrl._on_thinking()
        self.ctrl._handle_steer_utterance("猫河")
        self.assertTrue(self.ducker.active)
        self.ctrl._handle_steer_utterance("猫河，打开记事本")
        self.assertEqual(self.brain.steer_calls, ["打开记事本"])
        self.assertFalse(self.ducker.active)
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.ctrl._end_steer_watch()
        self.ctrl.working = False

    def test_already_released_capture_allows_normal_tts_without_reducking(self):
        self.ctrl.begin()
        self.ctrl._arm_listen("manual")
        self.assertTrue(self.ducker.active)
        self.ctrl._release_listen_volume()
        self.ctrl._speak_result(__import__("engine").EngineReply(kind="command", text="你好。"))
        self.assertEqual(self.speaker.spoken, ["你好。"])
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.assertFalse(self.ducker.active)
        self.assertEqual(len(self.volume.sets), 2)  # duck + explicit restore, no extra duck by speak

    def test_close_in_listening_restores_and_prevents_next_duck(self):
        self.ctrl.begin()
        self.ctrl.engine.expect_command()
        self.ctrl._arm_listen("manual")
        self.assertTrue(self.ducker.close())
        self.assertAlmostEqual(self.volume.scalar, 0.68)
        self.assertFalse(self.ducker.duck())
        self.assertAlmostEqual(self.volume.scalar, 0.68)


if __name__ == "__main__":
    unittest.main()
