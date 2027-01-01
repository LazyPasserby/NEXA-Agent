# -*- coding: utf-8 -*-
"""Local application index: fast, offline, pinyin-aware lookup of installed apps.

Sources: Start Menu / Desktop shortcuts, App Paths, the uninstall registry and a
shallow scan of fixed drives for portable apps and games.  Results are cached
in data/app_index_cache.json so later starts are instant.
"""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import string
import threading
import time
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from config import DATA

log = logging.getLogger("kurisu.app_index")

try:
    from pypinyin import Style, lazy_pinyin
except Exception:  # pragma: no cover - pinyin is optional
    Style = None
    lazy_pinyin = None

try:
    import winreg
except Exception:  # pragma: no cover - non-Windows
    winreg = None


_CJK = re.compile(r"^[\u4e00-\u9fff]+$")
_SKIP_NAME = re.compile(r"卸载|uninstall|^readme|\.chm$|帮助|manual|文档|documentation|^website|官网|许可证|license|更新日志|release notes", re.I)

# Filler words people say around an app name; stripped before matching.
_FILLERS = (
    "我电脑里的", "我电脑上的", "我电脑中的", "我电脑里", "我电脑上", "电脑里的", "电脑上的", "电脑中的",
    "我电脑", "电脑里", "电脑上", "电脑中", "我的电脑", "我的", "咱们的", "那个", "这个", "一下",
    "软件", "应用程序", "应用", "程序", "客户端", "app", "App", "APP",
    "吧", "啊", "呀", "呢", "好吗", "谢谢",
)

# Digits are often transcribed as Arabic numerals ("绝区0" for "绝区零"); map
# them to their spoken reading so pinyin comparison still lines up.
_DIGIT_PINYIN = {"0": "ling", "1": "yi", "2": "er", "3": "san", "4": "si", "5": "wu", "6": "liu", "7": "qi", "8": "ba", "9": "jiu"}

# Mixed names spoken in Chinese but shipped in English (QQ音乐 ↔ QQMusic.exe).
_LATIN_WORDS = (("云音乐", "cloudmusic"), ("音乐", "music"), ("视频", "video"), ("播放器", "player"))


def _norm(text: str) -> str:
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", text or "").lower()


def clean_query(text: str) -> str:
    q = _norm(text)
    changed = True
    while changed and q:
        changed = False
        for f in _FILLERS:
            fn = _norm(f)
            if fn and q != fn and (q.startswith(fn) or q.endswith(fn)):
                q = q[len(fn):] if q.startswith(fn) else q[: -len(fn)]
                changed = True
    return q


def _units_for(normed: str) -> tuple[tuple[str, str], ...]:
    """Split normalized text into units: ('a', letter) for ASCII letters,
    ('s', syllable) for CJK characters and digits."""
    if not normed:
        return ()
    units: list[tuple[str, str]] = []
    i = 0
    n = len(normed)
    while i < n:
        ch = normed[i]
        if ch in _DIGIT_PINYIN:
            units.append(("s", _DIGIT_PINYIN[ch]))
            i += 1
        elif "\u4e00" <= ch <= "\u9fff":
            # Feed whole Chinese runs to pypinyin so 多音字 (音乐 → yin yue,
            # 银行 → yin hang) uses the phrase context instead of char-by-char.
            j = i
            while j < n and "\u4e00" <= normed[j] <= "\u9fff":
                j += 1
            chunk = normed[i:j]
            syl: list[str] = []
            if lazy_pinyin is not None:
                try:
                    syl = [str(s).lower() for s in lazy_pinyin(chunk, style=Style.NORMAL, errors="ignore")]
                except Exception:
                    syl = []
            if syl:
                units.extend(("s", s) for s in syl)
            else:
                units.extend(("s", c) for c in chunk)
            i = j
        elif ch.isascii() and ch.isalnum():
            units.append(("a", ch))
            i += 1
        else:
            i += 1
    return tuple(units)


def pinyin_flat(text: str) -> str:
    """Syllable key: Chinese characters become pinyin, ASCII letters/digits
    stay (digits become their spoken reading). "QQ音乐" -> "qqyinyue"."""
    return "".join(v for _, v in _units_for(_norm(text)))


