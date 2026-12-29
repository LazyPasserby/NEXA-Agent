# -*- coding: utf-8 -*-
"""Regression tests for NEXA v5 glass assets, the orb overlay and config persistence."""
import json
import sys
import tempfile
import threading
import types
import unittest
from pathlib import Path
from unittest.mock import patch

import numpy as np
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import config
import ui_assets


def _key_mask(pixels):
    key = np.array(ui_assets.KEY, dtype=np.uint8)
    return np.all(pixels == key, axis=2)


class OrbAssetTests(unittest.TestCase):
    def test_assets_are_ready_and_use_exact_transparency_key(self):
        bg, _width, _ico, orb = ui_assets.ensure_assets()
        self.assertEqual(orb, ROOT / "assets" / "orb.png")
        with Image.open(orb) as image:
            self.assertEqual(image.mode, "RGB")
            self.assertEqual(image.size, (ui_assets.ORB_PX, ui_assets.ORB_PX))
            orb_pixels = np.array(image)
        self.assertEqual(tuple(orb_pixels[0, 0].tolist()), ui_assets.KEY)
        self.assertEqual(tuple(orb_pixels[-1, -1].tolist()), ui_assets.KEY)
        self.assertGreater(int(_key_mask(orb_pixels).sum()), 10000)
        self.assertEqual((ROOT / "assets" / "orb_style.txt").read_text(encoding="utf-8").strip(), ui_assets.ORB_VERSION)

        # v4: the HUD background is 95%+ transparency key - the glass itself is DWM acrylic.
        with Image.open(bg) as image:
            self.assertEqual(image.mode, "RGB")
            self.assertEqual(image.size, (ui_assets.HUD_W, ui_assets.HUD_H))
            bg_pixels = np.array(image)
        self.assertGreater(float(_key_mask(bg_pixels).mean()), 0.90)
        self.assertEqual(tuple(bg_pixels[0, 0].tolist()), ui_assets.KEY)
        self.assertEqual(tuple(bg_pixels[-1, -1].tolist()), ui_assets.KEY)
        self.assertEqual((ROOT / "assets" / "bg_style.txt").read_text(encoding="utf-8").strip(), ui_assets.ASSET_VERSION)
        self.assertEqual((ROOT / "assets" / "bg_dimensions.txt").read_text(encoding="utf-8").strip(), str(ui_assets.HUD_W))

    def test_glass_orb_is_crisp_with_no_capsule_or_halo(self):
        pixels = np.array(Image.open(ROOT / "assets" / "orb.png").convert("RGB"))
        visible = ~_key_mask(pixels)
        scale = pixels.shape[0] / float(ui_assets.ORB_BASE)
        yy, xx = np.mgrid[0:pixels.shape[0], 0:pixels.shape[1]]
        radius = np.sqrt((xx - ui_assets.ORB_CX * scale) ** 2 + (yy - ui_assets.ORB_CY * scale) ** 2)
        # v4 bakes only the glass sphere on the key: no opaque status capsule below it,
        # no halo, and no semi-transparent LANCZOS ringing that would read as a dark fringe.
        outside = visible & (radius > (ui_assets.ORB_RADIUS + 1.5) * scale)
        self.assertEqual(int(outside.sum()), 0, "compact orb must be just the sphere on KEY")
        self.assertGreater(int(visible.sum()), 4000)
        dark = visible & (pixels.astype(np.int32).sum(axis=2) < 30)
        self.assertEqual(int(dark.sum()), 0, "transparency key must not bleed into visible pixels")

    def test_background_bakes_only_dark_ink_not_the_old_milk_panels(self):
        pixels = np.array(Image.open(ROOT / "assets" / "bg.png").convert("RGB"))
        s = ui_assets.HUD_SCALE

        def at(lx, ly):
            return tuple(int(v) for v in pixels[int(round(ly * s)), int(round(lx * s))])

        # N logo block and the primary "开始说话" pill stay solid dark ink.
        self.assertEqual(at(26, 30), ui_assets.INK)
        self.assertEqual(at(60, 338), ui_assets.INK)
        # Former milky stage, white dialogue card, top pill and the old capsule are gone (KEY).
        for lx, ly in ((100, 200), (240, 230), (360, 32), (60, 90)):
            self.assertEqual(at(lx, ly), ui_assets.KEY, "glass panels must not be baked anymore")

    def test_glass_layout_metrics(self):
        # v6: the HUD keeps its three text scales; the HUD orb is still 140px,
        # but the separate compact floating orb is a tightly cropped 100px sphere.
        self.assertEqual(ui_assets.HUD_W, 562)
        self.assertEqual(ui_assets.HUD_H, 437)
        self.assertEqual(ui_assets.HUD_SCALE, 1.2)
        self.assertNotEqual(ui_assets.ORB_PX, int(round(ui_assets.ORB_BASE * ui_assets.HUD_SCALE)))
        self.assertEqual(ui_assets.ORB_PX, 140)
        self.assertEqual(ui_assets.ORB_CX, 50.0)
        self.assertEqual(ui_assets.ORB_CY, 41.0)
        self.assertEqual(ui_assets.ORB_RADIUS, 37.0)
        self.assertEqual(ui_assets.FONT_FAMILY, "Noto Sans SC")
        self.assertEqual(ui_assets.ORB_VERSION, "nexa-studio-glass-orb-v5")
        self.assertEqual(ui_assets.COMPACT_ORB_PX, 100)
        self.assertEqual((ui_assets.COMPACT_W, ui_assets.COMPACT_H), (104, 128))
        # warm-white tint is translucent enough to read as glass, opaque enough to read dark ink on it
        self.assertTrue(0x70 <= ui_assets.GLASS_ALPHA <= 0xB0)
        self.assertEqual(ui_assets.GLASS_TINT, (246, 245, 242))
        self.assertIn("glass", ui_assets.ASSET_VERSION)
        self.assertIn("glass", ui_assets.ORB_VERSION)


