# -*- coding: utf-8 -*-
"""Live three-voice switching without a GPU or real model files."""
import copy
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import speech


class FakeRvc:
    instances = []
    available_models = {"mellow", "luotianyi"}

    def __init__(self, cfg, logger=None):
        self.cfg = dict(cfg)
        self.flavor = cfg.get("model", "mellow")
        self.alive = True
        self.closed = False
        self.started = False
        FakeRvc.instances.append(self)

    def available(self):
        if self.flavor in FakeRvc.available_models:
            return True, "ok"
        return False, f"missing {self.flavor}"

    def is_alive(self):
        return self.alive and not self.closed

    def ensure_started(self):
        self.started = True

    def close(self):
        self.closed = True
        self.alive = False


class VoiceSwitchTests(unittest.TestCase):
    def setUp(self):
        FakeRvc.instances = []
        FakeRvc.available_models = {"mellow", "luotianyi"}
        self.tmp = tempfile.TemporaryDirectory()
        self.cfg = {
            "active_voice": "miku",
            "tts": {
                "engine": "edge",
                "miku_rvc": {"enabled": True, "model": "mellow", "pitch": 8},
                "luotianyi_rvc": {"model": "luotianyi", "pitch": 4},
            },
        }
        self.p_rvc = patch.object(speech, "MikuVoiceConverter", FakeRvc)
        self.p_rvc.start()
        self.speaker = speech.Speaker(self.cfg, cache_dir=Path(self.tmp.name))

    def tearDown(self):
        self.speaker.close()
        self.p_rvc.stop()
        self.tmp.cleanup()

    def test_initial_persona_is_miku_with_single_converter(self):
        self.assertEqual(self.speaker.voice_preset(), "miku")
        self.assertIsInstance(self.speaker.miku, FakeRvc)
        self.assertEqual(self.speaker.miku.flavor, "mellow")
        self.assertTrue(self.speaker.miku_enabled)
        self.assertNotIn("kurisu", self.speaker.voice_cfgs)
        self.assertFalse(hasattr(self.speaker, "kurisu"))

    def test_switch_miku_to_luotianyi_closes_old_converter(self):
        old = self.speaker.miku
        ok, label = self.speaker.set_voice("luotianyi")
        self.assertTrue(ok, label)
        self.assertEqual(label, "洛天依")
        self.assertTrue(old.closed)
        self.assertIsNot(self.speaker.miku, old)
        self.assertEqual(self.speaker.miku.flavor, "luotianyi")
        self.assertEqual(self.speaker.miku.cfg.get("pitch"), 4)
        self.assertEqual(self.speaker.voice_preset(), "luotianyi")
        self.assertEqual(self.cfg["active_voice"], "luotianyi")
        self.assertTrue(self.cfg["tts"]["luotianyi_rvc"]["enabled"])
        self.assertNotIn("kurisu_sovits", self.cfg["tts"])

    def test_switch_back_to_miku_closes_luotianyi_converter(self):
        self.assertTrue(self.speaker.set_voice("luotianyi")[0])
        old = self.speaker.miku
        ok, label = self.speaker.set_voice("miku")
        self.assertTrue(ok, label)
        self.assertEqual(label, "初音未来")
        self.assertTrue(old.closed)
        self.assertIsNot(self.speaker.miku, old)
        self.assertEqual(self.speaker.miku.flavor, "mellow")
        self.assertEqual(self.speaker.voice_preset(), "miku")

    def test_healthy_rvc_worker_is_reused(self):
        first = self.speaker.miku
        ok, _ = self.speaker.set_voice("miku")
        self.assertTrue(ok)
        self.assertIs(self.speaker.miku, first)
        self.assertEqual(len(FakeRvc.instances), 1)

    def test_dead_rvc_worker_is_replaced_on_next_switch(self):
        self.speaker.miku.alive = False
        old = self.speaker.miku
        ok, _ = self.speaker.set_voice("miku")
        self.assertTrue(ok)
        self.assertTrue(old.closed)
        self.assertEqual(len(FakeRvc.instances), 2)
        self.assertIsNot(self.speaker.miku, old)
        self.assertTrue(self.speaker.miku.is_alive())

    def test_missing_target_keeps_current_voice(self):
        FakeRvc.available_models = {"mellow"}
        old = self.speaker.miku
        ok, reason = self.speaker.set_voice("luotianyi")
        self.assertFalse(ok)
        self.assertIn("missing luotianyi", reason)
        self.assertIs(self.speaker.miku, old)
        self.assertFalse(old.closed)
        self.assertEqual(self.speaker.voice_preset(), "miku")

    def test_unknown_and_removed_voice_are_rejected(self):
        for preset in ("robot", "kurisu", "off", "amadeus"):
            with self.subTest(preset=preset):
                ok, _ = self.speaker.set_voice(preset)
                self.assertFalse(ok)
                self.assertEqual(self.speaker.voice_preset(), "miku")
                self.assertIsInstance(self.speaker.miku, FakeRvc)

    def test_legacy_rvc_aliases_still_work(self):
        self.assertTrue(self.speaker.set_voice("mellow")[0])
        self.assertEqual(self.speaker.voice_preset(), "miku")
        self.assertTrue(self.speaker.set_voice("luo")[0])
        self.assertEqual(self.speaker.voice_preset(), "luotianyi")

    def test_legacy_config_falls_back_to_miku(self):
        for active in (None, "kurisu", "off"):
            with self.subTest(active=active):
                cfg = {"tts": {"engine": "edge", "miku_rvc": {"enabled": True, "model": "mellow"}}}
                if active is not None:
                    cfg["active_voice"] = active
                s = speech.Speaker(cfg, cache_dir=Path(self.tmp.name))
                try:
                    self.assertEqual(s.voice_preset(), "miku")
                finally:
                    s.close()

    def test_cache_key_differs_between_miku_and_luotianyi(self):
        k1 = self.speaker._cache_paths("你好，我是助手。")[0].name
        self.speaker.set_voice("luotianyi")
        k2 = self.speaker._cache_paths("你好，我是助手。")[0].name
        self.speaker.set_voice("miku")
        k3 = self.speaker._cache_paths("你好，我是助手。")[0].name
        self.assertNotEqual(k1, k2)
        self.assertEqual(k1, k3)

    def test_warmup_starts_active_rvc_worker(self):
        # Avoid network synthesis here; this test covers the cached-greeting path that
        # still explicitly starts the GPU worker for the first real reply.
        self.speaker.synthesize = lambda text: None
        self.speaker.warmup(["我在，请说。"])
        self.assertTrue(self.speaker.miku.started)

    def test_maohe_uses_edge_only_and_releases_rvc(self):
        old = self.speaker.miku
        created = len(FakeRvc.instances)
        ok, label = self.speaker.set_voice("猫河")
        self.assertTrue(ok, label)
        self.assertEqual(label, "猫河")
        self.assertTrue(old.closed, "the 8 GB GPU worker must be released for Edge-only Maohe")
        self.assertEqual(len(FakeRvc.instances), created, "Maohe must not create an RVC converter")
        self.assertIsNone(self.speaker.miku)
        self.assertFalse(self.speaker.miku_enabled)
        self.assertEqual(self.speaker.miku_cfg, {})
        self.assertEqual(self.speaker.voice_preset(), "maohe")
        self.assertEqual(self.speaker._edge_params(), ("zh-CN-YunxiNeural", "-8%", "-3Hz", "+0%"))
        self.assertEqual(self.cfg["active_voice"], "maohe")
        self.assertEqual(self.cfg["tts"]["maohe_edge"]["voice"], "zh-CN-YunxiNeural")
        # Re-selecting the same Edge-only persona is a fast no-op, and warmup has no GPU work.
        self.assertEqual(self.speaker.set_voice("maohe"), (True, "猫河"))
        self.speaker.synthesize = lambda text: None
        self.speaker.warmup(["你好"])
        self.assertIsNone(self.speaker.miku)
        # Switching back restores an RVC voice without reviving the closed converter.
        ok, label = self.speaker.set_voice("洛天依")
        self.assertTrue(ok, label)
        self.assertTrue(self.speaker.miku_enabled)
        self.assertEqual(self.speaker.miku.flavor, "luotianyi")
        self.assertEqual(self.speaker._edge_params()[0], self.speaker.voice)

    def test_starting_with_maohe_does_not_build_an_rvc_converter(self):
        cfg = copy.deepcopy(self.cfg)
        cfg["active_voice"] = "maohe"
        cfg["tts"]["maohe_edge"] = {"voice": "zh-CN-XiaoxiaoNeural", "rate": "+0%", "pitch": "+0Hz", "volume": "+0%"}
        created = len(FakeRvc.instances)
        s = speech.Speaker(cfg, cache_dir=Path(self.tmp.name))
        try:
            self.assertEqual(s.voice_preset(), "maohe")
            self.assertIsNone(s.miku)
            self.assertFalse(s.miku_enabled)
            self.assertEqual(len(FakeRvc.instances), created)
            self.assertEqual(s._edge_params(), ("zh-CN-XiaoxiaoNeural", "+0%", "+0Hz", "+0%"))
        finally:
            s.close()

    def test_maohe_synthesis_passes_recommended_edge_params_and_never_uses_rvc(self):
        import types
        calls = []

        class FakeCommunicate:
            def __init__(self, text, voice, **kwargs):
                calls.append((text, voice, kwargs))

            async def save(self, path):
                Path(path).write_bytes(b"ID3fake-mp3" + b"0" * 600)

        fake_edge = types.ModuleType("edge_tts")
        fake_edge.Communicate = FakeCommunicate

        def fake_run(cmd, **kwargs):
            Path(cmd[-1]).write_bytes(b"RIFF-fake-wav" + b"0" * 500)
            return types.SimpleNamespace(returncode=0)

        self.assertTrue(self.speaker.set_voice("maohe")[0])
        self.speaker.ffmpeg = "ffmpeg-test-stub"
        with patch.dict(sys.modules, {"edge_tts": fake_edge}), patch.object(speech.subprocess, "run", side_effect=fake_run):
            wav = self.speaker.synthesize("你好，我是猫河。以后由我来帮你，有事直接说就行。")
            self.assertTrue(wav.exists())
            self.assertEqual(self.speaker.last_engine, "edge")
            self.assertIsNone(self.speaker.last_error)
            self.assertEqual(calls, [("你好，我是猫河。以后由我来帮你，有事直接说就行。", "zh-CN-YunxiNeural", {"rate": "-8%", "pitch": "-3Hz", "volume": "+0%"})])
            self.assertIsNone(self.speaker.miku)
            self.assertEqual(self.speaker._cache_paths("你好，我是猫河。以后由我来帮你，有事直接说就行。")[0], wav)
            self.assertNotEqual(self.speaker._cache_paths("测试")[0], self._cache_name_for("miku", "测试"))
            # A second request is served from cache without another service call.
            self.speaker.synthesize("你好，我是猫河。以后由我来帮你，有事直接说就行。")
            self.assertEqual(len(calls), 1)
            self.assertEqual(self.speaker.last_engine, "maohe-cache")

    def _cache_name_for(self, persona, text):
        cfg = copy.deepcopy(self.cfg)
        cfg["active_voice"] = persona
        s = speech.Speaker(cfg, cache_dir=Path(self.tmp.name))
        try:
            return s._cache_paths(text)[0]
        finally:
            s.close()
        self.speaker.miku.started = False
        self.speaker.set_voice("luotianyi")
        self.speaker.warmup(["我在，请说。"])
        self.assertTrue(self.speaker.miku.started)


if __name__ == "__main__":
    unittest.main(verbosity=2)
