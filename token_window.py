# -*- coding: utf-8 -*-
"""独立的 Token 用量窗：显示 DSH 回报的真实 token 数，以及按官方价估算的人民币。"""
from __future__ import annotations

import logging
import time
import tkinter as tk
from typing import Callable, Optional

from token_usage import TokenLedger, TokenUsage, format_tokens
from token_pricing import format_cny

log = logging.getLogger("kurisu.tokens")
FONT = "Microsoft YaHei UI"
PAPER = "#FBF9F5"
INK = "#212126"
MUTED = "#686871"
ACCENT = "#315A85"
WARN = "#8A4E21"
BUTTON_BG = "#EFEAE2"
BUTTON_ACTIVE = "#E1D8CB"
CARD_BG = "#F3EFE7"
MIN_W, MIN_H = 440, 640
DEFAULT_W, DEFAULT_H = 580, 700
DEFAULT_HINT = "Token 为 DSH 回报的真实数字；人民币为估算，实际以账单为准"
PARTS = (("input", "未缓存输入"), ("output", "输出"), ("cache_read", "缓存读取"), ("cache_write", "缓存写入"))
NOTE_TEXT = ("只统计 DSH 回报的用量，“总计”包含缓存读取。人民币按 DeepSeek-V4.1-Flash 官方峰谷价估算，"
             "实际以账单为准：低谷每百万 token 缓存命中 ¥0.02、未缓存输入 ¥1、输出 ¥4；"
             "工作日 09:00–12:00、14:00–18:00（北京时间，节假日除外）为高峰，价格翻倍；"
             "缓存写入按未缓存输入计价。每次回复按记入时的价格估算。"
             "中途取消、超时或没有收到用量回报的调用可能漏计。")


