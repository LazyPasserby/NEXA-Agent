# -*- coding: utf-8 -*-
"""NEXA Studio 界面（v6 玻璃版）：整窗 DWM 亚克力雾纱 HUD（默认 562×437，可切三档大小，可拖动并记住位置），
加一颗会呼吸的紧贴玻璃球悬浮窗（104×128，可拖动并记住位置）。文字由独立透明分层窗绘制（ui_text.py，Noto Sans SC 抗锯齿）。

视觉窗口（root）用 KEY 色抠出亚克力区域：KEY 像素既透明，又能被 DWM 模糊成玻璃。
但 -transparentcolor 的 KEY 像素点击会穿透，所以鼠标事件全部交给一个同位置、
几乎全透明（alpha 0.01）的输入窗 self._input，再由回调驱动界面；鼠标悬停空白处显示四向移动光标，可拖动面板。
文字不画在 Tk Canvas 上（透明键色窗上的 Tk 中文无抗锯齿），而是画在一个同位置、不接收输入的分层文字浮层上。
窗口圆角不用 SetWindowRgn（实测它裁不动亚克力的模糊层），而用 DWM 原生圆角
（DWMWA_WINDOW_CORNER_PREFERENCE = DWMWCP_ROUND）：完整面板和悬浮球都是圆角玻璃卡片。
Controller 用的方法名保持不变。
"""
from __future__ import annotations

import ctypes
import logging
import math
import queue
import tkinter as tk
import tkinter.font as tkfont
from collections import OrderedDict
from ctypes import wintypes
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from PIL import Image, ImageTk

from config import save_config
from history_window import TranscriptWindow
from personas import DEFAULT_PERSONA, PERSONA_LABELS, PERSONA_ORDER, get_persona, label as persona_label, normalize_persona
from token_usage import TokenLedger
from token_window import TokenUsageWindow
from transcript import TranscriptStore
from ui_assets import (
    BASE_W, BTN_SPEAK, BTN_VOICE, BTN_WAKE, COMPACT_H, COMPACT_LABEL_CY, COMPACT_ORB_PX, COMPACT_ORB_TOP, COMPACT_W, FONT_FAMILY,
    GLASS_ALPHA, GLASS_TINT, HIDE_BOX, HUD_SCALES, INK, KEY_HEX,
    ORB_FRAMES, ORB_POS, ORB_PX, STATES, TOP_PILL, TRANSCRIPT_BOX, build_background,
    ensure_assets, normalize_hud_scale, orb_frame,
)
from ui_text import LayeredTextOverlay, TextSpec, render_text_layer

log = logging.getLogger("kurisu.ui")
INK_HEX = "#1D1D1F"
# 提示语气泡的最大排版宽度（逻辑像素，随 HUD 倍率缩放）。
# 只靠 Tk 自动换行会把句号/逗号甩到下一行开头，所以这里宽度略放宽，并在
# _wrap_hint 里优先在标点后换行。
HINT_WRAP_WIDTH = 238.0


class _AccentPolicy(ctypes.Structure):
    _fields_ = [("AccentState", ctypes.c_uint), ("AccentFlags", ctypes.c_uint),
                ("GradientColor", ctypes.c_uint), ("AnimationId", ctypes.c_uint)]


class _WindowCompositionAttributeData(ctypes.Structure):
    _fields_ = [("Attribute", ctypes.c_uint), ("Data", ctypes.c_void_p), ("SizeOfData", ctypes.c_size_t)]


_WIN32_TYPES_READY = False


def _win32():
    """user32 / dwmapi with explicit 64-bit-safe prototypes (handles are pointers)."""
    global _WIN32_TYPES_READY
    user32 = ctypes.windll.user32
    dwmapi = ctypes.windll.dwmapi
    if not _WIN32_TYPES_READY:
        user32.GetParent.restype = wintypes.HWND
        user32.GetParent.argtypes = [wintypes.HWND]
        user32.SetWindowCompositionAttribute.restype = wintypes.BOOL
        user32.SetWindowCompositionAttribute.argtypes = [wintypes.HWND, ctypes.POINTER(_WindowCompositionAttributeData)]
        user32.GetWindowLongW.restype = ctypes.c_long
        user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.SetWindowLongW.restype = ctypes.c_long
        user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
        user32.SetWindowPos.restype = wintypes.BOOL
        user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                        ctypes.c_int, ctypes.c_int, ctypes.c_uint]
        dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
        dwmapi.DwmSetWindowAttribute.argtypes = [wintypes.HWND, ctypes.c_uint, ctypes.c_void_p, ctypes.c_uint]
        _WIN32_TYPES_READY = True
    return user32, dwmapi

# HUD 右侧的大标题；紧凑成悬浮球时用 ORB_STATUS（更短）。
TITLES: Dict[str, str] = {
    "standby": "待命中",
    "listening": "聆听中",
    "thinking": "思考中",
    "speaking": "回答中",
    "confirm": "待确认",
    "paused": "已暂停",
    "error": "请检查",
}
ORB_STATUS: Dict[str, str] = {
    "standby": "待命中",
    "listening": "在聆听",
    "thinking": "思考中",
    "speaking": "回答中",
    "confirm": "待确认",
    "paused": "已暂停",
    "error": "请检查",
}

# 每种状态走完 24 帧的节奏：静息慢、说话/聆听快、暂停几乎定格。
STATE_STRIDE: Dict[str, int] = {
    "standby": 2,
    "listening": 1,
    "thinking": 1,
    "speaking": 1,
    "confirm": 2,
    "paused": 4,
    "error": 2,
}

# 提示语跟着人格的口吻走，但都控制在两行内。
HINTS: Dict[str, Dict[str, str]] = {
    "miku": {
        "standby": "叫一声“初音未来”，我随时来搭把手。",
        "listening": "你说，我听着呢。想到什么就说什么。",
        "thinking": "让我转一转脑筋，马上就好。",
        "speaking": "我把想到的说给你听。",
        "confirm": "这件事等你点头：说“确认”，或者“取消”。",
        "paused": "先歇一会儿。想聊了，就点“恢复唤醒”。",
        "error": "刚才出了点小状况，检查一下再叫我。",
    },
    "luotianyi": {
        "standby": "叫一声“洛天依”，我在这儿陪你。",
        "listening": "慢慢说，我在听。",
        "thinking": "稍等片刻，我理一理思路。",
        "speaking": "我慢慢说，你听着就好。",
        "confirm": "想再和你确认一下：说“确认”，或者“取消”。",
        "paused": "我先安静一会儿。想聊了，点“恢复唤醒”叫我。",
        "error": "好像有点小问题，检查一下再叫我，好吗？",
    },
    "maohe": {
        "standby": "叫一声“猫河”，我在。",
        "listening": "你说，我听着。",
        "thinking": "稍等，我想一下。",
        "speaking": "我说给你听。",
        "confirm": "这件事等你点头：说“确认”，或者“取消”。",
        "paused": "我先歇一会儿。想聊了，就点“恢复唤醒”。",
        "error": "出了点小岔子，检查一下，再叫我一次。",
    },
}


