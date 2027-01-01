# -*- coding: utf-8 -*-
"""Safe, allow-listed desktop tools. No arbitrary shell or file-deletion tool is exposed."""
from __future__ import annotations

import ctypes
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any

from config import DATA, SCREENSHOTS, strip_punct

log = logging.getLogger("kurisu.tools")

try:
    import pythoncom
    import win32api
    import win32clipboard
    import win32con
    import win32gui
    import win32process
    import win32com.client
    HAS_WIN32 = True
except Exception:  # pragma: no cover - allows import on non-Windows CI
    HAS_WIN32 = False


def _ok(message: str, **extra: Any) -> dict:
    return {"ok": True, "message": message, **extra}


def _fail(message: str, **extra: Any) -> dict:
    return {"ok": False, "message": message, **extra}


WEEKDAYS = ["星期一", "星期二", "星期三", "星期四", "星期五", "星期六", "星期日"]

# 应用别名：直接命令，或交给开始菜单按关键词搜索。
APP_ALIASES = {
    "记事本": ("exe", "notepad.exe", "记事本"), "notepad": ("exe", "notepad.exe", "记事本"),
    "计算器": ("exe", "calc.exe", "计算器"), "calculator": ("exe", "calc.exe", "计算器"),
    "画图": ("exe", "mspaint.exe", "画图"), "paint": ("exe", "mspaint.exe", "画图"),
    "资源管理器": ("exe", "explorer.exe", "文件资源管理器"), "文件资源管理器": ("exe", "explorer.exe", "文件资源管理器"),
    "我的电脑": ("exe", "explorer.exe", "文件资源管理器"), "此电脑": ("exe", "explorer.exe", "文件资源管理器"),
    "控制面板": ("exe", "control.exe", "控制面板"), "任务管理器": ("exe", "taskmgr.exe", "任务管理器"),
    "终端": ("exe", "wt.exe", "终端"), "windows终端": ("exe", "wt.exe", "终端"),
    "命令提示符": ("exe", "cmd.exe", "命令提示符"),
    "设置": ("shell", "ms-settings:", "设置"), "windows设置": ("shell", "ms-settings:", "设置"),
    "回收站": ("shell", "shell:RecycleBinFolder", "回收站"),
    "计算器应用": ("exe", "calc.exe", "计算器"),
    "edge": ("browser", "msedge.exe", "Microsoft Edge"), "microsoftedge": ("browser", "msedge.exe", "Microsoft Edge"),
    "浏览器": ("browser", "default", "默认浏览器"), "默认浏览器": ("browser", "default", "默认浏览器"),
    "chrome": ("browser", "chrome.exe", "Google Chrome"), "谷歌浏览器": ("browser", "chrome.exe", "Google Chrome"),
    "firefox": ("browser", "firefox.exe", "Firefox"),
    "word": ("app", "word", "Word"), "microsoftword": ("app", "word", "Word"),
    "excel": ("app", "excel", "Excel"), "microsoft excel": ("app", "excel", "Excel"),
    "powerpoint": ("app", "powerpoint", "PowerPoint"), "ppt": ("app", "powerpoint", "PowerPoint"),
    "wps": ("app", "wps", "WPS Office"), "wps文字": ("app", "wps", "WPS Office"),
    "微信": ("app", "wechat", "微信"), "wechat": ("app", "wechat", "微信"),
    "qq": ("app", "qq", "QQ"), "腾讯qq": ("app", "qq", "QQ"),
    "网易云音乐": ("app", "网易云音乐", "网易云音乐"), "网易云": ("app", "网易云音乐", "网易云音乐"),
    "steam": ("app", "steam", "Steam"), "钉钉": ("app", "钉钉", "钉钉"), "飞书": ("app", "飞书", "飞书"),
    "vscode": ("app", "visual studio code", "Visual Studio Code"), "visualstudiocode": ("app", "visual studio code", "Visual Studio Code"),
    "code": ("app", "visual studio code", "Visual Studio Code"),
    "截图工具": ("exe", "snippingtool.exe", "截图工具"),
}

SITES = {
    "百度": "https://www.baidu.com", "baidu": "https://www.baidu.com", "必应": "https://cn.bing.com", "bing": "https://cn.bing.com",
    "b站": "https://www.bilibili.com", "bilibili": "https://www.bilibili.com", "哔哩哔哩": "https://www.bilibili.com",
    "知乎": "https://www.zhihu.com", "zhihu": "https://www.zhihu.com", "微博": "https://weibo.com",
    "github": "https://github.com", "淘宝": "https://www.taobao.com", "天猫": "https://www.tmall.com", "京东": "https://www.jd.com",
    "网易云音乐": "https://music.163.com", "qq音乐": "https://y.qq.com", "酷狗音乐": "https://www.kugou.com",
    "抖音": "https://www.douyin.com", "小红书": "https://www.xiaohongshu.com", "豆瓣": "https://www.douban.com",
    "翻译": "https://fanyi.baidu.com", "地图": "https://map.baidu.com", "高德地图": "https://ditu.amap.com",
    "邮件": "https://mail.qq.com", "qq邮箱": "https://mail.qq.com", "deepseek": "https://chat.deepseek.com",
    "豆包": "https://www.doubao.com", "kimi": "https://www.kimi.com", "youtube": "https://www.youtube.com",
}

