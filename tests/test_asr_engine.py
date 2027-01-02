# -*- coding: utf-8 -*-
"""Tests for the hybrid ASR chain (SenseVoice fast path + Qwen3-ASR refinement)."""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import numpy as np

import speech


class FakeWake:
    def __init__(self, mapping):
        self.mapping = mapping

    def match(self, text):
        hit = self.mapping.get(text)
        if hit is None:
            return None
        return SimpleNamespace(matched=True, wake=hit[0], remainder=hit[1], wake_only=not hit[1])


class FakeParsed:
    def __init__(self, kind="none", actions=None):
        self.kind = kind
        self.actions = actions or []


class FakeAction:
    def __init__(self, name, args=None):
        self.name = name
        self.args = args or {}


class Qwen3ModelReadyTests(unittest.TestCase):
    def _make(self, d: Path, *, tokenizer=True, decoder=True):
        (d / "conv_frontend.onnx").write_bytes(b"x")
        (d / "encoder.int8.onnx").write_bytes(b"x")
        if decoder:
            (d / "decoder.int8.onnx").write_bytes(b"x")
        if tokenizer:
            (d / "tokenizer").mkdir()

    def test_ready_requires_all_files(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self.assertFalse(speech.qwen3_model_ready(d))
            self._make(d)
            self.assertTrue(speech.qwen3_model_ready(d))
            self.assertTrue(speech.qwen3_model_ready(str(d)))

    def test_missing_decoder_or_tokenizer_not_ready(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._make(d, decoder=False)
            self.assertFalse(speech.qwen3_model_ready(d))
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._make(d, tokenizer=False)
            self.assertFalse(speech.qwen3_model_ready(d))

    def test_default_dir_used_when_none(self):
        with tempfile.TemporaryDirectory() as td:
            d = Path(td)
            self._make(d)
            with mock.patch.object(speech, "QWEN3_DEFAULT_DIR", d):
                self.assertTrue(speech.qwen3_model_ready())


class FakeSherpa:
    def __init__(self):
        self.calls = []
        self.accepted = []
        self.decoded = []
        outer = self

        class Stream:
            def __init__(self):
                self.result = SimpleNamespace(text="  猫河，打开绝区零。 ")

            def accept_waveform(self, sr, audio):
                outer.accepted.append((sr, audio))

        class Recognizer:
            def create_stream(self):
                return outer.stream

            def decode_stream(self, st):
                outer.decoded.append(st)

        class OfflineRecognizer:
            @staticmethod
            def from_qwen3_asr(**kwargs):
                outer.calls.append(kwargs)
                return Recognizer()

        self.Stream = Stream
        self.stream = Stream()
        self.OfflineRecognizer = OfflineRecognizer


class Qwen3ASRTests(unittest.TestCase):
    def _run(self, hotwords="猫河,绝区零", num_threads=8):
        fake = FakeSherpa()
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake}):
            asr = speech.Qwen3ASR(model_dir=Path("C:/models/qwen3_asr"), num_threads=num_threads, hotwords=hotwords)
        return fake, asr

    def test_model_args_and_transcribe(self):
        fake, asr = self._run()
        kw = fake.calls[0]
        self.assertEqual(kw["conv_frontend"], str(Path("C:/models/qwen3_asr") / "conv_frontend.onnx"))
        self.assertEqual(kw["encoder"], str(Path("C:/models/qwen3_asr") / "encoder.int8.onnx"))
        self.assertEqual(kw["decoder"], str(Path("C:/models/qwen3_asr") / "decoder.int8.onnx"))
        self.assertEqual(kw["tokenizer"], str(Path("C:/models/qwen3_asr") / "tokenizer"))
        self.assertEqual(kw["num_threads"], 8)
        self.assertEqual(kw["provider"], "cpu")
        self.assertEqual(kw["max_total_len"], 1024)
        self.assertEqual(kw["hotwords"], "猫河,绝区零")
        self.assertEqual(asr.hotwords, "猫河,绝区零")
        self.assertGreaterEqual(asr.load_seconds, 0.0)

        audio = np.array([0.1, -0.2], dtype=np.float64)
        fake.stream.result.text = "  猫河，打开绝区零。 "
        self.assertEqual(asr.transcribe(audio, 16000), "猫河，打开绝区零。")
        self.assertEqual(fake.accepted[0][0], 16000)
        self.assertEqual(fake.accepted[0][1].dtype, np.float32)
        self.assertEqual(len(fake.decoded), 1)

    def test_empty_hotwords_omitted_and_threads_clamped(self):
        fake, _ = self._run(hotwords="", num_threads=0)
        self.assertNotIn("hotwords", fake.calls[0])
        self.assertEqual(fake.calls[0]["num_threads"], 1)

    def test_list_hotwords_joined(self):
        fake, _ = self._run(hotwords=["猫河", " ", "绝区零"])
        self.assertEqual(fake.calls[0]["hotwords"], "猫河,绝区零")

    def test_transcribe_none_text_returns_empty(self):
        fake, asr = self._run()
        fake.stream.result.text = None
        self.assertEqual(asr.transcribe(np.zeros(4, dtype=np.float32)), "")


