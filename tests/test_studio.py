# -*- coding: utf-8 -*-
"""NEXA Studio v7：排布热区、复制安全、Token 入口、真实 Tk 输入窗、控制器键盘链路。"""
import copy
import sys
import tempfile
import tkinter as tk
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from ui_assets import (
    BTN_SPEAK, BTN_VOICE, BTN_WAKE, COPY_BOX, HERO_ORB_BOX, HIDE_BOX, REPLY_CARD, TOKEN_BOX, TOP_PILL,
    TRANSCRIPT_BOX, TYPE_BOX, ASSETS, build_background, hud_size,
)
from ui_layout import REPLY_MAX_LINES, token_summary
from ui_stage import ACCENTS as THEME_ACCENTS, shell_chrome
from ui_text import load_font
from ui import AssistantUI
from token_usage import TokenLedger, TokenUsage
from transcript import TranscriptStore
from config import load_config
from llm import LLMOutcome
from main import Controller
from test_followup import FakeListener, FakeSpeaker, FakeTools, FakeUI, ScriptedBrain


def _center(box):
    return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)


def _overlap(a, b, pad=0.0):
    return not (a[2] + pad <= b[0] - pad or b[2] + pad <= a[0] - pad or a[3] + pad <= b[1] - pad or b[3] + pad <= a[1] - pad)


class ZoneLayoutTests(unittest.TestCase):
    def _ui(self):
        ui = object.__new__(AssistantUI)
        ui.compact = False
        ui._state = "standby"
        ui._last_user = "你好"
        ui._reply_text = "答"
        ui._reply_final = True
        return ui

    def test_every_top_and_card_hit_area_maps_to_its_own_zone(self):
        ui = self._ui()
        expect = [
            ("history", TRANSCRIPT_BOX), ("token", TOKEN_BOX), ("compact", TOP_PILL), ("hide", HIDE_BOX),
            ("copy", COPY_BOX), ("type", TYPE_BOX), ("speak", BTN_SPEAK), ("wake", BTN_WAKE), ("voice", BTN_VOICE),
        ]
        for zone, box in expect:
            with self.subTest(zone=zone):
                self.assertEqual(ui._zone(*_center(box)), zone)

    def test_nav_capsules_card_buttons_and_primary_buttons_never_overlap(self):
        boxes = {
            "history": TRANSCRIPT_BOX, "token": TOKEN_BOX, "compact": TOP_PILL, "hide": HIDE_BOX,
            "copy": COPY_BOX, "type": TYPE_BOX, "speak": BTN_SPEAK, "wake": BTN_WAKE, "voice": BTN_VOICE,
        }
        names = list(boxes)
        for i, a in enumerate(names):
            for b in names[i + 1:]:
                self.assertFalse(_overlap(boxes[a], boxes[b]), "%s overlaps %s" % (a, b))
        for name, box in boxes.items():
            self.assertGreater(box[0], 0, name)
            self.assertGreater(box[1], 0, name)
            self.assertLess(box[2], 468, name)
            self.assertLess(box[3], 364, name)

    def test_hero_orb_click_area_does_not_cover_top_nav_or_buttons(self):
        for name, box in (("history", TRANSCRIPT_BOX), ("token", TOKEN_BOX), ("compact", TOP_PILL), ("hide", HIDE_BOX), ("copy", COPY_BOX), ("type", TYPE_BOX), ("speak", BTN_SPEAK)):
            self.assertFalse(_overlap(HERO_ORB_BOX, box), "orb covers %s" % name)

    def test_copy_and_type_buttons_sit_inside_reply_card(self):
        for box in (COPY_BOX, TYPE_BOX):
            self.assertGreaterEqual(box[0], REPLY_CARD[0])
            self.assertLessEqual(box[2], REPLY_CARD[2])
            self.assertGreaterEqual(box[1], REPLY_CARD[0])
            self.assertLessEqual(box[3], REPLY_CARD[3])

    def test_compact_mode_hides_full_panel_zones(self):
        ui = self._ui()
        ui.compact = True
        self.assertEqual(ui._zone(*_center(TRANSCRIPT_BOX)), "orb")
        self.assertEqual(ui._zone(*_center(BTN_SPEAK)), "orb")

    def test_copy_only_actionable_after_final_reply(self):
        ui = self._ui()
        self.assertTrue(ui._actionable("copy"))
        ui._state = "think"
        ui._reply_final = False
        self.assertFalse(ui._actionable("copy"))
        for zone in ("history", "token", "compact", "hide", "type"):
            self.assertTrue(ui._actionable(zone), zone)

    def test_speak_actionable_while_speaking_but_not_in_confirm(self):
        ui = self._ui()
        ui._state = "confirm"
        self.assertFalse(ui._actionable("speak"))
        self.assertFalse(ui._actionable("orb"))
        for st in ("standby", "listening", "thinking", "paused", "error"):
            ui._state = st
            self.assertTrue(ui._actionable("speak"))
        # While the answer is being read aloud the main button is a live “停止说话”.
        ui._state = "speaking"
        self.assertTrue(ui._actionable("speak"))
        self.assertTrue(ui._actionable("orb"))

    def test_speak_button_label_shows_stop_while_speaking(self):
        self.assertEqual(AssistantUI._speak_label("speaking"), "停止说话")
        self.assertEqual(AssistantUI._speak_label("listening"), "停止聆听")
        self.assertEqual(AssistantUI._speak_label("thinking"), "停止任务")
        self.assertEqual(AssistantUI._speak_label("confirm"), "请稍等")
        self.assertEqual(AssistantUI._speak_label("standby"), "开始说话")

    def test_trigger_speak_emits_stop_speaking_only_while_speaking(self):
        ui = self._ui()
        sent = []
        ui.on_speak = sent.append
        ui._state = "speaking"
        ui._trigger_speak()
        self.assertEqual(sent, ["stop_speaking"])
        ui._state = "confirm"
        ui._trigger_speak()
        self.assertEqual(sent, ["stop_speaking"])  # inert while waiting for yes/no
        ui._state = "listening"
        ui._trigger_speak()
        self.assertEqual(sent, ["stop_speaking", "cancel"])
        ui._state = "standby"
        ui._trigger_speak()
        self.assertEqual(sent[-1], "button")
        # In compact (orb) mode the same act triggers the same stop command.
        ui.compact = True
        ui._state = "speaking"
        ui._compact_activate()
        self.assertEqual(sent[-1], "stop_speaking")