SITE_SEARCH = {
    "b站": "https://search.bilibili.com/all?keyword={}", "bilibili": "https://search.bilibili.com/all?keyword={}", "哔哩哔哩": "https://search.bilibili.com/all?keyword={}",
    "百度": "https://www.baidu.com/s?wd={}", "知乎": "https://www.zhihu.com/search?type=content&q={}",
    "github": "https://github.com/search?q={}", "淘宝": "https://s.taobao.com/search?q={}", "京东": "https://search.jd.com/Search?keyword={}",
    "小红书": "https://www.xiaohongshu.com/search_result?keyword={}", "豆瓣": "https://www.douban.com/search?q={}",
    "微博": "https://s.weibo.com/weibo?q={}", "youtube": "https://www.youtube.com/results?search_query={}",
}

FOLDER_ALIASES = {
    "桌面": "Desktop", "desktop": "Desktop", "下载": "Downloads", "下载文件夹": "Downloads", "downloads": "Downloads",
    "文档": "Documents", "documents": "Documents", "图片": "Pictures", "pictures": "Pictures",
    "音乐": "Music", "music": "Music", "视频": "Videos", "videos": "Videos",
}

KEY_NAMES = {
    "ctrl": "ctrl", "control": "ctrl", "alt": "alt", "shift": "shift", "win": "cmd", "cmd": "cmd", "command": "cmd",
    "enter": "enter", "return": "enter", "esc": "esc", "escape": "esc", "tab": "tab", "space": "space",
    "backspace": "backspace", "delete": "delete", "del": "delete", "insert": "insert", "home": "home", "end": "end",
    "pageup": "page_up", "pagedown": "page_down", "pgup": "page_up", "pgdn": "page_down",
    "up": "up", "down": "down", "left": "left", "right": "right", "uparrow": "up", "downarrow": "down", "leftarrow": "left", "rightarrow": "right",
    "capslock": "caps_lock", "printscreen": "print_screen", "prtsc": "print_screen", "pause": "pause", "menu": "menu",
    "volumeup": "media_volume_up", "volumedown": "media_volume_down", "volumemute": "media_volume_mute",
    "media_play_pause": "media_play_pause", "media_next": "media_next", "media_previous": "media_previous",
    "+": "plus", "plus": "plus", "-": "minus", "minus": "minus",
    **{f"f{i}": f"f{i}" for i in range(1, 13)},
}

KEY_DISPLAY = {"ctrl": "Ctrl", "alt": "Alt", "shift": "Shift", "win": "Win", "enter": "回车", "esc": "Esc", "tab": "Tab", "space": "空格", "delete": "Delete", "backspace": "Backspace"}

POWER_ACTIONS = {
    "lock": ("锁定电脑", lambda: ctypes.windll.user32.LockWorkStation()),
    "sleep": ("让电脑睡眠", lambda: subprocess.Popen(["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"])),
    "shutdown": ("关机", lambda: subprocess.Popen(["shutdown", "/s", "/t", "30"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))),
    "restart": ("重启", lambda: subprocess.Popen(["shutdown", "/r", "/t", "30"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))),
    "signout": ("注销", lambda: subprocess.Popen(["shutdown", "/l"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))),
    "cancel_shutdown": ("取消关机", lambda: subprocess.Popen(["shutdown", "/a"], creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))),
}


