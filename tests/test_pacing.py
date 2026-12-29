# -*- coding: utf-8 -*-
"""TTS pacing: shorten long silences after commas/full stops without cutting speech."""
import copy
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import speech

SR = 24000


def tone(ms: int, amp: float = 0.3, sr: int = SR) -> np.ndarray:
    n = sr * ms // 1000
    t = np.arange(n) / sr
    return (amp * np.sin(2 * np.pi * 220 * t)).astype(np.float32)


def silence(ms: int, sr: int = SR) -> np.ndarray:
    return np.zeros(sr * ms // 1000, dtype=np.float32)


def write_wav(path: Path, samples: np.ndarray, sr: int = SR) -> None:
    pcm = np.clip(np.round(samples * 32768.0), -32768, 32767).astype("<i2")
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sr)
        wf.writeframes(pcm.tobytes())


def read_wav(path: Path) -> tuple[np.ndarray, int]:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        raw = wf.readframes(wf.getnframes())
    return np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0, sr


def frame_rms(samples: np.ndarray, sr: int, window_ms: int = 10) -> np.ndarray:
    hop = max(1, int(round(sr * window_ms / 1000)))
    n = samples.size // hop
    frames = samples[: n * hop].reshape(n, hop).astype(np.float64)
    return np.sqrt(np.mean(frames * frames, axis=1) + 1e-18)


def silence_runs(samples: np.ndarray, sr: int, threshold: float = 0.03) -> list[tuple[int, int]]:
    rms = frame_rms(samples, sr)
    voiced = rms >= rms.max() * threshold
    idx = np.flatnonzero(voiced)
    runs = []
    cursor = int(idx[0])
    for j in idx[1:]:
        j = int(j)
        if j - cursor > 1:
            runs.append((cursor + 1, (j - cursor - 1) * 10))
        cursor = j
    return runs


BASE_CFG = {
    "active_voice": "maohe",
    "tts": {
        "engine": "edge",
        "maohe_edge": {"voice": "zh-CN-YunxiNeural", "rate": "+20%", "pitch": "-3Hz", "volume": "+0%"},
        "pacing": {"enabled": True, "max_pause_ms": 240, "lead_ms": 90, "tail_ms": 180, "threshold": 0.03},
    },
}


class PacingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def speaker(self, cfg: dict | None = None) -> speech.Speaker:
        return speech.Speaker(copy.deepcopy(cfg or BASE_CFG), cache_dir=self.dir)

    def test_long_pauses_are_capped_and_voiced_frames_are_preserved(self):
        original = np.concatenate([tone(200), silence(600), tone(200), silence(800), tone(200), silence(500)])
        paced = speech.tighten_pauses(original, SR)
        original_ms = original.size * 1000 / SR
        paced_ms = paced.size * 1000 / SR
        self.assertAlmostEqual(original_ms, 2500, delta=20)
        # 600 ms speech + 240 ms + 240 ms capped pauses + 180 ms tail
        self.assertAlmostEqual(paced_ms, 1260, delta=50)
        self.assertLess(paced_ms, original_ms)
        loud_before = int(np.count_nonzero(frame_rms(original, SR) > 0.01))
        loud_after = int(np.count_nonzero(frame_rms(paced, SR) > 0.01))
        self.assertEqual(loud_before, loud_after)
        runs = silence_runs(paced, SR)
        self.assertEqual(len(runs), 2)
        self.assertTrue(all(ms <= 240 for _, ms in runs), runs)
        self.assertTrue(all(ms >= 200 for _, ms in runs), runs)

    def test_short_pauses_and_short_edges_are_not_changed(self):
        original = np.concatenate([tone(200), silence(100), tone(200), silence(100)])
        paced = speech.tighten_pauses(original, SR)
        self.assertEqual(paced.size, original.size)
        np.testing.assert_allclose(paced, original, atol=1e-6)

    def test_leading_and_trailing_silence_are_capped(self):
        original = np.concatenate([silence(500), tone(300), silence(900)])
        paced = speech.tighten_pauses(original, SR)
        self.assertAlmostEqual(paced.size * 1000 / SR, 570, delta=30)
        hop = SR // 100
        rms = frame_rms(paced, SR)
        idx = np.flatnonzero(rms >= rms.max() * 0.03)
        self.assertAlmostEqual(int(idx[0]) * 10, 90, delta=20)
        tail_ms = (paced.size - (int(idx[-1]) + 1) * hop) * 1000 / SR
        self.assertAlmostEqual(tail_ms, 180, delta=20)

    def test_apply_pacing_rewrites_wav_and_keeps_original_on_bad_file(self):
        s = self.speaker()
        good = self.dir / "long.wav"
        original = np.concatenate([silence(300), tone(200), silence(700), tone(200), silence(600)])
        write_wav(good, original)
        self.assertTrue(s._apply_pacing(good))
        data, sr = read_wav(good)
        self.assertEqual(sr, SR)
        self.assertAlmostEqual(data.size * 1000 / SR, 910, delta=60)
        self.assertEqual(len(silence_runs(data, SR)), 1)
        bad = self.dir / "broken.wav"
        bad.write_bytes(b"not a wav at all")
        self.assertFalse(s._apply_pacing(bad))
        self.assertEqual(bad.read_bytes(), b"not a wav at all")

    def test_apply_pacing_can_be_disabled(self):
        cfg = copy.deepcopy(BASE_CFG)
        cfg["tts"]["pacing"]["enabled"] = False
        s = self.speaker(cfg)
        p = self.dir / "voice.wav"
        original = np.concatenate([tone(200), silence(800), tone(200)])
        write_wav(p, original)
        before = p.read_bytes()
        self.assertFalse(s._apply_pacing(p))
        self.assertEqual(p.read_bytes(), before)

    def test_defaults_apply_without_a_pacing_block(self):
        cfg = copy.deepcopy(BASE_CFG)
        del cfg["tts"]["pacing"]
        s = self.speaker(cfg)
        self.assertEqual(s.pacing, {"enabled": True, "max_pause_ms": 240, "lead_ms": 90, "tail_ms": 180, "threshold": 0.03})

    def test_cache_key_includes_pacing_settings(self):
        base = self.speaker()._cache_paths("你好，我是猫河。")[0].name
        same = self.speaker()._cache_paths("你好，我是猫河。")[0].name
        self.assertEqual(base, same)
        cfg = copy.deepcopy(BASE_CFG)
        cfg["tts"]["pacing"]["max_pause_ms"] = 300
        changed = self.speaker(cfg)._cache_paths("你好，我是猫河。")[0].name
        self.assertNotEqual(base, changed)
        cfg = copy.deepcopy(BASE_CFG)
        cfg["tts"]["pacing"]["enabled"] = False
        off = self.speaker(cfg)._cache_paths("你好，我是猫河。")[0].name
        self.assertNotEqual(base, off)
        cfg = copy.deepcopy(BASE_CFG)
        cfg["tts"]["maohe_edge"]["rate"] = "+12%"
        slower = self.speaker(cfg)._cache_paths("你好，我是猫河。")[0].name
        self.assertNotEqual(base, slower)

    def test_synthesis_applies_pacing_before_caching(self):
        calls = []
        long_audio = np.concatenate([silence(300), tone(200), silence(700), tone(200), silence(600)])

        class FakeCommunicate:
            def __init__(self, text, voice, **kwargs):
                calls.append((text, voice, kwargs))

            async def save(self, path):
                Path(path).write_bytes(b"ID3fake-mp3" + b"0" * 600)

        fake_edge = types.ModuleType("edge_tts")
        fake_edge.Communicate = FakeCommunicate

        def fake_run(cmd, **kwargs):
            write_wav(Path(cmd[-1]), long_audio)
            return types.SimpleNamespace(returncode=0)

        s = self.speaker()
        s.ffmpeg = "ffmpeg-test-stub"
        with patch.dict(sys.modules, {"edge_tts": fake_edge}), patch.object(speech.subprocess, "run", side_effect=fake_run):
            wav = s.synthesize("你好，我是猫河。今天过得怎么样？")
            self.assertTrue(wav.exists())
            self.assertEqual(s.last_engine, "edge")
            self.assertIsNone(s.last_error)
            self.assertEqual(calls[0][2]["rate"], "+20%")
            data, sr = read_wav(wav)
            self.assertAlmostEqual(data.size * 1000 / sr, 910, delta=60)
            second = s.synthesize("你好，我是猫河。今天过得怎么样？")
            self.assertEqual(second, wav)
            self.assertEqual(s.last_engine, "maohe-cache")
            self.assertEqual(len(calls), 1)
            leftovers = list(self.dir.glob("*.pace.tmp.wav"))
            self.assertEqual(leftovers, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
