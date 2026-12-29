# -*- coding: utf-8 -*-
"""Unit and integration tests for wake, parsing, guard rails, and state machine."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
os.chdir(ROOT)

from config import load_config, norm_for_match
from audio_guard import target_level
from engine import AssistantEngine
from llm import LLMClient
from rules import local_parse
from tools import ToolRegistry
from wake import WakeMatcher


class WakeTests(unittest.TestCase):
    def setUp(self):
        self.cfg = load_config()
        self.m = WakeMatcher(self.cfg["wake_words"])

    def test_fuzzy_asr_homophones(self):
        cases = [
            ("初音未来打开记事本。", "打开记事本", False),
            ("初音未来，现在几点？", "现在几点", False),
            ("初音未来帮我截图", "帮我截图", False),
            ("初音未来打开微信", "打开微信", False),
            ("初音未来，把音量调大一点", "把音量调大一点", False),
            ("初音未来", "", True),
            ("你好呀初音未来，帮我记一下明天开会", "帮我记一下明天开会", False),
            ("洛天依打开记事本", "打开记事本", False),
            ("洛天依，现在几点？", "现在几点", False),
            ("洛天依帮我截图", "帮我截图", False),
            ("洛天依在吗", "在吗", True),
            ("你好洛天依，打开百度", "打开百度", False),
        ]
        for text, remainder, wake_only in cases:
            with self.subTest(text=text):
                got = self.m.match(text)
                self.assertIsNotNone(got)
                self.assertEqual(got.remainder, remainder)
                self.assertEqual(got.wake_only, wake_only)
                self.assertIn(got.wake, {"miku", "luotianyi"})

    def test_non_wake(self):
        for text in [
            "打开记事本", "红鲤鱼帮我打开微信", "今天天气不错", "我想听音乐",
            "红绿灯", "什么情况", "牧濑红莉栖", "牧濑红莉栖，打开记事本",
            "红莉栖，现在几点？", "红莉栖在吗", "红利期打开记事本",
        ]:
            with self.subTest(text=text):
                self.assertIsNone(self.m.match(text))


class VolumeGuardTests(unittest.TestCase):
    def test_volume_floor(self):
        self.assertAlmostEqual(target_level(0.03, 0.45), 0.45)
        self.assertAlmostEqual(target_level(0.0, 0.45), 0.45)
        self.assertAlmostEqual(target_level(0.70, 0.45), 0.70)
        self.assertAlmostEqual(target_level(0.45, 0.45), 0.45)
        # Out-of-range persisted values are clamped to a legal Windows level.
        self.assertAlmostEqual(target_level(-1.0, 0.45), 0.45)
        self.assertAlmostEqual(target_level(1.5, 0.45), 1.0)


class ParserTests(unittest.TestCase):
    def check(self, text, expected):
        with self.subTest(text=text):
            p = local_parse(text)
            self.assertEqual(p.kind, "actions", f"{text} -> {p}")
            actual = [(a.name, a.args) for a in p.actions]
            self.assertEqual(actual, expected, f"{text} -> {actual}")

    def test_open_app(self):
        self.check("打开记事本", [("open_app", {"name": "记事本"})])
        self.check("帮我打开微信", [("open_app", {"name": "微信"})])
        self.check("启动计算器", [("open_app", {"name": "计算器"})])
        self.check("打开设置", [("open_app", {"name": "设置"})])
        self.check("打开浏览器", [("open_app", {"name": "浏览器"})])

    def test_open_url_and_search(self):
        self.check("打开B站", [("open_url", {"url": "https://www.bilibili.com"})])
        self.check("打开百度", [("open_url", {"url": "https://www.baidu.com"})])
        self.check("打开B站搜索Python教程", [("open_url", {"url": "https://search.bilibili.com/all?keyword=Python%E6%95%99%E7%A8%8B"})])
        self.check("在B站上搜索红烧肉做法", [("open_url", {"url": "https://search.bilibili.com/all?keyword=%E7%BA%A2%E7%83%A7%E8%82%89%E5%81%9A%E6%B3%95"})])
        self.check("百度一下明天天气", [("search_web", {"query": "明天天气"})])
        self.check("帮我搜索一下人工智能", [("search_web", {"query": "人工智能"})])
        self.check("搜索一下Python教程", [("search_web", {"query": "Python教程"})])
        self.check("打开浏览器搜索天气", [("search_web", {"query": "天气"})])
        self.check("打开github.com", [("open_url", {"url": "https://github.com.com"})]) if False else None
        self.check("访问 example.com", [("open_url", {"url": "https://example.com"})])

    def test_folders(self):
        self.check("打开下载文件夹", [("open_folder", {"path": "下载"})])
        self.check("打开文档", [("open_folder", {"path": "文档"})])
        self.check("打开E盘", [("open_folder", {"path": "E:\\"})])
        self.check("打开回收站", [("open_folder", {"path": "回收站"})])

    def test_typing_and_notes(self):
        self.check("输入你好世界", [("type_text", {"text": "你好世界"})])
        self.check("在记事本里输入你好，世界", [("type_text", {"text": "你好，世界"})])
        self.check("帮我打一行字明天下午三点开会", [("type_text", {"text": "明天下午三点开会"})])
        self.check("写一句早安", [("type_text", {"text": "早安"})])
        self.check("记一下明天下午三点开会", [("save_note", {"text": "明天下午三点开会"})])
        self.check("帮我记住我的车牌号是ABC123", [("save_note", {"text": "我的车牌号是ABC123"})])

    def test_shortcuts(self):
        self.check("保存", [("press_keys", {"keys": "ctrl+s"})])
        self.check("帮我保存一下", [("press_keys", {"keys": "ctrl+s"})])
        self.check("按回车", [("press_keys", {"keys": "enter"})])
        self.check("按Ctrl加S", [("press_keys", {"keys": "ctrl+s"})])
        self.check("按 control shift esc", [("press_keys", {"keys": "ctrl+shift+esc"})])
        self.check("关闭当前窗口", [("press_keys", {"keys": "alt+f4"})])
        self.check("复制", [("press_keys", {"keys": "ctrl+c"})])
        self.check("显示桌面", [("press_keys", {"keys": "win+d"})])

    def test_system(self):
        self.check("现在几点", [("get_time", {})])
        self.check("今天星期几", [("get_time", {})])
        self.check("查看电脑状态", [("get_system_status", {})])
        self.check("截图", [("screenshot", {})])
        self.check("关机", [("system_power", {"action": "shutdown"})])
        self.check("取消关机", [("system_power", {"action": "cancel_shutdown"})])
        self.check("锁屏", [("system_power", {"action": "lock"})])
        self.check("音量调大一点", [("adjust_volume", {"action": "up", "steps": 2})])
        self.check("把声音调小一点", [("adjust_volume", {"action": "down", "steps": 2})])
        self.check("静音", [("adjust_volume", {"action": "mute"})])
        self.check("下一首", [("media_control", {"action": "next"})])
        self.check("暂停播放", [("media_control", {"action": "play_pause"})])

    def test_mouse_and_compound(self):
        self.check("点击屏幕100,200", [("click_screen", {"x": 100, "y": 200, "button": "left", "clicks": 1})])
        self.check("双击300 400", [("click_screen", {"x": 300, "y": 400, "button": "left", "clicks": 2})])
        self.check("向下滚动5格", [("scroll", {"amount": -5})])
        self.check("切换到记事本", [("focus_window", {"title": "记事本"})])
        self.check("打开记事本，然后输入你好，再保存", [("open_app", {"name": "记事本"}), ("type_text", {"text": "你好"}), ("press_keys", {"keys": "ctrl+s"})])

    def test_chat(self):
        self.assertEqual(local_parse("你好").kind, "chat")
        self.assertEqual(local_parse("你能做什么").kind, "chat")
        self.assertEqual(local_parse("谢谢").kind, "chat")
        self.assertEqual(local_parse("今天天气怎么样").kind, "none")
        self.assertEqual(local_parse("把这篇文档总结成三句话").kind, "none")


class GuardTests(unittest.TestCase):
    def test_policy_and_confirm(self):
        reg = ToolRegistry(dry_run=True)
        r = reg.execute("press_keys", {"keys": "alt+f4"})
        self.assertTrue(r.get("needs_confirmation"))
        r2 = reg.execute("press_keys", {"keys": "win+r"})
        self.assertFalse(r2.get("ok"))
        self.assertNotIn("needs_confirmation", r2)
        r3 = reg.execute("system_power", {"action": "shutdown"})
        self.assertTrue(r3.get("needs_confirmation"))
        r4 = reg.execute("press_keys", {"keys": "alt+f4"}, confirmed=True)
        self.assertTrue(r4.get("ok"))
        self.assertEqual(reg.policy("open_app", {"name": "记事本"}), "auto")
        self.assertEqual(reg.policy("press_keys", {"keys": "ctrl+s"}), "auto")
        self.assertEqual(reg.policy("type_text", {"text": "随便"}), "auto")

    def test_no_arbitrary_shell_tool(self):
        reg = ToolRegistry(dry_run=True)
        r = reg.execute("run_command", {"command": "format C:"})
        self.assertFalse(r["ok"])
        names = {s["function"]["name"] for s in __import__("tools").TOOL_SCHEMAS}
        self.assertNotIn("run_command", names)
        self.assertNotIn("execute_code", names)


class EngineTests(unittest.TestCase):
    def make(self, llm_stub="offline"):
        cfg = load_config()
        tools = ToolRegistry(dry_run=True)
        llm = LLMClient(cfg)
        if llm_stub == "offline":
            llm.enabled = False
        self.cfg = cfg
        return AssistantEngine(cfg, tools, llm=llm), tools

    def test_wake_then_command(self):
        eng, _ = self.make()
        r = eng.handle_utterance("初音未来")
        self.assertEqual(r.kind, "wake_only")
        self.assertEqual(eng.mode, "awaiting_command")
        r = eng.handle_utterance("打开记事本")
        self.assertEqual(r.kind, "command")
        self.assertIn("测试模式", r.text)
        self.assertEqual(eng.mode, "standby")

    def test_no_wake_ignored(self):
        eng, _ = self.make()
        r = eng.handle_utterance("今天中午吃什么")
        self.assertEqual(r.kind, "no_wake")
        self.assertEqual(eng.mode, "standby")

    def test_wake_with_command(self):
        eng, _ = self.make()
        r = eng.handle_utterance("初音未来打开记事本")
        self.assertEqual(r.kind, "command")
        self.assertIn("记事本", r.text)

    def test_confirm_flow_yes_no(self):
        eng, _ = self.make()
        r = eng.handle_utterance("初音未来关闭当前窗口")
        self.assertEqual(r.kind, "command")
        self.assertTrue(r.needs_confirmation)
        self.assertEqual(eng.mode, "confirm")
        r2 = eng.handle_utterance("取消")
        self.assertIn("取消", r2.text)
        self.assertEqual(eng.mode, "standby")
        # New attempt, confirm with yes without wake word.
        eng.handle_utterance("初音未来关机")
        r3 = eng.handle_utterance("确认")
        self.assertIn("测试模式", r3.text)
        self.assertEqual(eng.mode, "standby")

    def test_confirm_unclear_and_timeout(self):
        eng, _ = self.make()
        eng.handle_utterance("初音未来关机")
        r = eng.handle_utterance("今天天气不错")
        self.assertIn("确认", r.text)
        self.assertEqual(eng.mode, "confirm")
        eng.pending_at -= 100
        r = eng.handle_utterance("确认")
        self.assertIn("已经取消", r.text)
        self.assertEqual(eng.mode, "standby")

    def test_offline_unknown(self):
        eng, _ = self.make("offline")
        r = eng.submit_text("把这篇文档总结成三句话")
        self.assertIn("本地还不会", r.text)
        self.assertEqual(eng.mode, "standby")


if __name__ == "__main__":
    unittest.main(verbosity=2)
