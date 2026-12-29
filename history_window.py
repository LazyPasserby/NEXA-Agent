# -*- coding: utf-8 -*-
"""独立的可选中文字对话窗：原生标题栏移动/缩放、滚轮、搜索、导出。"""
from __future__ import annotations

import logging
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox
from typing import Callable, Optional

from transcript import LABELS, TranscriptEntry, TranscriptStore, format_time, format_transcript
from token_usage import TokenLedger, format_tokens

log = logging.getLogger("kurisu.history")
FONT = "Microsoft YaHei UI"
PAPER = "#FBF9F5"
INK = "#212126"
MUTED = "#686871"
ACCENT = "#315A85"
BUTTON_BG = "#EFEAE2"
BUTTON_ACTIVE = "#E1D8CB"
MIN_W, MIN_H = 460, 320
DEFAULT_W, DEFAULT_H = 720, 640
DEFAULT_HINT = "拖选后按 Ctrl+C 复制 · 右键有更多操作"


class TranscriptWindow:
    """只读对话记录窗。普通 Toplevel（不透明、可激活），与 HUD 的透明输入层无关。"""

    def __init__(self, parent: tk.Misc, store: TranscriptStore, ui_cfg: Optional[dict] = None,
                 on_persist: Optional[Callable[..., None]] = None,
                 confirm_clear: Optional[Callable[[], bool]] = None,
                 choose_export: Optional[Callable[[str, str], object]] = None,
                 show_error: Optional[Callable[[str, str], None]] = None,
                 token_ledger: Optional[TokenLedger] = None,
                 on_open_token_usage: Optional[Callable[[], None]] = None):
        self.store = store
        self.ui_cfg = dict(ui_cfg or {})
        self._persist = on_persist or (lambda **kw: None)
        self._confirm_clear = confirm_clear
        self._choose_export = choose_export
        self._show_error = show_error
        self._token_ledger = token_ledger
        self._open_token_usage = on_open_token_usage
        self._raw: dict[int, TranscriptEntry] = {}
        self._context_entry: Optional[TranscriptEntry] = None
        self._matches: list[tuple[str, str]] = []
        self._match_idx = -1
        self._match_pattern = ""
        self._geom_after = None
        self._status_after = None
        self._has_new = False
        self._destroyed = False
        self._persist_geom: Optional[tuple[int, int, int, int]] = None
        self.visible = False

        w, h, x, y = self._initial_geometry()
        self.win = tk.Toplevel(parent)
        self.win.withdraw()
        self.win.title("NEXA Agent · 对话记录")
        self.win.configure(bg=PAPER)
        self.win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.win.minsize(MIN_W, MIN_H)
        self.topmost = bool(self.ui_cfg.get("transcript_topmost", True))
        try:
            self.win.attributes("-topmost", self.topmost)
        except tk.TclError:
            pass
        self.win.protocol("WM_DELETE_WINDOW", self.hide)
        self._build_ui()
        self.store.subscribe(self._on_store_event)
        self.win.bind("<Configure>", self._on_configure, add="+")
        self.win.bind("<Control-f>", self._focus_search)
        self.win.bind("<Control-F>", self._focus_search)
        self.win.bind("<Escape>", self._on_escape)
        for e in tuple(self.store.entries):
            self._append_entry(e, initial=True)
        self._update_follow_indicator(force=True)

    # ------------------------------------------------------------ geometry / config
    def _initial_geometry(self) -> tuple[int, int, int, int]:
        sw, sh = max(800, self.win_sw()), max(600, self.win_sh())
        def number(key, default):
            v = self.ui_cfg.get(key)
            return int(v) if isinstance(v, (int, float)) else default
        w = max(MIN_W, min(sw - 20, number("transcript_w", min(DEFAULT_W, sw - 80))))
        h = max(MIN_H, min(sh - 60, number("transcript_h", min(DEFAULT_H, sh - 120))))
        x = number("transcript_x", (sw - w) // 2)
        y = number("transcript_y", max(20, (sh - h) // 2))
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

    def _save_geometry(self) -> None:
        self._geom_after = None
        if self._destroyed:
            return
        try:
            if self.win.state() == "normal":
                self._persist_geom = (int(self.win.winfo_x()), int(self.win.winfo_y()), int(self.win.winfo_width()), int(self.win.winfo_height()))
        except tk.TclError:
            pass
        if self._persist_geom is not None:
            x, y, w, h = self._persist_geom
            self._persist(transcript_x=x, transcript_y=y, transcript_w=w, transcript_h=h)

    # ------------------------------------------------------------ widgets
    def _button(self, parent, text, command, padx=6, **kw):
        return tk.Button(parent, text=text, command=command, font=(FONT, 9), bg=BUTTON_BG, fg=INK,
                         activebackground=BUTTON_ACTIVE, activeforeground=INK, relief="flat", bd=0,
                         padx=padx, pady=4, cursor="hand2", highlightthickness=0, **kw)

    def _build_ui(self) -> None:
        win = self.win
        bar = tk.Frame(win, bg=PAPER, padx=12, pady=4)
        bar.pack(side="top", fill="x")
        title = tk.Label(bar, text="对话记录", bg=PAPER, fg=INK, font=(FONT, 13, "bold"))
        title.pack(side="left", padx=(2, 12))
        self.pin_var = tk.BooleanVar(master=win, value=self.topmost)
        pin = tk.Checkbutton(bar, text="置顶", variable=self.pin_var, command=self._toggle_pin,
                             bg=PAPER, fg=INK, activebackground=PAPER, activeforeground=INK,
                             selectcolor=PAPER, highlightthickness=0, font=(FONT, 9), cursor="hand2")
        pin.pack(side="right")
        self.token_button = self._button(bar, self._token_button_text(), self._open_token_usage, padx=8)
        self.token_button.pack(side="right", padx=(0, 10))

        # 操作按钮单独一行，窗口缩到最小宽度时也不会被挤出右边界。

        actions = tk.Frame(win, bg=PAPER, padx=12, pady=6)
        actions.pack(side="top", fill="x")
        self._button(actions, "复制选中", self.copy_selection).pack(side="left", padx=(0, 6))
        self._button(actions, "复制全部", self.copy_all).pack(side="left", padx=(0, 6))
        self._button(actions, "全选", self.select_all).pack(side="left", padx=(0, 6))
        self._button(actions, "导出 TXT", self._export_dialog).pack(side="left", padx=(0, 6))
        self._button(actions, "清空", self._clear_history).pack(side="left", padx=(0, 6))

        search = tk.Frame(win, bg="#F3EFE7", padx=12, pady=7)
        search.pack(side="top", fill="x")
        tk.Label(search, text="查找", bg="#F3EFE7", fg=MUTED, font=(FONT, 9)).pack(side="left")
        self.search_var = tk.StringVar(master=win)
        self.search_entry = tk.Entry(search, textvariable=self.search_var, width=6, font=(FONT, 10), bg="#FFFFFF", fg=INK,
                                     insertbackground=INK, relief="flat", bd=0, highlightthickness=1,
                                     highlightbackground="#D5CFC5", highlightcolor="#7EA5D1")
        self.search_entry.pack(side="left", fill="x", expand=True, padx=(8, 6), ipady=4)
        self._button(search, "上一个 ↑", lambda: self._search_next(True), padx=6).pack(side="left", padx=2)
        self._button(search, "下一个 ↓", lambda: self._search_next(False), padx=6).pack(side="left", padx=2)
        self._button(search, "清除", self.clear_search, padx=6).pack(side="left", padx=2)
        self.match_var = tk.StringVar(master=win, value="")
        tk.Label(search, textvariable=self.match_var, bg="#F3EFE7", fg=MUTED, font=(FONT, 9), width=8).pack(side="left", padx=(8, 0))
        self.search_entry.bind("<Return>", lambda e: self._return_key(e, False))
        self.search_entry.bind("<Shift-Return>", lambda e: self._return_key(e, True))
        self.search_entry.bind("<Escape>", lambda e: self.clear_search(focus_text=True))

        footer = tk.Frame(win, bg=PAPER, padx=14, pady=6)
        footer.pack(side="bottom", fill="x")
        self.status_var = tk.StringVar(master=win, value=DEFAULT_HINT)
        self.status_label = tk.Label(footer, textvariable=self.status_var, bg=PAPER, fg=MUTED, font=(FONT, 9), anchor="w")
        # 第一行完整显示操作提示；第二行放计数和新内容提示，窄窗下互不挤占。
        self.status_label.pack(side="top", fill="x")
        meta = tk.Frame(footer, bg=PAPER)
        meta.pack(side="top", fill="x")
        self.count_var = tk.StringVar(master=win, value="")
        tk.Label(meta, textvariable=self.count_var, bg=PAPER, fg=MUTED, font=(FONT, 9)).pack(side="right")
        self.new_button = self._button(meta, "有新内容 ↓", self._scroll_to_bottom, padx=6)

        tk.Frame(win, bg="#E6E0D6", height=1).pack(side="top", fill="x")
        body = tk.Frame(win, bg=PAPER)
        body.pack(side="top", fill="both", expand=True)
        self.vbar = tk.Scrollbar(body, orient="vertical")
        self.vbar.pack(side="right", fill="y")
        self.text = tk.Text(body, wrap="word", bg=PAPER, fg=INK, relief="flat", bd=0, highlightthickness=0,
                            padx=24, pady=16, font=(FONT, 11), spacing1=2, spacing3=2, undo=False,
                            selectbackground="#B9D8F5", selectforeground="#111111", inactiveselectbackground="#D6E4F2",
                            cursor="xterm", insertwidth=0, yscrollcommand=self._on_text_scroll)
        self.text.pack(side="left", fill="both", expand=True)
        self.vbar.configure(command=self._on_scrollbar)
        self.text.configure(state="disabled")
        self._configure_tags()
        self._bind_text()

    # ------------------------------------------------------------ token summary
    def _token_button_text(self) -> str:
        total = self._token_ledger.cumulative.total_tokens if self._token_ledger is not None else 0
        return "Token " + format_tokens(total)

    def refresh_token_usage(self) -> None:
        if self._destroyed:
            return
        try:
            self.token_button.configure(text=self._token_button_text())
        except tk.TclError:
            pass

    def _open_token_usage(self) -> None:
        cb = self._open_token_usage
        if callable(cb):
            cb()

    def _configure_tags(self) -> None:
        t = self.text
        t.tag_configure("body", spacing3=8)
        t.tag_configure("user_header", foreground=ACCENT, font=(FONT, 9, "bold"), lmargin1=10, spacing1=12, spacing3=2)
        t.tag_configure("assistant_header", foreground="#8A4E21", font=(FONT, 9, "bold"), lmargin1=10, spacing1=12, spacing3=2)
        t.tag_configure("notice_header", foreground=MUTED, font=(FONT, 9, "bold"), lmargin1=10, spacing1=12, spacing3=2)
        t.tag_configure("user_body", background="#EEF5FC", lmargin1=10, lmargin2=10, rmargin=26)
        t.tag_configure("assistant_body", lmargin1=10, lmargin2=10, rmargin=16)
        t.tag_configure("notice_body", foreground="#5C4A1A", background="#FFF5D9", lmargin1=10, lmargin2=10, rmargin=22)
        t.tag_configure("search_hit", background="#FFE48A", foreground="#171717")
        t.tag_configure("search_current", background="#FF9E3D", foreground="#171717")

    def _bind_text(self) -> None:
        self.text.bind("<Control-c>", self._ctrl_c)
        self.text.bind("<Control-C>", self._ctrl_c)
        self.text.bind("<Control-a>", self._ctrl_a)
        self.text.bind("<Control-A>", self._ctrl_a)
        self.text.bind("<Control-f>", self._focus_search)
        self.text.bind("<Control-F>", self._focus_search)
        self.text.bind("<MouseWheel>", self._on_mousewheel)
        self.text.bind("<Button-3>", self._show_context_menu)
        for seq in ("<<Paste>>", "<<Cut>>", "<<Clear>>", "<Control-v>", "<Control-V>", "<Control-x>", "<Control-X>"):
            self.text.bind(seq, lambda e: "break")
        self.context_menu = tk.Menu(self.win, tearoff=0)
        self.context_menu.add_command(label="复制选中", command=self.copy_selection)
        self.context_menu.add_command(label="复制这条发言", command=self._copy_context_entry)
        self.context_menu.add_separator()
        self.context_menu.add_command(label="复制全部", command=self.copy_all)
        self.context_menu.add_command(label="全选", command=self.select_all)
        self.context_menu.add_command(label="查找…", command=lambda: self._focus_search(None))

    # ------------------------------------------------------------ visibility
    def show(self) -> None:
        if self._destroyed:
            return
        self.win.deiconify()
        try:
            self.win.attributes("-topmost", self.topmost)
            self.win.lift()
            self.win.focus_force()
        except tk.TclError:
            pass
        self.visible = True
        self._update_follow_indicator(force=True)

    def hide(self) -> None:
        if self._destroyed:
            return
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
        self._save_geometry()
        self._destroyed = True
        self.visible = False
        try:
            self.win.destroy()
        except tk.TclError:
            pass

    def _toggle_pin(self) -> None:
        self.topmost = bool(self.pin_var.get())
        try:
            self.win.attributes("-topmost", self.topmost)
        except tk.TclError:
            pass
        self._persist(transcript_topmost=self.topmost)
        self._flash("已开启置顶" if self.topmost else "已取消置顶")

    # ------------------------------------------------------------ store rendering
    def _on_store_event(self, event: str, entry: Optional[TranscriptEntry]) -> None:
        if self._destroyed:
            return
        if event == "clear":
            self._clear_widget()
        elif event == "add" and entry is not None:
            self._append_entry(entry)

    def _clear_widget(self) -> None:
        t = self.text
        t.configure(state="normal")
        t.delete("1.0", "end")
        t.configure(state="disabled")
        self._raw.clear()
        self._has_new = False
        self.new_button.pack_forget()
        self._matches = []
        self._match_idx = -1
        self._match_pattern = ""
        self.match_var.set("")
        self._update_count()

    def _append_entry(self, e: TranscriptEntry, initial: bool = False) -> None:
        t = self.text
        was_bottom = self._at_bottom() if not initial else True
        self._raw[e.id] = e
        msg_tag = "msg_%d" % e.id
        role_tag = e.role if e.role in ("user", "assistant", "notice") else "notice"
        t.configure(state="normal")
        try:
            if t.compare("end-1c", ">", "1.0"):
                t.insert("end-1c", "\n\n")
            header = "%s  ·  %s" % (LABELS.get(e.role, "NEXA"), format_time(e.ts))
            t.insert("end-1c", header, (role_tag + "_header", msg_tag))
            t.insert("end-1c", "\n", (role_tag + "_header", msg_tag))
            t.insert("end-1c", e.text, ("body", role_tag + "_body", msg_tag))
        finally:
            t.configure(state="disabled")
        self._update_count()
        if initial or was_bottom:
            self._scroll_to_bottom()
        else:
            self._has_new = True
            if not self.new_button.winfo_ismapped():
                self.new_button.pack(side="right", padx=(0, 8))
        if self._match_pattern:
            self._search_next(False, reset=True)

    def _update_count(self) -> None:
        self.count_var.set("共 %d 条 · 仅存本机" % len(self.store.entries))

    def _at_bottom(self) -> bool:
        try:
            return float(self.text.yview()[1]) >= 0.999
        except (tk.TclError, IndexError):
            return True

    def _scroll_to_bottom(self) -> None:
        if self._destroyed:
            return
        try:
            self.text.yview_moveto(1.0)
            self._has_new = False
            self.new_button.pack_forget()
        except tk.TclError:
            pass

    def _update_follow_indicator(self, force: bool = False) -> None:
        if self._destroyed or not self.visible:
            return
        try:
            bottom = self._at_bottom()
            if bottom and (self._has_new or force):
                self._has_new = False
                self.new_button.pack_forget()
            elif self._has_new and not self.new_button.winfo_ismapped():
                self.new_button.pack(side="right", padx=(0, 8))
        except tk.TclError:
            pass

    def _on_text_scroll(self, first, last) -> None:
        try:
            self.vbar.set(first, last)
            if self._destroyed:
                return
            if float(last) >= 0.999 and self._has_new:
                self.win.after_idle(self._update_follow_indicator)
        except tk.TclError:
            pass
    def _on_scrollbar(self, *args) -> None:
        self.text.yview(*args)
        self._update_follow_indicator()

    def _on_mousewheel(self, event):
        if event.delta:
            self.text.yview_scroll(-int(event.delta / 120) or (-1 if event.delta > 0 else 1), "units")
            self._update_follow_indicator()
        return "break"

    # ------------------------------------------------------------ clipboard / select
    def _selected_text(self) -> str:
        try:
            return str(self.text.get("sel.first", "sel.last"))
        except tk.TclError:
            return ""

    def _set_clipboard(self, text: str) -> bool:
        try:
            self.win.clipboard_clear()
            self.win.clipboard_append(text)
            self.win.update_idletasks()
            return True
        except tk.TclError as exc:
            log.warning("Clipboard unavailable: %s", exc)
            return False

    def copy_selection(self) -> bool:
        text = self._selected_text()
        if not text:
            self._flash("还没有选中文字：按住鼠标左键拖过要复制的字")
            return False
        ok = self._set_clipboard(text)
        self._flash("已复制选中的 %d 个字符" % len(text) if ok else "复制失败，请再试一次")
        return ok

    def copy_all(self) -> bool:
        if not self.store.entries:
            self._flash("还没有对话可以复制")
            return False
        text = format_transcript(self.store.entries)
        ok = self._set_clipboard(text)
        self._flash("已复制全部对话（%d 个字符）" % len(text) if ok else "复制失败，请再试一次")
        return ok

    def select_all(self) -> bool:
        try:
            if self.text.compare("end-1c", "<=", "1.0"):
                self._flash("还没有对话可以选取")
                return False
            self.text.tag_remove("sel", "1.0", "end")
            self.text.tag_add("sel", "1.0", "end-1c")
            self.text.mark_set("insert", "1.0")
            self.text.focus_set()
            self._flash("已选中全部文字：按 Ctrl+C 复制")
            return True
        except tk.TclError:
            return False

    def _ctrl_c(self, event=None):
        self.copy_selection()
        return "break"

    def _ctrl_a(self, event=None):
        self.select_all()
        return "break"

    def _entry_tag_at(self, index: str) -> Optional[TranscriptEntry]:
        try:
            for tag in self.text.tag_names(index):
                if tag.startswith("msg_") and tag[4:].isdigit():
                    return self._raw.get(int(tag[4:]))
        except tk.TclError:
            pass
        return None

    def _show_context_menu(self, event):
        try:
            idx = self.text.index("@%d,%d" % (event.x, event.y))
        except tk.TclError:
            return "break"
        self._context_entry = self._entry_tag_at(idx)
        try:
            self.context_menu.entryconfigure(1, state=("normal" if self._context_entry else "disabled"))
            self.context_menu.tk_popup(event.x_root, event.y_root)
        finally:
            try:
                self.context_menu.grab_release()
            except tk.TclError:
                pass
        return "break"

    def _copy_context_entry(self) -> bool:
        if self._context_entry is None:
            return False
        text = self._context_entry.text
        ok = self._set_clipboard(text)
        self._flash("已复制这条发言（%d 个字符）" % len(text) if ok else "复制失败，请再试一次")
        return ok

    # ------------------------------------------------------------ search
    def _focus_search(self, event=None):
        self.search_entry.focus_set()
        self.search_entry.select_range(0, "end")
        return "break"

    def _on_escape(self, event=None):
        if self.win.focus_get() is self.search_entry:
            self.clear_search(focus_text=True)
            return "break"
        return None

    def _return_key(self, event, backwards: bool):
        self._search_next(backwards)
        return "break"

    def clear_search(self, focus_text: bool = False) -> None:
        self.search_var.set("")
        self._match_pattern = ""
        self._matches = []
        self._match_idx = -1
        self.match_var.set("")
        try:
            self.text.tag_remove("search_hit", "1.0", "end")
            self.text.tag_remove("search_current", "1.0", "end")
            if focus_text:
                self.text.focus_set()
        except tk.TclError:
            pass

    def _search_next(self, backwards: bool = False, reset: bool = False) -> bool:
        """Enter/下一个从当前位置往后找，到头回绕；上一个反向。"""
        pattern = self.search_var.get()
        if not pattern:
            self.clear_search()
            self._flash("在上面的输入框里输入要查找的字或词")
            return False
        t = self.text
        try:
            t.tag_remove("search_hit", "1.0", "end")
            t.tag_remove("search_current", "1.0", "end")
            if reset or pattern != self._match_pattern:
                pairs: list[tuple[str, str]] = []
                pos = "1.0"
                while True:
                    idx = t.search(pattern, pos, "end-1c", nocase=True)
                    if not idx:
                        break
                    end = t.index("%s+%dc" % (idx, len(pattern)))
                    pairs.append((idx, end))
                    if t.compare(end, "<=", pos):
                        break
                    pos = end
                self._matches = pairs
                self._match_pattern = pattern
                self._match_idx = -1
            for idx, end in self._matches:
                t.tag_add("search_hit", idx, end)
            if not self._matches:
                self._match_idx = -1
                self.match_var.set("没有找到")
                self._flash("没有找到“%s”" % pattern)
                return False
            if self._match_idx < 0:
                self._match_idx = len(self._matches) - 1 if backwards else 0
            else:
                self._match_idx = (self._match_idx + (-1 if backwards else 1)) % len(self._matches)
            idx, end = self._matches[self._match_idx]
            t.tag_add("search_current", idx, end)
            t.tag_raise("search_hit")
            t.tag_raise("search_current")
            t.see(end)
            t.see(idx)
            self.match_var.set("%d / %d 处" % (self._match_idx + 1, len(self._matches)))
            return True
        except tk.TclError as exc:
            log.debug("Search failed: %s", exc)
            self._matches = []
            self._match_pattern = pattern
            self._match_idx = -1
            self.match_var.set("没有找到")
            return False

    # ------------------------------------------------------------ export / clear / status
    def export_to(self, path) -> bool:
        """直接写给指定路径（UI 文件对话框也调用这里）。UTF-8 带 BOM，记事本可直接打开。"""
        try:
            if not self.store.entries:
                self._flash("还没有对话可以导出")
                return False
            # 明确 LF，避免 Windows 文本模式把导出的换行悄悄改成 CRLF。
            with open(path, "w", encoding="utf-8-sig", newline="\n") as fh:
                fh.write(format_transcript(self.store.entries))
            self._flash("已导出到：%s" % Path(path).name)
            return True
        except OSError as exc:
            log.warning("Could not export transcript: %s", exc)
            if self._show_error is not None:
                self._show_error("导出失败", "无法保存这个文件：\n%s" % exc)
            else:
                messagebox.showerror("导出失败", "无法保存这个文件：\n%s" % exc, parent=self.win)
            return False

    def _export_dialog(self) -> None:
        if not self.store.entries:
            self._flash("还没有对话可以导出")
            return
        initial = "NEXA-对话-" + time.strftime("%Y%m%d-%H%M") + ".txt"
        if self._choose_export is not None:
            try:
                path = self._choose_export("导出对话记录", initial)
            except Exception as exc:
                log.warning("Export dialog failed: %s", exc)
                return
        else:
            path = filedialog.asksaveasfilename(parent=self.win, title="导出对话记录", initialfile=initial,
                                                  defaultextension=".txt", filetypes=[("文本文件", "*.txt"), ("所有文件", "*.*")])
        if path:
            self.export_to(path)

    def _clear_history(self) -> None:
        if not self.store.entries:
            self._flash("还没有记录可以清空")
            return
        try:
            if self._confirm_clear is not None:
                yes = bool(self._confirm_clear())
            else:
                yes = bool(messagebox.askyesno("清空对话记录", "确定清空本机保存的全部对话吗？\n清空后不能恢复；需要留档请先导出 TXT。", parent=self.win, icon="warning"))
        except Exception as exc:
            log.warning("Clear confirmation failed: %s", exc)
            return
        if yes:
            self.store.clear()
            self._flash("已清空本机对话记录")

    def _flash(self, message: str) -> None:
        if self._destroyed:
            return
        self.status_var.set(message)
        if self._status_after is not None:
            try:
                self.win.after_cancel(self._status_after)
            except tk.TclError:
                pass
        try:
            self._status_after = self.win.after(4200, lambda: (self.status_var.set(DEFAULT_HINT), setattr(self, "_status_after", None)))
        except tk.TclError:
            self._status_after = None