class ToolRegistry:
    """Executes actions requested by the rule parser or LLM, after policy checks."""

    def __init__(self, dry_run: bool = False):
        self.dry_run = dry_run
        self._links_cache: tuple[float, list[tuple[str, str]]] | None = None
        self._lock = threading.RLock()

    # ---------------------------- policy layer ----------------------------
    def policy(self, name: str, args: dict) -> str:
        normalized = [KEY_NAMES.get(t, t) for t in self._key_tokens(str(args.get("keys", "")))]
        if not self.dry_run and name in ("type_text", "press_keys") and self._foreground_process() in {
            "cmd.exe", "powershell.exe", "pwsh.exe", "wt.exe", "windowsterminal.exe",
            "conhost.exe", "mintty.exe", "bash.exe", "wsl.exe",
        }:
            # Typing into a terminal would turn the assistant into an unrestricted shell.
            return "blocked"
        if name == "press_keys":
            tokens = normalized
            s = set(tokens)
            if "cmd" in s and "r" in s:
                return "blocked"
            if s == {"alt", "f4"} or s == {"delete"}:
                return "confirm"
        if name == "system_power":
            action = str(args.get("action", "")).lower()
            if action in ("shutdown", "restart", "signout", "sleep"):
                return "confirm"
        return "auto"

    @staticmethod
    def _foreground_process() -> str:
        if not HAS_WIN32:
            return ""
        try:
            import psutil
            _, pid = win32process.GetWindowThreadProcessId(win32gui.GetForegroundWindow())
            return psutil.Process(pid).name().lower()
        except Exception:
            return ""

    def confirm_message(self, name: str, args: dict) -> str:
        if name == "press_keys":
            keys = str(args.get("keys", ""))
            tokens = [KEY_NAMES.get(t, t) for t in self._key_tokens(keys)]
            if tokens == ["alt", "f4"]:
                return "这会关闭当前窗口，未保存的内容可能会丢失。确认关闭吗？请说确认或取消。"
            if tokens == ["delete"]:
                return "这会删除当前选中的内容。确认删除吗？请说确认或取消。"
            return f"即将按下 {keys}，确认继续吗？请说确认或取消。"
        if name == "system_power":
            action = str(args.get("action", "")).lower()
            label = POWER_ACTIONS.get(action, ("执行操作", None))[0]
            if action in ("shutdown", "restart"):
                return f"即将{label}。请先保存好正在编辑的内容。确认{label}吗？请说确认或取消。"
            return f"即将{label}。确认吗？请说确认或取消。"
        return "这个操作需要确认。请说确认或取消。"

    def execute(self, name: str, args: dict | None = None, confirmed: bool = False) -> dict:
        args = args if isinstance(args, dict) else {}
        if name not in HANDLERS:
            return _fail(f"没有这个能力：{name}")
        risk = self.policy(name, args)
        if risk == "blocked":
            return _fail("这个操作出于安全考虑不能执行。")
        if risk == "confirm" and not confirmed:
            return {"ok": False, "needs_confirmation": True, "tool": name, "args": args, "message": self.confirm_message(name, args)}
        if self.dry_run and name not in ("get_time", "get_system_status", "list_windows"):
            preview = self.confirm_message(name, args) if risk == "confirm" else self._preview(name, args)
            return {"ok": True, "message": f"测试模式，未实际执行：{preview}", "dry_run": True}
        try:
            with self._lock:
                result = HANDLERS[name](self, args)
            if result.get("ok") and risk == "confirm":
                result["confirmed_action"] = True
            return result
        except Exception as exc:  # tools must never crash the assistant
            return _fail(f"操作没有成功：{type(exc).__name__}")

    def _preview(self, name: str, args: dict) -> str:
        simple = {
            "open_app": lambda: f"打开应用 {args.get('name', '')}", "open_url": lambda: f"打开网页 {args.get('url', '')}",
            "open_folder": lambda: f"打开文件夹 {args.get('path', '')}", "search_web": lambda: f"搜索 {args.get('query', '')}",
            "type_text": lambda: f"输入文字 {str(args.get('text', ''))[:40]}", "click_screen": lambda: f"点击屏幕 {args.get('x')}, {args.get('y')}",
            "move_mouse": lambda: f"移动鼠标到 {args.get('x')}, {args.get('y')}", "scroll": lambda: f"滚动 {args.get('amount')} 格",
            "focus_window": lambda: f"切换到窗口 {args.get('title', '')}", "screenshot": lambda: "截图", "adjust_volume": lambda: f"调节音量 {args.get('action', '')}",
            "media_control": lambda: f"媒体控制 {args.get('action', '')}", "save_note": lambda: "保存笔记", "press_keys": lambda: f"按下 {args.get('keys', '')}",
        }
        fn = simple.get(name)
        return fn() if fn else name

    # ---------------------------- helpers ----------------------------
    def _kb(self):
        from pynput.keyboard import Controller
        return Controller()

    def _key_tokens(self, keys: str) -> list[str]:
        raw = re.split(r"\s*\+\s*|\s+", str(keys or "").strip().lower())
        return [t for t in raw if t]

    def _resolve_key(self, token: str):
        from pynput.keyboard import Key
        name = KEY_NAMES.get(token, token)
        if hasattr(Key, name):
            return getattr(Key, name)
        if len(token) == 1:
            return token
        raise ValueError(f"不认识的按键：{token}")

    def tap_combo(self, keys: str) -> None:
        tokens = self._key_tokens(keys)
        resolved = [self._resolve_key(t) for t in tokens]
        kb = self._kb()
        pressed = []
        try:
            for key in resolved:
                kb.press(key)
                pressed.append(key)
                time.sleep(0.025)
            time.sleep(0.04)
        finally:
            for key in reversed(pressed):
                try:
                    kb.release(key)
                except Exception:
                    pass

    # ---------------------------- handlers ----------------------------
    def h_open_app(self, args: dict) -> dict:
        query = str(args.get("name", "")).strip()
        if not query:
            return _fail("要打开哪个应用呢？")
        key = re.sub(r"\s+", "", query.lower())
        entry = APP_ALIASES.get(key)
        if not entry:
            from app_index import clean_query
            entry = APP_ALIASES.get(clean_query(query))
        if entry:
            kind, value, display = entry
            if kind == "exe":
                exe = shutil.which(value) or value
                subprocess.Popen([exe], cwd=str(Path.home()), creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                return _ok(f"已打开{display}。", app=display)
            if kind == "shell":
                os.startfile(value)  # type: ignore[attr-defined]
                return _ok(f"已打开{display}。", app=display)
            if kind == "browser":
                if value == "default":
                    os.startfile("https://cn.bing.com")  # type: ignore[attr-defined]
                    return _ok("已打开浏览器。", app=display)
                exe = shutil.which(value)
                if exe:
                    subprocess.Popen([exe], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
                    return _ok(f"已打开{display}。", app=display)
                query = display
            elif kind == "app":
                query = value
        # 0) 本机应用索引：开始菜单 / 桌面 / App Paths / 注册表，支持拼音同音与近音，全程离线。
        try:
            import app_index
            idx = app_index.get_index()
            hits = idx.find(query, limit=4)
        except Exception:
            hits = []
            idx = None
            log.warning("App index lookup failed for %r", query, exc_info=True)
        for hit in hits:
            if hit.score < 0.5 or hit.kind == "stub":
                continue
            launched = self._launch_index_entry(hit)
            if not launched:
                continue
            try:
                if idx is not None and hit.score < 0.999:
                    idx.remember(query, hit)
            except Exception:
                pass
            return _ok(f"已打开{hit.name}。", app=hit.name, matched_by="index")
        # 1) 开始菜单快捷方式（覆盖大多数已安装桌面软件）
        links = self._start_menu_links()
        nq = re.sub(r"\s+", "", query.lower())
        exact, partial = [], []
        for name, path in links:
            nn = re.sub(r"\s+", "", name.lower())
            if nn == nq:
                exact.append((name, path))
            elif nq and (nq in nn or nn in nq) and len(nn) <= len(nq) + 12:
                partial.append((name, path))
        chosen = (exact or sorted(partial, key=lambda x: len(x[0])))[:1]
        if chosen:
            name, path = chosen[0]
            os.startfile(path)  # type: ignore[attr-defined]
            return _ok(f"已打开{name}。", app=name)
        # 2) PATH 中的可执行程序
        if re.fullmatch(r"[A-Za-z0-9 _.\-]+", query):
            exe = shutil.which(query) or shutil.which(query + ".exe")
            if exe:
                subprocess.Popen([exe], creationflags=getattr(subprocess, "DETACHED_PROCESS", 0))
                return _ok(f"已打开{query}。", app=query)
        return _fail(f"开始菜单里没有找到“{query}”。可以告诉我它的快捷方式全名，或者先手动打开一次。")

    def _launch_index_entry(self, hit) -> bool:
        """Start whatever the index found. Shortcuts go through the shell so
        their arguments and working directory are honoured; bare executables
        from the registry are started directly."""
        try:
            if hit.source in ("start_user", "start_common", "desktop_user", "desktop_common") and Path(hit.path).exists():
                os.startfile(hit.path)  # type: ignore[attr-defined]
                return True
            target = hit.target or hit.path
            ext = Path(target).suffix.lower()
            if ext == ".exe" and Path(target).exists():
                subprocess.Popen([target], cwd=str(Path(target).parent), creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
                return True
            if ext in (".bat", ".cmd", ".url", ".lnk") and Path(target).exists():
                os.startfile(target)  # type: ignore[attr-defined]
                return True
        except Exception:
            log.warning("Could not launch indexed app %r (%s)", getattr(hit, "name", ""), getattr(hit, "target", ""), exc_info=True)
        return False

    def _start_menu_links(self) -> list[tuple[str, str]]:
        now = time.time()
        if self._links_cache and now - self._links_cache[0] < 180:
            return self._links_cache[1]
        links: list[tuple[str, str]] = []
        roots = [Path(os.environ.get("APPDATA", "")) / "Microsoft/Windows/Start Menu/Programs", Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Microsoft/Windows/Start Menu/Programs"]
        for root in roots:
            try:
                for p in root.rglob("*.lnk"):
                    links.append((p.stem, str(p)))
            except OSError:
                pass
        self._links_cache = (now, links)
        return links

    def h_open_url(self, args: dict) -> dict:
        url = str(args.get("url", "")).strip()
        if not url:
            return _fail("要打开哪个网址？")
        key = re.sub(r"\s+", "", url.lower())
        if key in SITES:
            url = SITES[key]
        elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.\-]*://", url):
            url = "https://" + url
        parsed = urllib.parse.urlparse(url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return _fail("这个网址看起来不对，我只打开 http 或 https 网页。")
        import webbrowser
        webbrowser.open(url, new=2)
        host = parsed.netloc
        return _ok("已在浏览器打开。", url=url, host=host)

    def h_open_folder(self, args: dict) -> dict:
        raw = strip_punct(str(args.get("path", ""))).strip(" \"'“”")
        if not raw:
            return _fail("要打开哪个文件夹？")
        raw = raw.replace("文件夹", "").strip() or "文档"
        home = Path.home()
        low = raw.lower()
        if "回收站" in raw or low == "recyclebin":
            os.startfile("shell:RecycleBinFolder")  # type: ignore[attr-defined]
            return _ok("已打开回收站。")
        if raw in ("主目录", "用户目录", "个人文件夹", "home"):
            os.startfile(str(home))  # type: ignore[attr-defined]
            return _ok("已打开用户文件夹。")
        val = FOLDER_ALIASES.get(low) or FOLDER_ALIASES.get(raw)
        if val:
            p = home / val
            if p.exists():
                os.startfile(str(p))  # type: ignore[attr-defined]
                return _ok(f"已打开{raw}文件夹。", path=str(p))
        p = Path(os.path.expandvars(os.path.expanduser(raw)))
        if p.exists():
            if p.is_dir():
                os.startfile(str(p))  # type: ignore[attr-defined]
                return _ok(f"已打开文件夹 {p.name}。", path=str(p))
            subprocess.Popen(["explorer", "/select,", str(p)])
            return _ok(f"已定位到文件 {p.name}。", path=str(p))
        return _fail(f"没有找到“{raw}”这个文件夹。")

    def h_search_web(self, args: dict) -> dict:
        query = str(args.get("query", "")).strip()
        if not query:
            return _fail("想搜索什么内容？")
        url = "https://www.baidu.com/s?wd=" + urllib.parse.quote_plus(query)
        import webbrowser
        webbrowser.open(url, new=2)
        return _ok(f"已帮你搜索：{query}。", url=url)

    def h_type_text(self, args: dict) -> dict:
        text = str(args.get("text", ""))
        if not text:
            return _fail("要输入什么文字？")
        if len(text) > 2000:
            return _fail("一次最多输入两千个字符，太长了可以分几次说。")
        if not HAS_WIN32:
            return _fail("当前环境不支持剪贴板输入。")
        old_text, had_text = None, False
        for _ in range(8):
            try:
                win32clipboard.OpenClipboard()
                try:
                    had_text = bool(win32clipboard.IsClipboardFormatAvailable(win32con.CF_UNICODETEXT))
                    if had_text:
                        old_text = win32clipboard.GetClipboardData(win32con.CF_UNICODETEXT)
                    win32clipboard.EmptyClipboard()
                    win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, text)
                finally:
                    win32clipboard.CloseClipboard()
                break
            except Exception:
                time.sleep(0.06)
        else:
            return _fail("剪贴板正忙，请再试一次。")
        time.sleep(0.08)
        self.tap_combo("ctrl+v")
        time.sleep(0.5)
        if had_text and old_text is not None:
            try:
                win32clipboard.OpenClipboard()
                win32clipboard.EmptyClipboard()
                win32clipboard.SetClipboardData(win32con.CF_UNICODETEXT, old_text)
                win32clipboard.CloseClipboard()
            except Exception:
                pass
        preview = text if len(text) <= 22 else text[:22] + "…"
        return _ok(f"已输入：{preview}", text=text)

    def h_press_keys(self, args: dict) -> dict:
        keys = str(args.get("keys", "")).strip()
        tokens = self._key_tokens(keys)
        if not tokens or len(tokens) > 4:
            return _fail("不太明白要按哪个键。")
        try:
            resolved = [self._resolve_key(t) for t in tokens]
        except ValueError:
            return _fail("这个按键我还不认识。")
        # 先释放可能残留的修饰键，避免组合键错乱
        try:
            self.tap_combo(keys)
        except Exception as exc:
            return _fail(f"按键没有成功：{type(exc).__name__}")
        display = "+".join(KEY_DISPLAY.get(t, t.upper() if len(t) == 1 else t.title()) for t in tokens)
        return _ok(f"已按下 {display}。", keys=keys)

    def h_click_screen(self, args: dict) -> dict:
        from pynput.mouse import Button, Controller
        try:
            x, y, clicks = int(args.get("x")), int(args.get("y")), int(args.get("clicks", 1))
        except (TypeError, ValueError):
            return _fail("点击需要屏幕上的 x、y 坐标，而且要是数字。")
        button = str(args.get("button", "left")).lower()
        buttons = {"left": Button.left, "right": Button.right, "middle": Button.middle}
        if button not in buttons or clicks not in (1, 2):
            return _fail("只支持左键、右键、中键，单击或双击。")
        width, height = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
        if not (0 <= x < width and 0 <= y < height):
            return _fail(f"坐标超出屏幕范围了。当前屏幕是 {width} 乘 {height}。")
        mouse = Controller()
        mouse.position = (x, y)
        time.sleep(0.1)
        for _ in range(clicks):
            mouse.press(buttons[button])
            time.sleep(0.04)
            mouse.release(buttons[button])
            time.sleep(0.1 if clicks == 2 else 0.03)
        label = {"left": "左键", "right": "右键", "middle": "中键"}[button]
        action = "双击" if clicks == 2 else "点击"
        return _ok(f"已在屏幕坐标 {x}，{y} {action}{label}。")

    def h_move_mouse(self, args: dict) -> dict:
        from pynput.mouse import Controller
        try:
            x, y = int(args.get("x")), int(args.get("y"))
        except (TypeError, ValueError):
            return _fail("移动鼠标需要数字坐标 x 和 y。")
        width, height = win32api.GetSystemMetrics(0), win32api.GetSystemMetrics(1)
        if not (0 <= x < width and 0 <= y < height):
            return _fail("坐标超出屏幕范围了。")
        Controller().position = (x, y)
        return _ok(f"鼠标已移动到 {x}，{y}。")

    def h_scroll(self, args: dict) -> dict:
        from pynput.mouse import Controller
        try:
            amount = int(args.get("amount", 3))
        except (TypeError, ValueError):
            return _fail("滚动格数要是数字。")
        amount = max(-60, min(60, amount))
        if amount == 0:
            return _fail("滚动格数不能是零。")
        Controller().scroll(0, amount)
        direction = "向上" if amount > 0 else "向下"
        return _ok(f"已{direction}滚动 {abs(amount)} 格。")

    def h_focus_window(self, args: dict) -> dict:
        title = str(args.get("title", "")).strip()
        if not title:
            return _fail("要切换到哪个窗口？")
        if not HAS_WIN32:
            return _fail("当前环境不支持窗口切换。")
        windows = self._top_windows()
        tl = title.lower()
        matches = [(t, h) for t, h in windows if tl in t.lower() or t.lower() in tl]
        if not matches:
            return _fail(f"没有找到标题包含“{title}”的窗口。")
        t, hwnd = sorted(matches, key=lambda x: len(x[0]))[0]
        if win32gui.IsIconic(hwnd):
            win32gui.ShowWindow(hwnd, win32con.SW_RESTORE)
        fg = win32gui.GetForegroundWindow()
        cur = win32api.GetCurrentThreadId()
        fg_thread, _ = win32process.GetWindowThreadProcessId(fg) if fg else (0, 0)
        target_thread, _ = win32process.GetWindowThreadProcessId(hwnd)
        attached = []
        for tid in {fg_thread, target_thread}:
            if tid and tid != cur:
                try:
                    if win32process.AttachThreadInput(cur, tid, True):
                        attached.append(tid)
                except Exception:
                    pass
        try:
            win32gui.BringWindowToTop(hwnd)
            win32gui.SetForegroundWindow(hwnd)
            try:
                win32gui.SetFocus(hwnd)
            except Exception:
                pass
            time.sleep(0.25)
        finally:
            for tid in attached:
                try:
                    win32process.AttachThreadInput(cur, tid, False)
                except Exception:
                    pass
        return _ok(f"已切换到 {t}。", window=t)

    def _top_windows(self) -> list[tuple[str, int]]:
        out: list[tuple[str, int]] = []

        def cb(hwnd, _):
            try:
                if win32gui.IsWindowVisible(hwnd):
                    title = win32gui.GetWindowText(hwnd)
                    if title.strip():
                        out.append((title.strip(), hwnd))
            except Exception:
                pass
            return True
        win32gui.EnumWindows(cb, None)
        return out

    def h_list_windows(self, args: dict) -> dict:
        if not HAS_WIN32:
            return _fail("当前环境不能列出窗口。")
        titles = []
        for t, _ in self._top_windows():
            if t not in titles and t not in ("Program Manager", "Windows 输入体验", "Windows Input Experience"):
                titles.append(t)
        return _ok("当前打开的窗口有：" + "、".join(titles[:12]) + "。", windows=titles[:30])

    def h_screenshot(self, args: dict) -> dict:
        from PIL import ImageGrab
        SCREENSHOTS.mkdir(parents=True, exist_ok=True)
        now = datetime.now()
        path = SCREENSHOTS / f"截图_{now:%Y%m%d_%H%M%S}.png"
        image = ImageGrab.grab(all_screens=True)
        image.save(path, "PNG")
        return _ok(f"截图完成，保存在 NEXA 的 screenshots 文件夹里，文件名是 {path.name}。", path=str(path), width=image.width, height=image.height)

    def h_adjust_volume(self, args: dict) -> dict:
        from pynput.keyboard import Controller, Key
        action = str(args.get("action", "")).lower()
        try:
            steps = max(1, min(20, int(args.get("steps", 2))))
        except (TypeError, ValueError):
            steps = 2
        kb = Controller()
        if action in ("up", "increase", "调大", "增大"):
            for _ in range(steps):
                kb.press(Key.media_volume_up); kb.release(Key.media_volume_up); time.sleep(0.08)
            return _ok(f"音量已调大 {steps} 格。")
        if action in ("down", "decrease", "调小", "减小"):
            for _ in range(steps):
                kb.press(Key.media_volume_down); kb.release(Key.media_volume_down); time.sleep(0.08)
            return _ok(f"音量已调小 {steps} 格。")
        if action in ("mute", "toggle", "静音", "切换"):
            kb.press(Key.media_volume_mute); kb.release(Key.media_volume_mute)
            return _ok("已切换静音状态。")
        return _fail("音量操作只支持调大、调小或切换静音。")

    def h_media_control(self, args: dict) -> dict:
        from pynput.keyboard import Controller, Key
        action = str(args.get("action", "")).lower()
        keys = {"play_pause": Key.media_play_pause, "next": Key.media_next, "previous": Key.media_previous, "stop": Key.media_stop}
        labels = {"play_pause": "播放或暂停", "next": "下一首", "previous": "上一首", "stop": "停止播放"}
        if action not in keys:
            return _fail("媒体控制只支持播放暂停、下一首、上一首、停止。")
        kb = Controller()
        kb.press(keys[action]); kb.release(keys[action])
        return _ok(f"已发送{labels[action]}的媒体按键。")

    def h_system_power(self, args: dict) -> dict:
        action = str(args.get("action", "")).lower()
        if action not in POWER_ACTIONS:
            return _fail("电源操作只支持锁屏、睡眠、关机、重启、注销、取消关机。")
        label, fn = POWER_ACTIONS[action]
        result = fn()
        if action == "lock":
            return _ok("已锁定电脑。")
        if action in ("shutdown", "restart"):
            return _ok(f"已安排{label}，三十秒后执行。")
        if action == "signout":
            return _ok("正在注销。")
        if action == "cancel_shutdown":
            return _ok("已取消关机计划。")
        return _ok(f"正在{label}。")

    def h_get_time(self, args: dict) -> dict:
        now = datetime.now()
        hour = now.hour
        period = "凌晨" if hour < 6 else "早上" if hour < 9 else "上午" if hour < 12 else "中午" if hour < 14 else "下午" if hour < 18 else "晚上"
        h12 = hour if hour <= 12 else hour - 12
        if hour == 0:
            h12 = 12
        message = f"现在是 {now.year} 年 {now.month} 月 {now.day} 日，{WEEKDAYS[now.weekday()]}，{period} {h12} 点 {now.minute:02d} 分。"
        return _ok(message, iso=now.isoformat(timespec="seconds"))

    def h_get_system_status(self, args: dict) -> dict:
        import psutil
        cpu = psutil.cpu_percent(interval=0.15)
        mem = psutil.virtual_memory().percent
        msg = f"CPU 使用率大约 {cpu:.0f}%，内存已经用了 {mem:.0f}%。"
        data = {"cpu_percent": cpu, "memory_percent": mem}
        try:
            disk = psutil.disk_usage("E:\\")
            data["e_drive_free_gb"] = round(disk.free / 1024 ** 3, 1)
        except Exception:
            pass
        try:
            battery = psutil.sensors_battery()
            if battery:
                data["battery_percent"] = round(battery.percent)
                msg += f"电池还剩 {battery.percent:.0f}%，" + ("正在充电。" if battery.power_plugged else "没有在充电。")
        except Exception:
            pass
        return _ok(msg, **data)

    def h_save_note(self, args: dict) -> dict:
        text = str(args.get("text", "")).strip()
        if not text:
            return _fail("要记下什么内容？")
        if len(text) > 4000:
            return _fail("这条笔记太长了，最多四千字，可以分几条记。")
        folder = DATA / "notes"
        folder.mkdir(parents=True, exist_ok=True)
        path = folder / "notes.md"
        now = datetime.now()
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"\n## {now:%Y-%m-%d %H:%M}\n\n{text}\n")
        preview = text if len(text) <= 30 else text[:30] + "…"
        return _ok(f"记好了：{preview}", path=str(path))


HANDLERS = {
    "open_app": ToolRegistry.h_open_app, "open_url": ToolRegistry.h_open_url, "open_folder": ToolRegistry.h_open_folder,
    "search_web": ToolRegistry.h_search_web, "type_text": ToolRegistry.h_type_text, "press_keys": ToolRegistry.h_press_keys,
    "click_screen": ToolRegistry.h_click_screen, "move_mouse": ToolRegistry.h_move_mouse, "scroll": ToolRegistry.h_scroll,
    "focus_window": ToolRegistry.h_focus_window, "list_windows": ToolRegistry.h_list_windows, "screenshot": ToolRegistry.h_screenshot,
    "adjust_volume": ToolRegistry.h_adjust_volume, "media_control": ToolRegistry.h_media_control, "system_power": ToolRegistry.h_system_power,
    "get_time": ToolRegistry.h_get_time, "get_system_status": ToolRegistry.h_get_system_status, "save_note": ToolRegistry.h_save_note,
}


def _schema(name: str, description: str, properties: dict | None = None, required: list[str] | None = None) -> dict:
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {"type": "object", "properties": properties or {}, "required": required or []}}}


