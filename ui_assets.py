# -*- coding: utf-8 -*-
"""NEXA Studio 的静态视觉资产与发光球帧渲染（v4 玻璃版）。

这里只依赖 Pillow / numpy，不导入 Tk：背景、图标、玻璃球都能单独生成和预览。
界面运行时的动画帧也由 orb_frame() 产出（返回普通 PIL Image），由 ui.py 转成 Tk 图片。

v4 起整窗使用 Windows 亚克力（DWM 背景模糊）：
- bg.png 只用 KEY 色 (1,2,3) 之外的像素烘焙「实心件」：深墨徽标、NEXA 字标、
  主按钮深底、细描边、发丝线、下拉箭头、减号。其余全是 KEY，运行时变成透明玻璃。
- 玻璃球帧（HUD 与悬浮球共用）也是 KEY 透明底，不再烘焙舞台底色和奶白胶囊；
  悬浮球底部胶囊是窗口 region 挖出的一个圆角洞，文字由 Tk 直接画在玻璃上。
"""
from __future__ import annotations

import math
from functools import lru_cache
from pathlib import Path
from typing import Tuple

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent
ASSETS = ROOT / "assets"

ASSET_VERSION = "nexa-studio-glass-v5"
ORB_VERSION = "nexa-studio-glass-orb-v5"

# 整窗物理尺寸 = 逻辑底座 × HUD_SCALE
# v4 是 1.4（655×510）；v5 默认收紧到 1.2（562×437），同时把逻辑字号整体调大：
# 字更大、窗更小、中间不再留大段空白。右键「界面大小」可切到 1.4 / 1.6（等比例放大）。
BASE_W, BASE_H = 468, 364
HUD_SCALE = 1.2
HUD_SCALES = ((1.2, "紧凑（默认）"), (1.4, "标准"), (1.6, "大号"))
HUD_W = int(round(BASE_W * HUD_SCALE))
HUD_H = int(round(BASE_H * HUD_SCALE))
HUD_RADIUS = 26.0                 # 窗口圆角（逻辑像素），也用于 SetWindowRgn

# DWM 亚克力底色：暖白雾纱（与任务栏一致的清透感），alpha 0x98 ≈ 60% 不透明
GLASS_TINT = (246, 245, 242)
GLASS_ALPHA = 0x98                # 0x00–0xFF；在深色应用上要保证深墨字仍读得清

# 玻璃球：逻辑框 100×100。HUD 左侧的大球固定输出 ORB_PX（140）见方，不随 HUD 缩放。
# v6 起紧凑悬浮球有自己一套紧贴球体的小帧（COMPACT_ORB_PX=100），不再复用这一套 140px 大球帧。
ORB_BASE = 100
ORB_CX = 50.0
ORB_CY = 41.0
ORB_RADIUS = 37.0
ORB_PX = 140
ORB_FRAMES = 24
ORB_POS = (32, 70)                # v7: HUD 球帧的物理像素位置，外圈柔光与标题错开
# 悬浮球（v6）：专用紧贴球体的小玻璃卡，不再复用 140px HUD 球帧；四周只留 5–6px。
COMPACT_ORB_PX = 100               # 超采样后输出的球帧边长（px），球径约 94px
COMPACT_ORB_RADIUS_RATIO = 0.47   # 相对帧边长；球内切留 3px 抗锯齿余量
COMPACT_W, COMPACT_H = 104, 128   # 悬浮窗物理尺寸：球帧 100 + 左右各 2；下方放状态字
COMPACT_ORB_TOP = 2                # 球帧顶部偏移
COMPACT_LABEL_CY = 115             # 状态字墨迹中心 y

KEY = (1, 2, 3)
KEY_HEX = "#010203"
FONT_FAMILY = "Noto Sans SC"
FONT_DISPLAY = "Bahnschrift"

