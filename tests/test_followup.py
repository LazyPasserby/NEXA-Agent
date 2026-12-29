# -*- coding: utf-8 -*-
"""Continuous conversation after a brain question (no wake word needed)."""
import copy
import sys
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import load_config
from engine import AssistantEngine, _asks_user_for_reply
from llm import LLMOutcome
from main import Controller


QUESTION = (
    "好呀，不过你还没说歌名呢。想听哪一首，或者哪位歌手的？"
    "告诉我，我这就去放。要是不挑，我也可以帮你从播放器里随便挑一首。"
)


class FakeTools:
    def __init__(self):
        self.calls = []

    def execute(self, name, args, confirmed=False):
        self.calls.append((name, dict(args), confirmed))
        return {"ok": True, "message": f"已执行 {name}。"}


class ScriptedBrain:
    enabled = True
    prefer_dsh = False
    model_label = "scripted"

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.seen = []
        self.tools_seen = []

    def set_persona(self, persona):
        self.persona = persona

    def chat(self, text, tools):
        self.seen.append(text)
        self.tools_seen.append(tools)
        if not self.outcomes:
            raise AssertionError(f"unexpected brain call: {text!r}")
        return self.outcomes.pop(0)


class FakeUI:
    def __init__(self):
        self.visible = True
        self.status = None
        self.reply = None
        self.last_user = None
        self.calls = []

    def schedule(self, fn, *args):
        self.calls.append((fn.__name__, args))
        fn(*args)

    def set_status(self, value):
        self.status = value

    def set_reply(self, value):
        self.reply = value

    def set_last_user(self, value):
        self.last_user = value

    def set_voice_preset(self, value):
        self.preset = value

    def set_wake_enabled(self, value):
        self.wake = value

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False


class FakeSpeaker:
    def __init__(self, preset="maohe"):
        self.preset = preset
        self.spoken = []
        self.last_engine = "fake"

    def voice_preset(self):
        return self.preset

    def speak(self, text):
        self.spoken.append(text)
        return True

    def set_voice(self, preset):
        self.preset = preset
        return True, "fake"

    def close(self):
        pass


class FakeListener:
    def __init__(self):
        self.enables = 0
        self.disables = 0

    def enable(self):
        self.enables += 1

    def disable(self):
        self.disables += 1

    def close(self):
        pass


class FollowupEngineTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "maohe"
        self.cfg["followup_timeout_sec"] = 30
        self.tools = FakeTools()
        self.brain = ScriptedBrain()
        self.engine = AssistantEngine(self.cfg, self.tools, llm=self.brain)

    def test_question_reply_then_answer_without_wake_uses_same_brain(self):
        final = "好，这就为你播放周杰伦的晴天。"
        self.brain.outcomes = [LLMOutcome(reply=QUESTION), LLMOutcome(reply=final)]
        self.engine.expect_command()
        first = self.engine.handle_utterance("帮我播放一首。")
        self.assertTrue(first.used_llm)
        self.assertEqual(first.text, QUESTION)
        self.assertEqual(first.mode, "awaiting_command")
        self.assertEqual(self.engine.mode, "awaiting_command")
        self.assertTrue(self.engine.awaiting_reply)
        self.assertEqual(self.brain.seen, ["帮我播放一首"])

        second = self.engine.handle_utterance("周杰伦的晴天")
        self.assertEqual(self.brain.seen, ["帮我播放一首", "周杰伦的晴天"])
        self.assertEqual(second.text, final)
        self.assertEqual(second.mode, "standby")
        self.assertEqual(self.engine.mode, "standby")
        self.assertFalse(self.engine.awaiting_reply)
        self.assertEqual(self.tools.calls, [])

    def test_short_answer_bypasses_local_action_when_replying_to_question(self):
        self.brain.outcomes = [
            LLMOutcome(reply="你指的是哪篇文档？"),
            LLMOutcome(reply="好，已经记下来了。"),
        ]
        self.engine.expect_command()
        first = self.engine.handle_utterance("把这篇文档总结成三句话")
        self.assertTrue(self.engine.awaiting_reply)
        self.assertEqual(first.mode, "awaiting_command")
        second = self.engine.handle_utterance("打开记事本")
        self.assertEqual(self.brain.seen, ["把这篇文档总结成三句话", "打开记事本"])
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(second.text, "好，已经记下来了。")
        self.assertFalse(self.engine.awaiting_reply)

    def test_multiple_question_turns_keep_listening_state(self):
        self.brain.outcomes = [
            LLMOutcome(reply="你指的是哪篇文档？"),
            LLMOutcome(reply="要总结成几句话？"),
            LLMOutcome(reply="好的，已经总结好了。"),
        ]
        self.engine.expect_command()
        self.engine.handle_utterance("把这篇文档总结成三句话")
        second = self.engine.handle_utterance("桌面上的那个报告")
        self.assertEqual(second.text, "要总结成几句话？")
        self.assertEqual(second.mode, "awaiting_command")
        self.assertTrue(self.engine.awaiting_reply)
        self.assertEqual(self.brain.seen[-1], "桌面上的那个报告")
        third = self.engine.handle_utterance("三句话")
        self.assertEqual(third.text, "好的，已经总结好了。")
        self.assertEqual(third.mode, "standby")
        self.assertFalse(self.engine.awaiting_reply)
        self.assertEqual(len(self.brain.seen), 3)

    def test_needs_input_error_counts_even_without_question_mark(self):
        self.brain.outcomes = [
            LLMOutcome(reply="请把文件的完整路径发给我。", error="needs_input"),
            LLMOutcome(reply="好，已经打开了。"),
        ]
        first = self.engine.submit_text("把这篇文档总结成三句话")
        self.assertEqual(first.mode, "awaiting_command")
        self.assertTrue(self.engine.awaiting_reply)
        second = self.engine.handle_utterance("D盘里的报告")
        self.assertEqual(second.text, "好，已经打开了。")
        self.assertEqual(self.brain.seen, ["把这篇文档总结成三句话", "D盘里的报告"])
        self.assertFalse(self.engine.awaiting_reply)

    def test_normal_reply_returns_to_standby_and_requires_wake_again(self):
        self.brain.outcomes = [LLMOutcome(reply="已经帮你把音量调好了。")]
        reply = self.engine.submit_text("把这篇文档总结成三句话")
        self.assertEqual(reply.mode, "standby")
        self.assertFalse(self.engine.awaiting_reply)
        ignored = self.engine.handle_utterance("打开记事本")
        self.assertEqual(ignored.kind, "no_wake")
        self.assertEqual(len(self.brain.seen), 1)
        self.assertEqual(self.tools.calls, [])

    def test_expire_listening_clears_awaiting_reply(self):
        self.brain.outcomes = [LLMOutcome(reply=QUESTION)]
        self.engine.expect_command()
        self.engine.handle_utterance("帮我播放一首。")
        self.assertTrue(self.engine.awaiting_reply)
        message = self.engine.expire_listening()
        self.assertTrue(message)
        self.assertEqual(self.engine.mode, "standby")
        self.assertFalse(self.engine.awaiting_reply)
        self.assertIsNone(self.engine.expire_listening())

    def test_question_detection_examples(self):
        for text in (
            QUESTION,
            "想听周杰伦还是林俊杰？",
            "要我现在打开吗。",
            "已经放好了。想听下一首就告诉我。",
            "你想听哪一首",
        ):
            with self.subTest(text=text):
                self.assertTrue(_asks_user_for_reply(text))
        for text in (
            "已经帮你打开了记事本。",
            "我在这儿呢。",
            "这首歌很好听。",
            "请稍等。",
            "我没什么要补充的。",
        ):
            with self.subTest(text=text):
                self.assertFalse(_asks_user_for_reply(text))


class FollowupControllerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "maohe"
        self.cfg["wake_enabled"] = True
        self.cfg["listen_timeout_sec"] = 12
        self.cfg["followup_timeout_sec"] = 30
        self.brain = ScriptedBrain()
        self.tools = FakeTools()
        self.ui = FakeUI()
        self.speaker = FakeSpeaker("maohe")
        self.ctrl = Controller(self.cfg, self.ui, self.tools, self.brain, self.speaker)
        self.listener = FakeListener()
        self.ctrl.attach_listener(self.listener)
        self.ctrl._arm_listen("wake")

    def test_wake_question_opens_long_continuation_and_final_returns_to_wake(self):
        final = "好，这就为你播放周杰伦的晴天。"
        self.brain.outcomes = [LLMOutcome(reply=QUESTION), LLMOutcome(reply=final)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.brain.seen, ["帮我播放一首"])
        self.assertEqual(self.ctrl.engine.mode, "awaiting_command")
        self.assertTrue(self.ctrl.engine.awaiting_reply)
        self.assertTrue(self.ctrl.listening)
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.assertEqual(self.ui.status, "listening")
        self.assertEqual(self.speaker.spoken[-1], QUESTION)
        self.assertGreater(self.ctrl.armed_at, 0.0)

        self.ctrl._on_utterance("周杰伦的晴天")
        self.assertEqual(self.brain.seen[-1], "周杰伦的晴天")
        self.assertEqual(len(self.brain.seen), 2)
        self.assertEqual(self.ctrl.engine.mode, "standby")
        self.assertFalse(self.ctrl.engine.awaiting_reply)
        self.assertEqual(self.ctrl.listen_reason, "wake")
        self.assertEqual(self.ui.status, "standby")
        self.assertEqual(self.speaker.spoken[-1], final)

        # After a finished answer the wake word is required again.
        self.ctrl._on_utterance("打开记事本")
        self.assertEqual(len(self.brain.seen), 2)
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(self.ctrl.listen_reason, "wake")

    def test_continuation_uses_longer_window_than_wake_followup(self):
        self.brain.outcomes = [LLMOutcome(reply=QUESTION)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.ctrl.armed_at = time.monotonic() - 20
        self.ctrl._tick()
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.assertEqual(self.ctrl.engine.mode, "awaiting_command")
        self.ctrl.armed_at = time.monotonic() - 31
        self.ctrl._tick()
        self.assertEqual(self.ctrl.listen_reason, "wake")
        self.assertEqual(self.ctrl.engine.mode, "standby")
        self.assertFalse(self.ctrl.engine.awaiting_reply)
        self.assertEqual(len(self.brain.seen), 1)
        self.assertEqual(self.ui.status, "standby")

    def test_wake_only_followup_still_uses_short_window(self):
        self.ctrl._on_utterance("猫河")
        self.assertEqual(self.ctrl.engine.mode, "awaiting_command")
        self.assertFalse(self.ctrl.engine.awaiting_reply)
        self.assertEqual(self.ctrl.listen_reason, "followup")
        self.ctrl.armed_at = time.monotonic() - 20
        self.ctrl._tick()
        self.assertEqual(self.ctrl.listen_reason, "wake")
        self.assertEqual(self.brain.seen, [])

    def test_empty_transcription_keeps_continuation_reason_and_start_time(self):
        self.brain.outcomes = [LLMOutcome(reply=QUESTION)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        old_armed_at = self.ctrl.armed_at
        self.ctrl._on_utterance("")
        self.assertTrue(self.ctrl.listening)
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.assertEqual(self.ctrl.armed_at, old_armed_at)
        self.assertTrue(self.ctrl.engine.awaiting_reply)
        self.assertEqual(len(self.brain.seen), 1)

    def test_cancel_while_waiting_for_reply_returns_to_wake(self):
        self.brain.outcomes = [LLMOutcome(reply=QUESTION)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.ctrl._manual_cancel()
        self.assertEqual(self.ctrl.engine.mode, "standby")
        self.assertFalse(self.ctrl.engine.awaiting_reply)
        self.assertTrue(self.ctrl.listening)
        self.assertEqual(self.ctrl.listen_reason, "wake")

    def test_manual_activation_with_wake_off_also_gets_continuation_then_pauses(self):
        self.ctrl.wake_enabled = False
        self.ctrl.engine.expect_command()
        self.ctrl._arm_listen("manual")
        self.brain.outcomes = [LLMOutcome(reply="你指的是哪篇文档？"), LLMOutcome(reply="好，已经记下来了。")]
        self.ctrl._on_utterance("把这篇文档总结成三句话")
        self.assertEqual(self.ctrl.listen_reason, "continuation")
        self.ctrl._on_utterance("桌面上的那个报告")
        self.assertEqual(self.ctrl.engine.mode, "standby")
        self.assertFalse(self.ctrl.engine.awaiting_reply)
        self.assertFalse(self.ctrl.listening)
        self.assertIsNone(self.ctrl.listen_reason)
        self.assertEqual(self.ui.status, "paused")


if __name__ == "__main__":
    unittest.main()