def latin_key(text: str) -> str:
    """Translate the handful of common Chinese app words to their English
    form, keeping ASCII letters. Returns "" when nothing was translated."""
    s = _norm(text)
    changed = False
    for cn, en in _LATIN_WORDS:
        if cn in s:
            s = s.replace(cn, en)
            changed = True
    return s if changed else ""


def pinyin_syllables(text: str) -> list[str]:
    if lazy_pinyin is None or not text:
        return []
    try:
        return [p.lower() for p in lazy_pinyin(text, style=Style.NORMAL, errors="ignore")]
    except Exception:
        return []


def _unit_similarity(a: str, b: str) -> float:
    if a == b:
        return 1.0
    if a.startswith(b) or b.startswith(a):
        return 0.86
    return difflib.SequenceMatcher(None, a, b).ratio()


def match_score(query: str, name: str) -> float:
    """How well a spoken/typed query matches an app name (0..1). Handles exact
    characters, pinyin homophones (夹夹/加加), near-homophones (佳将/加加) and
    mixed names (QQ音乐 stays "QQ"+"音乐" instead of dropping the letters)."""
    q = clean_query(query)
    n = _norm(name)
    if not q or not n:
        return 0.0
    if q == n:
        return 1.0
    best = 0.0
    # Plain character comparison.  Very short queries only count as a prefix,
    # so "B站" no longer hits any name whose pinyin merely contains "zhan".
    if len(q) >= 2:
        if n.startswith(q):
            best = max(best, 0.92)
        elif q in n:
            best = max(best, 0.84)
        if len(n) >= 3 and n in q:
            best = max(best, 0.64)
    elif n.startswith(q):
        best = max(best, 0.70)
    ql, nl = latin_key(q), latin_key(n)
    if ql or nl:
        a, b = (ql or q), (nl or n)
        if a == b:
            best = max(best, 0.95)
        elif len(a) >= 4 and b.startswith(a):
            best = max(best, 0.85)
    qk = "".join(v for _, v in _units_for(q))
    nk = "".join(v for _, v in _units_for(n))
    if qk and nk and qk != q:
        if qk == nk:
            best = max(best, 0.93)
        elif len(qk) >= 3 and nk.startswith(qk):
            best = max(best, 0.86)
        elif len(qk) >= 5 and qk in nk:
            best = max(best, 0.80)
        elif len(nk) >= 5 and nk in qk:
            best = max(best, 0.60)
    qu, nu = _units_for(q), _units_for(n)
    if len(qu) == len(nu) and len(qu) >= 2 and all(k1 == k2 for (k1, _), (k2, _) in zip(qu, nu)) and any(k == "s" for k, _ in qu):
        if sum(1 for k, _ in qu if k == "s") >= 2 or any(k == "s" and v == "ling" for k, v in qu):
            sims = [_unit_similarity(a, b) for (_, a), (_, b) in zip(qu, nu)]
            sim = sum(sims) / len(sims)
            if sim >= 0.85:
                best = max(best, 0.80 * sim + 0.08)
    return best


@dataclass
class AppEntry:
    name: str
    path: str
    target: str = ""
    kind: str = "other"  # exe | bat | stub | url | other
    source: str = ""
    weight: float = 1.0
    score: float = 0.0


_KIND_WEIGHT = {"exe": 1.0, "bat": 0.72, "stub": 0.30, "url": 0.6, "other": 0.7}
_SOURCE_WEIGHT = {
    "alias": 1.0, "start_user": 1.0, "start_common": 1.0,
    "desktop_user": 0.97, "desktop_common": 0.97, "apppath": 0.92, "uninstall": 0.88,
    "portable": 0.90, "steam": 0.92, "builtin": 0.90,
}