def _hex(rgb) -> str:
    return "#%02X%02X%02X" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


class AssistantUI:
    """Tk 无边框窗口：默认 562×437 的整窗亚克力面板（右键可切标准/大号，可拖动并记住位置） / 104×128 的紧贴玻璃球悬浮球（可拖动并记住位置）。底图与玻璃动画由 Tk Canvas 承载，文字由独立透明分层窗绘制。"""

    FRAME_MS = 45
    MAX_FRAME_SETS = 6

    def __init__(
        self,
        cfg: dict,
        on_speak: Optional[Callable[[str], None]] = None,
        on_toggle_wake: Optional[Callable[[], None]] = None,
        on_hide: Optional[Callable[[], None]] = None,
        on_voice: Optional[Callable[[str], None]] = None,
        on_quit: Optional[Callable[[], None]] = None,
        transcript_store: Optional[TranscriptStore] = None,
        token_ledger: Optional[TokenLedger] = None,
    ):
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            pass

        self.cfg = cfg
        self._closing = False
        self._tick = 0
        self._frame_index = 0
        self._frame_sets: "OrderedDict[Tuple[str, str, bool], List[ImageTk.PhotoImage]]" = OrderedDict()
        self._shown_key: Optional[Tuple[str, str, bool]] = None
        self._shown_frame = -1
        self._uiq: "queue.Queue" = queue.Queue()
        self._cursor = ""
        self._pointer: Tuple[float, float] = (0.0, 0.0)
        self._drag = None
        self._text_specs: Dict[str, TextSpec] = {}
        self._text_overlay: Optional[LayeredTextOverlay] = None
        self._history_win: Optional[TranscriptWindow] = None
        self._history_restore = False
        self._transcript_store = transcript_store or TranscriptStore(Path(__file__).resolve().parent / "data" / "transcript.json")
        self._token_ledger = token_ledger if token_ledger is not None else TokenLedger()
        self._token_win: Optional[TokenUsageWindow] = None
        self._token_restore = False

        ui_cfg = cfg.get("ui") if isinstance(cfg.get("ui"), dict) else {}
        self.hud_scale = normalize_hud_scale(ui_cfg.get("hud_scale"))
        bg_path, width, _ico, _orb = ensure_assets(scale=self.hud_scale)
        with Image.open(bg_path) as im:
            self.W, self.H = im.size
        self.s = self.W / float(BASE_W)
        # 悬浮球是自己的一套紧贴球体的小尺寸（100px 球帧/104×128 窗口）；HUD 里的大球仍用 ORB_PX=140。
        self.orb_px = COMPACT_ORB_PX
        self.orb_w, self.orb_h = COMPACT_W, COMPACT_H

        self.persona = normalize_persona(cfg.get("active_voice")) or DEFAULT_PERSONA
        self._wake_enabled = bool(cfg.get("wake_enabled", True))
        self._state = "standby" if self._wake_enabled else "paused"
        self._last_user = None
        self._reply_text = ""

        self.on_speak = on_speak or (lambda cmd: None)
        self.on_toggle_wake = on_toggle_wake or (lambda: None)
        self.on_hide = on_hide or (lambda: None)
        self.on_voice = on_voice
        self.on_quit = on_quit

        self.compact = bool(ui_cfg.get("compact_mode", True))
        self.visible = True
        hx, hy = ui_cfg.get("hud_x"), ui_cfg.get("hud_y")
        if isinstance(hx, (int, float)) and isinstance(hy, (int, float)):
            self._hud_pos: Optional[Tuple[int, int]] = (int(hx), int(hy))
        else:
            self._hud_pos = None
        ox, oy = ui_cfg.get("orb_x"), ui_cfg.get("orb_y")
        if isinstance(ox, (int, float)) and isinstance(oy, (int, float)):
            ox, oy = int(ox), int(oy)
        else:
            ox, oy = self._default_orb_position()
        self.orb_x, self.orb_y = self._clamp_orb(ox, oy)

        self.root = tk.Tk()
        self.root.title("NEXA Agent")
        self.root.overrideredirect(True)
        self.root.configure(bg=KEY_HEX)
        try:
            self.root.attributes("-transparentcolor", KEY_HEX)
            self.root.attributes("-topmost", bool(ui_cfg.get("always_on_top", True)))
        except tk.TclError:
            log.debug("Window attributes not supported", exc_info=True)
        self.root.resizable(False, False)

        self.canvas = tk.Canvas(self.root, width=self.W, height=self.H, bg=KEY_HEX, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)

        self.bg_photo = tk.PhotoImage(master=self.root, file=str(bg_path))
        # 图像层级：背景 -> 玻璃球 -> 文案（后建的在上层）
        self.bg_id = self.canvas.create_image(0, 0, anchor="nw", image=self.bg_photo, tags=("hud_bg",))
        self.orb_img_id = self.canvas.create_image(0, 0, anchor="nw", tags=("orb",))

        self._make_fonts()
        self._make_texts()
        self._make_menu()
        self._make_input_layer(ui_cfg)
        self._init_text_overlay()
        self._wire()

        self.set_last_user(None)
        self._reply_text = get_persona(self.persona).line("hello", "嗨，我在。")
        self.set_reply(self._reply_text)
        self._apply_persona_visual()
        self._apply_compact_visual(persist=False)

        self.root.after(120, self._apply_noactivate)
        self.root.after(20, self._drain)
        self.root.after(self.FRAME_MS, self._animate)

    # ------------------------------------------------------------------ fonts / items
    def _font(self, px: float, weight: str = "normal") -> tkfont.Font:
        return tkfont.Font(root=self.root, family=FONT_FAMILY, size=-max(1, int(round(px * self.s))), weight=weight)

    def _make_fonts(self) -> None:
        # 字号为逻辑像素，乘 HUD 倍率；tkfont 用于测量/换行与原生菜单，
        # 画布上的文字改由 ui_text 的 FreeType 图层渲染（像素级抗锯齿）。
        self.f_pill = self._font(12.0, "bold")
        self.f_eyebrow = self._font(12.0, "bold")
        self.f_title = self._font(40, "bold")
        self.f_hint = self._font(15.5)
        self.f_tag = self._font(13.0)
        self.f_tag_bold = self._font(13.0, "bold")
        self.f_user = self._font(15.5)
        self.f_reply = self._font(17.0)
        self.f_btn = self._font(15.0, "bold")
        self.f_smallbtn = self._font(14.0, "bold")
        self.f_voice = self._font(15.0, "bold")
        # 悬浮球是固定 100px 的专用小球，下面状态字固定 16px，不跟 HUD 缩放乘。
        self.f_orb = tkfont.Font(root=self.root, family=FONT_FAMILY, size=-16, weight="bold")
        self.f_menu = self._font(13.5)

    def _text(self, lx: float, ly: float, text: str, font: tkfont.Font, fill, anchor: str = "nw", width: Optional[int] = None, tags=("ui",), physical: bool = False) -> str:
        """登记一项文字（不直接画在 Canvas 上）：_redraw_text_overlay 统一用 FreeType 重绘。"""
        if isinstance(fill, (tuple, list)):
            fill = _hex(fill)
        px = max(1, abs(int(float(font.cget("size")))))
        weight = "bold" if str(font.actual("weight")).lower() == "bold" else "normal"
        key = "text%d" % len(self._text_specs)
        x, y = (lx, ly) if physical else (lx * self.s, ly * self.s)
        self._text_specs[key] = TextSpec(str(text), int(round(x)), int(round(y)), px, weight, str(fill), anchor)
        return key

    def _set_text(self, key: str, text=None, fill=None, redraw: bool = True) -> None:
        spec = self._text_specs.get(key)
        if spec is None:
            return
        changed = False
        if text is not None and str(text) != spec.text:
            spec.text = str(text)
            changed = True
        if fill is not None:
            fill_hex = _hex(fill) if isinstance(fill, (tuple, list)) else str(fill)
            if fill_hex != spec.fill:
                spec.fill = fill_hex
                changed = True
        if changed and redraw:
            self._redraw_text_overlay()

    def _init_text_overlay(self) -> None:
        try:
            self._text_overlay = LayeredTextOverlay(self._window_hwnd(self.root))
        except Exception:
            self._text_overlay = None
            log.exception("Could not create the antialiased text layer")

    def _redraw_text_overlay(self) -> None:
        """把所有文字重新合成到透明层（状态变化/换人格/切换形态时调用）。"""
        ov = self._text_overlay
        if ov is None:
            return
        try:
            if self._closing or not self.visible or not self._text_specs:
                ov.hide()
                return
            w, h = (self.orb_w, self.orb_h) if self.compact else (self.W, self.H)
            if self.compact:
                visible_specs = [self._text_specs[self.orb_label_id]]
            else:
                visible_specs = [spec for key, spec in self._text_specs.items() if key != self.orb_label_id]
            layer = render_text_layer(w, h, visible_specs)
            x, y = int(self.root.winfo_x()), int(self.root.winfo_y())
            if not ov.update(layer, x, y):
                return
            ov.show()
            ov.set_topmost(bool((self.cfg.get("ui") or {}).get("always_on_top", True)))
            ov.place_below(self._window_hwnd(self._input))
        except Exception:
            log.exception("Could not redraw the text layer")

    def _make_texts(self) -> None:
        self._text_specs = {}
        p = get_persona(self.persona)
        ink = self._accent_ink(p)
        self.pill_id = self._text((TOP_PILL[0] + TOP_PILL[2]) / 2.0, (TOP_PILL[1] + TOP_PILL[3]) / 2.0, "悬浮球", self.f_pill, "#3A3A3C", anchor="center")
        self.history_id = self._text((TRANSCRIPT_BOX[0] + TRANSCRIPT_BOX[2]) / 2.0, (TRANSCRIPT_BOX[1] + TRANSCRIPT_BOX[3]) / 2.0, "记录", self.f_pill, "#3A3A3C", anchor="center")
        self.eyebrow_id = self._text(206, 60, p.eyebrow, self.f_eyebrow, ink)
        self.title_id = self._text(203, 77, TITLES["standby"], self.f_title, INK)
        self.hint_id = self._text(206, 134, "", self.f_hint, "#444448")
        self.user_label_id = self._text(36, 194, "你", self.f_tag, "#66666C")
        self.user_id = self._text(64, 191, "", self.f_user, "#2F2F33")
        self.reply_label_id = self._text(36, 216, p.name, self.f_tag_bold, ink)
        self.reply_id = self._text(36, 235, "", self.f_reply, INK)
        self.btn_speak_id = self._text((BTN_SPEAK[0] + BTN_SPEAK[2]) / 2.0, (BTN_SPEAK[1] + BTN_SPEAK[3]) / 2.0, "开始说话", self.f_btn, "#FFFFFF", anchor="center")
        self.btn_wake_id = self._text((BTN_WAKE[0] + BTN_WAKE[2]) / 2.0, (BTN_WAKE[1] + BTN_WAKE[3]) / 2.0, "暂停唤醒", self.f_smallbtn, INK, anchor="center")
        self.voice_id = self._text(368, (BTN_VOICE[1] + BTN_VOICE[3]) / 2.0, p.name, self.f_voice, INK, anchor="center")
        dcx, dcy, dr = 314.0 * self.s, 338.0 * self.s, 3.4 * self.s
        self.voice_dot_id = self.canvas.create_oval(int(round(dcx - dr)), int(round(dcy - dr)), int(round(dcx + dr)), int(round(dcy + dr)), fill=_hex(p.palette[0]), outline="", tags=("ui",))
        self.orb_label_id = self._text(COMPACT_W / 2.0, COMPACT_LABEL_CY, "", self.f_orb, INK_HEX, anchor="center", physical=True)

    def _make_menu(self) -> None:
        self.voice_var = tk.StringVar(master=self.root, value=self.persona)
        self.menu = tk.Menu(
            self.root, tearoff=0, bg="#FBF9F6", fg=INK_HEX,
            activebackground="#ECE7E0", activeforeground=INK_HEX,
            disabledforeground="#B0B0B5", bd=0, relief="flat", font=self.f_menu,
        )
        self.menu.add_command(label="开始说话", command=self._menu_speak)
        self.menu.add_command(label="暂停语音唤醒", command=self._menu_wake)
        self.menu.add_command(label="打开对话记录", command=self.open_history)
        self.menu.add_command(label="Token 用量", command=self.open_token_usage)
        self.menu.add_separator()
        for pid in PERSONA_ORDER:
            self.menu.add_radiobutton(label=PERSONA_LABELS[pid], variable=self.voice_var, value=pid, command=(lambda p=pid: self._menu_voice(p)))
        self.menu.add_separator()
        self.menu.add_command(label="切换到悬浮球", command=self.toggle_compact)
        self.compact_menu_index = self.menu.index("end")
        self.scale_var = tk.StringVar(master=self.root, value="%.1f" % self.hud_scale)
        self.scale_menu = tk.Menu(
            self.menu, tearoff=0, bg="#FBF9F6", fg=INK_HEX,
            activebackground="#ECE7E0", activeforeground=INK_HEX,
            disabledforeground="#B0B0B5", bd=0, relief="flat", font=self.f_menu,
        )
        for sc, label in HUD_SCALES:
            self.scale_menu.add_radiobutton(label=label, variable=self.scale_var, value="%.1f" % sc, command=(lambda v=sc: self.set_hud_scale(v)))
        self.menu.add_cascade(label="界面大小", menu=self.scale_menu)
        self.menu.add_command(label="隐藏到后台", command=self._menu_hide)
        self.menu.add_separator()
        self.menu.add_command(label="退出 NEXA", command=self._menu_quit)

    def _wire(self) -> None:
        self._input.bind("<ButtonPress-1>", self._on_press)
        self._input.bind("<B1-Motion>", self._on_drag)
        self._input.bind("<ButtonRelease-1>", self._on_release)
        self._input.bind("<Button-3>", self._on_right_click)
        self._input.bind("<Motion>", self._on_motion)
        self._input.bind("<Leave>", self._on_leave)

    def _make_input_layer(self, ui_cfg: dict) -> None:
        """叠在视觉窗正上方的隐形输入窗：同位置、同几何、alpha 0.01。

        视觉 root 用了 -transparentcolor，KEY 像素上的鼠标点击会被 Windows 交给
        下面的窗口；输入窗不是透明的（alpha 不能为 0，否则又会点穿），所以整个
        圆角玻璃卡片都能收到点击、悬停、拖拽与右键。圆角在 _apply_glass 里设置。
        """
        hit = tk.Toplevel(self.root)
        hit.withdraw()
        hit.overrideredirect(True)
        try:
            hit.configure(bg="#F6F5F2", bd=0, highlightthickness=0)
            hit.attributes("-topmost", bool(ui_cfg.get("always_on_top", True)))
            hit.attributes("-alpha", 0.01)
        except tk.TclError:
            log.debug("Input layer attributes not supported", exc_info=True)
        hit.withdraw()
        self._input = hit

    # ------------------------------------------------------------------ look & text
    @staticmethod
    def _accent_ink(p) -> str:
        h = str(p.accent or "").lstrip("#")
        try:
            ar, ag, ab = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
        except Exception:
            ar, ag, ab = INK
        t = 0.45
        r = int(round(ar * t + INK[0] * (1.0 - t)))
        g = int(round(ag * t + INK[1] * (1.0 - t)))
        b = int(round(ab * t + INK[2] * (1.0 - t)))
        return "#%02X%02X%02X" % (r, g, b)

    def _apply_persona_visual(self) -> None:
        p = get_persona(self.persona)
        ink = self._accent_ink(p)
        self._set_text(self.eyebrow_id, p.eyebrow, ink, redraw=False)
        self._set_text(self.reply_label_id, p.name, ink, redraw=False)
        self._set_text(self.voice_id, persona_label(self.persona), redraw=False)
        self.canvas.itemconfigure(self.voice_dot_id, fill=_hex(p.palette[0]))
        self._render_status()

    def _hint(self, p, st: str) -> str:
        return HINTS.get(p.id, HINTS[DEFAULT_PERSONA]).get(st, "")

    @staticmethod
    def _speak_label(st: str) -> str:
        if st == "listening":
            return "停止聆听"
        if st == "thinking":
            return "停止任务"
        if st in ("speaking", "confirm"):
            return "请稍等"
        return "开始说话"

    def _render_status(self) -> None:
        st = self._state if self._state in STATES else "standby"
        p = get_persona(self.persona)
        self._set_text(self.title_id, TITLES.get(st, TITLES["standby"]), redraw=False)
        self._set_text(self.hint_id, self._wrap_hint(self._hint(p, st), int(HINT_WRAP_WIDTH * self.s)), redraw=False)
        self._set_text(self.btn_speak_id, self._speak_label(st), redraw=False)
        self._set_text(self.btn_wake_id, "暂停唤醒" if self._wake_enabled else "恢复唤醒", redraw=False)
        self._set_text(self.orb_label_id, ORB_STATUS.get(st, ORB_STATUS["standby"]), redraw=False)
        self._redraw_text_overlay()

    def _elide(self, text: str, font: tkfont.Font, max_px: int) -> str:
        if font.measure(text) <= max_px:
            return text
        ell = "…"
        while text and font.measure(text + ell) > max_px:
            text = text[:-1]
        return text.rstrip() + ell

    def _wrap_reply(self, text: str, max_px: int, max_lines: int = 3) -> str:
        text = str(text or "").replace("**", "").replace(chr(96), "")
        text = " ".join(text.split())
        if not text:
            return ""
        no_line_start = "，。、；：！？）》」』】”’…,.!?;:)"
        no_line_end = "（《「『【“‘("
        lines: List[str] = []
        cur = ""
        i = 0
        n = len(text)
        truncated = False
        while i < n:
            ch = text[i]
            if not cur or self.f_reply.measure(cur + ch) <= max_px:
                cur += ch
                i += 1
            else:
                if ch in no_line_start:
                    # Let closing punctuation hang at the end of the line instead of
                    # starting the next one with "。" or "，".
                    cur += ch
                    i += 1
                    continue
                hold = ""
                if len(cur) > 1 and cur[-1] in no_line_end:
                    # Never leave an opening quote/bracket stranded at a line end.
                    hold, cur = cur[-1], cur[:-1]
                lines.append(cur)
                cur = ""
                if len(lines) >= max_lines:
                    truncated = True
                    break
                cur = hold
        if not truncated:
            if cur:
                lines.append(cur)
            if len(lines) > max_lines:
                truncated = True
                lines = lines[:max_lines]
        if truncated and lines:
            last = lines[-1]
            while last and self.f_reply.measure(last + "…") > max_px:
                last = last[:-1]
            lines[-1] = last + "…"
        return chr(10).join(lines)

    def _wrap_hint(self, text: str, max_px: int) -> str:
        """给提示语排版：优先在标点后换行；行首不放收尾标点，行尾不留开引号。"""
        text = " ".join(str(text or "").split())
        if not text or self.f_hint.measure(text) <= max_px:
            return text
        no_line_start = "，。、；：！？）》」』】”’…,.!?;:)"
        no_line_end = "（《「『【“‘("
        break_after = "，。；：！？、,.!?;:"
        # 先按标点切成小句（标点留在句尾），整句放不下时优先在小句边界断行，
        # 避免把“搭把手”“恢复”这类词从中间劈开。
        chunks: List[str] = []
        cur = ""
        i = 0
        while i < len(text):
            ch = text[i]
            i += 1
            cur += ch
            if ch in break_after:
                # 把紧跟在标点后的收尾引号/括号也留在这一句里。
                while i < len(text) and text[i] in "”’」』）》】)":
                    cur += text[i]
                    i += 1
                chunks.append(cur)
                cur = ""
        if cur:
            chunks.append(cur)
        lines: List[str] = []
        line = ""
        for chunk in chunks:
            if line and self.f_hint.measure(line + chunk) > max_px:
                lines.append(line)
                line = ""
            if self.f_hint.measure(chunk) <= max_px:
                line += chunk
                continue
            # 单个小句本身超宽（正常文案不会）：退回到逐字换行 + 避头尾。
            for ch in chunk:
                if not line or self.f_hint.measure(line + ch) <= max_px:
                    line += ch
                elif ch in no_line_start:
                    line += ch  # 让收尾标点悬挂在行尾，不落到下一行开头。
                else:
                    hold = ""
                    if len(line) > 1 and line[-1] in no_line_end:
                        hold, line = line[-1], line[:-1]
                    lines.append(line)
                    line = hold + ch
        if line:
            lines.append(line)
        return chr(10).join(lines)

    # ------------------------------------------------------------------ public API
    def set_last_user(self, text) -> None:
        self._last_user = text
        if text:
            clean = " ".join(str(text).split())
            self._set_text(self.user_id, self._elide(clean, self.f_user, int(368 * self.s)), "#2F2F33")
        else:
            self._set_text(self.user_id, "叫我的名字，或点“开始说话”", "#6E6E72")

    def set_reply(self, text) -> None:
        self._reply_text = str(text or "")
        wrapped = self._wrap_reply(self._reply_text, int(396 * self.s), 3)
        self._set_text(self.reply_id, wrapped)

    def set_status(self, state) -> None:
        st = state if state in STATES else "standby"
        if st == "standby" and not self._wake_enabled:
            st = "paused"
        self._state = st
        self._render_status()
        self._refresh_cursor()

    def set_wake_enabled(self, enabled) -> None:
        self._wake_enabled = bool(enabled)
        if not self._wake_enabled and self._state == "standby":
            self._state = "paused"
        elif self._wake_enabled and self._state == "paused":
            self._state = "standby"
        self._render_status()
        self._refresh_cursor()

    def set_voice_preset(self, preset) -> None:
        canon = normalize_persona(preset) or DEFAULT_PERSONA
        self.persona = canon
        try:
            self.voice_var.set(canon)
            self._apply_persona_visual()
        except tk.TclError:
            pass

    def schedule(self, fn, *args) -> None:
        self._uiq.put((fn, args))

    def record_transcript(self, role: str, text) -> None:
        """把一次真实发言或最终回复完整原文保存到本机；只在 UI 线程执行。"""
        self._transcript_store.add(role, text)

    def record_token_usage(self, usage) -> None:
        """把一次真实回复的 token 数记入本机账本并刷新已打开的窗口；只在 UI 线程执行。"""
        if self._closing or usage is None:
            return
        if not self._token_ledger.add(usage):
            return
        if self._history_win is not None:
            try:
                self._history_win.refresh_token_usage()
            except Exception:
                log.exception("Could not refresh token summary in transcript window")
        if self._token_win is not None:
            try:
                self._token_win.refresh()
            except Exception:
                log.exception("Could not refresh token usage window")

    def _ensure_history_window(self) -> Optional[TranscriptWindow]:
        if self._closing:
            return None
        if self._history_win is None:
            try:
                self._history_win = TranscriptWindow(
                    self.root, self._transcript_store, self.cfg.get("ui") if isinstance(self.cfg.get("ui"), dict) else {},
                    on_persist=self._persist_ui,
                    token_ledger=self._token_ledger,
                    on_open_token_usage=self.open_token_usage,
                )
            except Exception:
                log.exception("Could not create transcript window")
                return None
        return self._history_win

    def open_history(self) -> None:
        if self._closing:
            return
        if not self.visible:
            self._history_restore = False
            self.show()
        win = self._ensure_history_window()
        if win is not None:
            win.show()

    def _ensure_token_window(self) -> Optional[TokenUsageWindow]:
        if self._closing:
            return None
        if self._token_win is None:
            try:
                self._token_win = TokenUsageWindow(
                    self.root, self._token_ledger, self.cfg.get("ui") if isinstance(self.cfg.get("ui"), dict) else {},
                    on_persist=self._persist_ui,
                )
            except Exception:
                log.exception("Could not create token usage window")
                return None
        return self._token_win

    def open_token_usage(self) -> None:
        if self._closing:
            return
        if not self.visible:
            self._token_restore = False
            self.show()
        win = self._ensure_token_window()
        if win is not None:
            win.show()

    def hide(self) -> None:
        if self._closing or not self.visible:
            return
        if self._history_win is not None and self._history_win.visible:
            self._history_restore = True
            self._history_win.hide()
        if self._token_win is not None and self._token_win.visible:
            self._token_restore = True
            self._token_win.hide()
        try:
            self.root.withdraw()
            self._input.withdraw()
        except tk.TclError:
            return
        self.visible = False
        self._drag = None
        if self._text_overlay is not None:
            self._text_overlay.hide()

    def show(self) -> None:
        if self._closing or self.visible:
            return
        self.root.deiconify()
        try:
            self._input.deiconify()
        except tk.TclError:
            pass
        self.visible = True
        self._apply_noactivate()
        self._redraw_text_overlay()
        if self._history_restore and self._history_win is not None:
            self._history_restore = False
            self._history_win.show()
        if self._token_restore and self._token_win is not None:
            self._token_restore = False
            self._token_win.show()

    def toggle_visibility(self) -> None:
        if self.visible:
            self.hide()
        else:
            self.show()

    def toggle_compact(self) -> None:
        if self._closing:
            return
        if self.compact:
            self.compact = False
            self._drag = None
        else:
            try:
                self._hud_pos = (int(self.root.winfo_x()), int(self.root.winfo_y()))
            except tk.TclError:
                self._hud_pos = None
            self.compact = True
            self.orb_x, self.orb_y = self._clamp_orb(self.orb_x, self.orb_y)
        self._apply_compact_visual(persist=True)

    def set_hud_scale(self, scale) -> None:
        """切换 HUD 大小（紧凑 1.2 / 标准 1.4 / 大号 1.6）：重新出图、重排文字并记住选择。"""
        if self._closing:
            return
        new_scale = normalize_hud_scale(scale)
        if abs(new_scale - self.hud_scale) < 1e-6:
            return
        bg_path, _width = build_background(scale=new_scale)
        self.hud_scale = new_scale
        self._reload_hud(bg_path)
        try:
            self.scale_var.set("%.1f" % new_scale)
        except tk.TclError:
            pass
        self._persist_ui(hud_scale=new_scale)

    def _reload_hud(self, bg_path) -> None:
        """换了 HUD 背景后，按新尺寸/新倍率重建字体和画布文字，其他状态原样保留。"""
        with Image.open(bg_path) as im:
            self.W, self.H = im.size
        self.s = self.W / float(BASE_W)
        self.bg_photo = tk.PhotoImage(master=self.root, file=str(bg_path))
        self.canvas.configure(width=self.W, height=self.H)
        self.canvas.itemconfigure(self.bg_id, image=self.bg_photo)
        self._make_fonts()
        # 旧文字挂在旧字体上：整组删掉重建，省得逐项改字体和坐标。
        self.canvas.delete("ui")
        self.canvas.delete("orb_label")
        self._make_texts()
        try:
            self.menu.configure(font=self.f_menu)
            self.scale_menu.configure(font=self.f_menu)
        except tk.TclError:
            pass
        self._apply_persona_visual()
        self.set_last_user(self._last_user)
        self.set_reply(self._reply_text)
        self._refresh_cursor()
        self._apply_compact_visual(persist=False)

    def quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._drag = None
        try:
            self.root.quit()
        except Exception:
            pass
        if self._text_overlay is not None:
            try:
                self._text_overlay.destroy()
            except Exception:
                pass
            self._text_overlay = None
        if self._history_win is not None:
            try:
                self._history_win.destroy()
            except Exception:
                pass
            self._history_win = None
        if self._token_win is not None:
            try:
                self._token_win.destroy()
            except Exception:
                pass
            self._token_win = None
        try:
            self.root.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------------ layout
    def _work_area(self) -> Tuple[int, int, int, int]:
        try:
            rect = wintypes.RECT()
            ok = ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(rect), 0)
            if ok and rect.right > rect.left and rect.bottom > rect.top:
                return int(rect.left), int(rect.top), int(rect.right), int(rect.bottom)
        except Exception:
            log.debug("Work area query failed", exc_info=True)
        return 0, 0, 1920, 1080

    def _clamp_window(self, x, y, w: int, h: int) -> Tuple[int, int]:
        l, t, r, b = self._work_area()
        x, y = int(x), int(y)
        if r - l >= w:
            x = max(l, min(x, r - w))
        else:
            x = l
        if b - t >= h:
            y = max(t, min(y, b - h))
        else:
            y = t
        return x, y

    def _clamp_orb(self, x, y) -> Tuple[int, int]:
        return self._clamp_window(x, y, self.orb_w, self.orb_h)

    def _default_position(self, margin: Optional[int] = None) -> Tuple[int, int]:
        l, t, r, b = self._work_area()
        if margin is None:
            margin = int(round(20 * self.s))
        return self._clamp_window(r - self.W - margin, b - self.H - margin, self.W, self.H)

    def _default_orb_position(self, margin: Optional[int] = None) -> Tuple[int, int]:
        l, t, r, b = self._work_area()
        if margin is None:
            margin = int(round(16 * self.s))
        return self._clamp_window(r - self.orb_w - margin, b - self.orb_h - margin, self.orb_w, self.orb_h)

    def _apply_compact_visual(self, persist: bool = True) -> None:
        try:
            if self.compact:
                w, h = self.orb_w, self.orb_h
                x, y = self.orb_x, self.orb_y
                # 专用小玻璃卡片 104×128：100px 球帧左右只留 2px，状态字用独立透明文字层贴在球下。
                self.canvas.coords(self.orb_img_id, (COMPACT_W - COMPACT_ORB_PX) // 2, COMPACT_ORB_TOP)
                self.canvas.itemconfigure("hud_bg", state="hidden")
                self.canvas.itemconfigure("ui", state="hidden")
                self.canvas.itemconfigure("orb", state="normal")
            else:
                w, h = self.W, self.H
                if self._hud_pos is None:
                    self._hud_pos = self._default_position()
                x, y = self._clamp_window(self._hud_pos[0], self._hud_pos[1], w, h)
                self._hud_pos = (x, y)
                self.canvas.coords(self.orb_img_id, int(round(ORB_POS[0] * self.s)), int(round(ORB_POS[1] * self.s)))
                self.canvas.itemconfigure("hud_bg", state="normal")
                self.canvas.itemconfigure("ui", state="normal")
                self.canvas.itemconfigure("orb", state="normal")
            self._set_geometry(w, h, x, y)
            self.root.update_idletasks()
        except tk.TclError:
            log.exception("Could not apply compact layout")
            return
        self._apply_glass(w, h)
        self._apply_noactivate()
        self._redraw_text_overlay()
        if persist:
            values = {"compact_mode": bool(self.compact)}
            if self._hud_pos is not None:
                values.update(hud_x=self._hud_pos[0], hud_y=self._hud_pos[1])
            self._persist_ui(**values)
        try:
            self.menu.entryconfigure(self.compact_menu_index, label=("切换到悬浮球" if not self.compact else "返回完整面板"))
        except (tk.TclError, AttributeError):
            pass
        self._refresh_cursor()
        self._refresh_orb(force=True)

    def _persist_ui(self, **values) -> None:
        ui = self.cfg.setdefault("ui", {})
        changed = False
        for k, v in values.items():
            if ui.get(k) != v:
                ui[k] = v
                changed = True
        if changed:
            try:
                save_config(self.cfg)
            except Exception:
                log.exception("Could not save UI preferences")

    def _apply_noactivate(self) -> None:
        try:
            self.root.update_idletasks()
            user32, _dwmapi = _win32()
            hwnd = self._window_hwnd(self.root)
            input_hwnd = self._window_hwnd(self._input)
            GWL_EXSTYLE = -20
            WS_EX_NOACTIVATE = 0x08000000
            WS_EX_TOOLWINDOW = 0x00000080
            for target in (hwnd, input_hwnd):
                ex = user32.GetWindowLongW(target, GWL_EXSTYLE)
                user32.SetWindowLongW(target, GWL_EXSTYLE, ex | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW)
            SWP_NOSIZE, SWP_NOMOVE, SWP_NOACTIVATE = 0x0001, 0x0002, 0x0010
            ui_cfg = self.cfg.get("ui") if isinstance(self.cfg.get("ui"), dict) else {}
            topmost = bool(ui_cfg.get("always_on_top", True))
            flags = SWP_NOSIZE | SWP_NOMOVE | SWP_NOACTIVATE
            after = -1 if topmost else -2
            # 视觉窗先、输入窗后，保证输入窗始终压在最上面（它才是接鼠标的那一层）
            user32.SetWindowPos(hwnd, after, 0, 0, 0, 0, flags)
            user32.SetWindowPos(input_hwnd, after, 0, 0, 0, 0, flags)
            if self._text_overlay is not None:
                self._text_overlay.set_topmost(topmost)
                self._text_overlay.place_below(input_hwnd)
        except Exception:
            log.debug("Could not apply no-activate style", exc_info=True)

    @staticmethod
    def _window_hwnd(win) -> int:
        user32 = ctypes.windll.user32
        hwnd = user32.GetParent(win.winfo_id())
        return int(hwnd) if hwnd else int(win.winfo_id())

    def _set_geometry(self, w: int, h: int, x: int, y: int) -> None:
        spec = "%dx%d+%d+%d" % (int(w), int(h), int(x), int(y))
        self.root.geometry(spec)
        self._input.geometry(spec)
        if self._text_overlay is not None:
            self._text_overlay.move(x, y)
        if self.visible and self._input.state() == "withdrawn":
            self._input.deiconify()

    def _apply_glass(self, w: int, h: int) -> None:
        """视觉窗刷亚克力，再给视觉窗与输入窗套上 DWM 原生圆角。"""
        try:
            self.root.update_idletasks()
            user32, dwmapi = _win32()
            hwnd = self._window_hwnd(self.root)
            input_hwnd = self._window_hwnd(self._input)
            accent = _AccentPolicy(
                4,  # ACCENT_ENABLE_ACRYLICBLURBEHIND
                2,  # ACCENT_FLAG_DRAW_ALL_BORDERS（不画系统边框，仅保留模糊）
                ((GLASS_ALPHA & 0xFF) << 24) | (GLASS_TINT[2] << 16) | (GLASS_TINT[1] << 8) | GLASS_TINT[0],
                0,
            )
            data = _WindowCompositionAttributeData(
                19,  # WCA_ACCENT_POLICY
                ctypes.cast(ctypes.pointer(accent), ctypes.c_void_p),
                ctypes.sizeof(accent),
            )
            user32.SetWindowCompositionAttribute(hwnd, ctypes.byref(data))
            # SetWindowRgn 裁不动亚克力的模糊层（整窗仍然是方的）；改用 Win11 的 DWM 圆角：
            # DWMWA_WINDOW_CORNER_PREFERENCE(33) = DWMWCP_ROUND(2)。旧系统调用失败就保持直角。
            pref = ctypes.c_int(2)
            for target in (hwnd, input_hwnd):
                dwmapi.DwmSetWindowAttribute(target, 33, ctypes.byref(pref), ctypes.sizeof(pref))
        except Exception:
            log.debug("Could not apply glass surface", exc_info=True)

    # ------------------------------------------------------------------ input
    @staticmethod
    def _hit(box, lx: float, ly: float, pad: float = 0.0) -> bool:
        return (box[0] - pad) <= lx <= (box[2] + pad) and (box[1] - pad) <= ly <= (box[3] + pad)

    def _zone(self, lx: float, ly: float) -> Optional[str]:
        if self.compact:
            return "orb"
        if self._hit(BTN_SPEAK, lx, ly):
            return "speak"
        if self._hit(BTN_WAKE, lx, ly):
            return "wake"
        if self._hit(BTN_VOICE, lx, ly):
            return "voice"
        if self._hit(TRANSCRIPT_BOX, lx, ly, pad=1.0):
            return "history"
        if self._hit(TOP_PILL, lx, ly, pad=1.0):
            return "compact"
        if self._hit((HIDE_BOX[0] - 4, HIDE_BOX[1] - 3, HIDE_BOX[2] + 4, HIDE_BOX[3] + 3), lx, ly):
            return "hide"
        return None

    def _actionable(self, zone: Optional[str]) -> bool:
        if zone in ("wake", "voice", "hide", "compact", "history"):
            return True
        if zone in ("speak", "orb"):
            return self._state not in ("speaking", "confirm")
        return False

    def _refresh_cursor(self) -> None:
        if self.compact:
            want = "hand2"
        else:
            lx, ly = self._pointer
            zone = self._zone(lx, ly)
            if zone is not None and self._actionable(zone):
                want = "hand2"
            elif zone is None and lx >= 0 and ly >= 0:
                want = "fleur"   # 空白/文字区域按住可拖动整个面板
            else:
                want = "arrow"
        if want != self._cursor:
            self._cursor = want
            try:
                self._input.configure(cursor=want)
            except tk.TclError:
                pass

    def _on_motion(self, event) -> None:
        try:
            self._pointer = (event.x / self.s, event.y / self.s)
        except Exception:
            return
        self._refresh_cursor()

    def _on_leave(self, event) -> None:
        self._pointer = (-1.0, -1.0)
        self._refresh_cursor()

    def _emit(self, callback, *args) -> None:
        if not callable(callback):
            return
        try:
            callback(*args)
        except Exception:
            log.exception("UI callback failed")

    def _trigger_speak(self) -> None:
        st = self._state
        if st in ("speaking", "confirm"):
            return
        if st in ("listening", "thinking"):
            self._emit(self.on_speak, "cancel")
        else:
            self._emit(self.on_speak, "button")

    def _compact_activate(self) -> None:
        self._trigger_speak()

    def _on_press(self, event) -> None:
        if self._closing:
            return
        if self.compact:
            self._drag = {"mode": "compact", "sx": event.x_root, "sy": event.y_root, "wx": self.root.winfo_x(), "wy": self.root.winfo_y(), "moved": False}
            return
        lx, ly = event.x / self.s, event.y / self.s
        zone = self._zone(lx, ly)
        if zone is None:
            # 完整面板：从标题、提示、对话等非按钮区域按住可拖动；按钮仍是按下即触发。
            self._drag = {"mode": "hud", "sx": event.x_root, "sy": event.y_root, "wx": self.root.winfo_x(), "wy": self.root.winfo_y(), "moved": False}
            return
        self._on_click(zone)

    def _on_drag(self, event) -> None:
        d = self._drag
        if not d:
            return
        dx = event.x_root - d["sx"]
        dy = event.y_root - d["sy"]
        if not d["moved"] and max(abs(dx), abs(dy)) < max(4, int(round(2 * self.s))):
            return
        d["moved"] = True
        nx, ny = d["wx"] + dx, d["wy"] + dy
        if d.get("mode") == "hud":
            self._hud_pos = (nx, ny)
            w, h = self.W, self.H
        else:
            self.orb_x, self.orb_y = nx, ny
            w, h = self.orb_w, self.orb_h
        try:
            self._set_geometry(w, h, nx, ny)
        except tk.TclError:
            pass
        self.menu.unpost()

    def _on_release(self, event) -> None:
        d = self._drag
        self._drag = None
        if not d:
            return
        if d.get("moved"):
            try:
                cx, cy = int(self.root.winfo_x()), int(self.root.winfo_y())
            except tk.TclError:
                cx, cy = d["wx"] + (event.x_root - d["sx"]), d["wy"] + (event.y_root - d["sy"])
            if d.get("mode") == "hud":
                x, y = self._clamp_window(cx, cy, self.W, self.H)
                self._hud_pos = (x, y)
                try:
                    self._set_geometry(self.W, self.H, x, y)
                except tk.TclError:
                    pass
                self._persist_ui(hud_x=x, hud_y=y)
            else:
                x, y = self._clamp_orb(cx, cy)
                self.orb_x, self.orb_y = x, y
                try:
                    self._set_geometry(self.orb_w, self.orb_h, x, y)
                except tk.TclError:
                    pass
                self._persist_ui(orb_x=x, orb_y=y)
        elif d.get("mode") == "compact":
            self._compact_activate()

    def _on_right_click(self, event) -> None:
        self._popup_menu(event.x_root, event.y_root)

    def _on_click(self, zone: Optional[str]) -> None:
        if zone is None:
            return
        if zone == "speak":
            self._trigger_speak()
        elif zone == "wake":
            self._emit(self.on_toggle_wake)
        elif zone == "voice":
            self._popup_menu()
        elif zone == "history":
            self.open_history()
        elif zone == "compact":
            self.toggle_compact()
        elif zone == "hide":
            self._emit(self.on_hide)
        elif zone == "orb":
            self._compact_activate()

    # ------------------------------------------------------------------ context menu
    def _refresh_menu(self) -> None:
        try:
            self.menu.entryconfigure(0, label=self._speak_label(self._state))
            self.menu.entryconfigure(1, label=("暂停语音唤醒" if self._wake_enabled else "恢复语音唤醒"))
            self.menu.entryconfigure(self.compact_menu_index, label=("切换到悬浮球" if not self.compact else "返回完整面板"))
            self.voice_var.set(self.persona)
            self.scale_var.set("%.1f" % self.hud_scale)
        except tk.TclError:
            pass

    def _popup_menu(self, x_root=None, y_root=None) -> None:
        self._refresh_menu()
        if x_root is None:
            x_root = self.root.winfo_rootx() + int(BTN_VOICE[0] * self.s)
            y_root = self.root.winfo_rooty() + int(BTN_VOICE[3] * self.s) + 6
        try:
            self.menu.tk_popup(int(x_root), int(y_root))
        finally:
            try:
                self.menu.grab_release()
            except tk.TclError:
                pass

    def _menu_speak(self) -> None:
        self._trigger_speak()

    def _menu_wake(self) -> None:
        self._emit(self.on_toggle_wake)

    def _menu_voice(self, preset: str) -> None:
        canon = normalize_persona(preset)
        if canon is None:
            return
        self._emit(self.on_voice, canon)

    def _menu_hide(self) -> None:
        self._emit(self.on_hide)

    def _menu_quit(self) -> None:
        cb = self.on_quit
        if callable(cb):
            self._emit(cb)
        else:
            self.quit()

    # ------------------------------------------------------------------ animation
    def _current_key(self) -> Tuple[str, str, bool]:
        st = self._state if self._state in STATES else "standby"
        return (self.persona, st, bool(self.compact))

    def _get_frames(self) -> List[ImageTk.PhotoImage]:
        key = self._current_key()
        frames = self._frame_sets.get(key)
        if frames is not None:
            self._frame_sets.move_to_end(key)
            return frames
        persona, st, compact = key
        frames = []
        for i in range(ORB_FRAMES):
            img = orb_frame(persona, st, i, frames=ORB_FRAMES, compact=compact)
            frames.append(ImageTk.PhotoImage(image=img, master=self.root))
        self._frame_sets[key] = frames
        while len(self._frame_sets) > self.MAX_FRAME_SETS:
            self._frame_sets.popitem(last=False)
        return frames

    def _refresh_orb(self, force: bool = False) -> None:
        frames = self._get_frames()
        key = self._current_key()
        idx = self._frame_index % len(frames)
        if force or key != self._shown_key or idx != self._shown_frame:
            self.canvas.itemconfigure(self.orb_img_id, image=frames[idx])
            self._shown_key = key
            self._shown_frame = idx

    def _animate(self) -> None:
        if self._closing:
            return
        try:
            if self.visible:
                st = self._state if self._state in STATES else "standby"
                self._tick += 1
                if self._tick % STATE_STRIDE.get(st, 2) == 0:
                    self._frame_index = (self._frame_index + 1) % ORB_FRAMES
                self._refresh_orb()
        except Exception:
            log.exception("UI animation failed")
        if not self._closing:
            try:
                self.root.after(self.FRAME_MS, self._animate)
            except tk.TclError:
                pass

    def _drain(self) -> None:
        if self._closing:
            return
        try:
            for _ in range(200):
                try:
                    fn, args = self._uiq.get_nowait()
                except queue.Empty:
                    break
                self._safe_call(fn, *args)
        finally:
            if not self._closing:
                try:
                    self.root.after(20, self._drain)
                except tk.TclError:
                    pass

    @staticmethod
    def _safe_call(fn, *args) -> None:
        try:
            fn(*args)
        except Exception:
            log.exception("UI task failed")