class FakeEngine:
    def __init__(self, text="", fail=False):
        self.text = text
        self.fail = fail
        self.calls = []

    def transcribe(self, audio, sample_rate=16000):
        self.calls.append((audio, sample_rate))
        if self.fail:
            raise RuntimeError("engine down")
        return self.text


class HybridASRTests(unittest.TestCase):
    AUDIO = np.zeros(8, dtype=np.float32)

    def test_fast_accepted_skips_accurate(self):
        fast = FakeEngine("猫河，打开绝区零。")
        acc = FakeEngine("慢结果")
        h = speech.HybridASR(fast, acc, accept=lambda t: True)
        self.assertEqual(h.transcribe(self.AUDIO), "猫河，打开绝区零。")
        self.assertEqual(h.last_used, "fast")
        self.assertEqual(h.refined, 0)
        self.assertEqual(acc.calls, [])
        self.assertGreaterEqual(h.last_ms, 0)

    def test_fast_rejected_uses_accurate(self):
        fast = FakeEngine("猫盒打开攫区0。")
        acc = FakeEngine("猫河，打开绝区零。")
        h = speech.HybridASR(fast, acc, accept=lambda t: t == "ok")
        self.assertEqual(h.transcribe(self.AUDIO), "猫河，打开绝区零。")
        self.assertEqual(h.last_used, "qwen3")
        self.assertEqual(h.refined, 1)
        self.assertEqual(len(acc.calls), 1)

    def test_no_accurate_returns_fast(self):
        h = speech.HybridASR(FakeEngine("原样"))
        self.assertEqual(h.transcribe(self.AUDIO), "原样")
        self.assertEqual(h.last_used, "fast")

    def test_accept_exception_refines(self):
        acc = FakeEngine("精修结果")
        h = speech.HybridASR(FakeEngine("快"), acc, accept=lambda t: 1 / 0)
        self.assertEqual(h.transcribe(self.AUDIO), "精修结果")
        self.assertEqual(h.last_used, "qwen3")

    def test_accurate_exception_falls_back(self):
        acc = FakeEngine(fail=True)
        h = speech.HybridASR(FakeEngine("快"), acc, accept=lambda t: False)
        self.assertEqual(h.transcribe(self.AUDIO), "快")
        self.assertEqual(h.last_used, "fast")
        self.assertEqual(h.refined, 0)

    def test_accurate_blank_falls_back(self):
        for blank in ("", "   ", None):
            acc = FakeEngine(blank)
            h = speech.HybridASR(FakeEngine("快"), acc, accept=lambda t: False)
            self.assertEqual(h.transcribe(self.AUDIO), "快")
            self.assertEqual(h.last_used, "fast")
            self.assertEqual(h.refined, 0)

    def test_accurate_text_stripped(self):
        acc = FakeEngine("  精修  ")
        h = speech.HybridASR(FakeEngine("快"), acc, accept=lambda t: False)
        self.assertEqual(h.transcribe(self.AUDIO), "精修")


