# -*- coding: utf-8 -*-
"""NEXA 对话记录：完整原文、持久化、可选中窗与主流程记录。"""
from __future__ import annotations

import copy
import json
import os
import sys
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TESTS = Path(__file__).resolve().parent
for p in (str(ROOT), str(TESTS)):
    if p not in sys.path:
        sys.path.insert(0, p)

from config import load_config
from history_window import DEFAULT_HINT, MIN_H, MIN_W, TranscriptWindow
from llm import LLMOutcome
from main import Controller
from transcript import LABELS, TranscriptEntry, TranscriptStore, format_transcript
from ui import AssistantUI
from ui_assets import HIDE_BOX, TOP_PILL, TRANSCRIPT_BOX
from test_followup import FakeListener, FakeSpeaker, FakeTools, FakeUI, QUESTION, ScriptedBrain
from test_steering import FakeListener as SteerListener, FakeSpeaker as SteerSpeaker, FakeUI as SteerUI, SteerBrain


class RecordingUI(FakeUI):
    def __init__(self):
        super().__init__()
        self.records = []

    def record_transcript(self, role, text):
        self.records.append((role, text))


class SteerRecordingUI(SteerUI):
    def __init__(self):
        super().__init__()
        self.records = []

    def record_transcript(self, role, text):
        self.records.append((role, text))


class TranscriptStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "data" / "transcript.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_full_markdown_and_unicode_survive_roundtrip(self):
        store = TranscriptStore(self.path)
        text = "第一行 **不是加粗，应保留星号**\n第二行 `code` 😀\n\n    缩进也保留\n" + "长内容" * 600
        e = store.add("assistant", text, ts=100.0)
        self.assertEqual(e.text, text.strip())
        self.assertTrue(self.path.exists())
        loaded = TranscriptStore(self.path)
        self.assertIsNone(loaded.load_error)
        self.assertEqual(len(loaded), 1)
        self.assertEqual(loaded.entries[0].role, "assistant")
        self.assertEqual(loaded.entries[0].text, text.strip())
        self.assertEqual(loaded.entries[0].ts, 100.0)
        self.assertEqual(loaded.add("user", "下一句", ts=101.0).id, 2)

    def test_blank_rejected_trim_oldest_and_ids_continue_after_reload(self):
        store = TranscriptStore(self.path, max_entries=20)
        self.assertIsNone(store.add("user", " \n\t "))
        for i in range(25):
            store.add("user", "消息%d" % i, ts=float(i))
        self.assertEqual(len(store), 20)
        self.assertEqual(store.entries[0].text, "消息5")
        self.assertEqual(store.entries[-1].id, 25)
        loaded = TranscriptStore(self.path, max_entries=20)
        self.assertEqual([e.text for e in loaded.entries], ["消息%d" % i for i in range(5, 25)])
        self.assertEqual(loaded.add("assistant", "新消息").id, 26)
        self.assertIsNone(loaded.save_error)

    def test_corrupt_file_recovers_empty_and_save_failure_is_nonfatal(self):
        self.path.parent.mkdir(parents=True)
        self.path.write_text("{坏文件", encoding="utf-8")
        store = TranscriptStore(self.path)
        self.assertEqual(store.entries, ())
        self.assertIsNotNone(store.load_error)
        e = store.add("notice", "可以继续使用")
        self.assertIsNotNone(e)
        self.assertIsNone(store.save_error)
        with tempfile.TemporaryDirectory() as bad:
            broken = TranscriptStore(Path(bad))  # 路径是目录，写入只能失败
            entry = broken.add("user", "仍留在内存里")
            self.assertIsNotNone(entry)
            self.assertEqual(len(broken), 1)
            self.assertIsNotNone(broken.save_error)

    def test_bad_entries_ignored_and_duplicate_ids_deduplicated(self):
        self.path.parent.mkdir(parents=True)
        payload = {"version": 1, "entries": [
            {"id": 1, "role": "user", "text": "先到", "ts": 1},
            {"id": 1, "role": "assistant", "text": "重复编号", "ts": 2},
            {"id": 2, "role": "alien", "text": "未知角色", "ts": 3},
            {"id": 3, "role": "notice", "text": "   ", "ts": 4},
            {"id": 4, "role": "assistant", "text": "坏时间", "ts": "oops"},
            {"id": 5, "role": "assistant", "text": "有效后一条", "ts": 5},
        ]}
        self.path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        store = TranscriptStore(self.path)
        self.assertEqual([(e.id, e.text) for e in store.entries], [(1, "先到"), (5, "有效后一条")])
        self.assertEqual(store.add("user", "新的").id, 6)

    def test_subscribe_add_clear_and_format_is_verbatim(self):
        store = TranscriptStore()
        events = []
        store.subscribe(lambda event, entry: events.append((event, entry.id if entry else None)))
        body = "**原样**\n第二行"
        a = store.add("user", "你好", ts=100.0)
        b = store.add("assistant", body, ts=160.0)
        self.assertEqual(events, [("add", a.id), ("add", b.id)])
        exported = format_transcript(store.entries)
        self.assertIn(LABELS["user"] + "\n你好", exported)
        self.assertIn("**原样**\n第二行", exported)
        self.assertEqual(exported.count("\n\n"), 1)
        self.assertTrue(exported.endswith("\n"))
        store.clear()
        store.clear()
        self.assertEqual(events[-1], ("clear", None))
        self.assertEqual(len(events), 3)
        self.assertEqual(format_transcript(()), "")
        with self.assertRaises(ValueError):
            store.add("system", "未知角色")


class TranscriptWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tk.Tk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        try:
            cls.root.destroy()
        except tk.TclError:
            pass

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "transcript.json"
        self.store = TranscriptStore(self.path)
        self.writes = []
        self.window = None

    def tearDown(self):
        if self.window is not None:
            self.window.destroy()
        self.root.update()
        self.tmp.cleanup()

    def make(self, entries=()):
        for role, text in entries:
            self.store.add(role, text, ts=100.0)
        self.window = TranscriptWindow(self.root, self.store, {"transcript_topmost": False, "transcript_x": 100, "transcript_y": 80},
                                       on_persist=lambda **kw: self.writes.append(kw),
                                       confirm_clear=lambda: bool(getattr(self, "confirm", False)),
                                       show_error=lambda title, text: self.writes.append({"error": (title, text)}))
        return self.window

    def test_is_ordinary_window_and_full_long_text_is_visible_and_selectable(self):
        long = "开头 **保留星号** 🍊\n" + ("这是一句不能被三行截断的完整原文。" * 80) + "\n完完整整的结尾 END_MARK"
        w = self.make([("user", "猫河，请给我一段长回答"), ("assistant", long), ("notice", "已转告插话")])
        self.assertIsInstance(w.win, tk.Toplevel)
        self.assertEqual(w.win.title(), "NEXA Agent · 对话记录")
        self.assertNotEqual(w.win.wm_attributes("-alpha"), 0.01)
        w.show()
        self.root.update()
        full = w.text.get("1.0", "end-1c")
        self.assertIn("END_MARK", full)
        self.assertIn("**保留星号**", full)
        self.assertIn("已转告插话", full)
        self.assertEqual(w.win.state(), "normal")
        self.assertTrue(w.select_all())
        self.assertTrue(w.copy_selection())
        self.root.update()
        self.assertEqual(self.root.clipboard_get(), full)
        self.assertIn("已复制选中的", w.status_var.get())
        # 只选中间一小段，验证复制的是选区而不是整窗。
        start = full.index("这是一句不能") + 2
        w.text.tag_remove("sel", "1.0", "end")
        w.text.tag_add("sel", "1.0+%dc" % start, "1.0+%dc" % (start + 6))
        expected = full[start:start + 6]
        self.assertEqual(w._selected_text(), expected)
        self.assertTrue(w.copy_selection())
        self.assertEqual(self.root.clipboard_get(), expected)
        self.assertTrue(w.select_all())  # 已全选，可以按 Ctrl+C
        w.hide()
        self.root.update()
        self.assertFalse(w.visible)
        self.assertEqual(w.win.state(), "withdrawn")
        w.show()
        self.assertTrue(w.visible)

    def test_text_is_readonly_but_copy_all_and_clipboard_work(self):
        w = self.make([("user", "你好"), ("assistant", "这是 **原始** 回答\n第二行")])
        w.show()
        self.root.update()
        self.assertEqual(w.text.cget("state"), "disabled")
        self.assertTrue(w.copy_all())
        self.assertEqual(self.root.clipboard_get(), format_transcript(self.store.entries))
        self.assertIn("已复制全部", w.status_var.get())
        self.assertTrue(w.text.bind("<Control-c>"))
        self.assertTrue(w.text.bind("<Control-a>"))
        self.assertTrue(w.text.bind("<Control-v>"))

    def test_right_click_target_copies_that_whole_entry(self):
        w = self.make([("user", "第一条短话"), ("assistant", "第二条 很长\n" + "内容" * 180)])
        w.show()
        self.root.update()
        idx = w.text.search("第二条 很长", "1.0", "end")
        entry = w._entry_tag_at(idx)
        self.assertIsNotNone(entry)
        self.assertEqual(entry.role, "assistant")
        self.assertEqual(w._entry_tag_at("1.0").role, "user")
        w._context_entry = entry
        self.assertTrue(w._copy_context_entry())
        self.assertEqual(self.root.clipboard_get(), entry.text)
        w._context_entry = None
        self.assertFalse(w._copy_context_entry())

    def test_search_case_insensitive_literal_wrap_and_updates_with_new_entries(self):
        first = "Apple apple APPLE。\n第二行 apple，还有 apple。"
        second = "pineapple APPLE 以及符号 .* 原样查找"
        w = self.make([("assistant", first), ("assistant", second)])
        w.show()
        self.root.update()
        w.search_var.set("apple")
        total = (first + second).lower().count("apple")
        self.assertEqual(total, 7)
        self.assertTrue(w._search_next())
        self.assertEqual(w.match_var.get(), "1 / %d 处" % total)
        self.assertEqual(len(w.text.tag_ranges("search_hit")) // 2, total)
        for expected in range(2, total + 1):
            self.assertTrue(w._search_next())
            self.assertEqual(w.match_var.get(), "%d / %d 处" % (expected, total))
        self.assertTrue(w._search_next())  # 回绕
        self.assertEqual(w.match_var.get(), "1 / %d 处" % total)
        self.assertTrue(w._search_next(True))  # 反向回绕
        self.assertEqual(w.match_var.get(), "%d / %d 处" % (total, total))
        self.store.add("user", "新消息里也有 apple", ts=101.0)
        self.root.update()
        self.assertEqual(w.match_var.get(), "1 / %d 处" % (total + 1))
        w.search_var.set(".*")
        self.assertTrue(w._search_next())
        self.assertEqual(w.match_var.get(), "1 / 1 处")
        w.search_var.set("不存在的词")
        self.assertFalse(w._search_next())
        self.assertEqual(w.match_var.get(), "没有找到")
        w.clear_search()
        self.assertEqual(w.match_var.get(), "")
        self.assertEqual(w.text.tag_ranges("search_hit"), ())

    def test_export_txt_is_utf8_bom_complete_and_errors_are_reported(self):
        w = self.make([("user", "问题"), ("assistant", "**完整**\n答案 END")])
        out = Path(self.tmp.name) / "导出.txt"
        self.assertTrue(w.export_to(out))
        raw = out.read_bytes()
        self.assertTrue(raw.startswith(b"\xef\xbb\xbf"))
        self.assertEqual(raw.decode("utf-8-sig"), format_transcript(self.store.entries))
        self.assertIn("已导出", w.status_var.get())
        folder = Path(self.tmp.name) / "作为目录"
        folder.mkdir()
        self.assertFalse(w.export_to(folder))
        self.assertTrue(any("error" in x for x in self.writes))
        empty = TranscriptWindow(self.root, TranscriptStore(), show_error=lambda *a: None)
        try:
            self.assertFalse(empty.export_to(Path(self.tmp.name) / "空.txt"))
        finally:
            empty.destroy()

    def test_clear_requires_confirmation_and_updates_window(self):
        w = self.make([("user", "别误删"), ("assistant", "要确认")])
        w.show()
        self.root.update()
        self.confirm = False
        w._clear_history()
        self.assertEqual(len(self.store), 2)
        self.assertIn("别误删", w.text.get("1.0", "end-1c"))
        self.confirm = True
        w._clear_history()
        self.assertEqual(len(self.store), 0)
        self.assertEqual(w.text.get("1.0", "end-1c"), "")
        self.assertEqual(w._raw, {})
        self.assertIn("共 0 条", w.count_var.get())
        self.assertIn("已清空", w.status_var.get())
        self.confirm = False  # 空记录不应再询问
        w._clear_history()
        self.assertIn("还没有记录", w.status_var.get())

    def test_geometry_pin_and_new_message_not_taken_away_by_scrolling(self):
        w = self.make()
        w.show()
        w.win.geometry("780x560+140+120")
        self.root.update()
        w._save_geometry()
        geo = [x for x in self.writes if "transcript_w" in x]
        self.assertTrue(geo)
        self.assertGreaterEqual(geo[-1]["transcript_w"], MIN_W)
        self.assertGreaterEqual(geo[-1]["transcript_h"], MIN_H)
        w.pin_var.set(False)
        w._toggle_pin()
        self.assertFalse(w.topmost)
        self.assertEqual([x for x in self.writes if "transcript_topmost" in x][-1]["transcript_topmost"], False)
        w.pin_var.set(True)
        w._toggle_pin()
        self.assertTrue(w.topmost)
        for i in range(35):
            self.store.add("assistant", ("第%d段内容，用来撑出滚动条。\n" % i) + "文字" * 35, ts=200.0 + i)
        self.root.update()
        w.text.yview_moveto(0.0)
        self.root.update()
        self.assertFalse(w._at_bottom())
        self.store.add("assistant", "新来的最后一条 NEW_MARK", ts=300.0)
        self.root.update()
        self.assertTrue(w._has_new)
        self.assertTrue(w.new_button.winfo_ismapped())
        self.assertIn("NEW_MARK", w.text.get("1.0", "end-1c"))
        w._scroll_to_bottom()
        self.root.update()
        self.assertFalse(w._has_new)
        self.assertFalse(w.new_button.winfo_ismapped())
        self.root.update()
        self.assertTrue(w._at_bottom())
        w.destroy()
        w.show()
        self.root.update()

    def test_toolbar_search_and_footer_all_fit_at_minimum_width(self):
        w = self.make([("user", "测试布局"), ("assistant", "一整段**完整**文字，可拖选、复制、查找和导出。" * 3)])
        w.show()
        def descendants(widget):
            for child in widget.winfo_children():
                yield child
                yield from descendants(child)
        for width, height in ((MIN_W, MIN_H), (720, 640)):
            w.win.geometry("%dx%d+100+80" % (width, height))
            self.root.update()
            self.assertEqual((w.win.winfo_width(), w.win.winfo_height()), (width, height))
            visible = [x for x in descendants(w.win) if x.winfo_ismapped()]
            button_texts = {x.cget("text") for x in visible if isinstance(x, (tk.Button, tk.Checkbutton))}
            for label in ("清空", "置顶", "下一个 ↓", "清除", "复制全部"):
                self.assertIn(label, button_texts)
            for widget in visible:
                right = widget.winfo_rootx() - w.win.winfo_rootx() + widget.winfo_width()
                bottom = widget.winfo_rooty() - w.win.winfo_rooty() + widget.winfo_height()
                self.assertLessEqual(right, width, "控件超出右边界：%s / %s" % (widget.winfo_class(), widget))
                self.assertLessEqual(bottom, height, "控件超出下边界：%s / %s" % (widget.winfo_class(), widget))
            self.assertGreaterEqual(w.search_entry.winfo_width(), 50)
            self.assertGreaterEqual(w.status_label.winfo_width(), w.status_label.winfo_reqwidth(), "页脚提示被裁切")
            self.assertGreaterEqual(w.new_button.winfo_reqwidth(), 1)

    def test_close_and_status_timer_cleanup(self):
        w = self.make([("user", "测试")])
        w._flash("短暂提示")
        self.assertEqual(w.status_var.get(), "短暂提示")
        w.show()
        self.root.update()
        w.destroy()
        w.destroy()
        self.assertTrue(w._destroyed)
        self.assertFalse(w.visible)
        self.assertIsNone(w._status_after)
        self.assertIsNone(w._geom_after)


class ControllerRecordingTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "maohe"
        self.cfg["wake_enabled"] = True
        self.cfg["listen_timeout_sec"] = 12
        self.cfg["followup_timeout_sec"] = 30
        self.brain = ScriptedBrain()
        self.tools = FakeTools()
        self.ui = RecordingUI()
        self.speaker = FakeSpeaker("maohe")
        self.ctrl = Controller(self.cfg, self.ui, self.tools, self.brain, self.speaker)
        self.listener = FakeListener()
        self.ctrl.attach_listener(self.listener)
        self.ctrl._arm_listen("wake")

    def test_conversation_keeps_original_wake_word_and_raw_questions_and_answers(self):
        final = "好，这就为你播放周杰伦的晴天。"
        self.brain.outcomes = [LLMOutcome(reply=QUESTION), LLMOutcome(reply=final)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.brain.seen, ["帮我播放一首"])
        self.assertEqual(self.ui.records, [("user", "猫河，帮我播放一首。"), ("assistant", QUESTION)])
        self.ctrl._on_utterance("周杰伦的晴天")
        self.assertEqual(self.ui.records, [("user", "猫河，帮我播放一首。"), ("assistant", QUESTION),
                                           ("user", "周杰伦的晴天"), ("assistant", final)])
        self.assertFalse(any("让我想想" in text for _, text in self.ui.records))
        # 对用户喊话但不构成真实请求的词，不入记录。
        self.ctrl._on_utterance("随便说一句没有唤醒词的话")
        self.assertEqual(len(self.ui.records), 4)

    def test_timeout_notice_is_recorded_but_thinking_or_cancelled_placeholder_is_not(self):
        self.brain.outcomes = [LLMOutcome(reply=QUESTION)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.ctrl.armed_at = time.monotonic() - 31
        self.ctrl._tick()
        self.assertEqual(self.ui.records[-1][0], "notice")
        self.assertTrue(self.ui.records[-1][1])
        self.assertEqual(self.ui.records[-1][1], self.speaker.spoken[-1])
        self.assertEqual(len(self.ui.records), 3)
        # 麦克风/识别异常以提示落盘，不伪装成 NEXA 的最终答复。
        self.ctrl._arm_listen("wake")
        self.ctrl._on_listener_error("麦克风暂时不可用")
        self.assertEqual(self.ui.records[-1], ("notice", "麦克风暂时不可用"))

    def test_plain_old_ui_without_record_method_is_still_supported(self):
        class LegacyUI(FakeUI):
            pass
        self.ctrl.ui = LegacyUI()
        self.brain.outcomes = [LLMOutcome(reply=QUESTION)]
        self.ctrl._on_utterance("猫河，帮我播放一首。")
        self.assertEqual(self.brain.seen, ["帮我播放一首"])
        self.assertEqual(self.speaker.spoken[-1], QUESTION)


class InterjectionRecordingTests(unittest.TestCase):
    def setUp(self):
        cfg = copy.deepcopy(load_config())
        cfg["active_voice"] = "maohe"
        cfg["wake_enabled"] = True
        cfg["listen_timeout_sec"] = 12
        self.brain = SteerBrain()
        self.ui = SteerRecordingUI()
        self.speaker = SteerSpeaker()
        self.ctrl = Controller(cfg, self.ui, None, self.brain, self.speaker)
        self.listener = SteerListener()
        self.ctrl.attach_listener(self.listener)
        self.ctrl.working = True
        self.ctrl._on_thinking()

    def tearDown(self):
        self.ctrl.shutdown = True
        self.ctrl._end_steer_watch()

    def test_accepted_interjection_keeps_full_command_even_beyond_hud_limit(self):
        command = "保留现有文件，把报告里的最后一句改成：" + "今天也要早点睡，" * 12 + "最后的补充 TAIL_12345 不能丢"
        self.assertGreater(len(command), 80)
        self.ctrl._handle_steer_utterance("猫河，" + command)
        sent = self.brain.steer_calls[0]
        self.assertGreater(len(sent), 80)
        self.assertIn("tail12345", sent.lower())
        self.assertEqual(self.ui.records[0], ("user", sent))
        self.assertEqual(self.ui.records[1][0], "notice")
        self.assertIn(sent, self.ui.records[1][1])
        self.assertIn("做完眼下这一步", self.ui.records[1][1])
        self.assertIn(sent[:80], self.ui.reply)
        self.assertNotIn("tail_12345", self.ui.reply.lower())  # HUD 可以短，记录窗不能丢
        self.assertEqual(self.speaker.spoken, [])

    def test_rejected_and_wake_only_interjections_are_not_recorded_as_dialogue(self):
        self.ctrl._handle_steer_utterance("猫河")
        self.assertEqual(self.ui.records, [])
        self.brain.steer_result = (False, "not-running")
        self.ctrl._handle_steer_utterance("猫河，改成蓝色的")
        self.assertEqual(self.ui.records, [])
        self.assertIn("没有送出去", self.ui.reply)


class HudHistoryEntryTests(unittest.TestCase):
    def test_history_button_has_its_own_zone_and_other_zones_stay_intact(self):
        ui = object.__new__(AssistantUI)
        ui.compact = False
        ui._state = "standby"
        cx = (TRANSCRIPT_BOX[0] + TRANSCRIPT_BOX[2]) / 2.0
        cy = (TRANSCRIPT_BOX[1] + TRANSCRIPT_BOX[3]) / 2.0
        self.assertEqual(ui._zone(cx, cy), "history")
        self.assertTrue(ui._actionable("history"))
        self.assertEqual(ui._zone((TOP_PILL[0] + TOP_PILL[2]) / 2.0, (TOP_PILL[1] + TOP_PILL[3]) / 2.0), "compact")
        self.assertEqual(ui._zone((HIDE_BOX[0] + HIDE_BOX[2]) / 2.0, (HIDE_BOX[1] + HIDE_BOX[3]) / 2.0), "hide")
        self.assertIsNone(ui._zone(40.0, 60.0))
        ui.compact = True
        self.assertEqual(ui._zone(cx, cy), "orb")
        self.assertLess(TRANSCRIPT_BOX[2], TOP_PILL[0])  # 两个入口不重叠
        self.assertGreaterEqual(TRANSCRIPT_BOX[0], 0)


if __name__ == "__main__":
    unittest.main()