# Commonly spoken Chinese names for games/apps whose executable is English-only
# (the exe's own version info has no friendly name).  Matched against the exe
# stem: equal, or starting with the pattern when it ends with "*" (kept tight
# so "豆包" never attaches to Doubao_proxy / DoubaoLinkRouter helpers).
_BUILTIN_NAMES: dict[str, tuple[str, ...]] = {
    "绝区零": ("zenlesszonezero", "zzz"),
    "明日方舟：终末地": ("endfield",),
    "终末地": ("endfield",),
    "原神": ("yuanshen", "genshinimpact"),
    "崩坏：星穹铁道": ("starrail",),
    "崩坏3": ("bh3",),
    "三角洲行动": ("deltaforce*",),
    "三角洲": ("deltaforce*",),
    "永劫无间": ("narakabladepoint",),
    "雀魂": ("jantama*", "mahjongsoul*"),
    "豆包": ("doubao",),
    "剪映": ("jianyingpro",),
    "哔哩哔哩": ("bilibili",),
    "B站": ("bilibili",),
    "网易云音乐": ("cloudmusic",),
    "QQ音乐": ("qqmusic",),
    "微信": ("weixin", "wechat"),
    "光遇": ("sky",),
}

# Portable-scan filters: installers, updaters and background helpers.
_PORTABLE_SKIP_EXE = re.compile(
    r"(unins|uninstall|setup|installer|install_|_install|update|updater|upgrade|repair|crash|reporter|helper|"
    r"vcredist|dxsetup|dotnet|redist|patch|补丁|汉化|卸载|安装|3DMGAME|wusa|npcap|7z|rar|ffmpeg|ffprobe|"
    r"clang|python\d*\.exe|pythonw|node\.exe|npm|npx|pnpm|pip|uv\.exe|doctor|service|daemon|health|cleaner|"
    r"boost|turbo|tunnel|shim|cli\.exe|tui\.exe|debug|stats|tray|overlay|hook|inject|worker|context|"
    r"elevation|register|sethome|language|locale|uninst|migrate|backup)", re.I
)
_SKIP_TOP_DIRS = {
    "windows", "program files", "program files (x86)", "programdata", "users", "$recycle.bin",
    "system volume information", "recovery", "perflogs", "msocache", "onedrivetemp", "config.msi",
    "documents and settings", "boot", "efi", "intel", "amd", "nvidia", "drivers", "windows.old",
    "$windows.~bt", "$windows.~ws", "msys64", "anaconda3", "miniconda3", "windowsapps",
}
_SKIP_DIR_RE = re.compile(
    r"^(resources?|res|node_modules|\.git|__pycache__|installers?|setups?|downloads?|下载|下载软件|软件下载|"
    r"安装包|安装程序|重装软件|电脑重装软件|软件安装|pandownload|pandowloads|cache|caches|temp|tmp|logs?|"
    r"backups?|备份|驱动|drivers?|压缩包|locales?|swiftshader|crashpad|uninstall|packages?|vendor|redist|"
    r"vcredist|dxsetup|dotnet|docs?|templates?|samples?|updates?|install|uninst|plugins?|help|文档|logs?)$", re.I
)
# Directories that look like an updater/backup copy of an app (Doubao_update etc.).
_SKIP_DIR_HINT = re.compile(r"(^|[_\-\. ])(update|updater|upgrade|backup|old|bak|cache|temp)([_\-\. ]|$)", re.I)
# Versioned installer names downloaded from the web (NeteaseCloudMusic_Music_official_2.10.11.201538_32.exe).
_INSTALLER_EXE = re.compile(r"(_\d+(\.\d+){2,}|_official_|_setup(_|\d|$)|\.\d+(\.\d+){2,}_)", re.I)
_GENERIC_NAMES = {"electron", "node.js", "node.js javascript runtime", "ffmpeg", "launcher", "update", "setup", "installer", "python", "pythonw"}


def _friendly_name(path: str) -> str:
    """FileDescription/ProductName from the exe's version info, if usable."""
    try:
        import win32api
        trans = win32api.GetFileVersionInfo(path, "\\VarFileInfo\\Translation")
        if not trans:
            return ""
        lang, cp = trans[0]
        base = "\\StringFileInfo\\%04x%04x\\" % (lang, cp)
        for key in ("FileDescription", "ProductName"):
            try:
                val = win32api.GetFileVersionInfo(path, base + key)
            except Exception:
                val = None
            if not val:
                continue
            val = str(val).strip()
            if not val or len(val) > 24:
                continue
            if val.lower() in _GENERIC_NAMES or _SKIP_NAME.search(val) or _PORTABLE_SKIP_EXE.search(val):
                continue
            return val
    except Exception:
        return ""
    return ""