class BuildHotwordsTests(unittest.TestCase):
    def test_order_dedupe_and_clean(self):
        out = speech.build_hotwords(["猫河", " 猫河 ", "绝区零。"], ["游戏加加", "绝区零"], ["猫河", "微信"])
        self.assertEqual(out, "猫河,绝区零,游戏加加,微信")

    def test_limit_and_long_terms_skipped(self):
        out = speech.build_hotwords(["一" * 13, "短"], ["a" * 12, "b" * 12], ["c"], limit=3)
        self.assertEqual(out, "短,aaaaaaaaaaaa,bbbbbbbbbbbb")

    def test_empty_inputs(self):
        self.assertEqual(speech.build_hotwords(), "")
        self.assertEqual(speech.build_hotwords(["", "  ", "..."], limit=0), "")


class AcceptJudgeTests(unittest.TestCase):
    def judge(self, text, wake=None, manual=False, parse=None, best=None):
        return speech.build_accept_judge(
            wake=wake, is_manual=lambda: manual,
            best_app=best if best is not None else (lambda name: False),
            local_parse=parse if parse is not None else (lambda s: FakeParsed()),
        )(text)

    def test_short_or_empty_false(self):
        self.assertFalse(self.judge(""))
        self.assertFalse(self.judge("，。！"))
        self.assertFalse(self.judge("嗯"))

    def test_no_wake_and_not_manual_false(self):
        wake = FakeWake({})
        self.assertFalse(self.judge("打开绝区零", wake=wake))
        self.assertFalse(self.judge("打开绝区零"))  # no wake matcher and not manual

    def test_wake_only_true(self):
        wake = FakeWake({"猫河。": ("猫河", "")})
        self.assertTrue(self.judge("猫河。", wake=wake))

    def test_manual_without_wake_parses(self):
        p = lambda s: FakeParsed("command", [FakeAction("stop", {})])
        self.assertTrue(self.judge("停下", manual=True, parse=p))
        self.assertFalse(self.judge("打开绝区零", manual=True, parse=lambda s: FakeParsed()))

    def test_open_app_requires_resolvable_app(self):
        wake = FakeWake({"猫河打开绝区零": ("猫河", "打开绝区零")})
        parse = lambda s: FakeParsed("command", [FakeAction("open_app", {"name": "绝区零"})])
        self.assertTrue(self.judge("猫河打开绝区零", wake=wake, parse=parse, best=lambda n: n == "绝区零"))
        self.assertFalse(self.judge("猫河打开绝区零", wake=wake, parse=parse, best=lambda n: n != "绝区零"))
        self.assertFalse(self.judge("猫河打开绝区零", wake=wake, parse=parse))

    def test_best_app_exception_false(self):
        wake = FakeWake({"猫河打开游戏加加": ("猫河", "打开游戏加加")})
        parse = lambda s: FakeParsed("command", [FakeAction("open_app", {"name": "游戏加加"})])
        self.assertFalse(self.judge("猫河打开游戏加加", wake=wake, parse=parse, best=lambda n: 1 / 0))

    def test_non_open_app_action_true(self):
        wake = FakeWake({"猫河停一下": ("猫河", "停一下")})
        parse = lambda s: FakeParsed("command", [FakeAction("stop", {})])
        self.assertTrue(self.judge("猫河停一下", wake=wake, parse=parse))

    def test_parse_exception_false(self):
        wake = FakeWake({"猫河打开绝区零": ("猫河", "打开绝区零")})
        self.assertFalse(self.judge("猫河打开绝区零", wake=wake, parse=lambda s: 1 / 0))

    def test_wake_exception_false(self):
        class BadWake:
            def match(self, t):
                raise RuntimeError("bad")
        self.assertFalse(self.judge("打开绝区零", wake=BadWake()))

    def test_is_manual_exception_false(self):
        def boom():
            raise RuntimeError("x")
        j = speech.build_accept_judge(wake=FakeWake({}), is_manual=boom,
                                      local_parse=lambda s: FakeParsed())
        self.assertFalse(j("打开绝区零"))