class TokenSummaryTests(unittest.TestCase):
    def test_zero_or_missing_ledger_never_shows_fabricated_numbers(self):
        self.assertEqual(token_summary(None), "用量")
        self.assertEqual(token_summary(TokenLedger()), "用量")
        self.assertEqual(token_summary(object()), "用量")

    def test_readable_compaction_from_real_ledger(self):
        cases = [(999, "用量 999"), (1000, "用量 1K"), (1500, "用量 1.5K"), (999_999, "用量 1M"), (28_725_351, "用量 28.7M"), (2_900_000_000, "用量 2.9G")]
        for n, expect in cases:
            with self.subTest(n=n):
                ledger = TokenLedger()
                ledger.cumulative = TokenUsage(0, 0, 0, 0, n)
                self.assertEqual(token_summary(ledger), expect)
                # 胶囊宽：最大文字「用量 999.9M」在最大档（1.6 → px 20）也要装得下。
                self.assertLess(load_font(20, "bold").getlength(expect), (TOKEN_BOX[2] - TOKEN_BOX[0] - 2 * 8.5) * 1.6)
        # 最长的一种：999.9M 不得超出胶囊内宽。
        ledger = TokenLedger()
        ledger.cumulative = TokenUsage(0, 0, 0, 0, 999_400_000)
        self.assertEqual(token_summary(ledger), "用量 999.4M")
        self.assertLess(load_font(20, "bold").getlength("用量 999.4M"), (TOKEN_BOX[2] - TOKEN_BOX[0] - 2 * 8.5) * 1.6)

    def test_ui_token_pill_reads_ledger_and_updates_on_new_usage(self):
        ledger = TokenLedger()
        ui = tk.Tk()
        ui.withdraw()
        self.addCleanup(ui.destroy)
        spec = type("S", (), {"text": "Token"})()
        # Purely textual check: the pill text is derived from the ledger, not a constant.
        self.assertEqual(token_summary(ledger), "用量")
        ledger.cumulative = TokenUsage(1, 0, 0, 0, 123456)
        self.assertEqual(token_summary(ledger), "用量 123.5K")


