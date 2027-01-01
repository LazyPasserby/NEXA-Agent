# -*- coding: utf-8 -*-
"""NEXA 文字层：Pillow/FreeType 抗锯齿排版 + Win32 每像素透明浮层。

为什么不用 Tk Canvas 直接画字：主窗为 -transparentcolor 亚克力分层窗，Tk/GDI
在其上绘制汉字会失去抗锯齿（大标题和小按钮都有彩色锯齿）。这里把文字用
FreeType 画成 RGBA，再经 UpdateLayeredWindow 以 per-pixel alpha 合成到亚克力上。
文字层不接受鼠标、不抢焦点，鼠标仍由 ui.AssistantUI 的输入层统一处理。
"""
from __future__ import annotations

import ctypes
import logging
from ctypes import wintypes
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Iterable

import numpy as np
from PIL import Image, ImageColor, ImageDraw, ImageFont

log = logging.getLogger("kurisu.ui.text")

FONT_FAMILY = "Noto Sans SC"
FONT_FILES = {"normal": Path("C:/Windows/Fonts/NotoSansSC-VF.ttf"), "bold": Path("C:/Windows/Fonts/NotoSansSC-VF.ttf")}
FALLBACK_FILES = {"normal": Path("C:/Windows/Fonts/msyh.ttc"), "bold": Path("C:/Windows/Fonts/msyhbd.ttc")}
NOTO_WEIGHTS = {"normal": "Regular", "bold": "Bold"}


@dataclass(slots=True)
class TextSpec:
    """一项文字；x/y 为物理像素。anchor 仅需 nw（左对齐多行）与 center。"""
    text: str
    x: int
    y: int
    px: int
    weight: str
    fill: str
    anchor: str = "nw"


@lru_cache(maxsize=256)
def load_font(px: int, weight: str = "normal") -> ImageFont.FreeTypeFont:
    weight = "bold" if str(weight).lower() == "bold" else "normal"
    px = max(1, int(round(px)))
    path = FONT_FILES[weight]
    if path.exists():
        font = ImageFont.truetype(str(path), px)
        try:
            font.set_variation_by_name(NOTO_WEIGHTS[weight])
        except Exception:
            pass
        return font
    fallback = FALLBACK_FILES[weight]
    if not fallback.exists():
        fallback = FALLBACK_FILES["normal"]
    if fallback.exists():
        return ImageFont.truetype(str(fallback), px)
    log.warning("No usable Chinese UI font found, falling back to Pillow default")
    return ImageFont.load_default()


def _fill_rgba(fill) -> tuple[int, int, int, int]:
    if isinstance(fill, (tuple, list)):
        return (int(fill[0]), int(fill[1]), int(fill[2]), 255)
    rgb = ImageColor.getrgb(str(fill))
    return (int(rgb[0]), int(rgb[1]), int(rgb[2]), 255)


def render_text_layer(width: int, height: int, specs: Iterable[TextSpec]) -> Image.Image:
    """把若干文字画到透明 RGBA 图层（给 UpdateLayeredWindow 做预乘 BGRA）。"""
    layer = Image.new("RGBA", (max(1, int(width)), max(1, int(height))), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)
    for spec in specs:
        text = str(spec.text or "")
        if not text:
            continue
        font = load_font(spec.px, spec.weight)
        fill = _fill_rgba(spec.fill)
        if spec.anchor == "e" and chr(10) not in text:
            right = font.getbbox(text)[2]
            draw.text((spec.x - right, spec.y), text, font=font, fill=fill)
        elif spec.anchor == "center" and chr(10) not in text:
            # Tk 的 center 是墨迹包围盒居中；用 bbox 复刻，避免字形上下偏。
            try:
                box = font.getbbox(text)
                cx = (box[0] + box[2]) / 2.0
                cy = (box[1] + box[3]) / 2.0
            except Exception:
                cx = cy = 0.0
            draw.text((spec.x - cx, spec.y - cy), text, font=font, fill=fill)
        else:
            line_h = max(1, int(round(spec.px * 1.30)))
            for i, line in enumerate(text.split(chr(10))):
                if line:
                    draw.text((spec.x, spec.y + i * line_h), line, font=font, fill=fill)
    return layer


# ----------------------------------------------------------------------------- Win32
_user32 = ctypes.WinDLL("user32", use_last_error=True)
_gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
_kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
_WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_CLASS_NAME = "NEXALayeredTextOverlay"
_class_atom = None