class AppNamesForHotwordsTests(unittest.TestCase):
    def test_filters_and_orders(self):
        entries = [
            SimpleNamespace(name="绝区零", weight=0.9),
            SimpleNamespace(name="Doubao", weight=1.0),
            SimpleNamespace(name="哔哩哔哩", weight=0.8),
            SimpleNamespace(name="游戏加加", weight=0.95),
            SimpleNamespace(name="游戏加加", weight=0.5),
            SimpleNamespace(name="ABCDE中文", weight=0.99),
            SimpleNamespace(name="12345中文", weight=0.99),
            SimpleNamespace(name="很长的中文名字超过十个字", weight=0.99),
            SimpleNamespace(name="微信", weight=0.6),
            SimpleNamespace(name="", weight=1.0),
        ]
        self.assertEqual(speech.app_names_for_hotwords(entries, limit=3), ["游戏加加", "绝区零", "哔哩哔哩"])
        builtin = [
            SimpleNamespace(name="绝区零", weight=0.85, source="builtin"),
            SimpleNamespace(name="游戏加加", weight=1.0, source="start_common"),
        ]
        self.assertEqual(speech.app_names_for_hotwords(builtin, limit=2), ["绝区零", "游戏加加"])
        self.assertEqual(speech.app_names_for_hotwords(entries, limit=0), [])
        self.assertEqual(speech.app_names_for_hotwords(None), [])


class SpeechListenerDefaultsTests(unittest.TestCase):
    def _listener(self, cfg):
        with mock.patch.object(speech, "resolve_input_device", lambda setting, logger=None: None):
            return speech.SpeechListener(cfg, object(), lambda t: None)

    def test_defaults_wait_longer(self):
        l = self._listener({})
        self.assertEqual(l.end_silence_ms, 1000)
        self.assertEqual(l.max_utterance_sec, 15)

    def test_config_overrides(self):
        l = self._listener({"vad": {"end_silence_ms": 800, "max_utterance_sec": 12}})
        self.assertEqual(l.end_silence_ms, 800)
        self.assertEqual(l.max_utterance_sec, 12)