class HudScaleTests(unittest.TestCase):
    def test_three_size_choices_resize_the_whole_hud(self):
        self.assertEqual([sc for sc, _ in ui_assets.HUD_SCALES], [1.2, 1.4, 1.6])
        self.assertEqual(ui_assets.HUD_SCALES[0][0], ui_assets.HUD_SCALE)
        self.assertEqual(ui_assets.hud_size(), (562, 437))
        self.assertEqual(ui_assets.hud_size(1.2), (562, 437))
        self.assertEqual(ui_assets.hud_size(1.4), (655, 510))
        self.assertEqual(ui_assets.hud_size(1.6), (749, 582))
        # The orb is fixed-size in every choice.
        self.assertEqual(ui_assets.ORB_PX, 140)

    def test_unknown_or_bad_scale_falls_back_to_the_compact_default(self):
        for bad in (None, "abc", 0, 1.0, 3.0, [], {}):
            self.assertEqual(ui_assets.normalize_hud_scale(bad), ui_assets.HUD_SCALE)
        self.assertEqual(ui_assets.normalize_hud_scale("1.4"), 1.4)
        self.assertEqual(ui_assets.normalize_hud_scale(1.61), 1.6)


class OrbFrameTests(unittest.TestCase):
    def test_frames_are_deterministic_per_persona_and_state(self):
        import personas
        frames = {}
        side = ui_assets.COMPACT_ORB_PX
        for pid in personas.PERSONA_ORDER:
            a = np.array(ui_assets.orb_frame(pid, "standby", 3, compact=True))
            b = np.array(ui_assets.orb_frame(pid, "standby", 3, compact=True))
            self.assertEqual(a.shape, (side, side, 3))
            np.testing.assert_array_equal(a, b)
            frames[pid] = a
        self.assertFalse(np.array_equal(frames[personas.PERSONA_ORDER[0]], frames[personas.PERSONA_ORDER[1]]),
                         "each persona needs its own orb palette")
        m = personas.PERSONA_ORDER[0]
        standby = np.array(ui_assets.orb_frame(m, "standby", 0, compact=True))
        listening = np.array(ui_assets.orb_frame(m, "listening", 0, compact=True))
        self.assertFalse(np.array_equal(standby, listening), "states must be visually distinguishable")

    def test_frames_are_key_transparent_in_both_modes(self):
        # v6: HUD and floating orb have separate geometry; both are key-only spheres.
        for pid in ("miku", "luotianyi", "maohe"):
            hud = np.array(ui_assets.orb_frame(pid, "thinking", 5, compact=False))
            compact = np.array(ui_assets.orb_frame(pid, "thinking", 5, compact=True))
            self.assertEqual(hud.shape, (ui_assets.ORB_PX, ui_assets.ORB_PX, 3))
            self.assertEqual(compact.shape, (ui_assets.COMPACT_ORB_PX, ui_assets.COMPACT_ORB_PX, 3))
            ys, xs = np.where(~_key_mask(compact))
            # The glass must hug all four edges: only a few pixels for the anti-aliased rim.
            self.assertLessEqual(int(xs.min()), 4)
            self.assertLessEqual(int(ys.min()), 4)
            self.assertGreaterEqual(int(xs.max()), compact.shape[1] - 5)
            self.assertGreaterEqual(int(ys.max()), compact.shape[0] - 5)
            for frame in (hud, compact):
                for y, x in ((0, 0), (0, -1), (-1, 0), (-1, -1)):
                    self.assertEqual(tuple(int(v) for v in frame[y, x]), ui_assets.KEY)
            self.assertTrue(bool(_key_mask(hud).any()))
            self.assertTrue(bool((~_key_mask(hud)).any()))


