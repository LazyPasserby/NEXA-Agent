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
    BASE_W, BTN_SPEAK, BTN_VOICE, BTN_WAKE, COMPACT_H, COMPACT_LABEL_CY, COMPACT_ORB_PX, COMPACT_ORB_TOP, COMPACT_W, COPY_BOX, FONT_FAMILY,
    GLASS_ALPHA, GLASS_TINT, HERO_ORB_BOX, HIDE_BOX, HUD_SCALES, INK, KEY_HEX, REPLY_CARD, TOKEN_BOX, TYPE_BOX,
    ORB_FRAMES, ORB_POS, ORB_PX, STATES, TOP_PILL, TRANSCRIPT_BOX, build_background,
    ensure_assets, normalize_hud_scale, orb_frame, orb_frame_rgba,
)
from ui_text import LayeredTextOverlay, TextSpec, render_text_layer
from ui_stage import ACCENTS as THEME_ACCENTS, shell_chrome
from ui_layout import (
    CARD_X, CARD_RIGHT, CARD_LABEL_TY, CARD_LABEL_CY, CARD_BODY_Y, CARD_META_TY, CARD_USER_Y, CARD_TEXT_WIDTH,
    HINTS_EXTRA, REPLY_MAX_LINES, HINT_Y, COPY_TEXT_X, TYPE_TEXT_X, reply_card_rect, reply_meta_y, token_summary,
)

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
        "speaking": "我说给你听；想打断就点“停止说话”。",
        "confirm": "这件事等你点头：说“确认”，或者“取消”。",
        "paused": "先歇一会儿。想聊了，就点“恢复唤醒”。",
        "error": "刚才出了点小状况，检查一下再叫我。",
    },
    "luotianyi": {
        "standby": "叫一声“洛天依”，我在这儿陪你。",
        "listening": "慢慢说，我在听。",
        "thinking": "稍等片刻，我理一理思路。",
        "speaking": "我慢慢说；想打断就点“停止说话”。",
        "confirm": "想再和你确认一下：说“确认”，或者“取消”。",
        "paused": "我先安静一会儿。想聊了，点“恢复唤醒”叫我。",
        "error": "好像有点小问题，检查一下再叫我，好吗？",
    },
    "maohe": {
        "standby": "叫一声“猫河”，我在。",
        "listening": "你说，我听着。",
        "thinking": "稍等，我想一下。",
        "speaking": "我说给你听；想打断就点“停止说话”。",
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
        on_text: Optional[Callable[[str], None]] = None,
        on_compose_open: Optional[Callable[[], None]] = None,
        on_compose_close: Optional[Callable[[], None]] = None,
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
        self._typing = False
        self._composer: Optional[tk.Toplevel] = None
        self._composer_entry = None
        self._composer_var = None
        self._composer_hint = None
        self._feedback = ""
        self._feedback_after = None
        self._skin_cache = {}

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
        saved_accent = ui_cfg.get("accent")
        self._accent = saved_accent if saved_accent in THEME_ACCENTS else None
        self._wake_enabled = bool(cfg.get("wake_enabled", True))
        self._state = "standby" if self._wake_enabled else "paused"
        self._last_user = None
        self._reply_text = ""

        self.on_speak = on_speak or (lambda cmd: None)
        self.on_toggle_wake = on_toggle_wake or (lambda: None)
        self.on_hide = on_hide or (lambda: None)
        self.on_voice = on_voice
        self.on_quit = on_quit
        self.on_text = on_text
        self.on_compose_open = on_compose_open
        self.on_compose_close = on_compose_close
        self._reply_final = False
        self._draft = ""
        self._composer_notified = False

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
        self._render_token_summary()

        self.root.after(120, self._apply_noactivate)
        self.root.after(20, self._drain)
        self.root.after(self.FRAME_MS, self._animate)

    # ------------------------------------------------------------------ fonts / items
    def _font(self, px: float, weight: str = "normal") -> tkfont.Font:
        return tkfont.Font(root=self.root, family=FONT_FAMILY, size=-max(1, int(round(px * self.s))), weight=weight)

    def _make_fonts(self) -> None:
        # 字号为逻辑像素，乘 HUD 倍率；tkfont 用于测量/换行与原生菜单，
        # 画布上的文字改由 ui_text 的 FreeType 图层渲染（像素级抗锯齿）。
        self.f_pill = self._font(12.5, "bold")
        self.f_eyebrow = self._font(11.5, "bold")
        self.f_title = self._font(43, "bold")
        self.f_hint = self._font(15.5)
        self.f_tag = self._font(13.0)
        self.f_tag_bold = self._font(13.0, "bold")
        self.f_user = self._font(14.0)
        self.f_reply = self._font(16.5)
        self.f_btn = self._font(15.0, "bold")
        self.f_smallbtn = self._font(14.0, "bold")
        self.f_cardmeta = self._font(10.5, "bold")
        self.f_mini = self._font(11.0, "bold")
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

    def _render_token_summary(self) -> None:
        """顶栏 Token 胶囊只显示真实账本的累计；不伪造数字。"""
        spec = getattr(self, "_text_specs", {}).get(getattr(self, "token_id", ""), None)
        if spec is None:
            return
        spec.text = token_summary(getattr(self, "_token_ledger", None))
        if hasattr(self, "_text_overlay"):
            self._redraw_text_overlay()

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
        def mid(box):
            return ((box[0] + box[2]) / 2.0, (box[1] + box[3]) / 2.0)
        # Top navigation: each label names its real action. The token count lives in the history window.
        self.history_id = self._text(*mid(TRANSCRIPT_BOX), "记录", self.f_pill, "#3A3A3C", anchor="center")
        self.token_id = self._text(*mid(TOKEN_BOX), token_summary(getattr(self, "_token_ledger", None)), self.f_pill, "#3A3A3C", anchor="center")
        self.pill_id = self._text(*mid(TOP_PILL), "悬浮球", self.f_pill, "#3A3A3C", anchor="center")
        self.eyebrow_id = self._text(164, 52, p.eyebrow, self.f_eyebrow, ink)
        self.title_id = self._text(162, 69, TITLES["standby"], self.f_title, INK)
        self.hint_id = self._text(165, HINT_Y, "", self.f_hint, "#444448")
        # Conversation card: answer first, small meta row and a subdued previous utterance below.
        self.reply_label_id = self._text(CARD_X, CARD_LABEL_TY, p.name, self.f_tag_bold, ink)
        self.card_meta_id = self._text(CARD_X + 65, CARD_LABEL_TY + 0.5, "", self.f_cardmeta, "#77777C")
        self.reply_id = self._text(CARD_X, CARD_BODY_Y, "", self.f_reply, INK)
        self.user_label_id = self._text(CARD_X, CARD_META_TY, "你说", self.f_cardmeta, "#77777C")
        self.user_id = self._text(CARD_RIGHT, CARD_META_TY + 0.5, "", self.f_user, "#5E5E63", anchor="e")
        # 图标在左、文字在右，各自居中在自己的小格子里，互不压叠。
        self.copy_id = self._text(COPY_TEXT_X, CARD_LABEL_CY, "复制", self.f_mini, "#55555C", anchor="center")
        self.type_id = self._text(TYPE_TEXT_X, CARD_LABEL_CY, "输入", self.f_mini, "#55555C", anchor="center")
        self.btn_speak_id = self._text(*mid(BTN_SPEAK), "开始说话", self.f_btn, "#FFFFFF", anchor="center")
        self.btn_wake_id = self._text(*mid(BTN_WAKE), "暂停唤醒", self.f_smallbtn, INK, anchor="center")
        self.voice_id = self._text(371, (BTN_VOICE[1] + BTN_VOICE[3]) / 2.0, p.name, self.f_voice, INK, anchor="center")
        self.hide_id = self._text(*mid(HIDE_BOX), "隐藏", self.f_pill, "#3A3A3C", anchor="center")
        self.orb_label_id = self._text(COMPACT_W / 2.0, COMPACT_LABEL_CY, "", self.f_orb, INK_HEX, anchor="center", physical=True)
        self._set_text(self.orb_label_id, ORB_STATUS.get(self._state, ORB_STATUS["standby"]), redraw=False)
        self._render_reply_card()
        # 反馈条放在眉题与复制/输入按钮之间，不盖住按钮。
        self.feedback_id = self._text(292.0, CARD_LABEL_TY + 0.5, "", self.f_cardmeta, "#686871", anchor="e")

    def _show_feedback(self, text: str, clear_after_ms: int = 1800) -> None:
        if getattr(self, "_feedback_after", None) is not None:
            try:
                self.root.after_cancel(self._feedback_after)
            except tk.TclError:
                pass
        self._feedback = text
        spec = self._text_specs.get(getattr(self, "feedback_id", ""))
        if spec is not None:
            self._set_text(self.feedback_id, text)
        self._render_reply_card()
        if text and clear_after_ms > 0:
            self._feedback_after = self.root.after(clear_after_ms, self._clear_feedback)

    def _clear_feedback(self) -> None:
        self._feedback_after = None
        self._feedback = ""
        if not self._closing and getattr(self, "feedback_id", None) in self._text_specs:
            self._set_text(self.feedback_id, "")
            self._render_reply_card()

    def _menu_theme(self, pid: str) -> None:
        self.set_accent(pid)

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
        self.theme_menu = tk.Menu(
            self.menu, tearoff=0, bg="#FBF9F6", fg=INK_HEX,
            activebackground="#ECE7E0", activeforeground=INK_HEX,
            bd=0, relief="flat", font=self.f_menu,
        )
        for pid in PERSONA_ORDER:
            self.theme_menu.add_command(label="%s · %s" % (THEME_ACCENTS[pid]["name"], PERSONA_LABELS[pid]), command=(lambda v=pid: self.set_accent(v)))
        self.menu.add_cascade(label="配色", menu=self.theme_menu)
        self.menu.add_command(label="复制最近回复", command=self.copy_reply)
        self.menu.add_command(label="键盘输入…", command=self.open_composer)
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
        ink = self._accent_ink_for(p, getattr(self, "_accent", None) or self.persona)
        self._set_text(self.eyebrow_id, p.eyebrow, ink, redraw=False)
        self._set_text(self.reply_label_id, p.name, ink, redraw=False)
        self._set_text(self.voice_id, persona_label(self.persona), redraw=False)
        self._apply_skin()
        self._render_status()

    def _reply_line_count(self) -> int:
        """卡片正文当前占了几行（1..REPLY_MAX_LINES）；没有正文时按一行算。"""
        spec = getattr(self, "_text_specs", {}).get(getattr(self, "reply_id", ""))
        if spec is None:
            return 1
        n = str(spec.text or "").count(chr(10)) + 1
        return max(1, min(REPLY_MAX_LINES, n))

    def _apply_skin(self) -> None:
        """Repaint the transparent canvas chrome only when tint, scale or card height changes."""
        if getattr(self, "canvas", None) is None:
            return
        preset = getattr(self, "_accent", None) or self.persona
        if preset not in THEME_ACCENTS:
            preset = "maohe"
        lines = self._reply_line_count()
        key = (preset, self.hud_scale, lines)
        if getattr(self, "_skin_key", None) == key:
            return
        cache = getattr(self, "_skin_cache", None)
        if cache is None:
            cache = self._skin_cache = {}
        img = cache.get(key)
        if img is None:
            img = ImageTk.PhotoImage(
                image=shell_chrome(preset, self.hud_scale, reply_card=reply_card_rect(lines)), master=self.root)
            cache[key] = img
            while len(cache) > 12:
                cache.pop(next(iter(cache)))
        self._skin_key = key
        self.canvas.itemconfigure(self.bg_id, image=img)

    def _render_reply_card(self) -> None:
        meta = getattr(self, "card_meta_id", None)
        if meta is None:
            return
        if getattr(self, "_feedback", ""):
            self._set_text(meta, "", redraw=False)
        else:
            text = str(getattr(self, "_reply_text", "") or "")
            plain = " ".join(text.split())
            if not plain or not getattr(self, "_has_reply", False):
                self._set_text(meta, "", redraw=False)
            elif getattr(self, "_reply_final", False) and getattr(self, "_trunc", False):
                self._set_text(meta, "已截短 · 完整原文看「记录」", redraw=False)
            else:
                self._set_text(meta, "", redraw=False)
        # 卡片跟着正文行数伸缩：移动「你说 …」这一行，再换一张对应高度的底图。
        meta_y = reply_meta_y(self._reply_line_count()) * self.s
        for key, dy in ((getattr(self, "user_label_id", ""), 0.0), (getattr(self, "user_id", ""), 0.5)):
            spec = getattr(self, "_text_specs", {}).get(key)
            if spec is not None:
                spec.y = int(round(meta_y + dy * self.s))
        if getattr(self, "canvas", None) is not None:
            self._apply_skin()

    def _hint(self, p, st: str) -> str:
        if getattr(self, "_typing", False) and st in ("standby", "paused", "error"):
            return HINTS_EXTRA["typing"]
        return HINTS.get(p.id, HINTS[DEFAULT_PERSONA]).get(st, "")

    @staticmethod
    def _speak_label(st: str) -> str:
        if st == "listening":
            return "停止聆听"
        if st == "thinking":
            return "停止任务"
        if st == "speaking":
            return "停止说话"
        if st == "confirm":
            return "请稍等"
        return "开始说话"

    def _render_status(self) -> None:
        st = self._state if self._state in STATES else "standby"
        p = get_persona(self.persona)
        self._set_text(self.title_id, TITLES.get(st, TITLES["standby"]), redraw=False)
        hint = self._hint(p, st)
        self._set_text(self.hint_id, self._wrap_hint(hint, int(HINT_WRAP_WIDTH * self.s)), redraw=False)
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

    def _wrap_reply(self, text: str, max_px: int, max_lines: int = 4) -> str:
        return self._wrap_reply_ex(text, max_px, max_lines)[0]

    def _wrap_reply_ex(self, text: str, max_px: int, max_lines: int = 4):
        """Card body keeps list/paragraph boundaries and avoids punctuation at line start.

        The original text is never modified: copy and the transcript window use it.
        Returns (wrapped_text, truncated) so the card can say the preview was shortened.
        """
        no_line_start = "，。、；：！？）》」』】”’…,.!?;:)"
        no_line_end = "（《「『【“‘("
        result: List[str] = []
        truncated = False
        for paragraph in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
            remaining = " ".join(paragraph.split())
            if not remaining:
                if result and result[-1] != "" and len(result) < max_lines:
                    result.append("")
                continue
            if len(result) >= max_lines:
                truncated = True
                break
            while remaining:
                if len(result) >= max_lines:
                    truncated = True
                    break
                # Binary search longest prefix that fits; avoids quadratic shrinking on long replies.
                lo, hi = 1, len(remaining)
                best = 0
                while lo <= hi:
                    md = (lo + hi) // 2
                    if self.f_reply.measure(remaining[:md]) <= max_px:
                        best, lo = md, md + 1
                    else:
                        hi = md - 1
                if best == 0:
                    best = 1
                cur, rest = remaining[:best], remaining[best:]
                while rest and rest[0] in no_line_start and best < len(remaining):
                    cur, rest = remaining[:best + 1], remaining[best + 1:]
                    best += 1
                while rest and len(cur) > 1 and cur[-1] in no_line_end:
                    rest = cur[-1] + rest
                    cur = cur[:-1]
                # Prefer whitespace boundary for latin prose, not for CJK or markdown characters.
                if rest and rest[0].isascii() and rest[0].isalnum() and cur[-1].isascii() and cur[-1].isalnum():
                    cut = cur.rfind(" ")
                    if cut > len(cur) // 2:
                        rest = cur[cut + 1:] + rest
                        cur = cur[:cut]
                if len(result) + 1 >= max_lines and rest:
                    last = cur
                    while last and self.f_reply.measure(last + "…") > max_px:
                        last = last[:-1]
                    result.append(last.rstrip() + "…")
                    truncated = True
                    break
                result.append(cur.rstrip())
                remaining = rest.lstrip()
        while result and result[-1] == "":
            result.pop()
        return chr(10).join(result[:max_lines]), bool(truncated)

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
            self._set_text(self.user_id, self._elide(clean, self.f_user, int(CARD_TEXT_WIDTH * self.s)), "#48484D")
        else:
            self._set_text(self.user_id, "还没有提问", "#818186")

    def set_reply(self, text) -> None:
        """Show text on the card. Any new text is not a finished reply until set_status("speaking").

        The full original stays in _reply_text for copy/transcript; the card only shows a
        wrapped preview of at most REPLY_MAX_LINES lines and grows/shrinks to fit it.
        """
        self._reply_text = str(text or "")
        self._reply_final = False
        self._has_reply = bool(self._last_user)
        wrapped, truncated = self._wrap_reply_ex(self._reply_text, int(CARD_TEXT_WIDTH * self.s), REPLY_MAX_LINES)
        self._trunc = bool(truncated)
        self._set_text(self.reply_id, wrapped, redraw=False)
        self._render_reply_card()
        self._redraw_text_overlay()

    def set_accent(self, preset: str) -> None:
        """Local visual theme, persisted with ui preferences. Does not switch voice/wake word."""
        if preset not in THEME_ACCENTS or getattr(self, "_closing", True):
            return
        self._accent = preset
        self._persist_ui(accent=preset)
        p = get_persona(self.persona)
        self._set_text(self.reply_label_id, p.name, self._accent_ink_for(p, preset), redraw=False)
        self._set_text(self.eyebrow_id, p.eyebrow, self._accent_ink_for(p, preset), redraw=False)
        self._apply_skin()
        self._redraw_text_overlay()

    @staticmethod
    def _accent_ink_for(p, preset: str) -> str:
        rgb = THEME_ACCENTS.get(preset, THEME_ACCENTS["maohe"])["muted"]
        return "#%02X%02X%02X" % tuple(int(round(c * 0.79 + INK[i] * 0.21)) for i, c in enumerate(rgb))

    def set_status(self, state) -> None:
        st = state if state in STATES else "standby"
        if st == "standby" and not self._wake_enabled:
            st = "paused"
        self._state = st
        if st in ("listening", "thinking", "speaking", "confirm"):
            self._typing = False
        if st == "speaking":
            # Reaching "speaking" with a real user question and non-empty text marks an answer.
            self._reply_final = bool(getattr(self, "_has_reply", False)) and bool(str(getattr(self, "_reply_text", "") or "").strip())
        elif st in ("thinking", "error"):
            # A new request or a failure invalidates the previous finished answer.
            self._reply_final = False
        self._render_reply_card()
        self._render_status()
        self._refresh_cursor()

    def mark_reply_final(self) -> bool:
        """Controller calls this only for a real final answer (same path as _speak_result).

        Greeting, thinking placeholders, errors, busy notices and voice-switch previews
        never call this, so they can never be copied as an answer.
        """
        self._reply_final = bool(getattr(self, "_has_reply", False)) and bool(str(getattr(self, "_reply_text", "") or "").strip())
        self._render_reply_card()
        self._refresh_cursor()
        self._redraw_text_overlay()
        return self._reply_final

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
        self._render_token_summary()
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

    # ------------------------------------------------------------------ keyboard composer
    def _composer_style(self) -> tuple[str, str, str, str]:
        tone = THEME_ACCENTS.get(getattr(self, "_accent", None) or self.persona, THEME_ACCENTS["maohe"])
        return "#FAF8F5", "#34343A", "#8A7460", "#FFFFFF"

    def _place_composer(self) -> None:
        win = getattr(self, "_composer", None)
        if win is None:
            return
        try:
            if win.state() != "normal":
                return
            l, t, r, b = self._work_area()
            w = min(540, max(300, r - l - 32))
            h = 104
            rx, ry = self.root.winfo_x(), self.root.winfo_y()
            if self.compact:
                x = rx - (w - self.orb_w - 8)
                above = ry - h - 8
                below = ry + self.orb_h + 8
            else:
                x = rx + int(round((self.W - w) / 2.0))
                above = ry - h - 12
                below = ry + self.H + 12
            x = max(l + 8, min(int(x), r - w - 8))
            lo, hi = t + 8, b - h - 8
            # 主窗贴着屏幕顶部时上方放不下：改放到主窗下方，避免盖住顶栏按钮。
            if above >= lo:
                y = above
            elif below <= hi:
                y = below
            else:
                y = max(lo, min(int(above), hi))
            win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        except tk.TclError:
            pass

    def open_composer(self) -> bool:
        """A small real text-entry window; does not open a console or navigate a browser."""
        if self._closing:
            return False
        if self._composer is not None:
            try:
                self._place_composer()
                self._composer.deiconify()
                self._composer.lift()
                self._composer.focus_force()
                self._composer_entry.focus_set()
                return True
            except tk.TclError:
                self._composer = None
        bg, fg, muted, white = self._composer_style()
        win = tk.Toplevel(self.root)
        win.withdraw()
        win.title("NEXA · 输入一句")
        win.configure(bg=bg)
        win.resizable(False, False)
        try:
            win.attributes("-topmost", bool((self.cfg.get("ui") or {}).get("always_on_top", True)))
        except tk.TclError:
            pass
        box = tk.Frame(win, bg=bg, padx=14, pady=10)
        box.pack(fill="both", expand=True)
        self._composer_var = tk.StringVar(master=win, value=str(getattr(self, "_draft", "") or ""))
        entry = tk.Entry(box, textvariable=self._composer_var, font=self.f_user, bg=white, fg=fg,
                         insertbackground=fg, relief="flat", highlightthickness=1,
                         highlightbackground="#D8D0C7", highlightcolor="#A9937F")
        entry.pack(fill="x", ipady=7)
        self._composer_hint = tk.Label(box, text="Enter 发送 · Esc 关闭 · 不会提交空消息", bg=bg, fg=muted, font=self.f_cardmeta)
        self._composer_hint.pack(anchor="w", pady=(7, 0))
        self._composer = win
        self._composer_entry = entry
        entry.bind("<Return>", self._submit_composer)
        entry.bind("<Escape>", lambda event: self.close_composer())
        win.protocol("WM_DELETE_WINDOW", self.close_composer)
        win.bind("<Configure>", lambda event: None)
        self._composer_notified = True
        win.deiconify()
        self._place_composer()
        if callable(self.on_compose_open):
            self._emit(self.on_compose_open)
        try:
            win.lift()
            win.focus_force()
            entry.focus_set()
            entry.icursor("end")
        except tk.TclError:
            pass
        return True

    def _submit_composer(self, event=None) -> str:
        raw = str(self._composer_var.get()) if self._composer_var is not None else ""
        if not raw.strip():
            self._show_feedback("还没有输入内容")
            return "break"
        if not callable(self.on_text):
            self._show_feedback("键盘输入尚未接通")
            return "break"
        self._draft = raw
        if not self._emit(self.on_text, raw):
            # Keep the draft and the editor open so the user can retry.
            self._show_feedback("刚才没发出去，请再试一次")
            return "break"
        self._draft = ""
        try:
            if self._composer_var is not None:
                self._composer_var.set("")
        except tk.TclError:
            pass
        self.close_composer()
        return "break"

    def close_composer(self) -> None:
        win = getattr(self, "_composer", None)
        if win is None:
            return
        # Closing (Esc / X / hide) keeps an unsent draft for next time; it never submits or cancels work.
        try:
            if self._composer_var is not None:
                raw = str(self._composer_var.get())
                if raw.strip():
                    self._draft = raw
        except tk.TclError:
            pass
        try:
            win.withdraw()
            win.destroy()
        except tk.TclError:
            pass
        self._composer = None
        self._composer_entry = None
        self._composer_var = None
        self._composer_hint = None
        if self._composer_notified:
            self._composer_notified = False
            if callable(self.on_compose_close):
                self._emit(self.on_compose_close)

    def _is_typing(self) -> bool:
        return getattr(self, "_typing", False)

    def set_typing(self, typing: bool) -> None:
        self._typing = bool(typing)
        self._render_status()

    def hide(self) -> None:
        if self._closing or not self.visible:
            return
        self.close_composer()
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
        self._skin_key = None
        self._apply_skin()
        self._make_fonts()
        # 旧文字挂在旧字体上：整组删掉重建，省得逐项改字体和坐标。
        self.canvas.delete("ui")
        self.canvas.delete("orb_label")
        self._make_texts()
        try:
            self.menu.configure(font=self.f_menu)
            self.scale_menu.configure(font=self.f_menu)
            self.theme_menu.configure(font=self.f_menu)
        except tk.TclError:
            pass
        # Keep the previous answer's copyable state across a HUD resize.
        final, trunc = bool(getattr(self, "_reply_final", False)), bool(getattr(self, "_trunc", False))
        self._apply_persona_visual()
        self.set_last_user(self._last_user)
        self.set_reply(self._reply_text)
        self._reply_final = final and bool(self._has_reply) and bool(self._reply_text.strip())
        self._trunc = trunc
        self._render_reply_card()
        self._refresh_cursor()
        self._apply_compact_visual(persist=False)

    def quit(self) -> None:
        if self._closing:
            return
        self._closing = True
        self._drag = None
        if self._composer is not None:
            try:
                self._composer.withdraw()
                self._composer.destroy()
            except tk.TclError:
                pass
            self._composer = None
            self._composer_entry = None
            self._composer_var = None
            self._composer_hint = None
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
                self._apply_skin()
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
        self._place_composer()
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
        # Ordered by visual layer. Compact navigation is a glass pill, everything else is on the card.
        for name, box in (("speak", BTN_SPEAK), ("wake", BTN_WAKE), ("voice", BTN_VOICE),
                          ("history", TRANSCRIPT_BOX), ("token", TOKEN_BOX), ("compact", TOP_PILL), ("hide", HIDE_BOX)):
            if self._hit(box, lx, ly, pad=1.0):
                return name
        if self._hit(COPY_BOX, lx, ly, pad=1.0):
            return "copy"
        if self._hit(TYPE_BOX, lx, ly, pad=1.0):
            return "type"
        if self._hit(HERO_ORB_BOX, lx, ly):
            return "speak"
        return None

    def _actionable(self, zone: Optional[str]) -> bool:
        if zone in ("wake", "voice", "hide", "compact", "history", "token", "type"):
            return True
        if zone == "copy":
            return bool(getattr(self, "_reply_final", False))
        if zone in ("speak", "orb"):
            # While speaking the main button is “停止说话”; while waiting for a
            # yes/no it has no safe action and stays inert.
            return self._state != "confirm"
        return False

    def copy_reply(self) -> bool:
        """Only copy a finished real answer. Never copy a thinking placeholder or a greeting."""
        text = str(getattr(self, "_reply_text", "") or "")
        if not (getattr(self, "_reply_final", False) and text.strip()):
            self._show_feedback("收到回复后可复制")
            return False
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except tk.TclError:
            log.exception("Could not copy the last reply")
            self._show_feedback("复制失败，请到记录窗复制")
            return False
        self._show_feedback("已复制完整回复")
        return True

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
            return True
        except Exception:
            log.exception("UI callback failed")
        return False

    def _trigger_speak(self) -> None:
        st = self._state
        if st == "confirm":
            return
        if st == "speaking":
            # Stops only the voice playback; the finished answer stays on screen
            # and in the transcript.  The controller still finishes its normal
            # “after reply” bookkeeping so the microphone is re-armed.
            self._emit(self.on_speak, "stop_speaking")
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
            self._place_composer()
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
        elif zone == "token":
            self.open_token_usage()
        elif zone == "copy":
            self.copy_reply()
        elif zone == "type":
            self.open_composer()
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
            # Real alpha: a plain RGB frame shows its KEY background as a grey block on the canvas.
            img = orb_frame_rgba(persona, st, i, frames=ORB_FRAMES, compact=compact)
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