class BuildAsrTests(unittest.TestCase):
    def setUp(self):
        import main
        self.main = main
        self.controller = SimpleNamespace(
            listening=False, listen_reason="",
            engine=SimpleNamespace(wake=FakeWake({"猫河，打开绝区零。": ("猫河", "打开绝区零。")})),
        )
        self.fake_index = SimpleNamespace(
            entries=[SimpleNamespace(name="绝区零", weight=0.9), SimpleNamespace(name="游戏加加", weight=0.9)],
            build=lambda: None,
        )
        self.sense = mock.Mock()
        self.sense.load_seconds = 0.1

    def _build(self, cfg, *, ready=True, qwen=None):
        import app_index
        import speech as sp
        qwen = qwen or mock.Mock()
        qwen.load_seconds = 0.5
        with mock.patch.object(self.main, "SenseVoiceASR", return_value=self.sense), \
             mock.patch.object(sp, "qwen3_model_ready", return_value=ready), \
             mock.patch.object(sp, "Qwen3ASR", return_value=qwen) as qcls, \
             mock.patch.object(app_index, "get_index", return_value=self.fake_index):
            out = self.main._build_asr(cfg, self.controller, object())
        return out, qcls, qwen

    def test_sensevoice_mode_does_not_load_qwen(self):
        out, qcls, _ = self._build({"asr": {"engine": "sensevoice"}})
        self.assertIs(out, self.sense)
        qcls.assert_not_called()

    def test_auto_missing_model_falls_back(self):
        out, qcls, _ = self._build({"asr": {"engine": "auto"}}, ready=False)
        self.assertIs(out, self.sense)
        qcls.assert_not_called()

    def test_auto_ready_builds_hybrid_with_hotwords(self):
        cfg = {
            "wake_words": {"maohe": ["猫河", "猫河同学"], "miku": ["初音未来"]},
            "asr": {"engine": "auto", "num_threads": 6, "hotwords": "三角洲，微信"},
        }
        out, qcls, qwen = self._build(cfg)
        self.assertIsInstance(out, speech.HybridASR)
        self.assertIs(out.fast, self.sense)
        self.assertIs(out.accurate, qwen)
        kw = qcls.call_args.kwargs
        self.assertEqual(kw["num_threads"], 6)
        hot = kw["hotwords"]
        self.assertIn("猫河", hot)
        self.assertIn("初音未来", hot)
        self.assertIn("绝区零", hot)
        self.assertIn("游戏加加", hot)
        self.assertIn("微信", hot)
        self.assertIn("三角洲", hot)

    def test_qwen_load_failure_falls_back_to_sense(self):
        import speech as sp
        with mock.patch.object(self.main, "SenseVoiceASR", return_value=self.sense), \
             mock.patch.object(sp, "qwen3_model_ready", return_value=True), \
             mock.patch.object(sp, "Qwen3ASR", side_effect=RuntimeError("boom")):
            out = self.main._build_asr({"asr": {"engine": "qwen3"}}, self.controller, object())
        self.assertIs(out, self.sense)

    def test_explicit_model_dir_and_list_wake_words(self):
        cfg = {"wake_words": ["猫河"], "asr": {"engine": "qwen3", "qwen3_model": "C:/m", "hotword_limit": 2}}
        out, qcls, _ = self._build(cfg)
        self.assertEqual(qcls.call_args.kwargs["model_dir"], "C:/m")
        self.assertEqual(qcls.call_args.kwargs["hotwords"], "猫河,绝区零")


FULL_HOTWORDS = "初音未来,初音,miku,洛天依,天依,luotianyi,猫河,猫河同学,豆包,雀魂,剪映,终末地,绝区零,明日方舟：终末地,微信,游戏加加"


