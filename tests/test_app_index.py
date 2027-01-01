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

    def test_mixed_ascii_chinese_keeps_letters(self):
        # QQ音乐 must not collapse to "音乐" nor let "QQ" swallow it.
        self.assertEqual(match_score("QQ音乐", "QQ音乐"), 1.0)
        self.assertGreaterEqual(match_score("qq音乐", "QQMusic"), 0.5)
        self.assertLess(match_score("QQ音乐", "QQ"), 0.5)
        self.assertEqual(pinyin_flat("QQ音乐"), "qqyinyue")
        self.assertEqual(pinyin_flat("B站"), "bzhan")

    def test_short_query_is_prefix_only(self):
        self.assertEqual(match_score("B站", "哔哩哔哩"), 0.0)
        self.assertLess(match_score("B站", "王者荣耀"), 0.5)

    def test_ascii_prefix_and_contained_keys(self):
        self.assertGreaterEqual(match_score("qq", "QQMusic"), 0.85)
        # "VS Code" shortcut resolves via its target stem Code.exe
        self.assertGreaterEqual(match_score("vscode", "Code"), 0.5)
        self.assertGreaterEqual(match_score("music", "CloudMusic"), 0.8)

    def test_digit_reading_matches_pinyin(self):
        # "绝区0" spoken as "绝区零"
        self.assertGreaterEqual(match_score("绝区0", "绝区零"), 0.9)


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


class BuiltinAliasTests(unittest.TestCase):
    def test_alias_only_attaches_to_real_exe(self):
        names = app_index._builtin_names("Doubao")
        self.assertIn("豆包", names)
        self.assertEqual(app_index._builtin_names("Doubao_proxy"), [])
        self.assertEqual(app_index._builtin_names("DoubaoLinkRouter"), [])
        self.assertEqual(app_index._builtin_names("Doubao_browser_proxy"), [])
        self.assertEqual(app_index._builtin_names("Doubao_update"), [])
        self.assertIn("雀魂", app_index._builtin_names("Jantama_MahjongSoul"))
        self.assertIn("绝区零", app_index._builtin_names("ZenlessZoneZero"))
        self.assertEqual(app_index._builtin_names("QQ"), [])

    def test_alias_entries_carry_name_and_target(self):
        base = [AppEntry(name="Doubao", path=r"E:\Doubao\Doubao.exe", target=r"E:\Doubao\Doubao.exe", kind="exe", source="portable", weight=0.9),
                AppEntry(name="Doubao_proxy", path=r"E:\Doubao\app\Doubao_proxy.exe", target=r"E:\Doubao\app\Doubao_proxy.exe", kind="exe", source="portable", weight=0.9)]
        alias = AppIndex._builtin_alias_entries(base)
        self.assertEqual([e.name for e in alias], ["豆包"])
        self.assertEqual(alias[0].source, "builtin")
        self.assertEqual(alias[0].target, base[0].target)


class PortableScanTests(unittest.TestCase):
    def _make_exe(self, path):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"MZ" + b"\x00" * 40000)
        return path

    def test_portable_scan_collects_apps_and_skips_junk(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            good = self._make_exe(root / "Tool" / "GamePP" / "GamePP.exe")
            self._make_exe(root / "Tool" / "GamePP" / "updater.exe")
            self._make_exe(root / "Tool" / "GamePP" / "ffmpeg.exe")
            self._make_exe(root / "Tool" / "GamePP" / "tiny.exe")
            (root / "Tool" / "GamePP" / "tiny.exe").write_bytes(b"MZ")
            # installer in a download folder and versioned installer name
            self._make_exe(root / "下载" / "SomeApp_Setup.exe")
            self._make_exe(root / "Tool" / "NeteaseCloudMusic_Music_official_2.10.11.201538_32.exe")
            # updater/backup copy dir
            self._make_exe(root / "Doubao_update" / "Doubao.exe")
            self._make_exe(root / "Doubao" / "Doubao.exe")
            idx = AppIndex(alias_path=root / "aliases.json", portable_roots=[root])
            entries = idx._scan_portable()
            targets = {Path(e.path) for e in entries}
            self.assertIn(good, targets)
            self.assertIn(root / "Doubao" / "Doubao.exe", targets)
            self.assertNotIn(root / "Doubao_update" / "Doubao.exe", targets)
            self.assertNotIn(root / "Tool" / "GamePP" / "updater.exe", targets)
            self.assertNotIn(root / "Tool" / "GamePP" / "ffmpeg.exe", targets)
            self.assertNotIn(root / "下载" / "SomeApp_Setup.exe", targets)
            self.assertNotIn(root / "Tool" / "NeteaseCloudMusic_Music_official_2.10.11.201538_32.exe", targets)

    def test_steam_library_picks_best_exe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = root / "Steam" / "steamapps" / "common"
            game = self._make_exe(common / "ZenlessZoneZero" / "ZenlessZoneZero.exe")
            self._make_exe(common / "ZenlessZoneZero" / "Tools" / "CrashReporter.exe")
            self._make_exe(common / "ZenlessZoneZero" / "launcher_helper.exe")
            idx = AppIndex(alias_path=root / "aliases.json", portable_roots=[root])
            entries = idx._scan_portable()
            steam = [e for e in entries if e.source == "steam"]
            self.assertEqual([Path(e.path) for e in steam], [game])

    def test_cache_roundtrip_and_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self._make_exe(root / "App" / "GamePP.exe")
            cache = root / "cache.json"
            idx = AppIndex(alias_path=root / "aliases.json", cache_path=cache, portable_roots=[root])
            idx.build(force=True)
            built = list(idx.entries)
            self.assertTrue(built)
            self.assertTrue(cache.exists())
            # A fresh instance loads the cached entries without rescanning.
            idx2 = AppIndex(alias_path=root / "aliases.json", cache_path=cache, portable_roots=[root])
            with mock.patch.object(AppIndex, "_scan_portable", side_effect=AssertionError("should load from cache")):
                idx2.build()
            self.assertEqual([(e.name, e.path) for e in idx2.entries], [(e.name, e.path) for e in built])
            # Wrong version => old cache ignored.
            import json
            payload = json.loads(cache.read_text(encoding="utf-8"))
            payload["version"] = 0
            cache.write_text(json.dumps(payload), encoding="utf-8")
            idx3 = AppIndex(alias_path=root / "aliases.json", cache_path=cache, portable_roots=[root])
            self.assertFalse(idx3._load_cache())
            # Expired => ignored too.
            payload["version"] = idx.CACHE_VERSION
            payload["built_at"] = time.time() - 10 * 86400
            cache.write_text(json.dumps(payload), encoding="utf-8")
            idx4 = AppIndex(alias_path=root / "aliases.json", cache_path=cache, cache_ttl=3600)
            self.assertFalse(idx4._load_cache())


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