TOOL_SCHEMAS: list[dict] = [
    _schema("open_app", "打开本机已安装的应用（桌面软件、微信、浏览器、记事本、计算器等）。", {"name": {"type": "string", "description": "应用名称，例如：记事本、微信、计算器、Microsoft Edge"}}, ["name"]),
    _schema("open_url", "在默认浏览器打开一个网页地址。也可以传已知网站名（如 bilibili、github）。", {"url": {"type": "string", "description": "http/https 网址或网站名"}}, ["url"]),
    _schema("open_folder", "打开本机文件夹，如桌面、下载、文档、图片、音乐、视频，或已知的绝对路径。", {"path": {"type": "string", "description": "文件夹名称或路径"}}, ["path"]),
    _schema("search_web", "用默认浏览器在百度搜索关键词。", {"query": {"type": "string", "description": "搜索关键词"}}, ["query"]),
    _schema("type_text", "把文字输入到当前焦点所在的输入框，支持中文。调用前应先确保目标窗口/输入框在焦点上。", {"text": {"type": "string", "description": "要输入的文字"}}, ["text"]),
    _schema("press_keys", "按一个键盘按键或组合键，例如 ctrl+s、enter、esc、alt+tab、win+d、f5、alt+f4。危险的组合键系统会自动向用户确认。", {"keys": {"type": "string", "description": "按键组合，用 + 连接"}}, ["keys"]),
    _schema("click_screen", "在屏幕的指定坐标点击鼠标。屏幕左上角为 0,0。", {"x": {"type": "integer"}, "y": {"type": "integer"}, "button": {"type": "string", "enum": ["left", "right", "middle"]}, "clicks": {"type": "integer", "enum": [1, 2]}}, ["x", "y"]),
    _schema("move_mouse", "把鼠标移动到屏幕坐标 x,y。", {"x": {"type": "integer"}, "y": {"type": "integer"}}, ["x", "y"]),
    _schema("scroll", "滚动鼠标滚轮。", {"amount": {"type": "integer", "description": "正数向上，负数向下，一格约一行"}}, ["amount"]),
    _schema("focus_window", "根据标题把某个已经打开的窗口切到前台。", {"title": {"type": "string", "description": "窗口标题的一部分或全部"}}, ["title"]),
    _schema("list_windows", "列出当前桌面可见的窗口标题，帮助决定下一步操作。", {}),
    _schema("screenshot", "截取当前屏幕并保存为图片，可用于记录或确认屏幕内容。", {}),
    _schema("adjust_volume", "调节系统音量。", {"action": {"type": "string", "enum": ["up", "down", "mute"]}, "steps": {"type": "integer", "description": "调大/调小的格数，默认2格"}}, ["action"]),
    _schema("media_control", "控制音乐播放器的媒体按键。", {"action": {"type": "string", "enum": ["play_pause", "next", "previous", "stop"]}}, ["action"]),
    _schema("system_power", "电源和会话操作：lock锁屏、sleep睡眠、shutdown关机、restart重启、signout注销、cancel_shutdown取消关机。关机重启等系统会自动确认。", {"action": {"type": "string", "enum": ["lock", "sleep", "shutdown", "restart", "signout", "cancel_shutdown"]}}, ["action"]),
    _schema("get_time", "获取当前日期、星期和时间。", {}),
    _schema("get_system_status", "查看 CPU、内存、电池等电脑运行状态。", {}),
    _schema("save_note", "把用户要求记住的一段话追加保存到本地笔记。", {"text": {"type": "string", "description": "完整笔记内容"}}, ["text"]),
]