class EchoGuardTests(unittest.TestCase):
    def test_full_prompt_echo_detected(self):
        self.assertTrue(speech.is_hotword_echo(
            "初音未来 初音 miku 洛天依 天依 luotianyi 猫河 猫河同学 豆包 雀魂 剪映 终末地 绝区零 明日方舟：终末地 微信 游戏加加。",
            FULL_HOTWORDS,
        ))

    def test_real_commands_are_not_echo(self):
        self.assertFalse(speech.is_hotword_echo("猫河，打开绝区零。", FULL_HOTWORDS))
        self.assertFalse(speech.is_hotword_echo("猫河，打开明日方舟：终末地。", FULL_HOTWORDS))
        self.assertFalse(speech.is_hotword_echo("猫河，打开微信，再打开剪映，然后打开豆包，最后打开绝区零。", FULL_HOTWORDS))

    def test_short_and_empty_inputs_never_echo(self):
        self.assertFalse(speech.is_hotword_echo("", FULL_HOTWORDS))
        self.assertFalse(speech.is_hotword_echo("   ", FULL_HOTWORDS))
        self.assertFalse(speech.is_hotword_echo("猫河 猫河 猫河 猫河", FULL_HOTWORDS))
        self.assertFalse(speech.is_hotword_echo("猫河，打开绝区零。", ""))
        self.assertFalse(speech.is_hotword_echo("随便说点什么", []))

    def test_list_hotwords_supported_and_dedup(self):
        self.assertTrue(speech.is_hotword_echo(
            "猫河 豆包 雀魂 剪映 终末地 绝区零",
            ["猫河", "豆包", "雀魂", "剪映", "终末地", "绝区零", "猫河"],
        ))

    def test_prompt_echo_with_hallucinated_background_speech_detected(self):
        text = ("初音未来 初音 miku 洛天依 天依 luotianyi 猫河 猫河同学 豆包 雀魂 剪映 终末地 绝区零 "
                "明日方舟：终末地 微信 游戏加加加。本来呢，一百十多个反对美国首都向改造，这些老百姓们组织这些委员出来讲两句，"
                "把他们点名到。这么长时间，他们搞不起来。最后结果呢，这个美国政府，这个美国政府，他们全部都全打倒。最后然后")
        self.assertTrue(speech.is_hotword_echo(text, FULL_HOTWORDS))

    def test_qwen3_discards_echoed_prompt(self):
        fake = FakeSherpa()
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake}):
            asr = speech.Qwen3ASR(model_dir=Path("C:/models/qwen3_asr"), hotwords=FULL_HOTWORDS)
        fake.stream.result.text = "初音未来 初音 miku 洛天依 天依 luotianyi 猫河 猫河同学 豆包 雀魂 剪映 终末地 绝区零 明日方舟：终末地 微信 游戏加加。"
        self.assertEqual(asr.transcribe(np.zeros(4, dtype=np.float32)), "")
        fake.stream.result.text = "猫河，打开绝区零。"
        self.assertEqual(asr.transcribe(np.zeros(4, dtype=np.float32)), "猫河，打开绝区零。")

    def test_hybrid_falls_back_to_fast_when_accurate_echo_is_dropped(self):
        fake = FakeSherpa()
        with mock.patch.dict(sys.modules, {"sherpa_onnx": fake}):
            accurate = speech.Qwen3ASR(model_dir=Path("C:/models/qwen3_asr"), hotwords=FULL_HOTWORDS)
        fake.stream.result.text = "初音未来 初音 miku 洛天依 天依 luotianyi 猫河 猫河同学 豆包 雀魂 剪映 终末地 绝区零 明日方舟：终末地 微信 游戏加加。"
        fast = SimpleNamespace(transcribe=lambda audio, sr=16000: "背景视频里的声音")
        hybrid = speech.HybridASR(fast, accurate, accept=lambda t: False)
        self.assertEqual(hybrid.transcribe(np.zeros(4, dtype=np.float32)), "背景视频里的声音")

    def test_repeated_name_list_from_last_night_is_detected(self):
        """2027-01-02 00:29 miscall: no trailing 微信/游戏加加, names repeated."""
        text = ("猫河同学，豆包，初音未来，初音 miku，洛天依，天依 luotianyi，"
                "猫河，猫河同学，豆包，初音未来，初音 miku，洛天依，天依 luotianyi。")
        self.assertTrue(speech.looks_like_name_list(text, FULL_HOTWORDS))

    def test_name_list_detector_keeps_real_commands(self):
        self.assertFalse(speech.looks_like_name_list("猫河，打开绝区零。", FULL_HOTWORDS))
        self.assertFalse(speech.looks_like_name_list("初音未来，今天天气怎么样？", FULL_HOTWORDS))
        self.assertFalse(speech.looks_like_name_list("猫河，打开微信，再打开剪映，然后打开豆包，最后打开绝区零。", FULL_HOTWORDS))
        self.assertFalse(speech.looks_like_name_list("", FULL_HOTWORDS))

    def test_sensevoice_echo_is_filtered_when_hybrid_has_hotwords(self):
        fast = SimpleNamespace(transcribe=lambda audio, sr=16000: (
            "猫河同学，豆包，初音未来，初音 miku，洛天依，天依 luotianyi，"
            "猫河，猫河同学，豆包，初音未来，初音 miku，洛天依，天依 luotianyi。"))
        accurate = SimpleNamespace(transcribe=lambda audio, sr=16000: "猫河，打开绝区零。")
        hybrid = speech.HybridASR(fast, accurate, accept=lambda t: False, hotwords=FULL_HOTWORDS)
        self.assertEqual(hybrid.transcribe(np.zeros(4, dtype=np.float32)), "猫河，打开绝区零。")


if __name__ == "__main__":
    unittest.main()