# v7 的顶栏是四个文字胶囊，功能一眼可见，不再把“用量”藏在右键菜单里。
# 用量胶囊比别的宽：要装得下「用量 999.9M」这样的中文标签 + 数字（三档缩放都不截断）。
TRANSCRIPT_BOX = (200, 20, 244, 46)      # 记录（26 宽文字 + 左右各 9）
TOKEN_BOX = (248, 20, 340, 46)           # 用量 42.2M（75 宽文字 + 左右各 8.5）
TOP_PILL = (344, 20, 398, 46)            # 悬浮球（39 宽文字 + 左右各 7.7）
HIDE_BOX = (402, 20, 444, 46)            # 隐藏到托盘（26 宽文字 + 左右各 8）
# 对话卡片：独立的静读层；顶边固定在这里，底边随正文行数伸缩（见 ui_layout.reply_card_rect）。
# 这里保留「三行正文」时的最大卡片矩形，作为静态图与测试的默认值。
REPLY_CARD = (22, 176, 446, 307.7)
COPY_BOX = (302, 181, 369, 206)          # 复制最近一次完整回复
TYPE_BOX = (374, 181, 438, 206)          # 打开键盘提问
HERO_ORB_BOX = (28, 80, 160, 188)        # 点大球也能开始/停止，空白处照旧可拖
BTN_SPEAK = (22, 322, 166, 354)    # 主按钮
BTN_WAKE = (176, 322, 288, 354)    # 唤醒开关
BTN_VOICE = (298, 322, 446, 354)   # 声线/人格切换
VOICE_CHEVRON = ((426.5, 333.5), (431.5, 338.5), (436.5, 333.5))

# 悬浮球底部状态胶囊（逻辑坐标，位于球的下方，和球之间留 3.5 逻辑像素的玻璃缝）
CAPSULE_BOX = (14.0, 81.5, 86.0, 97.0)
CAPSULE_RADIUS = 7.75

STATES = ("standby", "listening", "thinking", "speaking", "confirm", "paused", "error")

INK = (29, 29, 31)
MUTED = (134, 134, 139)
PEARL = (252, 250, 247)
GLASS_TINT_HEX = "#%02X%02X%02X" % GLASS_TINT

_STATE_ENERGY = {
    "standby": 0.48,
    "listening": 0.90,
    "thinking": 0.72,
    "speaking": 1.0,
    "confirm": 0.62,
    "paused": 0.14,
    "error": 0.55,
}


def normalize_hud_scale(value) -> float:
    """把配置/菜单里的缩放值收敛到 HUD_SCALES 里的一档；认不出就用默认档。"""
    try:
        v = float(value)
    except (TypeError, ValueError):
        return HUD_SCALE
    for scale, _label in HUD_SCALES:
        if abs(v - scale) < 0.051:
            return scale
    return HUD_SCALE


def hud_size(scale=None) -> Tuple[int, int]:
    s = normalize_hud_scale(scale if scale is not None else HUD_SCALE)
    return int(round(BASE_W * s)), int(round(BASE_H * s))


# ---------------------------------------------------------------------------
# small helpers
# ---------------------------------------------------------------------------
def _mix(a, b, t):
    return tuple(int(round(a[i] + (b[i] - a[i]) * t)) for i in range(3))


@lru_cache(maxsize=32)
def _load_font(face: str, px: int) -> ImageFont.FreeTypeFont:
    fonts = Path("C:/Windows/Fonts")
    table = {
        "bold": fonts / "msyhbd.ttc",
        "regular": fonts / "msyh.ttc",
        "light": fonts / "msyhl.ttc",
        "display": fonts / "bahnschrift.ttf",
        "display_bold": fonts / "bahnschrift.ttf",
        "latin": fonts / "segoeuib.ttf",
    }
    path = table.get(face, fonts / "msyh.ttc")
    if not path.exists():
        path = fonts / "segoeui.ttf"
    try:
        font = ImageFont.truetype(str(path), max(1, int(px)))
    except Exception:
        font = ImageFont.load_default()
        return font
    if face == "display_bold":
        for name in ("Bold", "SemiBold", "Semibold"):
            try:
                font.set_variation_by_name(name)
                break
            except Exception:
                continue
    return font


