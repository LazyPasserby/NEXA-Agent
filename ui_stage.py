# -*- coding: utf-8 -*-
"""NEXA Studio v7 的静态绘制层：柔光背景、可点按的胶囊与对话卡片、小图标。

只画「玻璃上值得有体积的东西」。文字仍由 ui_text.py 的 FreeType 图层抗锯齿绘制，
亚克力模糊仍由 ui.py 的 DWM 调用负责。所有实心件都以逻辑坐标排版，三档缩放共用。
不要在这里烘焙文案或整张不透明的窗口：Canvas 的透明键会穿透，输入窗负责接鼠标。
"""
from __future__ import annotations

from typing import Callable, Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

from ui_assets import (
    BASE_H, BASE_W, BTN_SPEAK, BTN_VOICE, BTN_WAKE, GLASS_TINT, HIDE_BOX, INK, KEY,
    REPLY_CARD, TOKEN_BOX, TOP_PILL, TRANSCRIPT_BOX, VOICE_CHEVRON,
)

# 个人界面的三个色系：只改色调，不改交互布局。palette 来自 personas.py 的实际色值。
ACCENTS = {
    "maohe": {"name": "暖杏", "sheen": (236, 178, 143), "muted": (149, 120, 93)},
    "miku": {"name": "薄荷", "sheen": (112, 208, 190), "muted": (89, 145, 130)},
    "luotianyi": {"name": "天青", "sheen": (130, 174, 222), "muted": (104, 128, 165)},
}


def _color(c: Tuple[int, int, int], alpha: int = 255) -> Tuple[int, int, int, int]:
    return (int(c[0]), int(c[1]), int(c[2]), int(alpha))


