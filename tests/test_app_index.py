# -*- coding: utf-8 -*-
"""Tests for the offline application index and its open_app integration."""
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import app_index
from app_index import AppEntry, AppIndex, clean_query, match_score, pinyin_flat, _is_stub_batch
from tools import ToolRegistry


def _index_with(entries):
    idx = AppIndex(alias_path=Path(tempfile.gettempdir()) / "nexa_test_aliases_missing.json")
    idx.entries = entries
    idx._built_at = time.time() + 9999
    return idx


class MatchScoreTests(unittest.TestCase):
    def test_clean_query_strips_spoken_fillers(self):
        self.assertEqual(clean_query("我电脑里的游戏夹夹"), "游戏夹夹")
        self.assertEqual(clean_query("打开微信软件"), "打开微信")
        self.assertEqual(clean_query("那个记事本"), "记事本")
        self.assertEqual(clean_query("游戏加加"), "游戏加加")

    def test_exact_and_prefix(self):
        self.assertEqual(match_score("微信", "微信"), 1.0)
        self.assertGreaterEqual(match_score("游戏", "游戏加加"), 0.9)

    def test_pinyin_homophone_beats_plain_substring(self):
        self.assertGreaterEqual(match_score("游戏夹夹", "游戏加加"), 0.9)
        self.assertEqual(pinyin_flat("游戏夹夹"), pinyin_flat("游戏加加"))

    def test_near_homophone_still_scores_high_enough(self):
        self.assertGreaterEqual(match_score("游戏佳将", "游戏加加"), 0.8)

    def test_unrelated_names_score_low(self):
        self.assertLess(match_score("完全无关", "微信"), 0.5)
        self.assertLess(match_score("xyz", "Steam"), 0.5)


class AppIndexTests(unittest.TestCase):
    def test_find_prefers_executable_over_stub(self):
        idx = _index_with([
            AppEntry(name="游戏加加", path=r"C:\ProgramData\Start Menu\游戏加加\游戏加加.lnk", target=r"E:\Tool\GamePP\GamePP.exe", kind="exe", source="start_common", weight=1.0),
            AppEntry(name="游戏加加", path=r"C:\Users\u\Start Menu\游戏加加\游戏加加.lnk", target=r"E:\Tool\stub\start.bat", kind="stub", source="start_user", weight=0.3),
        ])
        hits = idx.find("游戏夹夹")
        self.assertEqual(hits[0].kind, "exe")
        self.assertTrue(hits[0].target.endswith("GamePP.exe"))
        self.assertLess(hits[1].score, hits[0].score)

    def test_best_rejects_weak_matches(self):
        idx = _index_with([AppEntry(name="微信", path="a.lnk", target="wechat.exe", kind="exe", source="start_common", weight=1.0)])
        self.assertIsNone(idx.best("完全不相干的程序"))
        self.assertEqual(idx.best("微信").name, "微信")

    def test_remember_makes_next_lookup_exact(self):
        with tempfile.TemporaryDirectory() as tmp:
            alias_path = Path(tmp) / "app_aliases.json"
            idx = AppIndex(alias_path=alias_path)
            idx.entries = [AppEntry(name="游戏加加", path="g.lnk", target="GamePP.exe", kind="exe", source="start_common", weight=1.0)]
            idx._built_at = time.time() + 9999
            idx.remember("游戏佳将", idx.entries[0])
            self.assertTrue(alias_path.exists())
            self.assertEqual(idx.find("游戏佳将")[0].score, 1.0)
            reloaded = AppIndex(alias_path=alias_path)
            reloaded.entries = idx.entries
            reloaded._built_at = idx._built_at
            self.assertEqual(reloaded.find("游戏佳将")[0].score, 1.0)

    def test_stub_batch_detection(self):
        with tempfile.TemporaryDirectory() as tmp:
            stub = Path(tmp) / "start.bat"
            stub.write_text("@echo off\r\necho 请去官网下载\r\npause\r\nstart http://www.example.com/gamepp\r\n", encoding="gbk")
            real = Path(tmp) / "run.bat"
            real.write_text("@echo off\r\npython app.py\r\n", encoding="gbk")
            self.assertTrue(_is_stub_batch(str(stub)))
            self.assertFalse(_is_stub_batch(str(real)))


class OpenAppIntegrationTests(unittest.TestCase):
    def test_fuzzy_name_opens_indexed_executable_and_remembers(self):
        idx = _index_with([AppEntry(name="游戏加加", path="g.lnk", target="GamePP.exe", kind="exe", source="start_common", weight=1.0)])
        reg = ToolRegistry()
        launched = []
        reg._launch_index_entry = lambda hit: launched.append(hit) or True
        with mock.patch.object(app_index, "get_index", return_value=idx):
            r = reg.execute("open_app", {"name": "游戏佳将"})
        self.assertTrue(r["ok"], r)
        self.assertEqual(r.get("matched_by"), "index")
        self.assertEqual(launched[0].name, "游戏加加")
        self.assertEqual(idx.find("游戏佳将")[0].score, 1.0)

    def test_stub_is_skipped(self):
        idx = _index_with([
            AppEntry(name="游戏加加", path="g.lnk", target="start.bat", kind="stub", source="start_user", weight=0.3),
        ])
        reg = ToolRegistry()
        launched = []
        reg._launch_index_entry = lambda hit: launched.append(hit) or True
        with mock.patch.object(app_index, "get_index", return_value=idx):
            r = reg.execute("open_app", {"name": "游戏夹夹"})
        self.assertEqual(launched, [])
        self.assertFalse(r.get("matched_by") == "index")

    def test_builtin_alias_still_wins(self):
        reg = ToolRegistry(dry_run=False)
        called = []
        def fake_popen(args, *a, **k):
            called.append(args)
            return mock.MagicMock()
        with mock.patch("tools.subprocess.Popen", fake_popen), mock.patch.object(app_index, "get_index", side_effect=AssertionError("index should not be consulted for a builtin alias")):
            r = reg.execute("open_app", {"name": "我的电脑"})
        self.assertTrue(r["ok"], r)
        self.assertTrue(str(called[0][0]).lower().endswith("explorer.exe"))
        self.assertIn("文件资源管理器", r["message"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