class TokenUsageWindow:
    """Token 明细窗。普通 Toplevel（不透明、可激活），与 HUD 的透明输入层无关。"""

    def __init__(self, parent: tk.Misc, ledger: TokenLedger, ui_cfg: Optional[dict] = None,
                 on_persist: Optional[Callable[..., None]] = None):
        self._ledger = ledger
        self.ui_cfg = dict(ui_cfg or {})
        self._persist = on_persist or (lambda **kw: None)
        self._geom_after = None
        self._status_after = None
        self._fit_after = None
        self._wrap = 0
        self._destroyed = False
        self._persist_geom: Optional[tuple[int, int, int, int]] = None
        self._vars: dict[str, tk.StringVar] = {}
        self.visible = False

        w, h, x, y = self._initial_geometry()
        self.win = tk.Toplevel(parent)
        self.win.withdraw()
        self.win.title("NEXA Agent · Token 用量")
        self.win.configure(bg=PAPER)
        self.win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.win.minsize(MIN_W, MIN_H)
        self.topmost = bool(self.ui_cfg.get("token_topmost", True))
        try:
            self.win.attributes("-topmost", self.topmost)
        except tk.TclError:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        self.win.bind("<Escape>", lambda e: self.hide())
        self._build_ui()
        self.win.bind("<Configure>", self._on_configure, add="+")
        self.refresh()

    # ------------------------------------------------------------ geometry / config
    def _initial_geometry(self) -> tuple[int, int, int, int]:
        sw, sh = max(800, self.win_sw()), max(600, self.win_sh())

        def number(key, default):
            v = self.ui_cfg.get(key)
            return int(v) if isinstance(v, (int, float)) and not isinstance(v, bool) else default

        w = max(MIN_W, min(sw - 20, number("token_w", min(DEFAULT_W, sw - 80))))
        h = max(MIN_H, min(sh - 60, number("token_h", min(DEFAULT_H, sh - 120))))
        x = number("token_x", (sw - w) // 2)
        y = number("token_y", max(20, (sh - h) // 2))
        x = max(0, min(x, sw - 120))
        y = max(0, min(y, sh - 80))
        return w, h, x, y

    @staticmethod
    def win_sw() -> int:
        try:
            root = tk._default_root
            return int(root.winfo_screenwidth()) if root is not None else 1920
        except Exception:
            return 1920

    @staticmethod
    def win_sh() -> int:
        try:
            root = tk._default_root
            return int(root.winfo_screenheight()) if root is not None else 1080
        except Exception:
            return 1080

    def _on_configure(self, event) -> None:
        if event.widget is not self.win or self._destroyed:
            return
        try:
            if self.win.state() != "normal":
                return
        except tk.TclError:
            return
        if event.width >= MIN_W and event.height >= MIN_H:
            self._persist_geom = (int(event.x), int(event.y), int(event.width), int(event.height))
        if self._geom_after is not None:
            try:
                self.win.after_cancel(self._geom_after)
            except tk.TclError:
                pass
        self._geom_after = self.win.after(450, self._save_geometry)

    def _cancel_fit(self) -> None:
        if self._fit_after is not None:
            try:
                self.win.after_cancel(self._fit_after)
            except tk.TclError:
                pass
            self._fit_after = None

    def _on_body_configure(self, event) -> None:
        """说明文字随实际宽度换行，避免固定像素换行在不同 DPI 下被裁。"""
        if self._destroyed:
            return
        width = int(getattr(event, "width", 0) or 0)
        if width <= 1:
            return
        wrap = max(160, width - 38)
        if wrap != self._wrap:
            self._wrap = wrap
            for label in (self._error_label, self._note_label, self._status_label):
                try:
                    label.configure(wraplength=wrap)
                except tk.TclError:
                    pass
        self._schedule_fit()

    def _schedule_fit(self) -> None:
        """下一次空闲时按内容所需高度调整最小高度；同一时间只排一次。"""
        if self._destroyed or self._fit_after is not None:
            return
        try:
            self._fit_after = self.win.after_idle(self._fit_height)
        except tk.TclError:
            self._fit_after = None

    def _fit_height(self) -> None:
        self._fit_after = None
        if self._destroyed:
            return
        try:
            if self.win.state() != "normal":
                return
            self.win.update_idletasks()
            minimum = max(MIN_H, int(self.win.winfo_reqheight()))
            if tuple(int(v) for v in self.win.minsize()) != (MIN_W, minimum):
                self.win.minsize(MIN_W, minimum)
            width = int(self.win.winfo_width())
            height = int(self.win.winfo_height())
            if width >= MIN_W and height < minimum:
                self.win.geometry("%dx%d+%d+%d" % (width, minimum, self.win.winfo_x(), self.win.winfo_y()))
        except tk.TclError:
            return

    def _save_geometry(self) -> None:
        self._geom_after = None
        if self._destroyed:
            return
        try:
            if self.win.state() == "normal":
                self._persist_geom = (int(self.win.winfo_x()), int(self.win.winfo_y()),
                                      int(self.win.winfo_width()), int(self.win.winfo_height()))
        except tk.TclError:
            pass
        if self._persist_geom is not None:
            x, y, w, h = self._persist_geom
            self._persist(token_x=x, token_y=y, token_w=w, token_h=h)

    # ------------------------------------------------------------ widgets
    def _button(self, parent, text, command, padx=8):
        return tk.Button(parent, text=text, command=command, font=(FONT, 9), bg=BUTTON_BG, fg=INK,
                         activebackground=BUTTON_ACTIVE, activeforeground=INK, relief="flat", bd=0,
                         padx=padx, pady=4, cursor="hand2", highlightthickness=0)

    def _build_ui(self) -> None:
        win = self.win
        bar = tk.Frame(win, bg=PAPER, padx=12, pady=4)
        bar.pack(side="top", fill="x")
        tk.Label(bar, text="Token 用量", bg=PAPER, fg=INK, font=(FONT, 13, "bold")).pack(side="left", padx=(2, 12))
        self.pin_var = tk.BooleanVar(master=win, value=self.topmost)
        tk.Checkbutton(bar, text="置顶", variable=self.pin_var, command=self._toggle_pin,
                       bg=PAPER, fg=INK, activebackground=PAPER, activeforeground=INK,
                       selectcolor=PAPER, highlightthickness=0, font=(FONT, 9), cursor="hand2").pack(side="right")

        actions = tk.Frame(win, bg=PAPER, padx=12, pady=6)
        actions.pack(side="top", fill="x")
        self._button(actions, "刷新", self.refresh).pack(side="left", padx=(0, 6))
        self._button(actions, "复制用量", self.copy_usage).pack(side="left", padx=(0, 6))
        self._button(actions, "关闭", self.hide).pack(side="left")

        tk.Frame(win, bg="#E6E0D6", height=1).pack(side="top", fill="x")

        footer = tk.Frame(win, bg=PAPER, padx=14, pady=6)
        footer.pack(side="bottom", fill="x")
        self._footer = footer
        self.status_var = tk.StringVar(master=win, value=DEFAULT_HINT)
        self._status_label = tk.Label(footer, textvariable=self.status_var, bg=PAPER, fg=MUTED, font=(FONT, 9),
                                      anchor="w", justify="left", wraplength=MIN_W - 40)
        self._status_label.pack(side="top", fill="x")

        body = tk.Frame(win, bg=PAPER, padx=16, pady=8)
        body.pack(side="top", fill="both", expand=True)
        self._body = body
        self._build_card(body, "最近一次模型回复", "last_")
        self._build_card(body, "累计（本机统计）", "cum_")

        self._started_var = tk.StringVar(master=win)
        tk.Label(body, textvariable=self._started_var, bg=PAPER, fg=MUTED, font=(FONT, 9), anchor="w").pack(side="top", fill="x")
        self._imported_var = tk.StringVar(master=win)
        tk.Label(body, textvariable=self._imported_var, bg=PAPER, fg=MUTED, font=(FONT, 9), anchor="w").pack(side="top", fill="x")
        self._turns_var = tk.StringVar(master=win)
        tk.Label(body, textvariable=self._turns_var, bg=PAPER, fg=MUTED, font=(FONT, 9), anchor="w").pack(side="top", fill="x")
        self._error_var = tk.StringVar(master=win)
        self._error_label = tk.Label(body, textvariable=self._error_var, bg=PAPER, fg=WARN, font=(FONT, 9),
                                     anchor="w", justify="left", wraplength=MIN_W - 60)
        self._error_label.pack(side="top", fill="x", pady=(2, 0))
        self._note_label = tk.Label(body, text=NOTE_TEXT, bg=PAPER, fg=MUTED, font=(FONT, 9),
                                    anchor="w", justify="left", wraplength=MIN_W - 70)
        self._note_label.pack(side="top", fill="x", pady=(4, 0))
        body.bind("<Configure>", self._on_body_configure, add="+")

    def _build_card(self, parent, title: str, prefix: str) -> None:
        card = tk.Frame(parent, bg=CARD_BG, padx=14, pady=9)
        card.pack(side="top", fill="x", pady=(0, 10))
        tk.Label(card, text=title, bg=CARD_BG, fg=MUTED, font=(FONT, 9, "bold")).pack(side="top", anchor="w")
        for key in ("total", "cost") + tuple(k for k, _ in PARTS):
            self._vars[prefix + key] = tk.StringVar(master=self.win)
        total_row = tk.Frame(card, bg=CARD_BG)
        total_row.pack(side="top", anchor="w", pady=(0, 4))
        tk.Label(total_row, textvariable=self._vars[prefix + "total"], bg=CARD_BG, fg=INK,
                 font=(FONT, 20, "bold")).pack(side="left")
        tk.Label(total_row, text=" tokens", bg=CARD_BG, fg=MUTED, font=(FONT, 9)).pack(side="left", anchor="s", pady=(0, 9))
        cost_row = tk.Frame(card, bg=CARD_BG)
        cost_row.pack(side="top", anchor="w", pady=(0, 4))
        tk.Label(cost_row, text="折合人民币（估算）", bg=CARD_BG, fg=MUTED, font=(FONT, 9)).pack(side="left")
        tk.Label(cost_row, textvariable=self._vars[prefix + "cost"], bg=CARD_BG, fg=ACCENT,
                 font=(FONT, 12, "bold")).pack(side="left", padx=(8, 0))
        grid = tk.Frame(card, bg=CARD_BG)
        grid.pack(side="top", fill="x")
        for i, (key, label) in enumerate(PARTS):
            cell = tk.Frame(grid, bg=CARD_BG)
            cell.grid(row=i // 2, column=i % 2, sticky="w", padx=(0, 28), pady=1)
            tk.Label(cell, text=label, bg=CARD_BG, fg=MUTED, font=(FONT, 9)).pack(side="left")
            tk.Label(cell, textvariable=self._vars[prefix + key], bg=CARD_BG, fg=INK,
                     font=(FONT, 9, "bold")).pack(side="left", padx=(8, 0))

    # ------------------------------------------------------------ state
    def _set_card(self, prefix: str, usage: Optional[TokenUsage], empty_text: str,
                  cost: Optional[float] = None) -> None:
        v = self._vars
        if usage is None:
            v[prefix + "total"].set(empty_text)
            v[prefix + "cost"].set("—")
            for key, _ in PARTS:
                v[prefix + key].set("—")
            return
        v[prefix + "total"].set(format_tokens(usage.total_tokens))
        v[prefix + "input"].set(format_tokens(usage.input_tokens))
        v[prefix + "output"].set(format_tokens(usage.output_tokens))
        v[prefix + "cache_read"].set(format_tokens(usage.cache_read_tokens))
        v[prefix + "cache_write"].set(format_tokens(usage.cache_write_tokens))
        v[prefix + "cost"].set(("≈ " + format_cny(cost)) if cost is not None else "—")

    def refresh(self) -> None:
        """重新从 ledger 读取数字；可安全地在窗口销毁后调用。"""
        if self._destroyed:
            return
        try:
            self._set_card("last_", self._ledger.last, "尚无记录", getattr(self._ledger, "last_cost_cny", None))
            self._set_card("cum_", self._ledger.cumulative, "0", getattr(self._ledger, "cost_cny", 0.0))
            self._started_var.set("统计起点：" + time.strftime("%Y-%m-%d %H:%M", time.localtime(self._ledger.started_at)))
            imported = self._ledger.imported if isinstance(self._ledger.imported, dict) else {}
            if imported.get("messages"):
                self._imported_var.set("含历史 DSH 会话 {} 个 / {} 条模型回复".format(
                    imported.get("sessions", 0), imported.get("messages", 0)))
            else:
                self._imported_var.set("")
            if imported.get("messages"):
                self._turns_var.set("升级后已统计 {} 次新回复".format(self._ledger.turns))
            else:
                self._turns_var.set("已统计 {} 次新回复".format(self._ledger.turns))
            err = ""
            if self._ledger.load_error:
                err = "之前保存的用量文件读不出来，已从 0 开始统计；新数据会继续尝试写入。"
            elif self._ledger.save_error:
                err = "用量暂时无法写入本机文件，目前只保留在这次运行的内存里，关闭后会丢失。"
            self._error_var.set(err)
        except (tk.TclError, AttributeError, ValueError):
            log.exception("could not refresh token usage window")
            return
        self._schedule_fit()

    # ------------------------------------------------------------ actions
    def copy_usage(self) -> None:
        if self._destroyed:
            return
        try:
            text = self._ledger.summary_text()
            self.win.clipboard_clear()
            self.win.clipboard_append(text)
            self.win.update_idletasks()
        except tk.TclError:
            self._flash("复制失败，请稍后再试")
            return
        self._flash("已复制用量")

    def _flash(self, message: str) -> None:
        if self._destroyed:
            return
        try:
            self.status_var.set(message)
            if self._status_after is not None:
                try:
                    self.win.after_cancel(self._status_after)
                except tk.TclError:
                    pass
            self._status_after = self.win.after(3500, self._reset_status)
        except tk.TclError:
            pass

    def _reset_status(self) -> None:
        self._status_after = None
        if self._destroyed:
            return
        try:
            self.status_var.set(DEFAULT_HINT)
        except tk.TclError:
            pass

    def _toggle_pin(self) -> None:
        if self._destroyed:
            return
        self.topmost = bool(self.pin_var.get())
        try:
            self.win.attributes("-topmost", self.topmost)
        except tk.TclError:
            pass
        self._persist(token_topmost=self.topmost)
        self._flash("已置顶" if self.topmost else "已取消置顶")

    # ------------------------------------------------------------ visibility
    def show(self) -> None:
        if self._destroyed:
            return
        self.refresh()
        self.win.deiconify()
        self._schedule_fit()
        try:
            self.win.attributes("-topmost", self.topmost)
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass
        self.visible = True

    def hide(self) -> None:
        if self._destroyed:
            return
        self._cancel_fit()
        if self._geom_after is not None:
            try:
                self.win.after_cancel(self._geom_after)
            except tk.TclError:
                pass
            self._geom_after = None
        self._save_geometry()
        self.visible = False
        try:
            self.win.withdraw()
        except tk.TclError:
            pass

    def destroy(self) -> None:
        if self._destroyed:
            return
        self._cancel_fit()
        if self._geom_after is not None:
            try:
                self.win.after_cancel(self._geom_after)
            except tk.TclError:
                pass
            self._geom_after = None
        if self._status_after is not None:
            try:
                self.win.after_cancel(self._status_after)
            except tk.TclError:
                pass
            self._status_after = None
        try:
            self._save_geometry()
        except Exception:
            pass
        self._destroyed = True
        self.visible = False
        try:
            self.win.destroy()
        except tk.TclError:
            pass


__all__ = ["TokenUsageWindow", "PARTS", "NOTE_TEXT", "DEFAULT_HINT"]