def _tracked_width(draw: ImageDraw.ImageDraw, text: str, font, tracking: float) -> float:
    if not text:
        return 0.0
    widths = [draw.textlength(ch, font=font) for ch in text]
    return float(sum(widths) + tracking * (len(text) - 1))


def _draw_tracked(draw, x: float, baseline: float, text: str, font, fill, tracking: float):
    for ch in text:
        draw.text((x, baseline), ch, font=font, fill=fill, anchor="ls")
        x += draw.textlength(ch, font=font) + tracking
    return x


def _write_marker(path: Path, value: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")


# ---------------------------------------------------------------------------
# Glass orb
# ---------------------------------------------------------------------------
def _desat(c: np.ndarray, amount: float = 0.5) -> np.ndarray:
    lum = float(c[0] * 0.299 + c[1] * 0.587 + c[2] * 0.114)
    gray = np.array([lum, lum, lum], dtype=np.float32)
    return gray + (c - gray) * (1.0 - amount)


def _lerp(a, b, t):
    return a + (b - a) * t


def _smooth(lo: float, hi: float, x):
    t = np.clip((x - lo) / (hi - lo), 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def orb_array(persona: str = "miku", state: str = "standby", phase: float = 0.0,
              compact: bool = False) -> np.ndarray:
    """Render one frame as uint8 RGB array. 不依赖 Tk。

    两种形态都是 KEY 透明底：球外一律 KEY（玻璃透出来），球内是不透明的玻璃球。
    HUD 帧为 ORB_PX（140）见方、球居中偏上；compact 帧为 COMPACT_ORB_PX（100）见方，
    球体半径 47% 几乎贴满卡片，下面给悬浮球的 16px 状态字让位。
    """
    from personas import get_persona

    p = get_persona(persona)
    c0 = np.array(p.palette[0], dtype=np.float32) / 255.0
    c1 = np.array(p.palette[1], dtype=np.float32) / 255.0
    c2 = np.array(p.palette[2], dtype=np.float32) / 255.0
    energy = _STATE_ENERGY.get(state, 0.6)
    white = np.ones(3, dtype=np.float32)

    if state == "paused":
        c0, c1, c2 = _desat(c0, 0.55), _desat(c1, 0.45), _desat(c2, 0.45)
    elif state == "error":
        coral = np.array([0.98, 0.52, 0.44], dtype=np.float32)
        c0 = _lerp(c0, coral, 0.58)
        c1 = _lerp(c1, coral, 0.34)
        c2 = _lerp(c2, coral, 0.22)

    out_px = COMPACT_ORB_PX if compact else ORB_PX
    hi = out_px * 2                 # 先在 2 倍超采样上算，再 LANCZOS 缩到输出尺寸
    if compact:
        # 专用小球：缩小空白，不改变玻璃球的高光/呼吸算法。
        cx, cy, R = hi / 2.0, hi / 2.0, hi * COMPACT_ORB_RADIUS_RATIO
    else:
        scale = hi / float(ORB_BASE)
        cx, cy, R = ORB_CX * scale, ORB_CY * scale, ORB_RADIUS * scale
    yy, xx = np.mgrid[0:hi, 0:hi].astype(np.float32)
    dx = (xx + 0.5 - cx) / R
    dy = (yy + 0.5 - cy) / R
    rr = np.sqrt(dx * dx + dy * dy)
    theta = 2.0 * math.pi * phase

    inner = c1 * 0.60 + white * 0.40
    fill = _lerp(inner, c0, (_smooth(0.18, 1.05, rr) * 0.74)[..., None])
    # gentle bottom shading for volume
    fill = fill * (1.0 - 0.10 * _smooth(0.3, 1.0, rr)[..., None] * np.clip(dy, 0.0, 1.0)[..., None])

    # drifting aurora blobs
    bx, by = 0.34 * math.cos(theta), 0.26 * math.sin(theta)
    b1 = np.exp(-(((dx - bx) / 0.46) ** 2 + ((dy - by) / 0.42) ** 2))
    bx2, by2 = -0.32 * math.cos(theta + 0.7), -0.28 * math.sin(theta + 0.7)
    b2 = np.exp(-(((dx - bx2) / 0.50) ** 2 + ((dy - by2) / 0.46) ** 2))
    bx3, by3 = 0.26 * math.cos(2.0 * theta + 0.4), -0.30 * math.sin(2.0 * theta + 0.4)
    b3 = np.exp(-(((dx - bx3) / 0.25) ** 2 + ((dy - by3) / 0.23) ** 2))
    fill = _lerp(fill, c2, (0.50 * b1 * energy)[..., None])
    fill = _lerp(fill, c0, (0.36 * b2 * energy)[..., None])
    fill = _lerp(fill, white, (0.38 * b3 * energy)[..., None])

    # state-specific light inside the glass
    if state in ("listening", "speaking"):
        cycles = 2.0 if state == "speaking" else 1.0
        wave = np.sin(rr * 9.0 - theta * cycles)
        env = np.exp(-(((rr - 0.62) / 0.30) ** 2)) * np.clip(0.55 + 0.45 * dy, 0.0, 1.0)
        fill = _lerp(fill, white, (0.20 * energy * (0.5 + 0.5 * wave) * env)[..., None])
    elif state == "thinking":
        pos = dx * 0.72 + dy * 0.69
        band = np.exp(-((pos - 0.42 * math.sin(theta)) / 0.20) ** 2)
        fill = _lerp(fill, white, (0.40 * band)[..., None])
        pos2 = -dx * 0.52 + dy * 0.85
        band2 = np.exp(-((pos2 - 0.30 * math.sin(theta + 1.3)) / 0.13) ** 2)
        fill = _lerp(fill, c2, (0.32 * band2)[..., None])
    elif state == "confirm":
        ring = np.exp(-((rr - (0.55 + 0.12 * math.sin(theta))) / 0.06) ** 2)
        fill = _lerp(fill, white, (0.22 * ring * (0.6 + 0.4 * energy))[..., None])
    elif state == "error":
        pulse = 0.5 + 0.5 * math.cos(theta)
        rim_err = np.exp(-((rr - 0.90) / 0.10) ** 2) * pulse
        fill = _lerp(fill, c0, (0.30 * rim_err)[..., None])

    # glass highlights: large soft reflection + small crisp glint + lower arc
    hl = np.exp(-(((dx + 0.36) / 0.40) ** 2 + ((dy + 0.44) / 0.27) ** 2))
    fill = _lerp(fill, white, (0.66 * hl)[..., None])
    hl2 = np.exp(-(((dx + 0.10) / 0.11) ** 2 + ((dy + 0.62) / 0.055) ** 2))
    fill = _lerp(fill, white, (0.55 * hl2)[..., None])
    arc = np.exp(-((rr - 0.86) / 0.045) ** 2) * _smooth(0.1, 0.6, dx * 0.5 + dy * 0.8)
    fill = _lerp(fill, white, (0.35 * arc)[..., None])

    # rim light and dark refraction at the edge
    rim = np.exp(-((rr - 0.965) / 0.028) ** 2)
    rim_light = np.clip(0.25 + 0.75 * np.clip(-(dx * 0.45 + dy * 0.75), 0.0, 1.0), 0.0, 1.0)
    fill = _lerp(fill, white, np.clip(rim * rim_light * 0.70, 0.0, 1.0)[..., None])
    edge_dark = _smooth(0.86, 1.0, rr) * np.clip(dx * 0.45 + dy * 0.65, 0.0, 1.0)
    fill = np.clip(fill * (1.0 - 0.20 * edge_dark)[..., None], 0.0, 1.0)

    alpha = np.clip((1.0 - rr) * R / 1.4 + 0.5, 0.0, 1.0)
    alpha3 = alpha[..., None]

    # Tk 的透明键只认「是 / 不是 KEY」：先把半透明边缘与暖白混合，再缩到输出尺寸，
    # 最后按 alpha>=0.5 硬切出球体轮廓——球外一律 KEY，玻璃从那里透出来。
    light = np.array(GLASS_TINT, dtype=np.float32) / 255.0
    out = light[None, None, :] * (1.0 - alpha3) + fill * alpha3
    rgb = (np.clip(out, 0.0, 1.0) * 255.0).round().astype(np.uint8)
    rgb_img = Image.fromarray(rgb, "RGB").resize((out_px, out_px), Image.LANCZOS)
    a_img = Image.fromarray((alpha * 255.0).round().astype(np.uint8), "L").resize((out_px, out_px), Image.LANCZOS)
    arr = np.array(rgb_img)
    arr[np.array(a_img) < 128] = np.array(KEY, dtype=np.uint8)
    return arr


def orb_frame(persona: str = "miku", state: str = "standby", frame: int = 0,
              frames: int = ORB_FRAMES, compact: bool = False) -> Image.Image:
    """Return one orb animation frame (RGB, KEY-transparent; 100px compact / 140px HUD)."""
    phase = (frame % max(1, frames)) / float(max(1, frames))
    arr = orb_array(persona, state, phase, compact)
    return Image.fromarray(arr, "RGB")


def orb_frame_rgba(persona: str = "miku", state: str = "standby", frame: int = 0,
                   frames: int = ORB_FRAMES, compact: bool = False) -> Image.Image:
    """v7: Tk canvas frame with a real alpha channel (KEY pixels become fully transparent).

    Drawing the RGB frame directly on the canvas showed its KEY background as a grey
    rectangle over the shell on Windows Tk; only pixels outside the sphere are cleared.
    """
    phase = (frame % max(1, frames)) / float(max(1, frames))
    arr = orb_array(persona, state, phase, compact)
    key = np.array(KEY, dtype=np.uint8)
    mask = np.all(arr == key, axis=2)
    rgba = np.empty(arr.shape[:2] + (4,), dtype=np.uint8)
    rgba[..., :3] = arr
    rgba[mask, :3] = 0
    rgba[..., 3] = np.where(mask, 0, 255).astype(np.uint8)
    return Image.fromarray(rgba, "RGBA")


def make_orb(canvas: int, radius: int, ss: int = 2) -> Image.Image:
    """Compatibility helper: a keyed orb resized for docs / icons."""
    frame = orb_frame("miku", "standby", 0, 1, True)
    return frame.resize((int(canvas), int(canvas)), Image.LANCZOS)


# ---------------------------------------------------------------------------
# Icon
# ---------------------------------------------------------------------------
def _build_icon(size: int = 256) -> Image.Image:
    ss = 2
    s = size * ss
    yy, xx = np.mgrid[0:s, 0:s].astype(np.float32)
    u = xx / s
    v = yy / s
    top = np.array([40, 40, 45], dtype=np.float32)
    bottom = np.array([17, 17, 20], dtype=np.float32)
    grad = (v * 0.9 + u * 0.1)[..., None]
    arr = top + (bottom - top) * grad
    # mint glow top-left + lilac glow bottom-right
    for (gx, gy, color, strength) in (
        (0.12, 0.08, (120, 232, 214), 0.34),
        (0.92, 0.95, (166, 150, 246), 0.34),
        (0.86, 0.10, (255, 196, 224), 0.16),
    ):
        g = strength * np.exp(-(((u - gx) / 0.55) ** 2 + ((v - gy) / 0.55) ** 2))
        col = np.array(color, dtype=np.float32)
        arr = arr * (1.0 - g[..., None]) + col * g[..., None]
    img = Image.fromarray(np.clip(arr, 0, 255).astype(np.uint8), "RGB").convert("RGBA")
    mask = Image.new("L", (s, s), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, s - 1, s - 1], radius=int(round(s * 0.225)), fill=255)
    img.putalpha(mask)
    draw = ImageDraw.Draw(img)
    font = _load_font("display_bold", int(s * 0.60))
    draw.text((s * 0.5, s * 0.53), "N", font=font, fill=(255, 255, 255, 250), anchor="mm")
    # small mint accent dot
    r = s * 0.034
    draw.ellipse([s * 0.735 - r, s * 0.70 - r, s * 0.735 + r, s * 0.70 + r], fill=(112, 232, 214, 255))
    return img.resize((size, size), Image.LANCZOS)


def build_icon_files(force: bool = False) -> Path:
    ASSETS.mkdir(parents=True, exist_ok=True)
    icon_png = ASSETS / "icon.png"
    icon_ico = ASSETS / "icon.ico"
    marker = ASSETS / "icon_version.txt"
    current = (
        marker.exists()
        and marker.read_text(encoding="utf-8").strip() == ASSET_VERSION
        and icon_png.exists()
        and icon_ico.exists()
    )
    if current and not force:
        return icon_ico
    big = _build_icon(256)
    big.save(icon_png)
    big.save(icon_ico, format="ICO", sizes=[(16, 16), (24, 24), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])
    _write_marker(marker, ASSET_VERSION)
    return icon_ico


# ---------------------------------------------------------------------------
# Background (glass HUD, 562 x 437 at the default 1.2 scale) — only opaque ink pieces, the rest is KEY
# ---------------------------------------------------------------------------
def build_background(force: bool = False, scale=None) -> Tuple[Path, int]:
    ASSETS.mkdir(parents=True, exist_ok=True)
    bg_path = ASSETS / "bg.png"
    style = ASSETS / "bg_style.txt"
    dims = ASSETS / "bg_dimensions.txt"
    out_w, out_h = hud_size(scale)
    try:
        saved_style = style.read_text(encoding="utf-8").strip()
        saved_width = int(dims.read_text(encoding="utf-8").strip())
    except Exception:
        saved_style, saved_width = "", 0
    if not force and bg_path.exists() and saved_style == ASSET_VERSION and saved_width == out_w:
        with Image.open(bg_path) as probe:
            if probe.size == (out_w, out_h):
                return bg_path, out_w

    SS = 3
    w, h = BASE_W * SS, BASE_H * SS

    def px(v):
        return v * SS

    def box(b):
        return [px(b[0]), px(b[1]), px(b[2]), px(b[3])]

    img = Image.new("RGBA", (w, h), (0, 0, 0, 0))

    def shapes(fn):
        nonlocal img
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        fn(ImageDraw.Draw(layer))
        img = Image.alpha_composite(img, layer)

    # --- 极细的玻璃描边：让“悬浮球 / 最小化 / 暂停唤醒 / 声音”仍看得出是按钮 ----
    stroke = (29, 29, 31, 44)
    shapes(lambda d: (
        d.rounded_rectangle(box(TOP_PILL), radius=px(13), outline=stroke, width=max(1, int(px(1.0)))),
        d.rounded_rectangle(box(TRANSCRIPT_BOX), radius=px(13), outline=stroke, width=max(1, int(px(1.0)))),
        d.rounded_rectangle(box(HIDE_BOX), radius=px(12), outline=stroke, width=max(1, int(px(1.0)))),
        d.rounded_rectangle(box(BTN_WAKE), radius=px(16), outline=stroke, width=max(1, int(px(1.0)))),
        d.rounded_rectangle(box(BTN_VOICE), radius=px(16), outline=stroke, width=max(1, int(px(1.0)))),
    ))

    # 发丝线：“你”与回复之间
    shapes(lambda d: d.rounded_rectangle(
        [px(36), px(183.4), px(432), px(184.2)], radius=px(0.4), fill=(29, 29, 31, 30)))

    # --- brand header（深墨徽标 + NEXA 字标 + 小字）---------------------------
    LOGO = (22, 18, 50, 46)

    def draw_brand(d: ImageDraw.ImageDraw):
        d.rounded_rectangle(box(LOGO), radius=px(9), fill=INK + (255,))
        f_logo = _load_font("display_bold", int(px(17)))
        d.text((px(36), px(32.6)), "N", font=f_logo, fill=(255, 255, 255, 255), anchor="mm")
        f_brand = _load_font("display_bold", int(px(21.5)))
        tracking = px(1.25)
        end_x = _draw_tracked(d, px(58), px(38.2), "NEXA", f_brand, INK + (255,), tracking)
        # thin divider
        dx0 = end_x + px(8)
        d.rounded_rectangle([dx0, px(22.5), dx0 + px(1.0), px(40.5)], radius=px(0.5), fill=(29, 29, 31, 60))
        f_small = _load_font("display_bold", int(px(6.3)))
        tx = dx0 + px(8)
        _draw_tracked(d, tx, px(30.0), "DESKTOP", f_small, (84, 84, 90, 255), px(1.55))
        _draw_tracked(d, tx, px(39.6), "COMPANION", f_small, (84, 84, 90, 255), px(1.55))

    shapes(draw_brand)

    # --- 深色实心主按钮 + 声音箭头 + 减号 ------------------------------------
    shapes(lambda d: (
        d.rounded_rectangle(box(BTN_SPEAK), radius=px(16), fill=INK + (255,)),
        d.line([(px(x), px(y)) for (x, y) in VOICE_CHEVRON], fill=(29, 29, 31, 225),
               width=max(1, int(px(1.7))), joint="curve"),
        d.rounded_rectangle([px(429.6), px(31.3), px(440.4), px(32.7)], radius=px(0.7), fill=(29, 29, 31, 225)),
    ))

    # --- 合成：把 RGBA 的 alpha 合到暖白雾纱上；完全透明处写成 KEY --------------
    final = img.resize((out_w, out_h), Image.LANCZOS)
    arr = np.array(final).astype(np.float32)
    a = arr[..., 3:4] / 255.0
    tint = np.array(GLASS_TINT, dtype=np.float32)[None, None, :]
    comp = np.round(arr[..., :3] * a + tint * (1.0 - a)).clip(0, 255).astype(np.uint8)
    comp[arr[..., 3] < 8] = np.array(KEY, dtype=np.uint8)
    out = Image.fromarray(comp, "RGB")
    out.save(bg_path)
    _write_marker(dims, str(out_w))
    _write_marker(style, ASSET_VERSION)
    return bg_path, out_w


# ---------------------------------------------------------------------------
# Orb asset (miku standby, KEY-transparent) — the window's first paint
# ---------------------------------------------------------------------------
def build_orb_asset(force: bool = False) -> Path:
    ASSETS.mkdir(parents=True, exist_ok=True)
    orb_path = ASSETS / "orb.png"
    marker = ASSETS / "orb_style.txt"
    current = marker.exists() and marker.read_text(encoding="utf-8").strip() == ORB_VERSION and orb_path.exists()
    if current and not force:
        with Image.open(orb_path) as probe:
            if probe.size == (ORB_PX, ORB_PX):
                return orb_path
    frame = orb_frame("miku", "standby", 0, ORB_FRAMES, compact=False)   # orb.png 是 HUD 首帧，140px
    frame.save(orb_path)
    _write_marker(marker, ORB_VERSION)
    return orb_path


def ensure_assets(scale=None) -> Tuple[Path, int, Path, Path]:
    ico = build_icon_files()
    bg, width = build_background(scale=scale)
    orb = build_orb_asset()
    return bg, width, ico, orb


if __name__ == "__main__":
    import time

    t0 = time.time()
    print(ensure_assets())
    print("built in %.2fs" % (time.time() - t0))