def _builtin_names(stem: str) -> list[str]:
    s = _norm(stem)
    out: list[str] = []
    for cn, pats in _BUILTIN_NAMES.items():
        for pat in pats:
            if pat.endswith("*"):
                if s.startswith(pat[:-1]):
                    out.append(cn)
                    break
            elif s == pat:
                out.append(cn)
                break
    return out


def _fixed_drive_roots() -> list[Path]:
    roots: list[Path] = []
    try:
        import ctypes
        drives = ctypes.windll.kernel32.GetLogicalDrives()
    except Exception:
        drives = 0
        for letter in string.ascii_uppercase:
            if Path(letter + ":\\").exists():
                roots.append(Path(letter + ":\\"))
        return roots
    for i, letter in enumerate(string.ascii_uppercase):
        if not (drives & (1 << i)):
            continue
        try:
            if ctypes.windll.kernel32.GetDriveTypeW(letter + ":\\") == 3:  # DRIVE_FIXED
                roots.append(Path(letter + ":\\"))
        except Exception:
            continue
    return roots


def _is_stub_batch(target: str) -> bool:
    try:
        raw = Path(target).read_bytes()[:4096]
    except OSError:
        return False
    low = raw.decode("gbk", errors="ignore").lower()
    if not low:
        low = raw.decode("utf-8", errors="ignore").lower()
    has_url = "http://" in low or "https://" in low
    has_pause = "pause" in low
    has_start = re.search(r"\bstart\b|explorer|rundll32", low) is not None
    return has_url and (has_pause or has_start)


def _kind_of_target(target: str) -> str:
    ext = Path(target).suffix.lower() if target else ""
    if ext == ".exe":
        return "exe" if Path(target).exists() else "other"
    if ext in (".bat", ".cmd"):
        if not Path(target).exists():
            return "other"
        return "stub" if _is_stub_batch(target) else "bat"
    if ext == ".url":
        return "url"
    return "other"


def _resolve_lnk(path: str) -> str:
    try:
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        sh = win32com.client.Dispatch("WScript.Shell")
        sc = sh.CreateShortcut(path)
        target = str(sc.TargetPath or "")
        # Drop the COM wrappers before this thread exits; otherwise pywin32
        # complains "Win32 exception occurred releasing IUnknown" at shutdown.
        del sc, sh
        target_path = target
        return target_path
    except Exception:
        return ""