class ConfigPersistenceTests(unittest.TestCase):
    def test_parallel_saves_are_serialized_atomic_and_leave_valid_json(self):
        with tempfile.TemporaryDirectory() as td:
            target = Path(td) / "config.json"
            target.write_text(json.dumps({"seed": True}), encoding="utf-8")
            errors = []
            def writer(worker):
                try:
                    for round_no in range(15):
                        config.save_config({"worker": worker, "round": round_no, "payload": "x" * 128})
                except Exception as exc:  # pragma: no cover - only shown on regression
                    errors.append(exc)
            with patch.object(config, "CONFIG_FILE", target):
                threads = [threading.Thread(target=writer, args=(i,)) for i in range(6)]
                for thread in threads:
                    thread.start()
                for thread in threads:
                    thread.join(timeout=10)
            self.assertEqual(errors, [])
            self.assertTrue(all(not thread.is_alive() for thread in threads))
            self.assertIsInstance(json.loads(target.read_text(encoding="utf-8")), dict)
            self.assertFalse(target.with_suffix(".json.tmp").exists())


class HintWrapTests(unittest.TestCase):
    """提示语必须优先在标点后换行，不能把“。”或“，”甩到下一行开头。"""

    @classmethod
    def setUpClass(cls):
        import tkinter as tk
        import tkinter.font as tkfont
        import ui as ui_module
        cls.ui = ui_module
        cls.tkfont = tkfont
        cls.root = tk.Tk()
        cls.root.withdraw()

    @classmethod
    def tearDownClass(cls):
        cls.root.destroy()

    def _lines(self, scale, text):
        s = ui_assets.hud_size(scale)[0] / float(ui_assets.BASE_W)
        font = self.tkfont.Font(root=self.root, family=self.ui.FONT_FAMILY, size=-max(1, int(round(15.5 * s))))
        max_px = int(self.ui.HINT_WRAP_WIDTH * s)
        dummy = types.SimpleNamespace(f_hint=font)
        out = self.ui.AssistantUI._wrap_hint(dummy, text, max_px)
        return font, max_px, out.split(chr(10))

    def test_all_hints_wrap_cleanly_at_every_hud_scale(self):
        no_start = "，。、；：！？）》」』】”’…,.!?;:)"
        no_end = "（《「『【“‘("
        for scale in (1.2, 1.4, 1.6):
            for pid, states in self.ui.HINTS.items():
                for st, text in states.items():
                    with self.subTest(scale=scale, persona=pid, state=st):
                        font, max_px, lines = self._lines(scale, text)
                        self.assertEqual("".join(lines), text)
                        self.assertLessEqual(len(lines), 2)
                        for line in lines:
                            self.assertTrue(line)
                            self.assertNotIn(line[0], no_start)
                            self.assertNotIn(line[-1], no_end)
                            self.assertLessEqual(font.measure(line), max_px)

    def test_long_hints_break_after_punctuation_and_keep_phrases_whole(self):
        _font, _max_px, lines = self._lines(1.2, "叫一声“初音未来”，我随时来搭把手。")
        self.assertEqual(lines, ["叫一声“初音未来”，", "我随时来搭把手。"])
        _font, _max_px, lines = self._lines(1.2, "好像有点小问题，检查一下再叫我，好吗？")
        self.assertEqual(lines, ["好像有点小问题，", "检查一下再叫我，好吗？"])
        _font, _max_px, lines = self._lines(1.2, "叫一声“洛天依”，我在这儿陪你。")
        self.assertEqual(lines, ["叫一声“洛天依”，", "我在这儿陪你。"])


if __name__ == "__main__":
    unittest.main()