class _WNDCLASSEXW(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("style", wintypes.UINT), ("lpfnWndProc", _WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int), ("hInstance", wintypes.HINSTANCE),
                ("hIcon", wintypes.HANDLE), ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HANDLE),
                ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR), ("hIconSm", wintypes.HANDLE)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.c_ubyte), ("BlendFlags", ctypes.c_ubyte), ("SourceConstantAlpha", ctypes.c_ubyte), ("AlphaFormat", ctypes.c_ubyte)]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", wintypes.DWORD), ("biWidth", wintypes.LONG), ("biHeight", wintypes.LONG),
                ("biPlanes", wintypes.WORD), ("biBitCount", wintypes.WORD), ("biCompression", wintypes.DWORD),
                ("biSizeImage", wintypes.DWORD), ("biXPelsPerMeter", wintypes.LONG), ("biYPelsPerMeter", wintypes.LONG),
                ("biClrUsed", wintypes.DWORD), ("biClrImportant", wintypes.DWORD)]


class _BITMAPINFO(ctypes.Structure):
    _fields_ = [("bmiHeader", _BITMAPINFOHEADER), ("bmiColors", wintypes.DWORD * 3)]


@_WNDPROC
def _wndproc(hwnd, msg, wparam, lparam):
    # 鼠标完全穿透（真正接收点击的是 Tk 输入层）；也不接受激活。
    if msg == 0x0084:  # WM_NCHITTEST
        return -1      # HTTRANSPARENT
    if msg == 0x0021:  # WM_MOUSEACTIVATE
        return 3       # MA_NOACTIVATE
    if msg == 0x0014:  # WM_ERASEBKGND
        return 1
    return _user32.DefWindowProcW(hwnd, msg, wparam, lparam)


def _setup_prototypes() -> None:
    _user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    _user32.DefWindowProcW.restype = ctypes.c_ssize_t
    _user32.RegisterClassExW.argtypes = [ctypes.POINTER(_WNDCLASSEXW)]
    _user32.RegisterClassExW.restype = wintypes.ATOM
    _user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, ctypes.c_void_p]
    _user32.CreateWindowExW.restype = wintypes.HWND
    _user32.UpdateLayeredWindow.argtypes = [wintypes.HWND, wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                                            ctypes.POINTER(wintypes.SIZE), wintypes.HDC, ctypes.POINTER(wintypes.POINT),
                                            wintypes.DWORD, ctypes.POINTER(_BLENDFUNCTION), wintypes.DWORD]
    _user32.UpdateLayeredWindow.restype = wintypes.BOOL
    _user32.GetDC.argtypes = [wintypes.HWND]
    _user32.GetDC.restype = wintypes.HDC
    _user32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    _user32.ReleaseDC.restype = ctypes.c_int
    _user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindow.restype = wintypes.BOOL
    _user32.DestroyWindow.argtypes = [wintypes.HWND]
    _user32.DestroyWindow.restype = wintypes.BOOL
    _user32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.UINT]
    _user32.SetWindowPos.restype = wintypes.BOOL
    _kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    _kernel32.GetModuleHandleW.restype = wintypes.HMODULE
    _gdi32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    _gdi32.CreateCompatibleDC.restype = wintypes.HDC
    _gdi32.DeleteDC.argtypes = [wintypes.HDC]
    _gdi32.DeleteDC.restype = wintypes.BOOL
    _gdi32.CreateDIBSection.argtypes = [wintypes.HDC, ctypes.POINTER(_BITMAPINFO), wintypes.UINT, ctypes.POINTER(ctypes.c_void_p), wintypes.HANDLE, wintypes.DWORD]
    _gdi32.CreateDIBSection.restype = wintypes.HBITMAP
    _gdi32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    _gdi32.SelectObject.restype = wintypes.HGDIOBJ
    _gdi32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    _gdi32.DeleteObject.restype = wintypes.BOOL


_PROTOTYPES_READY = False


def _ensure_prototypes():
    global _PROTOTYPES_READY, _class_atom
    if not _PROTOTYPES_READY:
        _setup_prototypes()
        _PROTOTYPES_READY = True
    if _class_atom:
        return
    wc = _WNDCLASSEXW()
    wc.cbSize = ctypes.sizeof(_WNDCLASSEXW)
    wc.style = 0
    wc.lpfnWndProc = _wndproc
    wc.hInstance = _kernel32.GetModuleHandleW(None)
    wc.lpszClassName = _CLASS_NAME
    atom = _user32.RegisterClassExW(ctypes.byref(wc))
    if not atom:
        err = ctypes.get_last_error()
        if err != 1410:  # ERROR_CLASS_ALREADY_EXISTS
            raise OSError(err, "RegisterClassExW failed")
        atom = 1
    _class_atom = atom