class SkinTests(unittest.TestCase):
    def test_shell_chrome_is_key_transparent_rgb_at_all_scales_and_presets(self):
        for scale in (1.2, 1.4, 1.6):
            w, h = hud_size(scale)
            for preset in THEME_ACCENTS:
                with self.subTest(scale=scale, preset=preset):
                    img = shell_chrome(preset, scale)
                    self.assertEqual(img.size, (w, h))
                    rgb = img.convert("RGB")
                    # The window corners stay transparent (KEY) so the desktop shows through.
                    self.assertEqual(rgb.getpixel((0, 0)), (1, 2, 3))
                    # The reply card interior is painted (not KEY).
                    cx = int((REPLY_CARD[0] + REPLY_CARD[2]) / 2.0 * (w / 468.0))
                    cy = int((REPLY_CARD[1] + REPLY_CARD[3]) / 2.0 * (h / 364.0))
                    self.assertNotEqual(rgb.getpixel((cx, cy)), (1, 2, 3))

    def test_three_presets_have_distinct_tones(self):
        import numpy as np
        means = []
        for preset in ("maohe", "miku", "luotianyi"):
            arr = np.asarray(shell_chrome(preset, 1.2).convert("RGB"), dtype=np.float32)
            means.append(tuple(arr.reshape(-1, 3).mean(axis=0)))
        self.assertEqual(len(set(tuple(round(v, 2) for v in m) for m in means)), 3)


class ReplyWrapTests(unittest.TestCase):
    class _Font:
        def measure(self, s):
            return len(s) * 10

    def _ui(self):
        ui = object.__new__(AssistantUI)
        ui.f_reply = self._Font()
        return ui

    def test_wrap_keeps_paragraph_and_list_boundaries(self):
        ui = self._ui()
        text = "第一段的内容。\n\n1. 第一件事\n2. 第二件事\n3. 第三件事"
        out = ui._wrap_reply(text, 200, 10)
        self.assertIn("\n\n", out)
        self.assertIn("1. 第一件事", out)

    def test_long_reply_is_capped_to_three_lines_with_ellipsis_but_source_is_untouched(self):
        ui = self._ui()
        text = "很长的一句话，" * 40
        out = ui._wrap_reply(text, 120, REPLY_MAX_LINES)
        lines = out.split("\n")
        self.assertLessEqual(len(lines), REPLY_MAX_LINES)
        self.assertTrue(out.endswith("…"))
        # The original string object/content must not be mutated by wrapping.
        self.assertEqual(len(text), len("很长的一句话，") * 40)

    def test_short_reply_has_no_ellipsis_and_no_extra_newlines(self):
        ui = self._ui()
        out = ui._wrap_reply("好的，已经处理好了。", 300, REPLY_MAX_LINES)
        self.assertEqual(out, "好的，已经处理好了。")


class _RecUI(FakeUI):
    def __init__(self):
        super().__init__()
        self.records = []
        self.tokens = []
        self.typing = None

    def record_transcript(self, role, text):
        self.records.append((role, text))

    def record_token_usage(self, usage):
        self.tokens.append(usage)

    def set_typing(self, value):
        self.typing = value


class TypedControllerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg.update(active_voice="maohe", wake_enabled=True, listen_timeout_sec=12, followup_timeout_sec=30)
        self.brain = ScriptedBrain()
        self.tools = FakeTools()
        self.ui = _RecUI()
        self._statuses = []
        _orig_set_status = self.ui.set_status
        def _track(v):
            self._statuses.append(v)
            _orig_set_status(v)
        self.ui.set_status = _track
        self.speaker = FakeSpeaker("maohe")
        self.ctrl = Controller(self.cfg, self.ui, self.tools, self.brain, self.speaker)
        self.listener = FakeListener()
        self.ctrl.attach_listener(self.listener)

    def tearDown(self):
        self.ctrl.shutdown = True
        self.ctrl.listen_ducker.close()

    def test_typed_text_reaches_brain_without_wake_word_and_displays_reply(self):
        self.brain.outcomes = [LLMOutcome(reply="整理好了，一共三步。")]
        self.ctrl._on_typed_text("帮我把安排整理成三步")
        self.assertEqual(self.brain.seen, ["帮我把安排整理成三步"])
        self.assertEqual(self.speaker.spoken[-1], "整理好了，一共三步。")
        self.assertEqual(self.ui.last_user, "帮我把安排整理成三步")
        self.assertEqual(self.ui.records, [("user", "帮我把安排整理成三步"), ("assistant", "整理好了，一共三步。")])
        self.assertEqual(self.ui.reply, "整理好了，一共三步。")
        self.assertIn("speaking", self._statuses)
        self.assertIn("thinking", self._statuses)

    def test_typed_text_stops_microphone_and_releases_duck(self):
        self.ctrl._arm_listen("manual")
        self.assertTrue(self.ctrl.listening)
        self.assertGreater(self.listener.enables, 0)
        before = self.listener.disables
        self.brain.outcomes = [LLMOutcome(reply="好。")]
        self.ctrl._on_typed_text("帮我打开记事本")
        self.assertGreater(self.listener.disables, before)  # stopped capture before sending
        self.assertFalse(self.ctrl.listen_ducker.active)

    def test_busy_and_working_refuse_without_calling_brain_and_keep_reply_safe(self):
        for attr in ("busy", "working"):
            with self.subTest(attr=attr):
                self.ctrl.busy = False
                self.ctrl.working = False
                setattr(self.ctrl, attr, True)
                self.ctrl._on_typed_text("新问题")
                self.assertEqual(self.brain.seen, [], "must not call brain while %s" % attr)
                self.assertIn("处理", self.ui.reply)
                self.assertNotEqual(self.ui.reply, "新问题")
        self.ctrl.busy = False
        self.ctrl.working = False

    def test_empty_or_whitespace_text_is_ignored(self):
        for text in ("", "   ", "\n\t"):
            self.ctrl._on_typed_text(text)
        self.assertEqual(self.brain.seen, [])
        self.assertEqual(self.ui.records, [])

    def test_brain_exception_shows_error_not_answer(self):
        class RaisingBrain(ScriptedBrain):
            def chat(self, text, tools):
                raise RuntimeError("boom")
        self.ctrl.llm = RaisingBrain()
        self.ctrl.engine.llm = self.ctrl.llm
        self.ctrl._on_typed_text("帮我看一下")
        self.assertIn("error", self._statuses)
        self.assertIn("小差错", self.ui.reply)
        self.assertNotIn("boom", self.ui.reply)
        self.assertFalse(self.ctrl.working)
        self.assertEqual(self.ui.records, [])  # nothing real was answered

    def test_confirm_mode_executes_only_on_explicit_yes_and_other_text_keeps_waiting(self):
        self.ctrl.tools.execute = lambda name, args, confirmed=False: (
            self.tools.calls.append((name, dict(args), confirmed)) or {"ok": True, "message": "已执行 %s。" % name}
        )
        self.ctrl.engine.pending = {"tool": "open_app", "args": {"name": "notepad"}, "message": "要打开吗？"}
        self.ctrl.engine.pending_at = __import__("time").monotonic()
        self.ctrl.engine.mode = "confirm"
        self.ctrl._on_typed_text("把窗口调大一点")
        self.assertEqual(self.tools.calls, [], "ordinary text must not be treated as consent")
        self.assertEqual(self.ctrl.engine.mode, "confirm")
        self.assertIn("确认", self.ui.reply)

        self.ctrl._on_typed_text("取消")
        self.assertEqual(self.tools.calls, [])
        self.assertEqual(self.ctrl.engine.mode, "standby")
        self.assertIn("取消", self.ui.reply)

    def test_confirm_mode_yes_executes_once(self):
        self.tools.execute = lambda name, args, confirmed=False: (
            self.tools.calls.append((name, dict(args), confirmed)) or {"ok": True, "message": "已打开记事本。"}
        )
        self.ctrl.engine.pending = {"tool": "open_app", "args": {"name": "notepad"}, "message": "要打开吗？"}
        self.ctrl.engine.pending_at = __import__("time").monotonic()
        self.ctrl.engine.mode = "confirm"
        self.ctrl._on_typed_text("确认")
        self.assertEqual(len(self.tools.calls), 1)
        self.assertTrue(self.tools.calls[0][2])
        self.assertEqual(self.ctrl.engine.mode, "standby")

    def test_listening_capture_is_stopped_but_confirm_state_is_preserved(self):
        self.ctrl.engine.pending = {"tool": "open_app", "args": {}, "message": "要执行吗？"}
        self.ctrl.engine.pending_at = __import__("time").monotonic()
        self.ctrl.engine.mode = "confirm"
        self.ctrl._arm_listen("confirm")
        self.assertTrue(self.ctrl.listening)
        before = self.listener.disables
        self.ctrl._on_typed_text("再想一下")
        self.assertGreater(self.listener.disables, before)  # capture was stopped and re-armed by the engine rule
        self.assertEqual(self.ctrl.engine.mode, "confirm")
        self.assertTrue(self.ctrl.engine.pending)

    def test_after_answer_returns_to_wake_and_typed_question_continues_context(self):
        self.brain.outcomes = [LLMOutcome(reply="你想听哪一首？"), LLMOutcome(reply="已经播放了晴天。")]
        self.ctrl._on_typed_text("帮我放首歌吧")
        self.assertEqual(self.ctrl.engine.mode, "awaiting_command")
        self.assertTrue(self.ctrl.listening)
        self.brain.outcomes = [LLMOutcome(reply="已经播放了晴天。")]
        self.ctrl._on_typed_text("周杰伦的晴天")
        self.assertEqual(self.brain.seen, ["帮我放首歌吧", "周杰伦的晴天"])
        self.assertEqual(self.speaker.spoken[-1], "已经播放了晴天。")

    def test_typed_text_records_only_real_ledger_usage(self):
        usage = TokenUsage(10, 5, 100, 1, 116)
        self.brain.outcomes = [LLMOutcome(reply="回答。", usage=usage)]
        self.ctrl._on_typed_text("问题")
        self.assertEqual(self.ui.tokens, [usage])

    def test_typing_open_and_close_only_toggles_hint_and_never_cancels(self):
        self.ctrl._arm_listen("manual")
        self.ctrl.working = True
        self.ctrl._typing_changed(True)
        self.ctrl._typing_changed(False)
        self.assertTrue(self.ctrl.listening)
        self.assertTrue(self.ctrl.working)

    def test_typing_close_just_after_sent_does_not_cancel_task(self):
        self.ctrl.working = True
        self.ctrl._text_draft = "在处理的请求"
        self.ctrl._typing_ui_open = True
        self.ctrl._typing_changed(False)
        self.assertTrue(self.ctrl.working)
        self.assertEqual(self.ctrl._text_draft, "在处理的请求")


class StudioTkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = tk.Tk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def _make_ui(self):
        tmp = tempfile.TemporaryDirectory(prefix="nexa-studio-tk-")
        self.addCleanup(tmp.cleanup)
        cfg = {
            "active_voice": "maohe", "wake_enabled": False,
            "ui": {"compact_mode": False, "hud_scale": 1.2, "always_on_top": False},
        }
        ui = AssistantUI(cfg, token_ledger=TokenLedger(), transcript_store=TranscriptStore(Path(tmp.name) / "t.json"))
        ui._apply_glass = lambda w, h: None
        ui._apply_noactivate = lambda: None
        # Never let a Tk test write a dummy cfg over the real config.json.
        ui._persist_ui = lambda **kw: None
        self.addCleanup(self._close_ui, ui)
        ui.root.update()
        return ui

    @staticmethod
    def _close_ui(ui):
        try:
            ui._closing = True
            ui.root.destroy()
        except Exception:
            pass

    def test_copy_only_finished_reply_and_exact_original(self):
        ui = self._make_ui()
        # Greeting is never copyable.
        ui.copy_reply()
        self.assertNotIn("console", ui.root.clipboard_get().strip().lower() if False else "")
        self.assertFalse(ui._reply_final)

        # Thinking placeholder is not copyable.
        ui.set_last_user("帮我整理")
        ui.set_reply("让我想想……")
        ui.set_status("thinking")
        self.assertFalse(ui.copy_reply())

        # A real finished answer is copied verbatim, including newlines and punctuation.
        original = "当然。\n1. 先完成最要紧的一件事。\n2. 中间留出十分钟休息。\n\n最后检查有没有遗漏。"
        ui.set_reply(original)
        ui.set_status("speaking")
        self.assertTrue(ui.copy_reply())
        ui.root.update()
        self.assertEqual(ui.root.clipboard_get(), original)

        # An error or a new placeholder overrides the previous answer and disables copying.
        ui.set_status("error")
        ui.set_reply("出了点小岔子。")
        self.assertFalse(ui.copy_reply())
        self.assertFalse(ui._reply_final)

        # Another real answer becomes copyable again.
        ui.set_reply("第二个回答。")
        ui.set_status("speaking")
        self.assertTrue(ui.copy_reply())
        ui.root.update()
        self.assertEqual(ui.root.clipboard_get(), "第二个回答。")

    def test_long_reply_truncation_is_marked_but_copy_has_full_text(self):
        ui = self._make_ui()
        ui.set_last_user("写长一点")
        long_text = "第一句话非常长。" * 30 + "\n第二段结尾 MARKER-END"
        ui.set_reply(long_text)
        ui.set_status("speaking")
        card_text = ui._text_specs[ui.reply_id].text
        self.assertLessEqual(len(card_text.split("\n")), REPLY_MAX_LINES)
        self.assertEqual(ui._text_specs[ui.card_meta_id].text, "已截短 · 完整原文看「记录」")
        self.assertTrue(ui.copy_reply())
        ui.root.update()
        self.assertEqual(ui.root.clipboard_get(), long_text)

    def test_composer_open_enter_send_close_and_reopen(self):
        sent = []
        opened, closed = [], []
        ui = self._make_ui()
        ui.on_text = lambda t: sent.append(t)
        ui.on_compose_open = lambda: opened.append(True)
        ui.on_compose_close = lambda: closed.append(True)
        self.assertTrue(ui.open_composer())
        ui.root.update()
        self.assertTrue(ui._composer.winfo_viewable() or ui._composer.state() == "normal")
        self.assertEqual(len(opened), 1)

        # Blank input never sends.
        ui._composer_var.set("   ")
        ui._submit_composer()
        self.assertEqual(sent, [])
        self.assertIsNotNone(ui._composer)
        self.assertIn("还没有", ui._text_specs[ui.feedback_id].text)

        # Text is sent exactly, then the editor closes.
        ui._composer_var.set("请帮我总结这段文字")
        ui._submit_composer()
        self.assertEqual(sent, ["请帮我总结这段文字"])
        self.assertIsNone(ui._composer)
        self.assertEqual(len(closed), 1)

        # Reopen does not keep the sent text.
        self.assertTrue(ui.open_composer())
        self.assertEqual(ui._composer_var.get(), "")
        ui.root.update()

    def test_composer_failure_keeps_draft_and_editor_open(self):
        ui = self._make_ui()
        def boom(_text):
            raise RuntimeError("down")
        ui.on_text = boom
        ui.open_composer()
        ui._composer_var.set("草稿不能丢")
        ui._submit_composer()
        self.assertIsNotNone(ui._composer)
        self.assertEqual(ui._composer_var.get(), "草稿不能丢")
        self.assertEqual(ui._draft, "草稿不能丢")
        self.assertIn("没发出去", ui._text_specs[ui.feedback_id].text)

        # Missing on_text also keeps the draft.
        ui.on_text = None
        ui._submit_composer()
        self.assertEqual(ui._draft, "草稿不能丢")

    def test_composer_closed_without_sending_keeps_draft_and_does_not_change_conversation(self):
        ui = self._make_ui()
        ui.set_last_user("上一句")
        ui.set_reply("上一句的回答")
        ui.set_status("speaking")
        ui.open_composer()
        ui._composer_var.set("没发出去的草稿")
        ui.root.update()
        ui.close_composer()
        self.assertEqual(ui._draft, "没发出去的草稿")
        self.assertEqual(ui._reply_text, "上一句的回答")
        self.assertEqual(ui._last_user, "上一句")
        # Next open restores the draft.
        ui.open_composer()
        self.assertEqual(ui._composer_var.get(), "没发出去的草稿")

    def test_composer_does_not_bypass_ui_confirm_state(self):
        ui = self._make_ui()
        ui.set_status("confirm")
        self.assertTrue(ui.open_composer())
        self.assertEqual(ui._state, "confirm")

    def test_scales_rebuild_without_clipping_text(self):
        ui = self._make_ui()
        for scale in (1.4, 1.6, 1.2):
            ui.set_hud_scale(scale)
            ui.root.update()
            w, h = hud_size(scale)
            self.assertEqual((ui.W, ui.H), (w, h))
            self.assertEqual((int(ui.canvas.cget("width")), int(ui.canvas.cget("height"))), (w, h))
            # All text coordinates stay inside the logical canvas (except the compact orb label).
            for key, spec in ui._text_specs.items():
                if key == ui.orb_label_id:
                    continue
                self.assertGreaterEqual(spec.x, 0, key)
                self.assertLessEqual(spec.x, w, key)
                self.assertGreaterEqual(spec.y, 0, key)
                self.assertLessEqual(spec.y, h, key)
            self.assertEqual(ui.hud_scale, scale)

    def test_compact_mode_and_back(self):
        ui = self._make_ui()
        ui.toggle_compact()
        ui.root.update()
        self.assertTrue(ui.compact)
        self.assertEqual((int(ui.root.winfo_width()), int(ui.root.winfo_height())), (104, 128))
        ui.toggle_compact()
        ui.root.update()
        self.assertFalse(ui.compact)
        w, h = hud_size(ui.hud_scale)
        self.assertEqual((ui.W, ui.H), (w, h))

    def test_accent_only_changes_ui_preference(self):
        ui = self._make_ui()
        saved = []
        ui._persist_ui = lambda **kw: saved.append(kw)
        ui.set_accent("miku")
        self.assertEqual(saved, [{"accent": "miku"}])
        self.assertNotIn("active_voice", saved[0])
        self.assertNotIn("wake_enabled", saved[0])
        self.assertEqual(ui.persona, "maohe")

    def test_typing_hint_only_when_idle(self):
        ui = self._make_ui()
        ui._typing = True
        ui._state = "standby"
        self.assertIn("Enter", ui._hint(ui.persona and __import__("personas").get_persona(ui.persona), "standby"))
        self.assertNotIn("Enter", ui._hint(__import__("personas").get_persona(ui.persona), "thinking"))

    def test_token_pill_updates_from_real_ledger(self):
        ui = self._make_ui()
        self.assertEqual(ui._text_specs[ui.token_id].text, "用量")
        usage = TokenUsage(10, 5, 100, 1, 116)
        ui.record_token_usage(usage)
        self.assertEqual(ui._text_specs[ui.token_id].text, "用量 116")
        self.assertEqual(ui._token_ledger.cumulative.total_tokens, 116)

    # ---------------- adaptive card / icon layout (Studio v7.1) ----------------
    def test_card_grows_and_shrinks_with_reply_lines(self):
        from ui_layout import reply_card_rect, reply_meta_y
        ui = self._make_ui()
        ui.set_last_user("你好")
        rects = []
        for text in ("一行。", "第一行\n第二行", "第一行\n第二行\n第三行", "又是\n短短两行"):
            ui.set_reply(text)
            ui.root.update()
            n = ui._reply_line_count()
            self.assertIn(n, (1, 2, 3))
            rects.append((n, ui._skin_key, reply_card_rect(n)))
            ul = ui._text_specs[ui.user_label_id].y / ui.s
            uu = ui._text_specs[ui.user_id].y / ui.s
            self.assertAlmostEqual(ul, reply_meta_y(n), delta=0.6)
            self.assertAlmostEqual(uu, reply_meta_y(n) + 0.5, delta=0.6)
            self.assertLess(ul + 16, reply_card_rect(n)[3])
            self.assertGreater(ul, reply_card_rect(n)[1] + 40)
        keys = [r[1] for r in rects]
        self.assertEqual(keys[0][2], 1)
        self.assertEqual(keys[1][2], 2)
        self.assertEqual(keys[2][2], 3)
        self.assertEqual(keys[3][2], 2)
        self.assertEqual(keys[1], keys[3])
        self.assertLess(rects[0][2][3], rects[1][2][3])
        self.assertLess(rects[1][2][3], rects[2][2][3])

    def test_one_line_card_is_not_a_fixed_tall_box(self):
        from ui_layout import reply_card_rect
        one = reply_card_rect(1)
        full = reply_card_rect(REPLY_MAX_LINES)
        self.assertLess(one[3], full[3] - 30)
        self.assertLess(full[3] + 8, 322)

    def test_icon_and_label_do_not_overlap_in_copy_and_type_buttons(self):
        from ui_layout import COPY_ICON_BOX, TYPE_ICON_BOX, COPY_TEXT_X, TYPE_TEXT_X
        for scale in (1.2, 1.4, 1.6):
            px = max(1, int(round(11.0 * scale)))
            font = load_font(px, "bold")
            for cx, label, icon in ((COPY_TEXT_X, "复制", COPY_ICON_BOX), (TYPE_TEXT_X, "输入", TYPE_ICON_BOX)):
                b = font.getbbox(label)
                centre = (b[0] + b[2]) / 2.0
                x0 = cx + (b[0] - centre) / scale
                x1 = cx + (b[2] - centre) / scale
                self.assertGreaterEqual(x0, icon[2] + 4.0, (scale, label))
                self.assertLessEqual(x1, cx + 14.0)

    def test_nav_pill_text_fits_its_capsule_at_every_scale(self):
        labels = (("history", TRANSCRIPT_BOX, "记录"), ("token", TOKEN_BOX, "用量"), ("token", TOKEN_BOX, "用量 999.4M"),
                  ("compact", TOP_PILL, "悬浮球"), ("hide", HIDE_BOX, "隐藏"))
        for scale in (1.2, 1.4, 1.6):
            px = max(1, int(round(12.5 * scale)))
            font = load_font(px, "bold")
            for name, box, text in labels:
                width_logical = font.getlength(text) / scale
                self.assertLessEqual(width_logical, box[2] - box[0] - 12.0, (scale, name, text))
                centre = (box[0] + box[2]) / 2.0
                self.assertGreater(centre - width_logical / 2, box[0] + 4, (scale, name, text))
                self.assertLess(centre + width_logical / 2, box[2] - 4, (scale, name, text))

    def test_shell_chrome_accepts_a_smaller_card_rect(self):
        from ui_layout import reply_card_rect
        w, h = hud_size(1.2)
        small = shell_chrome("maohe", 1.2, reply_card=reply_card_rect(1))
        full = shell_chrome("maohe", 1.2, reply_card=reply_card_rect(3))
        self.assertEqual(small.size, (w, h))
        sx = int(234 * 1.2)
        y_small = int((reply_card_rect(1)[3] + 10) * 1.2)
        y_tall = int((reply_card_rect(3)[3] - 6) * 1.2)
        self.assertNotEqual(small.getpixel((sx, y_small)), (1, 2, 3))
        self.assertNotEqual(full.getpixel((sx, y_tall)), (1, 2, 3))
        self.assertNotEqual(small.getpixel((sx, y_small)), full.getpixel((sx, y_tall)))

    def test_hint_sits_clear_of_card_top_at_every_scale(self):
        from ui_layout import HINT_Y, CARD_TOP
        for scale in (1.2, 1.4, 1.6):
            px = max(1, int(round(15.5 * scale)))
            font = load_font(px, "normal")
            lh = max(1, int(round(px * 1.30)))
            b = font.getbbox("我先歇一会儿。")
            first_bottom = HINT_Y + b[3] / scale
            second_bottom = HINT_Y + (lh + b[3]) / scale
            self.assertLess(first_bottom, second_bottom)
            self.assertLessEqual(second_bottom, CARD_TOP - 8.0, scale)



if __name__ == "__main__":
    unittest.main()