class AppIndex:
    """Collects apps from Start Menu / Desktop shortcuts, App Paths, the
    installed-software registry, portable exe scans and user-taught aliases."""

    CACHE_VERSION = 2

    def __init__(self, alias_path: Path | None = None, ttl: float = 300.0, cache_path: Path | None = None,
                 cache_ttl: float = 21600.0, portable_roots: list | None = None, max_depth: int = 4):
        self.alias_path = Path(alias_path) if alias_path else (DATA / "app_aliases.json")
        self.cache_path = Path(cache_path) if cache_path else (self.alias_path.parent / "app_index_cache.json")
        self.ttl = ttl
        self.cache_ttl = cache_ttl
        self.portable_roots = portable_roots
        self.max_depth = max_depth
        self.entries: list[AppEntry] = []
        self._built_at = 0.0
        self._lock = threading.RLock()
        self._aliases: dict[str, str] = {}
        self._lnk_cache: dict[tuple[str, int], str] = {}
        self._load_aliases()

    # -------- persistent learned aliases --------
    def _load_aliases(self) -> None:
        try:
            if self.alias_path.exists():
                data = json.loads(self.alias_path.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    self._aliases = {_norm(k): str(v) for k, v in data.items() if k and v}
        except Exception:
            log.warning("Could not read app aliases", exc_info=True)
            self._aliases = {}

    def remember(self, spoken: str, entry: AppEntry) -> None:
        """Remember what a fuzzy spoken name meant, so next time it is exact."""
        key = _norm(spoken)
        if not key or not entry.path:
            return
        with self._lock:
            if self._aliases.get(key) == entry.path:
                return
            self._aliases[key] = entry.path
            try:
                self.alias_path.parent.mkdir(parents=True, exist_ok=True)
                tmp = self.alias_path.with_suffix(".json.tmp")
                tmp.write_text(json.dumps(self._aliases, ensure_ascii=False, indent=2), encoding="utf-8")
                tmp.replace(self.alias_path)
            except Exception:
                log.warning("Could not save app aliases", exc_info=True)

    # -------- scanning --------
    def _shortcut_roots(self) -> list[tuple[str, Path]]:
        appdata = os.environ.get("APPDATA", "")
        programdata = os.environ.get("PROGRAMDATA", r"C:\ProgramData")
        profile = os.environ.get("USERPROFILE", "")
        roots: list[tuple[str, Path]] = []
        if appdata:
            roots.append(("start_user", Path(appdata) / "Microsoft/Windows/Start Menu/Programs"))
        if programdata:
            roots.append(("start_common", Path(programdata) / "Microsoft/Windows/Start Menu/Programs"))
        if profile:
            roots.append(("desktop_user", Path(profile) / "Desktop"))
        if programdata:
            pub = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Desktop"
            roots.append(("desktop_common", pub))
        return roots

    def _scan_shortcuts(self) -> list[AppEntry]:
        out: list[AppEntry] = []
        for source, root in self._shortcut_roots():
            if not str(root) or not root.exists():
                continue
            try:
                paths = list(root.rglob("*.lnk"))
            except OSError:
                continue
            for p in paths:
                name = p.stem.strip()
                if not name or _SKIP_NAME.search(name):
                    continue
                if name.lower().startswith("unins"):
                    continue
                try:
                    stat = p.stat()
                    cache_key = (str(p), stat.st_mtime_ns)
                except OSError:
                    continue
                target = self._lnk_cache.get(cache_key, "")
                if not target:
                    target = _resolve_lnk(str(p))
                    self._lnk_cache[cache_key] = target
                kind = _kind_of_target(target) if target else "other"
                if target and kind == "other" and Path(target).suffix.lower() not in (".url",):
                    continue
                out.append(AppEntry(name=name, path=str(p), target=target, kind=kind, source=source))
        return out

    @staticmethod
    def _scan_app_paths() -> list[AppEntry]:
        out: list[AppEntry] = []
        if winreg is None:
            return out
        roots = (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths"),
        )
        for root, path in roots:
            try:
                key = winreg.OpenKey(root, path)
            except OSError:
                continue
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, i)
                    i += 1
                except OSError:
                    break
                try:
                    sk = winreg.OpenKey(key, sub)
                    exe = str(winreg.QueryValueEx(sk, "")[0] or "").strip().strip('"')
                except OSError:
                    continue
                if not exe or Path(exe).suffix.lower() != ".exe" or not Path(exe).exists():
                    continue
                name = Path(sub).stem
                if _SKIP_NAME.search(name):
                    continue
                out.append(AppEntry(name=name, path=exe, target=exe, kind="exe", source="apppath"))
        return out

    @staticmethod
    def _scan_uninstall() -> list[AppEntry]:
        out: list[AppEntry] = []
        if winreg is None:
            return out
        roots = (
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
            (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        )
        for root, path in roots:
            try:
                key = winreg.OpenKey(root, path)
            except OSError:
                continue
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(key, i)
                    i += 1
                except OSError:
                    break
                try:
                    sk = winreg.OpenKey(key, sub)
                    name = str(winreg.QueryValueEx(sk, "DisplayName")[0] or "").strip()
                except OSError:
                    continue
                if not name or _SKIP_NAME.search(name) or len(name) > 40:
                    continue
                exe = ""
                try:
                    icon = str(winreg.QueryValueEx(sk, "DisplayIcon")[0] or "").strip()
                except OSError:
                    icon = ""
                if icon:
                    cand = icon.split(",")[0].strip().strip('"')
                    if cand.lower().endswith(".exe"):
                        exe = cand
                if not exe or not Path(exe).exists():
                    continue
                out.append(AppEntry(name=name, path=exe, target=exe, kind="exe", source="uninstall"))
        return out

    def _exe_entry(self, path: Path, source: str) -> AppEntry | None:
        if _PORTABLE_SKIP_EXE.search(path.name) or _SKIP_NAME.search(path.name) or _INSTALLER_EXE.search(path.name):
            return None
        try:
            if path.stat().st_size < 30_000:
                return None
        except OSError:
            return None
        friendly = _friendly_name(str(path))
        name = friendly or path.stem
        return AppEntry(name=name, path=str(path), target=str(path), kind="exe", source=source)

    def _best_steam_exe(self, game_dir: Path) -> Path | None:
        cands: list[tuple[int, int, Path]] = []
        gname = _norm(game_dir.name)
        for dirpath, dirnames, filenames in os.walk(game_dir):
            d = Path(dirpath)
            try:
                rel = d.relative_to(game_dir).parts
            except ValueError:
                continue
            depth = len(rel)
            if depth > 3:
                dirnames[:] = []
                continue
            dirnames[:] = [dn for dn in dirnames if not _SKIP_DIR_RE.match(dn) and dn.lower() not in ("resources", "locales", "redist")]
            for fn in filenames:
                if not fn.lower().endswith(".exe"):
                    continue
                if _PORTABLE_SKIP_EXE.search(fn) or _SKIP_NAME.search(fn):
                    continue
                p = d / fn
                try:
                    size = p.stat().st_size
                except OSError:
                    continue
                if size < 30_000:
                    continue
                stem = _norm(p.stem)
                pri = 0
                if depth == 0:
                    pri += 2
                if gname and (stem == gname or stem.startswith(gname) or gname.startswith(stem)):
                    pri += 2
                if _friendly_name(str(p)):
                    pri += 1
                cands.append((pri, size, p))
        if not cands:
            return None
        cands.sort(key=lambda x: (-x[0], -x[1]))
        return cands[0][2]

    def _scan_portable(self) -> list[AppEntry]:
        """Shallow scan of fixed drives for portable apps, plus one entry per
        Steam game library folder."""
        roots = [Path(r) for r in self.portable_roots] if self.portable_roots is not None else _fixed_drive_roots()
        out: list[AppEntry] = []
        seen: set[str] = set()

        def add_exe(path: Path, source: str) -> None:
            key = str(path).lower()
            if key in seen:
                return
            entry = self._exe_entry(path, source)
            if entry is None:
                return
            seen.add(key)
            out.append(entry)

        steam_commons: list[Path] = []
        max_depth = max(1, int(self.max_depth))
        for root in roots:
            if not root.exists():
                continue
            for dirpath, dirnames, filenames in os.walk(root):
                d = Path(dirpath)
                try:
                    rel = d.relative_to(root).parts
                except ValueError:
                    continue
                depth = len(rel)
                if depth > max_depth:
                    dirnames[:] = []
                    continue
                keep: list[str] = []
                for dn in dirnames:
                    low = dn.lower()
                    if depth == 0 and low in _SKIP_TOP_DIRS:
                        continue
                    if low in ("$recycle.bin", "system volume information"):
                        continue
                    if _SKIP_DIR_RE.match(dn) or _SKIP_DIR_HINT.search(dn):
                        continue
                    if low == "steamapps":
                        common = d / dn / "common"
                        if common.exists():
                            steam_commons.append(common)
                        continue
                    if depth < max_depth:
                        keep.append(dn)
                dirnames[:] = keep
                for fn in filenames:
                    if fn.lower().endswith(".exe"):
                        add_exe(d / fn, "portable")
        for common in steam_commons:
            try:
                game_dirs = [p for p in common.iterdir() if p.is_dir()]
            except OSError:
                continue
            for gd in game_dirs:
                best = self._best_steam_exe(gd)
                if best is not None:
                    add_exe(best, "steam")
        return out

    @staticmethod
    def _builtin_alias_entries(entries: list[AppEntry]) -> list[AppEntry]:
        out: list[AppEntry] = []
        have = {(_norm(e.name), _norm(e.path)) for e in entries}
        for e in entries:
            if e.kind != "exe" or not e.target:
                continue
            for cn in _builtin_names(Path(e.target).stem):
                key = (_norm(cn), _norm(e.path))
                if key in have:
                    continue
                have.add(key)
                out.append(AppEntry(name=cn, path=e.path, target=e.target, kind=e.kind, source="builtin", weight=e.weight * 0.95))
        return out

    # -------- cache --------
    def _load_cache(self) -> bool:
        try:
            if not self.cache_path.exists():
                return False
            data = json.loads(self.cache_path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != self.CACHE_VERSION:
                return False
            built = float(data.get("built_at", 0) or 0)
            if time.time() - built > self.cache_ttl:
                return False
            entries: list[AppEntry] = []
            for row in data.get("entries", []):
                if not isinstance(row, dict):
                    continue
                name, path = str(row.get("name", "")), str(row.get("path", ""))
                if not name or not path:
                    continue
                entries.append(AppEntry(name=name, path=path, target=str(row.get("target", "")), kind=str(row.get("kind", "other")), source=str(row.get("source", "")), weight=float(row.get("weight", 0.9) or 0.9)))
            if not entries:
                return False
            self.entries = entries
            self._built_at = time.time()
            return True
        except Exception:
            return False

    def _save_cache(self, built_at: float) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": self.CACHE_VERSION,
                "built_at": built_at,
                "entries": [{"name": e.name, "path": e.path, "target": e.target, "kind": e.kind, "source": e.source, "weight": round(e.weight, 4)} for e in self.entries],
            }
            tmp = self.cache_path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
            tmp.replace(self.cache_path)
        except Exception:
            log.warning("Could not save app index cache", exc_info=True)

    def build(self, force: bool = False) -> None:
        with self._lock:
            now = time.time()
            if not force and self.entries and now - self._built_at < self.ttl:
                return
            if not force and self._load_cache():
                log.info("App index loaded from cache: %d entries", len(self.entries))
                return
            entries = self._scan_shortcuts() + self._scan_app_paths() + self._scan_uninstall() + self._scan_portable()
            # De-duplicate identical (name, path) pairs, keeping the best kind/source.
            best: dict[tuple[str, str], AppEntry] = {}
            for e in entries:
                key = (_norm(e.name), _norm(e.path))
                w = _KIND_WEIGHT.get(e.kind, 0.7) * _SOURCE_WEIGHT.get(e.source, 0.9)
                e.weight = w
                if key not in best or w > best[key].weight:
                    best[key] = e
            merged = list(best.values()) + self._builtin_alias_entries(list(best.values()))
            final: dict[tuple[str, str], AppEntry] = {}
            for e in merged:
                key = (_norm(e.name), _norm(e.path))
                if key not in final or e.weight > final[key].weight:
                    final[key] = e
            self.entries = list(final.values())
            self._built_at = now
            self._save_cache(now)
            log.info("App index built: %d entries", len(self.entries))

    def warm(self) -> None:
        try:
            self.build()
        except Exception:
            log.warning("App index build failed", exc_info=True)

    # -------- lookup --------
    def find(self, query: str, limit: int = 3) -> list[AppEntry]:
        self.build()
        q = clean_query(query)
        if not q:
            return []
        with self._lock:
            alias_path = self._aliases.get(q)
            entries = list(self.entries)
        hits: list[AppEntry] = []
        if alias_path:
            for e in entries:
                if _norm(e.path) == _norm(alias_path):
                    e = AppEntry(**{**e.__dict__, "score": 1.0})
                    hits.append(e)
                    break
            else:
                p = Path(alias_path)
                kind = _kind_of_target(alias_path)
                if kind != "other" or p.exists():
                    hits.append(AppEntry(name=p.stem, path=alias_path, target=alias_path, kind=kind, source="alias", weight=1.0, score=1.0))
        for e in entries:
            s = match_score(q, e.name)
            # Also try matching against the target exe's stem (GamePP.exe -> gamepp).
            if e.target:
                s = max(s, match_score(q, Path(e.target).stem))
            if s <= 0:
                continue
            hits.append(AppEntry(**{**e.__dict__, "score": s * e.weight}))
        hits.sort(key=lambda h: (-h.score, len(h.name), h.name))
        return hits[:limit]

    def best(self, query: str) -> AppEntry | None:
        hits = self.find(query, limit=1)
        if not hits:
            return None
        top = hits[0]
        if top.score < 0.5:
            log.info("App lookup %r: weak match %r (%.2f), treating as not found", query, top.name, top.score)
            return None
        return top


_INDEX: AppIndex | None = None
_INDEX_LOCK = threading.Lock()


def get_index() -> AppIndex:
    global _INDEX
    if _INDEX is None:
        with _INDEX_LOCK:
            if _INDEX is None:
                _INDEX = AppIndex()
    return _INDEX


def reset_index_for_tests() -> None:
    global _INDEX
    with _INDEX_LOCK:
        _INDEX = None
