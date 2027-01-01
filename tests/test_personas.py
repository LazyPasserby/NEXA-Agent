# -*- coding: utf-8 -*-
"""Wake word -> persona routing in the conversation engine (no LLM, no audio)."""
import copy
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from config import load_config
from engine import AssistantEngine
from personas import get_persona, normalize_persona
from wake import WakeMatcher


class FakeTools:
    def __init__(self):
        self.calls = []

    def execute(self, name, args, confirmed=False):
        self.calls.append((name, dict(args), confirmed))
        return {"ok": True, "message": f"已执行 {name}。"}


class FakeLLM:
    enabled = False
    prefer_dsh = False
    model_label = "fake"

    def chat(self, text, tools):
        raise AssertionError("local task must not reach the cloud brain")


class PersonaRoutingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "miku"
        self.tools = FakeTools()
        self.engine = AssistantEngine(self.cfg, self.tools, llm=FakeLLM())

    def test_every_wake_word_selects_its_persona_and_runs_local_task(self):
        cases = [
            ("初音未来，打开记事本", "miku"),
            ("洛天依，打开记事本", "luotianyi"),
            ("猫河，打开记事本", "maohe"),
        ]
        for text, persona in cases:
            with self.subTest(text=text):
                self.tools.calls.clear()
                r = self.engine.handle_utterance(text)
                self.assertEqual(r.kind, "command")
                self.assertEqual(r.wake, persona)
                self.assertEqual(r.persona, persona)
                self.assertEqual(self.engine.persona, persona)
                self.assertEqual(len(self.tools.calls), 1)
                self.assertEqual(self.tools.calls[0][0], "open_app")
                self.assertEqual(self.tools.calls[0][1].get("name"), "记事本")
                self.assertEqual(r.mode, "standby")

    def test_wake_only_then_followup_keeps_persona(self):
        for wake, persona in (("初音未来", "miku"), ("洛天依", "luotianyi"), ("猫河", "maohe")):
            with self.subTest(wake=wake):
                r = self.engine.handle_utterance(wake)
                self.assertEqual(r.kind, "wake_only")
                self.assertEqual(r.wake, persona)
                self.assertEqual(r.persona, persona)
                self.assertEqual(r.mode, "awaiting_command")
                self.tools.calls.clear()
                r2 = self.engine.handle_utterance("打开记事本")
                self.assertEqual(r2.persona, persona)
                self.assertEqual(r2.kind, "command")
                self.assertEqual(len(self.tools.calls), 1)

    def test_greeting_uses_current_persona_name(self):
        cases = [("初音未来", "miku", "初音未来"), ("洛天依", "luotianyi", "洛天依"), ("猫河", "maohe", "猫河")]
        for wake, persona, spoken in cases:
            with self.subTest(wake=wake):
                self.engine.cancel()
                r = self.engine.handle_utterance(wake)
                self.assertEqual(r.kind, "wake_only")
                self.assertEqual(r.persona, persona)
                r2 = self.engine.handle_utterance("你好")
                self.assertEqual(r2.persona, persona)
                self.assertIn(spoken, r2.text)
                self.assertNotIn("红莉栖", r2.text)

    def test_removed_kurisu_wake_word_is_ignored(self):
        for text in ("牧濑红莉栖，打开记事本", "红莉栖", "红莉栖在吗"):
            with self.subTest(text=text):
                self.tools.calls.clear()
                r = self.engine.handle_utterance(text)
                self.assertEqual(r.kind, "no_wake")
                self.assertEqual(len(self.tools.calls), 0)
                self.assertEqual(self.engine.persona, "miku")

    def test_stale_kurisu_wake_aliases_are_ignored(self):
        m = WakeMatcher({"kurisu": ["牧濑红莉栖", "红莉栖"], "miku": ["初音未来"], "luotianyi": ["洛天依"]})
        self.assertIsNone(m.match("牧濑红莉栖，打开记事本"))
        self.assertIsNone(m.match("红莉栖"))
        self.assertEqual(m.match("初音未来，打开记事本").wake, "miku")
        self.assertEqual(m.match("洛天依，打开记事本").wake, "luotianyi")

    def test_no_wake_does_not_change_persona(self):
        self.engine.set_persona("luotianyi")
        r = self.engine.handle_utterance("打开记事本")
        self.assertEqual(r.kind, "no_wake")
        self.assertEqual(self.engine.persona, "luotianyi")
        self.engine.expect_command()
        r2 = self.engine.handle_utterance("打开记事本")
        self.assertEqual(r2.persona, "luotianyi")

    def test_legacy_aliases_and_removed_persona(self):
        self.assertEqual(normalize_persona("mellow"), "miku")
        self.assertEqual(normalize_persona("default"), "miku")
        self.assertEqual(normalize_persona("luo"), "luotianyi")
        for removed in ("kurisu", "off", "amadeus", "amadeus_sovits", "kurisu_gpt"):
            self.assertIsNone(normalize_persona(removed))
        self.assertIsNone(normalize_persona("robot"))

    def test_live_config_has_three_voices(self):
        cfg = load_config()
        self.assertEqual(set(cfg["wake_words"]), {"miku", "luotianyi", "maohe"})
        self.assertIn(cfg["active_voice"], {"miku", "luotianyi", "maohe"})
        self.assertEqual(cfg["tts"]["maohe_edge"]["voice"], "zh-CN-YunxiNeural")
        # wake_enabled is a user preference and is intentionally not asserted here.
        self.assertNotIn("kurisu_sovits", cfg["tts"])

    def test_maohe_is_a_poet_and_no_longer_a_cat_persona(self):
        p = get_persona("maohe")
        self.assertIn("诗人", p.system_prompt)
        self.assertIn("平时写点诗", p.system_prompt)
        self.assertIn("不要主动念诗", p.system_prompt)
        self.assertIn("像正常朋友聊天", p.system_prompt)
        self.assertIn("用“他”指代自己", p.system_prompt)
        self.assertNotIn("喵", p.system_prompt)
        self.assertNotIn("猫系", p.system_prompt)
        poetic_words = ("诗稿", "灯下", "灯亮着", "细雨", "风起", "落笔", "一行诗", "诗一样的", "诗心")
        for key, text in p.lines.items():
            self.assertNotIn("喵", text, key)
            self.assertNotIn("猫系", text, key)
            self.assertNotIn("爪子", text, key)
            for word in poetic_words:
                self.assertNotIn(word, text, key)
        self.assertIn("猫河", p.lines["who"])
        # 切换声音时的开头试听必须是日常口语，不能念诗。
        self.assertEqual(p.lines["voice_preview"], "你好，我是猫河。以后由我来帮你，有事直接说就行。")
        self.assertNotIn("诗", p.lines["voice_preview"])
        self.assertIn("诗", p.tagline)
        self.assertIn("诗", p.presence)
        self.assertNotIn("诗人搭档", p.presence)
        self.assertNotIn("猫系", p.tagline + p.presence)

    def test_maohe_wake_aliases_and_homophones_route_to_maohe(self):
        cfg = load_config()
        matcher = WakeMatcher(cfg["wake_words"])
        for text, wake_only in (
            ("猫河", True),
            ("猫河同学", True),
            ("猫河，打开记事本", False),
            ("你好猫河，打开记事本", False),
            ("毛河，打开记事本", False),   # ASR homophone
            ("猫盒，你好", True),          # same sound; a bare greeting leaves the persona awaiting a command
        ):
            with self.subTest(text=text):
                hit = matcher.match(text)
                self.assertIsNotNone(hit)
                self.assertEqual(hit.wake, "maohe")
                self.assertEqual(hit.wake_only, wake_only)
        self.assertIsNone(matcher.match("猫咪，打开记事本"))
        self.assertIsNone(matcher.match("猫头鹰，打开记事本"))

    def test_long_sound_variants_wake_and_leave_the_whole_command_intact(self):
        matcher = WakeMatcher({"maohe": ["猫河", "猫河同学"]})
        for text, matched, remainder in (
            ("猫河同学", "猫河同学", ""),
            ("猫河同学，打开记事本", "猫河同学", "打开记事本"),
            ("猫和同学", "猫和同学", ""),
            ("毛河同学，帮我打开记事本", "毛河同学", "帮我打开记事本"),
            ("猫盒同学，现在几点", "猫盒同学", "现在几点"),
        ):
            with self.subTest(text=text):
                hit = matcher.match(text)
                self.assertIsNotNone(hit)
                self.assertEqual((hit.wake, hit.matched, hit.remainder), ("maohe", matched, remainder))
                self.assertEqual(hit.wake_only, not remainder)
        # Longer same-sound aliases are consumed as a unit; the rest is left
        # for the engine, not interpreted as a wake-word change by the matcher.
        ambiguous = matcher.match("猫和同学见面")
        self.assertEqual((ambiguous.matched, ambiguous.remainder), ("猫和同学", "见面"))
        self.assertEqual(matcher.match("猫河同学你好").wake_only, True)
        self.assertEqual(matcher.match("毛河，帮我打开记事本").remainder, "帮我打开记事本")
        self.assertIsNone(matcher.match("同学，猫河"))

    def test_variants_follow_configured_aliases_without_overriding_other_voices(self):
        custom = WakeMatcher({"maohe": ["猫河"]})
        # Pinyin fuzzy 猫和 is independent of the configured long alias.
        self.assertEqual(custom.match("猫和，打开记事本").remainder, "打开记事本")
        self.assertNotIn("猫和同学", custom.explicit)
        conflict = WakeMatcher({"maohe": ["猫河", "猫河同学"], "miku": ["猫和同学"]})
        self.assertEqual(conflict.match("猫和同学，帮我打开记事本").wake, "miku")

    def test_wake_display_lists_student_alias(self):
        from personas import WAKE_DISPLAY
        self.assertIn("猫河同学", WAKE_DISPLAY)
        self.assertIn("猫河", WAKE_DISPLAY)
        self.assertEqual(normalize_persona("猫河"), "maohe")


if __name__ == "__main__":
    unittest.main(verbosity=2)