def shell_chrome(preset: str = "maohe", scale: float = 1.2) -> Image.Image:
    """KEY 透明的结构层。暖白半透明卡 + 细白高光 + 局部彩色反光给出曲面层次，不遮住桌面。"""
    tone = ACCENTS.get(preset, ACCENTS["maohe"])
    w = int(round(BASE_W * scale))
    h = int(round(BASE_H * scale))
    ss = 2
    cw, ch = BASE_W * ss, BASE_H * ss
    # 逻辑像素到超采样坐标；所有圆角与线宽先按同一尺度算，再抗锯齿缩回。
    def box(box):
        return [int(round(v * ss)) for v in box]

    def px(v):
        return int(round(v * ss))

    canvas = Image.new("RGBA", (cw, ch), _color(GLASS_TINT, 0))
    # 大面积若有若无的色温：左下暖杏、右上薄荷，同时保持上半与下半可读的明度对比。
    yy, xx = np.mgrid[0:ch, 0:cw].astype(np.float32)
    u, v = xx / max(1, cw - 1), yy / max(1, ch - 1)
    glow_a = np.exp(-(((u - 0.12) / 0.62) ** 2 + ((v - 0.90) / 0.60) ** 2))
    glow_b = np.exp(-(((u - 0.96) / 0.45) ** 2 + ((v - 0.01) / 0.54) ** 2))
    base = np.zeros((ch, cw, 4), dtype=np.float32)
    base[..., :3] = np.array(GLASS_TINT, dtype=np.float32) / 255.0
    base[..., 3] = 0.065 + 0.045 * glow_a + 0.025 * glow_b
    warm = np.array(tone["sheen"], dtype=np.float32) / 255.0
    cool = np.array((217, 232, 248), dtype=np.float32) / 255.0
    for i in range(3):
        base[..., i] += (warm[i] - base[..., i]) * glow_a * 0.155
        base[..., i] += (cool[i] - base[..., i]) * glow_b * 0.45
    base_img = Image.fromarray((np.clip(base, 0, 1) * 255).astype(np.uint8), "RGBA")
    # 只在圆角窗口内保留薄雾；角落必须完全透明（KEY），否则透明键色窗会变成一块灰方板。
    glass_mask = Image.new("L", (cw, ch), 0)
    ImageDraw.Draw(glass_mask).rounded_rectangle(box((0.5, 0.5, BASE_W - 0.5, BASE_H - 0.5)), radius=px(26), fill=255)
    base_img.putalpha(Image.composite(base_img.getchannel("A"), Image.new("L", (cw, ch), 0), glass_mask))
    canvas = base_img

    # 对话卡片：有独立的圆角、柔和阴影和内缘；其余位置依旧是透亮的玻璃。
    shadow = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    d = ImageDraw.Draw(shadow)
    d.rounded_rectangle(box((REPLY_CARD[0] + 0.5, REPLY_CARD[1] + 4, REPLY_CARD[2] - 0.5, REPLY_CARD[3] + 4)), radius=px(17), fill=_color((37, 33, 28), 39))
    canvas = Image.alpha_composite(canvas, shadow.filter(ImageFilter.GaussianBlur(px(5.0))))
    glass = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    d = ImageDraw.Draw(glass)
    d.rounded_rectangle(box(REPLY_CARD), radius=px(17), fill=(253, 252, 250, 172))
    # Pillow 渐变裁剪到圆角卡片，避免出现上下两截的色块。
    y = np.arange(ch, dtype=np.float32)[:, None]
    t0, t1 = REPLY_CARD[1] * ss, REPLY_CARD[3] * ss
    t = np.clip((y - t0) / max(1.0, (t1 - t0)), 0, 1)
    arr = np.array(glass)
    arr[..., 3] = (arr[..., 3].astype(np.float32) * (0.90 - 0.12 * t)).astype(np.uint8)
    canvas = Image.alpha_composite(canvas, Image.fromarray(arr, "RGBA"))
    rim = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    d = ImageDraw.Draw(rim)
    d.rounded_rectangle(box(REPLY_CARD), radius=px(17), outline=(255, 255, 255, 182), width=px(1))
    d.rounded_rectangle(box((REPLY_CARD[0] + 0.8, REPLY_CARD[1] + 0.8, REPLY_CARD[2] - 0.8, REPLY_CARD[3] - 0.8)), radius=px(16.2), outline=_color(tone["muted"], 26), width=max(1, px(0.6)))
    canvas = Image.alpha_composite(canvas, rim)

    # 细小的装饰：球边光弧、面板左上反光、主按钮下的一滴跟着人格颜色的柔光。
    decor = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    d = ImageDraw.Draw(decor)
    d.arc(box((42, 61, 136, 155)), start=183, end=287, fill=_color(tone["muted"], 76), width=px(1.1))
    d.ellipse(box((122, 78, 127, 83)), fill=_color(tone["sheen"], 225))
    d.ellipse(box((131, 68, 133, 70)), fill=_color(tone["muted"], 115))
    d.rounded_rectangle(box((BTN_SPEAK[0], BTN_SPEAK[3] + 4, BTN_SPEAK[0] + 86, BTN_SPEAK[3] + 10)), radius=px(3), fill=_color(tone["sheen"], 110))
    d.line([(px(36), px(182)), (px(432), px(182))], fill=_color(tone["muted"], 38), width=px(1))
    layers = decor.filter(ImageFilter.GaussianBlur(px(2.5)))
    layers = Image.alpha_composite(layers, decor)
    canvas = Image.alpha_composite(canvas, layers)

    # 导航胶囊用细描边而非第二块实心卡，保留空间让内容站前面。
    chrome = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    d = ImageDraw.Draw(chrome)
    stroke = _color(tone["muted"], 71)
    for bx in (TRANSCRIPT_BOX, TOKEN_BOX, TOP_PILL, HIDE_BOX):
        d.rounded_rectangle(box(bx), radius=px(13), outline=stroke, width=px(0.95), fill=(255, 255, 255, 65))
    # 品牌徽标：圆角墨块里留一枚发光小点；字标仍由可替换文案层渲染。
    d.rounded_rectangle(box((20, 21, 45, 46)), radius=px(8), fill=_color(INK), )
    d.ellipse(box((26, 34, 31, 39)), fill=(255, 255, 255, 245))
    # 两块小操作按钮：复制和说话，保留柔和的轮廓但不做重阴影。
    for bx in ((302, 179, 369, 205), (374, 179, 438, 205)):
        d.rounded_rectangle(box(bx), radius=px(8), fill=(255, 255, 255, 155), outline=_color(tone["muted"], 50), width=px(0.75))
    d.rectangle(box((310, 187, 319, 197)), fill=(255, 255, 255, 180), outline=_color(INK, 190), width=px(0.8))
    d.rounded_rectangle(box((312.2, 189.3, 321, 198.4)), radius=px(0.8), fill=(253, 252, 250, 255), outline=_color(INK, 225), width=px(0.9))
    d.rounded_rectangle(box((383, 189, 398, 197)), radius=px(1.7), fill=(255, 255, 255, 120), outline=_color(INK, 175), width=px(0.9))
    for kx in (386, 389, 392, 395):
        d.ellipse(box((kx, 191.3, kx + 0.95, 192.25)), fill=_color(INK, 155))
    d.line([(px(388.5), px(200)), (px(392.5), px(200))], fill=_color(INK, 155), width=px(1))
    canvas = Image.alpha_composite(canvas, chrome)

    # 主操作、声线、唤醒都有实际形状；形状与输入热区来自同一组坐标。
    shapes = Image.new("RGBA", (cw, ch), (0, 0, 0, 0))
    d = ImageDraw.Draw(shapes)
    # 大按钮的上缘反光，以及可用状态明确的深色字形背景。
    d.rounded_rectangle(box(BTN_SPEAK), radius=px(16), fill=_color((30, 30, 33)))
    d.line([(px(BTN_SPEAK[0] + 12), px(BTN_SPEAK[1] + 1.5)), (px(BTN_SPEAK[2] - 12), px(BTN_SPEAK[1] + 1.5))], fill=(255, 255, 255, 60), width=px(1))
    for bx in (BTN_WAKE, BTN_VOICE):
        d.rounded_rectangle(box(bx), radius=px(16), fill=(255, 255, 255, 100), outline=_color(tone["muted"], 65), width=px(0.95))
    d.ellipse(box((309.4, 331.4, 319.2, 341.2)), fill=_color(tone["sheen"], 165))
    d.ellipse(box((311.0, 333.0, 317.6, 339.6)), fill=_color((146, 190, 182) if preset == "miku" else tone["sheen"], 255))
    # voice 的人名文字由下层画，这里右侧仅给下拉的细箭头与靠左的小色点。
    d.line([(px(x), px(y)) for x, y in VOICE_CHEVRON], fill=_color(INK, 220), width=px(1.5), joint="curve")
    canvas = Image.alpha_composite(canvas, shapes)
    # KEY: fully transparent semantic pixels. 抗锯齿处与原 KEY 不碰（已有 ≥8 alpha）。
    canvas = canvas.resize((w, h), Image.LANCZOS)
    arr = np.array(canvas)
    rgb = np.asarray(canvas.convert("RGB")).copy()
    rgb[arr[..., 3] < 8] = np.array(KEY, dtype=np.uint8)
    return Image.fromarray(rgb, "RGB")
