# -*- coding: utf-8 -*-
"""Miku RVC client tests using a protocol-faithful fake worker (no GPU needed)."""
import os
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from miku_voice import MikuVoiceConverter, MikuVoiceError


class MikuClientTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        (self.dir / "mellow").mkdir()
        (self.dir / "mellow" / "miku_mellow_rvc.pth").write_bytes(b"dummy")
        (self.dir / "mellow" / "miku_mellow_rvc.index").write_bytes(b"dummy")
        self.cfg = {
            "python": sys.executable,
            "worker_script": str(ROOT / "tests" / "fake_rvc_worker.py"),
            "models_dir": str(self.dir),
            "model": "mellow",
            "device": "cuda:0",
            "load_timeout_sec": 5,
            "timeout_sec": 5,
            "log_file": str(self.dir / "fake_worker.log"),
        }
        self.src = self.dir / "in.wav"
        self.src.write_bytes(b"RIFFxxxxWAVE" + b"\0" * 200)

    def tearDown(self):
        self.tmp.cleanup()

    def test_available_and_assets(self):
        conv = MikuVoiceConverter(self.cfg)
        ok, why = conv.available()
        self.assertTrue(ok, why)
        pth, index = conv._assets()
        self.assertEqual(pth.name, "miku_mellow_rvc.pth")
        self.assertEqual(index.name, "miku_mellow_rvc.index")
        conv.close()

    def test_missing_model_is_rejected(self):
        self.cfg["model"] = "power"
        conv = MikuVoiceConverter(self.cfg)
        ok, why = conv.available()
        self.assertFalse(ok)
        self.assertIn("power", why)
        with self.assertRaises(MikuVoiceError):
            conv.convert(self.src, self.dir / "out.wav")
        conv.close()

    def test_convert_twice_reuses_process_and_ignores_library_chatter(self):
        conv = MikuVoiceConverter(self.cfg)
        self.assertFalse(conv.is_alive())
        out1, out2 = self.dir / "out1.wav", self.dir / "out2.wav"
        conv.convert(self.src, out1)
        self.assertTrue(conv.is_alive())
        first_pid = conv._proc.pid
        conv.convert(self.src, out2)
        self.assertEqual(conv._proc.pid, first_pid)
        self.assertEqual(out1.read_bytes(), self.src.read_bytes())
        self.assertEqual(out2.read_bytes(), self.src.read_bytes())
        self.assertEqual(conv.load_seconds, 0.01)
        conv.close()
        self.assertIsNone(conv._proc)
        self.assertFalse(conv.is_alive())

    def test_ensure_started_loads_worker_without_conversion(self):
        conv = MikuVoiceConverter(self.cfg)
        self.assertFalse(conv.is_alive())
        conv.ensure_started()
        self.assertTrue(conv.is_alive())
        first_pid = conv._proc.pid
        conv.ensure_started()
        self.assertEqual(conv._proc.pid, first_pid)
        self.assertEqual(conv.load_seconds, 0.01)
        conv.close()

    def test_speaker_warmup_starts_worker_even_when_audio_is_cached(self):
        from speech import Speaker

        calls = []

        class FakeMiku:
            def ensure_started(self):
                calls.append("ensure_started")

        class CachedSpeaker:
            miku_enabled = True
            miku = FakeMiku()
            last_error = ""

            def synthesize(self, text):
                calls.append(f"synthesize:{text}")

        Speaker.warmup(CachedSpeaker(), ["我在，请说。"])
        self.assertEqual(calls, ["synthesize:我在，请说。", "ensure_started"])

    def test_worker_failure_raises_without_killing_process(self):
        conv = MikuVoiceConverter(self.cfg)
        bad = self.dir / "FAIL.wav"
        bad.write_bytes(b"x" * 300)
        with self.assertRaises(MikuVoiceError):
            conv.convert(bad, self.dir / "bad_out.wav")
        # A normal request still succeeds afterwards (failure was per-request, not fatal).
        conv.convert(self.src, self.dir / "ok.wav")
        self.assertTrue((self.dir / "ok.wav").is_file())
        conv.close()


if __name__ == "__main__":
    unittest.main(verbosity=2)