def premultiply_bgra(image: Image.Image) -> bytes:
    """Pillow straight RGBA -> UpdateLayeredWindow 需要的预乘 BGRA（DIB 4 字节/点）。"""
    arr = np.asarray(image.convert("RGBA"), dtype=np.uint32)
    alpha = arr[..., 3:4]
    rgb = ((arr[..., :3] * alpha + 127) // 255).astype(np.uint8)
    out = np.empty((arr.shape[0], arr.shape[1], 4), dtype=np.uint8)
    out[..., 0] = rgb[..., 2]
    out[..., 1] = rgb[..., 1]
    out[..., 2] = rgb[..., 0]
    out[..., 3] = arr[..., 3].astype(np.uint8)
    return out.tobytes()


class LayeredTextOverlay:
    """WS_EX_LAYERED 的透明文字窗；同一线程的 Tk 消息循环自然泵它的消息。"""

    def __init__(self, owner_hwnd: int):
        _ensure_prototypes()
        self.owner = int(owner_hwnd)
        self.hwnd: int | None = None
        self._visible = False
        self._width = 0
        self._height = 0
        self._x = 0
        self._y = 0
        ex = 0x00080000 | 0x00000020 | 0x08000000 | 0x00000080 | 0x00000008  # LAYERED|TRANSPARENT|NOACTIVATE|TOOLWINDOW|TOPMOST
        style = 0x80000000  # WS_POPUP
        hinst = _kernel32.GetModuleHandleW(None)
        hwnd = _user32.CreateWindowExW(ex, _CLASS_NAME, "NEXA text overlay", style, 0, 0, 1, 1, self.owner, None, hinst, None)
        if not hwnd:
            raise OSError(ctypes.get_last_error(), "CreateWindowExW(overlay) failed")
        self.hwnd = int(hwnd)

    def update(self, image: Image.Image, x: int, y: int) -> bool:
        """换一张完整 RGBA 文字层并同步位置；初次调用显示窗口。"""
        if not self.hwnd:
            return False
        w, h = image.size
        screen_dc = _user32.GetDC(None)
        mem_dc = _gdi32.CreateCompatibleDC(screen_dc)
        bmi = _BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # top-down，像素首行对应屏幕顶行
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = 0  # BI_RGB
        bits = ctypes.c_void_p()
        hbmp = _gdi32.CreateDIBSection(mem_dc, ctypes.byref(bmi), 0, ctypes.byref(bits), None, 0)
        old = _gdi32.SelectObject(mem_dc, hbmp)
        ok = False
        try:
            raw = premultiply_bgra(image)
            ctypes.memmove(bits, raw, len(raw))
            dst = wintypes.POINT(int(x), int(y))
            size = wintypes.SIZE(int(w), int(h))
            src = wintypes.POINT(0, 0)
            blend = _BLENDFUNCTION(0, 0, 255, 1)  # AC_SRC_OVER, AC_SRC_ALPHA
            ok = bool(_user32.UpdateLayeredWindow(self.hwnd, screen_dc, ctypes.byref(dst), ctypes.byref(size), mem_dc, ctypes.byref(src), 0, ctypes.byref(blend), 2))
            if not ok:
                log.warning("UpdateLayeredWindow failed: %s", ctypes.get_last_error())
        finally:
            _gdi32.SelectObject(mem_dc, old)
            if hbmp:
                _gdi32.DeleteObject(hbmp)
            if mem_dc:
                _gdi32.DeleteDC(mem_dc)
            if screen_dc:
                _user32.ReleaseDC(None, screen_dc)
        if ok:
            self._width, self._height, self._x, self._y = int(w), int(h), int(x), int(y)
        return ok

    def show(self) -> None:
        if self.hwnd and not self._visible:
            _user32.ShowWindow(self.hwnd, 4)  # SW_SHOWNOACTIVATE
            self._visible = True

    def hide(self) -> None:
        if self.hwnd and self._visible:
            _user32.ShowWindow(self.hwnd, 0)  # SW_HIDE
        self._visible = False

    def move(self, x: int, y: int) -> None:
        if self.hwnd:
            _user32.SetWindowPos(self.hwnd, None, int(x), int(y), 0, 0, 0x0001 | 0x0004 | 0x0010)  # NOSIZE|NOZORDER|NOACTIVATE
            self._x, self._y = int(x), int(y)

    def place_below(self, other_hwnd: int) -> None:
        """插到另一个窗口正下方（输入层要压在文字层上面，否则点不到）。"""
        if self.hwnd and other_hwnd:
            _user32.SetWindowPos(self.hwnd, int(other_hwnd), 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)  # NOSIZE|NOMOVE|NOACTIVATE

    def set_topmost(self, topmost: bool) -> None:
        if self.hwnd:
            after = -1 if topmost else -2
            _user32.SetWindowPos(self.hwnd, after, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)

    def destroy(self) -> None:
        if self.hwnd:
            _user32.DestroyWindow(self.hwnd)
            self.hwnd = None
        self._visible = False
