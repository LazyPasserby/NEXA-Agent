# -*- coding: utf-8 -*-
"""NEXA Token 用量：记账、DSH 回报、引擎/控制器接线，以及对话记录窗和 Token 用量窗。"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import textwrap
import threading
import time
import tkinter as tk
import unittest
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for entry in (str(ROOT), str(TESTS)):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from config import load_config
from dsh_agent import DshAgent
from engine import AssistantEngine
from history_window import MIN_H as TRANSCRIPT_MIN_H
from history_window import MIN_W as TRANSCRIPT_MIN_W
from history_window import TranscriptWindow
from llm import LLMOutcome
from main import Controller
from token_pricing import (BEIJING, PRICES_CNY_PER_MILLION, estimate_cost,
                           format_cny, is_peak_beijing)
from token_usage import TokenLedger, TokenUsage, format_tokens
from token_window import (DEFAULT_HINT, MIN_H, MIN_W, NOTE_TEXT, PARTS,
                          TokenUsageWindow)
from transcript import TranscriptStore
from ui import AssistantUI
from test_followup import (QUESTION, FakeListener, FakeSpeaker, FakeTools,
                           FakeUI, ScriptedBrain)

# 交接时由 DSH 历史会话导入的真实基线（2026-12-29 之前累计）。
BASELINE = TokenUsage(
    input_tokens=188134,
    output_tokens=137097,
    cache_read_tokens=22881408,
    cache_write_tokens=0,
    total_tokens=23206639,
)


def beijing_at(day, hour, minute=0):
    """2026-12-30 是周三；返回该北京时间对应的 Unix 秒。"""
    return datetime(2026, 12, day, hour, minute, tzinfo=BEIJING).timestamp()


OFF_PEAK = beijing_at(30, 13)   # 工作日午间低谷
PEAK = beijing_at(30, 10)       # 工作日上午高峰


class TokenPricingTests(unittest.TestCase):
    def test_price_table_is_the_official_cny_rate_per_million(self):
        self.assertEqual(PRICES_CNY_PER_MILLION, {
            "off_peak": {"cache_read": 0.02, "cache_miss": 1.0, "output": 4.0},
            "peak": {"cache_read": 0.04, "cache_miss": 2.0, "output": 8.0},
        })

    def test_peak_hours_are_workday_morning_and_afternoon_in_beijing(self):
        for hour, minute, expected in (
            (8, 59, False), (9, 0, True), (11, 59, True), (12, 0, False),
            (13, 59, False), (14, 0, True), (17, 59, True), (18, 0, False),
        ):
            with self.subTest(hour=hour, minute=minute):
                self.assertEqual(is_peak_beijing(beijing_at(30, hour, minute)), expected)
        self.assertFalse(is_peak_beijing(beijing_at(26, 10)))  # 周六
        self.assertFalse(is_peak_beijing(beijing_at(28, 20)))  # 工作日晚上

    def test_weekends_and_chinese_holidays_are_off_peak_all_day(self):
        self.assertFalse(is_peak_beijing(beijing_at(26, 10)))
        self.assertFalse(is_peak_beijing(beijing_at(27, 15)))
        self.assertFalse(is_peak_beijing(datetime(2026, 10, 1, 10, tzinfo=BEIJING).timestamp()))
        self.assertFalse(is_peak_beijing(datetime(2027, 1, 1, 15, tzinfo=BEIJING).timestamp()))
        self.assertTrue(is_peak_beijing(beijing_at(29, 10)))
        self.assertFalse(is_peak_beijing(float("nan")))

    def test_estimate_cost_uses_all_four_components_and_peak_doubles_it(self):
        usage = TokenUsage(1_000_000, 100_000, 10_000_000, 500_000, 11_600_000)
        self.assertAlmostEqual(estimate_cost(usage, OFF_PEAK), 2.1, places=9)
        self.assertAlmostEqual(estimate_cost(usage, PEAK), 4.2, places=9)
        self.assertAlmostEqual(estimate_cost(usage, beijing_at(26, 10)), 2.1, places=9)
        self.assertEqual(estimate_cost(TokenUsage(), OFF_PEAK), 0.0)
        self.assertEqual(estimate_cost(None, OFF_PEAK), 0.0)
        self.assertEqual(estimate_cost(usage, float("nan")), estimate_cost(usage, OFF_PEAK))

    def test_estimate_cost_of_the_imported_baseline(self):
        self.assertAlmostEqual(estimate_cost(BASELINE, OFF_PEAK), 1.19415016, places=9)
        self.assertAlmostEqual(estimate_cost(BASELINE, PEAK), 2.38830032, places=9)

    def test_format_cny_rounds_to_four_places_and_is_safe(self):
        self.assertEqual(format_cny(0), "¥0.0000")
        self.assertEqual(format_cny(0.00611572), "¥0.0061")
        self.assertEqual(format_cny(1.2384822), "¥1.2385")
        self.assertEqual(format_cny(1234.5), "¥1,234.5000")
        for value in (None, -1, float("nan"), float("inf"), "oops"):
            self.assertEqual(format_cny(value), "¥0.0000")


class UsageBrain:
    """按脚本返回带 usage 的 LLMOutcome，同时保留现有 ScriptedBrain 的接口。"""

    enabled = True
    prefer_dsh = False
    model_label = "usage-fake"

    def __init__(self, outcomes=None):
        self.outcomes = list(outcomes or [])
        self.seen = []

    def set_persona(self, persona):
        self.persona = persona

    def chat(self, text, tools):
        self.seen.append(text)
        if not self.outcomes:
            raise AssertionError("unexpected brain call: %r" % text)
        return self.outcomes.pop(0)


class TokenUsageTests(unittest.TestCase):
    def test_from_mapping_accepts_camel_and_snake_case(self):
        camel = TokenUsage.from_mapping({
            "inputTokens": 1000, "outputTokens": 200,
            "cacheReadTokens": 50000, "cacheWriteTokens": 300,
        })
        self.assertEqual(camel, TokenUsage(1000, 200, 50000, 300, 51500))
        snake = TokenUsage.from_mapping({
            "input_tokens": 10, "output_tokens": 20, "cache_read_tokens": 30,
            "cache_write_tokens": 40, "total_tokens": 100,
        })
        self.assertEqual(snake, TokenUsage(10, 20, 30, 40, 100))

    def test_from_mapping_missing_and_invalid_values_are_ignored(self):
        self.assertIsNone(TokenUsage.from_mapping(None))
        self.assertIsNone(TokenUsage.from_mapping("lots"))
        self.assertIsNone(TokenUsage.from_mapping([1, 2]))
        self.assertEqual(TokenUsage.from_mapping({}), TokenUsage())
        bad = TokenUsage.from_mapping({
            "inputTokens": -5, "outputTokens": True, "cacheReadTokens": "12",
            "cacheWriteTokens": None,
        })
        self.assertEqual(bad, TokenUsage())
        # 整数值的有限浮点数可用；小数、无穷大和 NaN 都忽略。
        mixed = TokenUsage.from_mapping({
            "inputTokens": 12.0, "outputTokens": 3.5, "cacheReadTokens": float("inf"),
            "cacheWriteTokens": float("nan"),
        })
        self.assertEqual(mixed, TokenUsage(input_tokens=12, total_tokens=12))

    def test_total_falls_back_to_parts_only_when_reported_is_missing_or_zero(self):
        self.assertEqual(TokenUsage.from_mapping({"inputTokens": 1, "outputTokens": 2, "totalTokens": 99}).total_tokens, 99)
        self.assertEqual(TokenUsage.from_mapping({"inputTokens": 1, "outputTokens": 2, "totalTokens": 0}).total_tokens, 3)
        self.assertEqual(TokenUsage.from_mapping({"inputTokens": 1, "outputTokens": 2}).total_tokens, 3)

    def test_add_is_immutable_and_sums_every_component(self):
        a = TokenUsage(1, 2, 3, 4, 10)
        b = TokenUsage(10, 20, 30, 40, 100)
        self.assertEqual(a + b, TokenUsage(11, 22, 33, 44, 110))
        self.assertEqual(a, TokenUsage(1, 2, 3, 4, 10))
        with self.assertRaises(TypeError):
            a + 1
        self.assertTrue(TokenUsage().is_zero)
        self.assertTrue(TokenUsage(total_tokens=0).is_zero)
        self.assertFalse(TokenUsage(total_tokens=5).is_zero)
        self.assertFalse(TokenUsage(cache_read_tokens=1).is_zero)

    def test_format_breakdown_and_dict(self):
        self.assertEqual(format_tokens(0), "0")
        self.assertEqual(format_tokens(None), "0")
        self.assertEqual(format_tokens(-5), "0")
        self.assertEqual(format_tokens(1234567), "1,234,567")
        usage = TokenUsage(1234, 56, 789012, 3, 790305)
        self.assertEqual(
            usage.breakdown(),
            "未缓存输入 1,234 · 输出 56 · 缓存读取 789,012 · 缓存写入 3",
        )
        self.assertEqual(usage.as_dict(), {
            "input_tokens": 1234, "output_tokens": 56, "cache_read_tokens": 789012,
            "cache_write_tokens": 3, "total_tokens": 790305,
        })
        self.assertEqual(TokenUsage.from_mapping(usage.as_dict()), usage)


class TokenLedgerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="nexa-token-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.path = self.dir / "nested" / "token_usage.json"

    def test_missing_file_starts_empty_and_is_not_created(self):
        ledger = TokenLedger(self.path)
        self.assertEqual(ledger.cumulative, TokenUsage())
        self.assertIsNone(ledger.last)
        self.assertEqual(ledger.turns, 0)
        self.assertEqual(ledger.imported, {"sessions": 0, "messages": 0, "at": None})
        self.assertIsNone(ledger.load_error)
        self.assertIsNone(ledger.save_error)
        self.assertFalse(self.path.exists())

    def test_add_persists_and_reloads(self):
        first = TokenUsage(100, 20, 1000, 5, 1125)
        second = TokenUsage(7, 3, 50, 0, 60)
        ledger = TokenLedger(self.path)
        base_time = time.time()
        self.assertTrue(ledger.add(first, at=base_time))
        self.assertEqual(ledger.cumulative, first)
        self.assertEqual(ledger.last, first)
        self.assertEqual(ledger.turns, 1)
        self.assertEqual(ledger.updated_at, max(base_time, ledger.started_at))
        self.assertTrue(self.path.exists())
        self.assertFalse(self.path.with_name(self.path.name + ".tmp").exists())
        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertEqual(payload["version"], 1)
        self.assertEqual(payload["turns"], 1)
        self.assertEqual(payload["cumulative"], first.as_dict())
        self.assertEqual(payload["last"], first.as_dict())
        self.assertEqual(payload["imported"], {"sessions": 0, "messages": 0, "at": None})
        self.assertGreater(ledger.cost_cny, 0.0)
        self.assertGreater(ledger.last_cost_cny, 0.0)
        self.assertEqual(payload["cost_cny"], ledger.cost_cny)
        self.assertEqual(payload["last_cost_cny"], ledger.last_cost_cny)
        self.assertIsInstance(ledger.updated_at, float)

        self.assertTrue(ledger.add(second, at=base_time + 5))
        self.assertEqual(ledger.cumulative, first + second)
        self.assertEqual(ledger.last, second)
        self.assertEqual(ledger.turns, 2)
        reloaded = TokenLedger(self.path)
        self.assertIsNone(reloaded.load_error)
        self.assertEqual(reloaded.cumulative, first + second)
        self.assertEqual(reloaded.last, second)
        self.assertEqual(reloaded.turns, 2)
        self.assertEqual(reloaded.started_at, ledger.started_at)
        self.assertEqual(reloaded.updated_at, ledger.updated_at)
        self.assertEqual(reloaded.imported, {"sessions": 0, "messages": 0, "at": None})
        self.assertAlmostEqual(reloaded.cost_cny, ledger.cost_cny, places=12)
        self.assertAlmostEqual(reloaded.last_cost_cny, ledger.last_cost_cny, places=12)

    def test_add_accrues_cost_using_the_rate_at_each_record_time(self):
        ledger = TokenLedger(self.path)
        usage = TokenUsage(1_000_000, 100_000, 10_000_000, 500_000, 11_600_000)
        self.assertTrue(ledger.add(usage, at=OFF_PEAK))
        self.assertAlmostEqual(ledger.cost_cny, 2.1, places=9)
        self.assertAlmostEqual(ledger.last_cost_cny, 2.1, places=9)
        self.assertTrue(ledger.add(usage, at=PEAK))
        self.assertAlmostEqual(ledger.cost_cny, 6.3, places=9)
        self.assertAlmostEqual(ledger.last_cost_cny, 4.2, places=9)
        self.assertEqual(ledger.cumulative, usage + usage)

        payload = json.loads(self.path.read_text(encoding="utf-8"))
        self.assertAlmostEqual(payload["cost_cny"], 6.3, places=9)
        self.assertAlmostEqual(payload["last_cost_cny"], 4.2, places=9)
        reloaded = TokenLedger(self.path)
        self.assertAlmostEqual(reloaded.cost_cny, 6.3, places=9)
        self.assertAlmostEqual(reloaded.last_cost_cny, 4.2, places=9)

    def test_add_ignores_none_zero_and_non_usage(self):
        ledger = TokenLedger(self.path)
        for value in (None, TokenUsage(), TokenUsage(total_tokens=0), {"total_tokens": 5}, "100"):
            with self.subTest(value=value):
                self.assertFalse(ledger.add(value))
        self.assertEqual(ledger.turns, 0)
        self.assertIsNone(ledger.last)
        self.assertEqual(ledger.cost_cny, 0.0)
        self.assertIsNone(ledger.last_cost_cny)
        self.assertFalse(self.path.exists())
        self.assertTrue(ledger.add(TokenUsage(cache_read_tokens=1, total_tokens=1)))
        self.assertEqual(ledger.turns, 1)
        self.assertGreater(ledger.cost_cny, 0.0)

    def test_import_baseline_adds_only_cumulative_and_happens_once(self):
        ledger = TokenLedger(self.path)
        at = 1798500000.0
        self.assertTrue(ledger.import_baseline(BASELINE, sessions=5, messages=236, at=at))
        self.assertEqual(ledger.cumulative, BASELINE)
        self.assertIsNone(ledger.last)
        self.assertEqual(ledger.turns, 0)
        self.assertEqual(ledger.imported, {"sessions": 5, "messages": 236, "at": at})
        self.assertTrue(self.path.exists())
        self.assertFalse(ledger.import_baseline(BASELINE, sessions=5, messages=236))
        self.assertEqual(ledger.cumulative, BASELINE)
        self.assertEqual(ledger.imported["at"], at)

        reloaded = TokenLedger(self.path)
        self.assertEqual(reloaded.cumulative, BASELINE)
        self.assertEqual(reloaded.imported, {"sessions": 5, "messages": 236, "at": at})
        self.assertFalse(reloaded.import_baseline(BASELINE, sessions=5, messages=236))
        self.assertEqual(reloaded.cumulative, BASELINE)

        fresh = TokenUsage(10, 5, 100, 0, 115)
        self.assertTrue(reloaded.add(fresh))
        self.assertEqual(reloaded.cumulative, BASELINE + fresh)
        self.assertEqual(reloaded.last, fresh)
        self.assertEqual(reloaded.turns, 1)
        self.assertFalse(reloaded.import_baseline(BASELINE, sessions=5, messages=236))
        self.assertEqual(reloaded.cumulative, BASELINE + fresh)

    def test_import_baseline_estimates_the_historical_cost_only_once(self):
        ledger = TokenLedger(self.path)
        self.assertTrue(ledger.import_baseline(BASELINE, sessions=5, messages=236, at=OFF_PEAK))
        self.assertAlmostEqual(ledger.cost_cny, 1.19415016, places=9)
        self.assertIsNone(ledger.last_cost_cny)
        self.assertFalse(ledger.import_baseline(BASELINE, sessions=5, messages=236, at=PEAK))
        self.assertAlmostEqual(ledger.cost_cny, 1.19415016, places=9)
        reloaded = TokenLedger(self.path)
        self.assertAlmostEqual(reloaded.cost_cny, 1.19415016, places=9)
        self.assertIsNone(reloaded.last_cost_cny)

    def test_import_baseline_can_use_a_supplied_historical_cost(self):
        ledger = TokenLedger(self.path)
        self.assertTrue(ledger.import_baseline(BASELINE, sessions=5, messages=236,
                                               at=PEAK, cost_cny=1.25))
        self.assertEqual(ledger.cost_cny, 1.25)
        self.assertIsNone(ledger.last_cost_cny)
        self.assertEqual(TokenLedger(self.path).cost_cny, 1.25)
        # 无效的显式金额（负数/字符串）退回按 token 和时段估算。
        for bad in (-1.0, "1.25", True, float("nan")):
            with self.subTest(cost=bad):
                other = TokenLedger()
                self.assertTrue(other.import_baseline(BASELINE, at=OFF_PEAK, cost_cny=bad))
                self.assertAlmostEqual(other.cost_cny, 1.19415016, places=9)

    def test_old_v1_ledger_without_cost_fields_is_migrated_from_updated_at(self):
        usage = TokenUsage(1000, 200, 50000, 300, 51500)
        payload = {
            "version": 1, "started_at": OFF_PEAK - 3600, "updated_at": OFF_PEAK,
            "turns": 1, "cumulative": usage.as_dict(), "last": usage.as_dict(),
            "imported": {"sessions": 0, "messages": 0, "at": None},
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload), encoding="utf-8")
        ledger = TokenLedger(self.path)
        self.assertIsNone(ledger.load_error)
        self.assertEqual(ledger.cumulative, usage)
        self.assertEqual(ledger.last, usage)
        self.assertAlmostEqual(ledger.cost_cny, 0.0031, places=9)
        self.assertAlmostEqual(ledger.last_cost_cny, 0.0031, places=9)
        # 迁移不改 token；下一条按高峰价累加，写盘后金额保持不变。
        self.assertTrue(ledger.add(TokenUsage(1_000_000, 0, 0, 0, 1_000_000), at=PEAK))
        self.assertAlmostEqual(ledger.cost_cny, 2.0031, places=9)
        reloaded = TokenLedger(self.path)
        self.assertAlmostEqual(reloaded.cost_cny, 2.0031, places=9)
        self.assertEqual(reloaded.last_cost_cny, 2.0)

        # 损坏的金额字段按缺失处理，不影响 token，也不崩溃。
        for bad in (-3, "oops", True, float("inf")):
            with self.subTest(cost=bad):
                path = self.dir / ("bad-cost-%s.json" % abs(hash(str(bad))))
                broken = dict(payload, cost_cny=bad, last_cost_cny=bad)
                path.write_text(json.dumps(broken), encoding="utf-8")
                migrated = TokenLedger(path)
                self.assertIsNone(migrated.load_error)
                self.assertAlmostEqual(migrated.cost_cny, 0.0031, places=9)
                self.assertAlmostEqual(migrated.last_cost_cny, 0.0031, places=9)

    def test_import_baseline_rejects_invalid_usage_without_marking(self):
        ledger = TokenLedger(self.path)
        for value in (None, TokenUsage(), "123"):
            with self.subTest(value=value):
                self.assertFalse(ledger.import_baseline(value, sessions=5, messages=236))
        self.assertIsNone(ledger.imported["at"])
        self.assertEqual(ledger.cumulative, TokenUsage())
        self.assertEqual(ledger.turns, 0)
        self.assertFalse(self.path.exists())
        self.assertTrue(ledger.import_baseline(BASELINE, sessions=5, messages=236))

    def test_import_baseline_can_only_move_started_at_earlier(self):
        ledger = TokenLedger()
        now = time.time()
        earlier = now - 86400 * 3
        self.assertTrue(ledger.import_baseline(BASELINE, started_at=earlier))
        self.assertAlmostEqual(ledger.started_at, earlier, places=3)
        other = TokenLedger()
        started = other.started_at
        self.assertTrue(other.import_baseline(BASELINE, started_at=now + 86400))
        self.assertEqual(other.started_at, started)
        self.assertEqual(other.cumulative, BASELINE)
        self.assertEqual(other.imported["sessions"], 0)
        self.assertEqual(other.imported["messages"], 0)
        self.assertIsNotNone(other.imported["at"])

    def test_summary_text_shows_real_numbers_and_limits(self):
        ledger = TokenLedger()
        empty = ledger.summary_text()
        self.assertEqual(empty.splitlines()[0], "Token 用量（NEXA 本机统计）")
        self.assertIn("最近一次：尚无新的用量记录", empty)
        self.assertIn("累计：0 tokens", empty)
        self.assertIn("升级后已统计 0 次新回复", empty)
        self.assertIn("包含缓存读取", empty)
        self.assertIn("折合人民币（估算）：¥0.0000", empty)
        self.assertNotIn("不是人民币金额", empty)
        self.assertNotIn("不估算价格", empty)
        self.assertIn("官方峰谷价估算", empty)
        self.assertIn("实际以账单为准", empty)
        self.assertEqual(empty.count("折合人民币（估算）："), 1)

        ledger.import_baseline(BASELINE, sessions=5, messages=236, at=OFF_PEAK)
        fresh = TokenUsage(1234, 56, 7890, 1, 9181)
        ledger.add(fresh, at=OFF_PEAK)
        text = ledger.summary_text()
        self.assertIn("最近一次：9,181 tokens", text)
        self.assertIn("  " + fresh.breakdown(), text)
        self.assertIn("累计：23,215,820 tokens", text)
        self.assertIn("  " + (BASELINE + fresh).breakdown(), text)
        self.assertIn("含历史 DSH 会话 5 个 / 236 条模型回复", text)
        self.assertIn("升级后已统计 1 次新回复", text)
        self.assertIn("统计起点：", text)
        self.assertIn("中途取消/没有收到用量回报的调用可能未计入", text)
        self.assertIn("折合人民币（估算）：¥0.0016", text)
        self.assertIn("折合人民币（估算）：¥1.1958", text)
        self.assertEqual(text.count("折合人民币（估算）："), 2)
        self.assertNotIn("不是人民币金额", text)
        self.assertTrue(text.endswith(chr(10)))

    def test_unreadable_or_unsupported_files_do_not_crash(self):
        cases = {
            "not json": "{not json",
            "not object": "[1, 2, 3]",
            "wrong version": json.dumps({"version": 2, "cumulative": {}}),
            "missing cumulative": json.dumps({"version": 1, "turns": 3}),
            "bad cumulative": json.dumps({"version": 1, "cumulative": "oops"}),
            "bad last": json.dumps({"version": 1, "cumulative": {}, "last": "oops"}),
            "negative turns": json.dumps({"version": 1, "cumulative": {}, "turns": -1}),
            "fraction turns": json.dumps({"version": 1, "cumulative": {}, "turns": 1.5}),
        }
        fresh = TokenUsage(9, 1, 90, 0, 100)
        for index, (name, body) in enumerate(cases.items()):
            with self.subTest(case=name):
                path = self.dir / ("bad_%d.json" % index)
                path.write_text(body, encoding="utf-8")
                ledger = TokenLedger(path)
                self.assertIsNotNone(ledger.load_error, name)
                self.assertEqual(ledger.cumulative, TokenUsage())
                self.assertIsNone(ledger.last)
                self.assertEqual(ledger.turns, 0)
                self.assertEqual(ledger.imported, {"sessions": 0, "messages": 0, "at": None})
                # 文件坏了也不会让助手崩溃：之后的新用量会重写一份可读的文件。
                self.assertTrue(ledger.add(fresh))
                self.assertIsNone(ledger.save_error)
                recovered = TokenLedger(path)
                self.assertIsNone(recovered.load_error)
                self.assertEqual(recovered.cumulative, fresh)
                self.assertEqual(recovered.turns, 1)

    def test_save_failure_keeps_usage_in_memory_and_reports_save_error(self):
        blocker = self.dir / "blocker"
        blocker.write_text("I am a file, not a folder", encoding="utf-8")
        ledger = TokenLedger(blocker / "token_usage.json")
        usage = TokenUsage(3, 4, 5, 6, 18)
        self.assertTrue(ledger.add(usage))
        self.assertIsNotNone(ledger.save_error)
        self.assertEqual(ledger.cumulative, usage)
        self.assertEqual(ledger.last, usage)
        self.assertEqual(ledger.turns, 1)
        self.assertFalse((blocker / "token_usage.json").exists())
        # 恢复可写后下一次保存成功，错误标记清空。
        ledger.path = self.path
        self.assertTrue(ledger.save())
        self.assertIsNone(ledger.save_error)
        self.assertEqual(TokenLedger(self.path).cumulative, usage)

    def test_ledger_without_path_is_memory_only(self):
        ledger = TokenLedger(None)
        self.assertTrue(ledger.save())
        self.assertTrue(ledger.add(TokenUsage(1, 1, 1, 1, 4)))
        self.assertTrue(ledger.import_baseline(BASELINE))
        self.assertEqual(ledger.cumulative, BASELINE + TokenUsage(1, 1, 1, 1, 4))
        self.assertEqual(ledger.turns, 1)
        self.assertIsNone(ledger.save_error)


class DshAgentUsageTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="nexa-token-dsh-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        (self.dir / "home").mkdir()

    def make_agent(self, script, timeout=20.0, enabled=True):
        fake = self.dir / "fake_dsh.py"
        fake.write_text(textwrap.dedent(script), encoding="utf-8")
        cfg = {"dsh": {
            "enabled": enabled, "prefer_dsh": True,
            "runtime_exe": sys.executable, "bin_js": str(fake),
            "install_dir": str(self.dir), "home": str(self.dir / "home"),
            "workdir": str(self.dir), "session_file": str(self.dir / "session.json"),
            "task_timeout_sec": timeout, "model_label": "测试模型",
            "live_steering": False,
        }}
        return DshAgent(cfg)

    def test_step_end_usage_sums_across_steps_and_stale_session_retry(self):
        agent = self.make_agent("""
            import sys, json
            args = sys.argv[1:]
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else ""
            if sid == "session-old":
                print(json.dumps({"type": "status", "phase": "step_start"}), flush=True)
                print(json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 20, "outputTokens": 2, "cacheReadTokens": 200, "cacheWriteTokens": 0, "totalTokens": 222}}), flush=True)
                print(json.dumps({"type": "error", "message": "session session-old does not exist; omit --session-id to start a new Session"}), flush=True)
                sys.exit(2)
            print(json.dumps({"type": "session", "sessionId": "session-fresh"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_start"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 30, "outputTokens": 5, "cacheReadTokens": 300, "cacheWriteTokens": 2, "totalTokens": 337}}), flush=True)
            print(json.dumps({"type": "tool_call", "tool": "pwsh", "callId": "c1", "input": {"description": "算一算", "command": "1+1"}}), flush=True)
            print(json.dumps({"type": "tool_result", "callId": "c1", "status": "completed", "result": "2"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_start"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_end", "usage": {"input_tokens": 10, "output_tokens": 4, "cache_read_tokens": 40, "cache_write_tokens": 1}}), flush=True)
            print(json.dumps({"type": "final", "text": "先算一步，再回答。", "reason": {"kind": "completed"}}), flush=True)
        """)
        old = {"session_id": "session-old", "cwd": str(self.dir), "home": str(self.dir / "home")}
        (self.dir / "session.json").write_text(json.dumps(old), encoding="utf-8")
        outcome = agent.chat("帮我算两道题", None)
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.reply, "先算一步，再回答。")
        self.assertEqual(outcome.provider, "dsh")
        # 失败重试那一轮的 step_end 也算；同一轮的多个 step 都算；没有 total 的步骤用分项和。
        self.assertEqual(outcome.usage, TokenUsage(60, 11, 540, 3, 614))
        saved = json.loads((self.dir / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["session_id"], "session-fresh")
        self.assertEqual(outcome.tool_events, [{"tool": "pwsh", "args": {"description": "算一算", "command": "1+1"}, "ok": True}])

    def test_reply_without_real_usage_reports_none(self):
        agent = self.make_agent("""
            import sys, json
            print(json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 0, "outputTokens": 0, "cacheReadTokens": 0, "cacheWriteTokens": 0}}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": -1, "outputTokens": "many"}}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_end", "usage": "not-a-usage"}), flush=True)
            print(json.dumps({"type": "session", "sessionId": "session-plain"}), flush=True)
            print(json.dumps({"type": "final", "text": "普通回答。", "reason": {"kind": "completed"}}), flush=True)
        """)
        outcome = agent.chat("你好", None)
        self.assertIsNone(outcome.error)
        self.assertEqual(outcome.reply, "普通回答。")
        self.assertIsNone(outcome.usage)

    def test_cancel_keeps_usage_already_reported(self):
        agent = self.make_agent("""
            import sys, json, time
            print(json.dumps({"type": "session", "sessionId": "session-cancel"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 40, "outputTokens": 8, "totalTokens": 48}}), flush=True)
            print(json.dumps({"type": "tool_call", "tool": "pwsh", "callId": "c1", "input": {"description": "查一下", "command": "1+1"}}), flush=True)
            time.sleep(60)
        """, timeout=40.0)
        connected = threading.Event()
        seen_progress = []

        def on_progress(text):
            seen_progress.append(text)
            if "执行电脑命令" in text:
                connected.set()

        agent.on_progress = on_progress
        box = {}

        def run():
            box["outcome"] = agent.chat("帮我查一下", None)

        thread = threading.Thread(target=run, daemon=True)
        thread.start()
        self.assertTrue(connected.wait(10), "fake DSH never reached the tool step")
        time.sleep(0.15)
        agent.cancel()
        thread.join(15)
        self.assertFalse(thread.is_alive())
        outcome = box["outcome"]
        self.assertIn("取消", outcome.reply)
        self.assertEqual(outcome.usage, TokenUsage(40, 8, 0, 0, 48))
        self.assertIsNone(agent._proc)

    def test_timeout_keeps_usage_already_reported(self):
        agent = self.make_agent("""
            import sys, json, time
            print(json.dumps({"type": "session", "sessionId": "session-slow"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_end", "usage": {"inputTokens": 30, "outputTokens": 6, "cacheReadTokens": 300, "cacheWriteTokens": 2, "totalTokens": 338}}), flush=True)
            time.sleep(60)
        """, timeout=1.5)
        started = time.monotonic()
        outcome = agent.chat("帮我慢慢想", None)
        self.assertLess(time.monotonic() - started, 30.0)
        self.assertEqual(outcome.error, "timeout")
        self.assertIn("时间有点长", outcome.reply)
        self.assertEqual(outcome.usage, TokenUsage(30, 6, 300, 2, 338))
        self.assertIsNone(agent._proc)

    def test_disabled_or_busy_has_no_usage(self):
        disabled = self.make_agent("""
            import sys
            sys.exit(99)
        """, enabled=False)
        outcome = disabled.chat("你好", None)
        self.assertEqual(outcome.error, "disabled")
        self.assertIsNone(outcome.usage)
        busy = self.make_agent("""
            import sys
            sys.exit(99)
        """)
        with busy._lock:
            outcome = busy.chat("你好", None)
        self.assertEqual(outcome.error, "busy")
        self.assertIsNone(outcome.usage)


class EngineUsageTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())

    def make(self, brain):
        return AssistantEngine(self.cfg, FakeTools(), llm=brain)

    def test_brain_reply_carries_its_usage(self):
        usage = TokenUsage(100, 20, 1000, 5, 1125)
        brain = UsageBrain([LLMOutcome(reply="已经改好了，你看看合不合适。", provider="dsh", usage=usage)])
        engine = self.make(brain)
        reply = engine.submit_text("把这篇文档总结成三句话")
        self.assertTrue(reply.used_llm)
        self.assertEqual(reply.text, "已经改好了，你看看合不合适。")
        self.assertEqual(reply.usage, usage)

    def test_question_reply_and_followup_each_carry_their_own_usage(self):
        first = TokenUsage(200, 10, 3000, 0, 3210)
        second = TokenUsage(50, 5, 500, 0, 555)
        brain = UsageBrain([
            LLMOutcome(reply=QUESTION, provider="dsh", usage=first),
            LLMOutcome(reply="好，这就为你播放周杰伦的晴天。", provider="dsh", usage=second),
        ])
        engine = self.make(brain)
        reply = engine.submit_text("把这篇文档总结成三句话")
        self.assertEqual(reply.usage, first)
        self.assertEqual(reply.mode, "awaiting_command")
        self.assertTrue(engine.awaiting_reply)
        followup = engine.handle_utterance("周杰伦的晴天")
        self.assertEqual(followup.text, "好，这就为你播放周杰伦的晴天。")
        self.assertEqual(followup.usage, second)
        self.assertEqual(followup.mode, "standby")

    def test_pending_confirmation_reply_keeps_usage_and_local_answers_have_none(self):
        usage = TokenUsage(11, 2, 110, 0, 123)
        brain = UsageBrain([LLMOutcome(
            pending={"tool": "press_keys", "args": {"keys": "alt+F4"}, "message": "要关闭当前窗口吗？请说确认或取消。"},
            usage=usage,
        )])
        engine = self.make(brain)
        reply = engine.submit_text("把这篇文档总结成三句话")
        self.assertTrue(reply.needs_confirmation)
        self.assertEqual(reply.text, "要关闭当前窗口吗？请说确认或取消。")
        self.assertEqual(reply.usage, usage)
        cancelled = engine.submit_text("取消")
        self.assertFalse(cancelled.needs_confirmation)
        self.assertIsNone(cancelled.usage)
        self.assertEqual(cancelled.text, "好，取消了，什么都没动。")

    def test_cloud_error_fallback_reply_keeps_usage(self):
        usage = TokenUsage(7, 3, 70, 0, 80)
        brain = UsageBrain([LLMOutcome(reply="", error="network down", usage=usage)])
        engine = self.make(brain)
        reply = engine.submit_text("把这篇文档总结成三句话")
        self.assertTrue(reply.used_llm)
        self.assertIn("云端大脑暂时没连上", reply.text)
        self.assertEqual(reply.usage, usage)

    def test_local_action_has_no_usage(self):
        brain = UsageBrain([])
        engine = self.make(brain)
        reply = engine.submit_text("打开记事本")
        self.assertFalse(reply.used_llm)
        self.assertIsNone(reply.usage)
        self.assertEqual(brain.seen, [])


class LedgerUI(FakeUI):
    def __init__(self, ledger):
        super().__init__()
        self.ledger = ledger
        self.recorded = []

    def record_token_usage(self, usage):
        self.recorded.append(usage)
        self.ledger.add(usage)


class ControllerTokenTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "maohe"
        self.cfg["wake_enabled"] = True
        self.cfg["listen_timeout_sec"] = 12
        self.cfg["followup_timeout_sec"] = 30
        self.ledger = TokenLedger()
        self.brain = ScriptedBrain()
        self.tools = FakeTools()
        self.ui = LedgerUI(self.ledger)
        self.speaker = FakeSpeaker("maohe")
        self.ctrl = Controller(self.cfg, self.ui, self.tools, self.brain, self.speaker)
        self.ctrl.attach_listener(FakeListener())
        self.ctrl._arm_listen("wake")

    def test_two_replies_accumulate_through_ui_schedule(self):
        first = TokenUsage(100, 20, 1000, 0, 1120)
        second = TokenUsage(30, 6, 300, 2, 338)
        final = "好，这就为你播放周杰伦的晴天。"
        self.brain.outcomes = [
            LLMOutcome(reply=QUESTION, provider="dsh", usage=first),
            LLMOutcome(reply=final, provider="dsh", usage=second),
        ]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.ledger.turns, 1)
        self.assertEqual(self.ledger.cumulative, first)
        self.assertEqual(self.ledger.last, first)
        self.assertEqual(self.ui.recorded, [first])
        self.assertIn(("record_token_usage", (first,)), self.ui.calls)
        self.assertEqual(self.speaker.spoken[-1], QUESTION)

        self.ctrl._on_utterance("周杰伦的晴天")
        self.assertEqual(self.ui.recorded, [first, second])
        self.assertEqual(self.ledger.turns, 2)
        self.assertEqual(self.ledger.cumulative, first + second)
        self.assertEqual(self.ledger.last, second)
        self.assertEqual(self.speaker.spoken[-1], final)

    def test_local_command_does_not_touch_ledger(self):
        self.ctrl._on_utterance("猫河，打开记事本")
        self.assertEqual(self.ui.recorded, [])
        self.assertEqual(self.ledger.turns, 0)
        self.assertEqual(self.ledger.cumulative, TokenUsage())
        self.assertFalse(any(name == "record_token_usage" for name, _ in self.ui.calls))
        self.assertEqual([call[0] for call in self.tools.calls], ["open_app"])

    def test_reply_without_usage_is_not_counted(self):
        self.brain.outcomes = [LLMOutcome(reply="已经帮你看过了。")]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.speaker.spoken[-1], "已经帮你看过了。")
        self.assertEqual(self.ui.recorded, [])
        self.assertEqual(self.ledger.turns, 0)
        self.assertIsNone(self.ledger.last)
        self.assertFalse(any(name == "record_token_usage" for name, _ in self.ui.calls))


class StubWindow:
    def __init__(self):
        self.refreshed = 0
        self.fail = False

    def refresh_token_usage(self):
        self.refreshed += 1
        if self.fail:
            raise RuntimeError("refresh failed")

    def refresh(self):
        self.refreshed += 1
        if self.fail:
            raise RuntimeError("refresh failed")


class AssistantUIUsageTests(unittest.TestCase):
    def make_ui(self, ledger):
        ui = object.__new__(AssistantUI)
        ui._closing = False
        ui._token_ledger = ledger
        ui._history_win = None
        ui._token_win = None
        return ui

    def test_record_adds_once_and_refreshes_open_windows(self):
        ledger = TokenLedger()
        ui = self.make_ui(ledger)
        history = StubWindow()
        detail = StubWindow()
        ui._history_win = history
        ui._token_win = detail
        usage = TokenUsage(10, 5, 100, 1, 116)
        ui.record_token_usage(usage)
        self.assertEqual(ledger.turns, 1)
        self.assertEqual(ledger.cumulative, usage)
        self.assertEqual(ledger.last, usage)
        self.assertEqual(history.refreshed, 1)
        self.assertEqual(detail.refreshed, 1)
        ui.record_token_usage(None)
        ui.record_token_usage(TokenUsage())
        self.assertEqual(ledger.turns, 1)
        self.assertEqual(ledger.cumulative, usage)
        self.assertEqual(history.refreshed, 1)
        self.assertEqual(detail.refreshed, 1)

    def test_record_is_ignored_after_closing(self):
        ledger = TokenLedger()
        ui = self.make_ui(ledger)
        ui._closing = True
        ui.record_token_usage(TokenUsage(1, 1, 1, 1, 4))
        self.assertEqual(ledger.turns, 0)
        self.assertEqual(ledger.cumulative, TokenUsage())

    def test_window_refresh_failure_does_not_block_recording(self):
        ledger = TokenLedger()
        ui = self.make_ui(ledger)
        history = StubWindow()
        history.fail = True
        detail = StubWindow()
        ui._history_win = history
        ui._token_win = detail
        first = TokenUsage(1, 2, 3, 4, 10)
        second = TokenUsage(10, 20, 30, 40, 100)
        with self.assertLogs("kurisu.ui", level="ERROR") as logs:
            ui.record_token_usage(first)
        self.assertTrue(any("Could not refresh token summary" in line for line in logs.output))
        self.assertEqual(ledger.cumulative, first)
        self.assertEqual(history.refreshed, 1)
        self.assertEqual(detail.refreshed, 1)
        detail.fail = True
        history.fail = False
        with self.assertLogs("kurisu.ui", level="ERROR") as logs:
            ui.record_token_usage(second)
        self.assertTrue(any("Could not refresh token usage window" in line for line in logs.output))
        self.assertEqual(ledger.cumulative, first + second)
        self.assertEqual(ledger.turns, 2)
        self.assertEqual(ledger.last, second)
        self.assertEqual(detail.refreshed, 2)

    def test_record_without_open_windows_still_ledgers(self):
        ledger = TokenLedger()
        ui = self.make_ui(ledger)
        usage = TokenUsage(5, 5, 0, 0, 10)
        ui.record_token_usage(usage)
        self.assertEqual(ledger.cumulative, usage)
        self.assertEqual(ledger.turns, 1)


class TokenTkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tk.Tk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="nexa-token-tk-")
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        self.ledger = TokenLedger()
        self.windows = []

    def tearDown(self):
        for win in reversed(self.windows):
            try:
                win.destroy()
            except Exception:
                pass
        self.root.update()

    @staticmethod
    def all_widgets(widget):
        found = []
        for child in widget.winfo_children():
            found.append(child)
            found.extend(TokenTkTests.all_widgets(child))
        return found

    def transcript(self, **kwargs):
        win = TranscriptWindow(self.root, TranscriptStore(),
                               {"transcript_topmost": False, "transcript_x": 100, "transcript_y": 80},
                               **kwargs)
        self.windows.append(win)
        return win

    def token_window(self, cfg=None, on_persist=None):
        settings = {"token_topmost": False}
        settings.update(cfg or {})
        win = TokenUsageWindow(self.root, self.ledger, settings, on_persist=on_persist)
        self.windows.append(win)
        return win

    def test_transcript_button_shows_ledger_total_and_opens_token_window(self):
        opened = []
        win = self.transcript(token_ledger=self.ledger, on_open_token_usage=lambda: opened.append(True))
        self.assertEqual(win.token_button.cget("text"), "Token 0")
        self.ledger.add(TokenUsage(123456789, 0, 0, 0, 123456789))
        win.refresh_token_usage()
        self.assertEqual(win.token_button.cget("text"), "Token 123,456,789")
        win.token_button.invoke()
        self.assertEqual(opened, [True])

        win.show()
        self.root.update()
        win.win.geometry("%dx%d+100+80" % (TRANSCRIPT_MIN_W, TRANSCRIPT_MIN_H))
        self.root.update()
        for widget in (win.token_button,):
            right = widget.winfo_rootx() - win.win.winfo_rootx() + widget.winfo_width()
            self.assertLessEqual(right, win.win.winfo_width(), "token button is clipped at minimum width")
            self.assertGreaterEqual(widget.winfo_width() + 1, widget.winfo_reqwidth(), "token button is squeezed")
        self.assertEqual(win.token_button.cget("text"), "Token 123,456,789")

    def test_transcript_without_ledger_shows_zero_and_refresh_after_destroy_is_safe(self):
        win = TranscriptWindow(self.root, TranscriptStore(), {"transcript_topmost": False})
        self.assertEqual(win.token_button.cget("text"), "Token 0")
        win.refresh_token_usage()
        self.assertEqual(win.token_button.cget("text"), "Token 0")
        win.destroy()
        win.refresh_token_usage()

        with_ledger = self.transcript(token_ledger=self.ledger)
        with_ledger.destroy()
        self.ledger.add(TokenUsage(5, 5, 0, 0, 10))
        with_ledger.refresh_token_usage()

    def test_window_shows_last_and_cumulative_numbers(self):
        win = self.token_window()
        self.assertEqual(win.win.title(), "NEXA Agent · Token 用量")
        self.assertEqual(win._vars["last_total"].get(), "尚无记录")
        self.assertEqual(win._vars["last_input"].get(), "—")
        self.assertEqual(win._vars["last_output"].get(), "—")
        self.assertEqual(win._vars["last_cache_read"].get(), "—")
        self.assertEqual(win._vars["last_cache_write"].get(), "—")
        self.assertEqual(win._vars["last_cost"].get(), "—")
        self.assertEqual(win._vars["cum_total"].get(), "0")
        self.assertEqual(win._vars["cum_input"].get(), "0")
        self.assertEqual(win._vars["cum_cost"].get(), "≈ ¥0.0000")
        self.assertEqual(win._imported_var.get(), "")
        self.assertEqual(win._turns_var.get(), "已统计 0 次新回复")
        self.assertEqual(win._error_var.get(), "")
        self.assertEqual(win.status_var.get(), DEFAULT_HINT)
        self.assertTrue(win._started_var.get().startswith("统计起点："))

        self.ledger.import_baseline(BASELINE, sessions=5, messages=236, at=OFF_PEAK)
        fresh = TokenUsage(1000, 200, 50000, 300, 51500)
        self.ledger.add(fresh, at=OFF_PEAK)
        win.refresh()
        self.assertEqual(win._vars["last_total"].get(), "51,500")
        self.assertEqual(win._vars["last_input"].get(), "1,000")
        self.assertEqual(win._vars["last_output"].get(), "200")
        self.assertEqual(win._vars["last_cache_read"].get(), "50,000")
        self.assertEqual(win._vars["last_cache_write"].get(), "300")
        self.assertEqual(win._vars["cum_total"].get(), "23,258,139")
        self.assertEqual(win._vars["cum_input"].get(), "189,134")
        self.assertEqual(win._vars["cum_output"].get(), "137,297")
        self.assertEqual(win._vars["cum_cache_read"].get(), "22,931,408")
        self.assertEqual(win._vars["cum_cache_write"].get(), "300")
        self.assertEqual(win._vars["last_cost"].get(), "≈ ¥0.0031")
        self.assertEqual(win._vars["cum_cost"].get(), "≈ ¥1.1973")
        self.assertEqual(win._imported_var.get(), "含历史 DSH 会话 5 个 / 236 条模型回复")
        self.assertEqual(win._turns_var.get(), "升级后已统计 1 次新回复")
        self.assertEqual(win._error_var.get(), "")

        self.ledger.add(TokenUsage(1, 1, 1, 1, 4), at=OFF_PEAK)
        win.refresh()
        self.assertEqual(win._vars["last_total"].get(), "4")
        self.assertEqual(win._vars["cum_total"].get(), "23,258,143")
        self.assertEqual(win._turns_var.get(), "升级后已统计 2 次新回复")
        self.assertEqual(win._vars["last_cost"].get(), "≈ ¥0.0000")
        self.assertEqual(win._vars["cum_cost"].get(), "≈ ¥1.1973")

    def test_window_cards_have_all_four_components_and_note(self):
        win = self.token_window()
        texts = [w.cget("text") for w in self.all_widgets(win.win) if isinstance(w, (tk.Label, tk.Button, tk.Checkbutton)) and w.cget("text")]
        for key, label in PARTS:
            with self.subTest(part=label):
                self.assertIn(label, texts)
        self.assertIn("最近一次模型回复", texts)
        self.assertIn("累计（本机统计）", texts)
        self.assertEqual(texts.count("折合人民币（估算）"), 2)
        for name in ("刷新", "复制用量", "关闭", "置顶"):
            self.assertIn(name, texts)
        self.assertIn(NOTE_TEXT, texts)
        for phrase in ("DeepSeek-V4.1-Flash", "官方峰谷价估算", "¥0.02", "¥1", "¥4",
                       "高峰", "缓存写入", "中途取消", "实际以账单为准", "包含缓存读取"):
            with self.subTest(phrase=phrase):
                self.assertIn(phrase, NOTE_TEXT)
        self.assertNotIn("不是人民币金额", NOTE_TEXT)
        self.assertNotIn("不估算价格", NOTE_TEXT)
        self.assertIn("人民币为估算", DEFAULT_HINT)
        self.assertIn("实际以账单为准", DEFAULT_HINT)
        self.assertNotIn("不折算人民币", DEFAULT_HINT)

    def test_window_reports_load_and_save_errors(self):
        self.ledger.load_error = "bad file"
        win = self.token_window()
        self.assertIn("读不出来", win._error_var.get())
        self.assertIn("从 0 开始", win._error_var.get())
        self.ledger.load_error = None
        self.ledger.save_error = "disk full"
        win.refresh()
        self.assertIn("暂时无法写入", win._error_var.get())
        self.assertIn("关闭后会丢失", win._error_var.get())
        self.ledger.save_error = None
        win.refresh()
        self.assertEqual(win._error_var.get(), "")

    def test_copy_usage_puts_summary_on_clipboard_and_flashes_status(self):
        win = self.token_window()
        self.ledger.add(TokenUsage(10, 20, 30, 40, 100), at=OFF_PEAK)
        win.refresh()
        win.show()
        self.root.update()
        win.copy_usage()
        clip = self.root.clipboard_get()
        self.assertIn("累计：100 tokens", clip)
        self.assertIn("未缓存输入 10 · 输出 20 · 缓存读取 30 · 缓存写入 40", clip)
        self.assertIn("最近一次：100 tokens", clip)
        self.assertIn("折合人民币（估算）：¥0.0001", clip)
        self.assertEqual(clip.count("折合人民币（估算）："), 2)
        self.assertIn("官方峰谷价估算", clip)
        self.assertIn("实际以账单为准", clip)
        self.assertNotIn("不是人民币金额", clip)
        self.assertEqual(win._vars["cum_cost"].get(), "≈ ¥0.0001")
        self.assertEqual(win.status_var.get(), "已复制用量")
        win._reset_status()
        self.assertEqual(win.status_var.get(), DEFAULT_HINT)

    def test_toggle_pin_persists_and_flashes_status(self):
        persisted = []
        win = self.token_window(on_persist=lambda **kw: persisted.append(kw))
        win.pin_var.set(True)
        win._toggle_pin()
        self.assertTrue(win.topmost)
        self.assertIn({"token_topmost": True}, persisted)
        self.assertEqual(win.status_var.get(), "已置顶")
        win.pin_var.set(False)
        win._toggle_pin()
        self.assertFalse(win.topmost)
        self.assertIn({"token_topmost": False}, persisted)
        self.assertEqual(win.status_var.get(), "已取消置顶")

    def test_show_hide_and_destroy_are_safe_and_idempotent(self):
        win = self.token_window()
        self.assertFalse(win.visible)
        self.assertEqual(win.win.state(), "withdrawn")
        win.show()
        self.root.update()
        self.assertTrue(win.visible)
        self.assertEqual(win.win.state(), "normal")
        win.hide()
        self.root.update()
        self.assertFalse(win.visible)
        self.assertEqual(win.win.state(), "withdrawn")
        win.show()
        self.root.update()
        self.assertTrue(win.visible)
        win.destroy()
        win.destroy()
        self.assertFalse(win.visible)
        self.assertTrue(win._destroyed)
        win.show()
        win.hide()
        win.refresh()
        win.copy_usage()
        win._flash("x")
        win._reset_status()
        win._toggle_pin()
        self.assertFalse(win.visible)

    def test_resize_geometry_is_persisted_after_debounce(self):
        persisted = []
        win = self.token_window({"token_x": 100, "token_y": 80}, on_persist=lambda **kw: persisted.append(kw))
        win.show()
        self.root.update()
        win.win.geometry("640x1000+120+90")
        self.root.update()
        time.sleep(0.6)
        self.root.update()
        saved = [item for item in persisted if "token_w" in item]
        self.assertTrue(saved, "resize was not persisted")
        last = saved[-1]
        self.assertEqual(set(last), {"token_x", "token_y", "token_w", "token_h"})
        self.assertEqual(last["token_w"], 640)
        self.assertEqual(last["token_h"], 1000)

    def test_initial_geometry_comes_from_saved_config(self):
        win = self.token_window({"token_x": 111, "token_y": 93, "token_w": 640, "token_h": 960})
        win.show()
        self.root.update()
        self.assertEqual(win.win.winfo_width(), 640)
        self.assertEqual(win.win.winfo_height(), 960)
        saved = []
        win._persist = lambda **kw: saved.append(kw)
        win.hide()
        saved_geom = [item for item in saved if "token_w" in item]
        self.assertTrue(saved_geom)
        self.assertEqual(saved_geom[-1]["token_w"], 640)
        self.assertEqual(saved_geom[-1]["token_h"], 960)

    def test_narrow_window_auto_expands_to_fit_every_widget_even_with_warnings(self):
        self.ledger.import_baseline(BASELINE, sessions=5, messages=236)
        self.ledger.add(TokenUsage(188134, 137097, 22881408, 123, 23206639))
        self.ledger.load_error = "unreadable"
        win = self.token_window()
        win.show()
        self.root.update()
        wide_wrap = int(win._note_label.cget("wraplength"))
        self.assertGreaterEqual(win.win.winfo_height(), win.win.winfo_reqheight())
        self.assertGreaterEqual(win.win.winfo_height(), MIN_H)
        # 直接缩回旧版的最小尺寸：说明文字变窄换行，窗口应自己长高，而不是裁掉底部。
        win.win.geometry("%dx%d+120+100" % (MIN_W, MIN_H))
        for _ in range(3):
            self.root.update()
        self.assertEqual(win.win.winfo_width(), MIN_W)
        self.assertGreater(win.win.winfo_height(), MIN_H, "window did not grow to fit wrapped text")
        self.assertGreaterEqual(win.win.winfo_width(), win.win.winfo_reqwidth())
        self.assertGreaterEqual(win.win.winfo_height(), win.win.winfo_reqheight())
        min_width, min_height = win.win.minsize()
        self.assertEqual(min_width, MIN_W)
        self.assertGreaterEqual(min_height, win.win.winfo_reqheight())
        narrow_wrap = int(win._note_label.cget("wraplength"))
        self.assertLess(narrow_wrap, wide_wrap)
        self.assertEqual(int(win._status_label.cget("wraplength")), narrow_wrap)
        self.assertGreaterEqual(win.win.winfo_height(), min_height)
        checked = 0
        for widget in [win.win] + self.all_widgets(win.win):
            if not widget.winfo_ismapped():
                continue
            right = widget.winfo_rootx() - win.win.winfo_rootx() + widget.winfo_width()
            bottom = widget.winfo_rooty() - win.win.winfo_rooty() + widget.winfo_height()
            label = widget.winfo_class() + " " + widget.winfo_name()
            self.assertLessEqual(right, win.win.winfo_width() + 1, label + " overflows the right edge")
            self.assertLessEqual(bottom, win.win.winfo_height() + 1, label + " overflows the bottom edge")
            self.assertGreaterEqual(widget.winfo_width() + 1, widget.winfo_reqwidth(), label + " is squeezed horizontally")
            self.assertGreaterEqual(widget.winfo_height() + 1, widget.winfo_reqheight(), label + " is squeezed vertically")
            checked += 1
        self.assertGreater(checked, 20)
        # 底部说明完整显示在页脚上方，两者不重叠。
        top = win.win.winfo_rooty()
        note_bottom = win._note_label.winfo_rooty() - top + win._note_label.winfo_height()
        footer_top = win._footer.winfo_rooty() - top
        self.assertLessEqual(note_bottom, footer_top + 1)
        self.assertGreaterEqual(win._status_label.winfo_height() + 1, win._status_label.winfo_reqheight())
        values = list(win._vars.values())
        self.assertEqual(win._vars["cum_total"].get(), "46,413,278")
        self.assertEqual(win._vars["last_total"].get(), "23,206,639")
        self.assertIn("读不出来", win._error_var.get())
        self.assertEqual(len(values), 12)
        self.assertEqual(set(win._vars), {
            "last_total", "last_cost", "last_input", "last_output", "last_cache_read", "last_cache_write",
            "cum_total", "cum_cost", "cum_input", "cum_output", "cum_cache_read", "cum_cache_write",
        })


if __name__ == "__main__":
    unittest.main()
