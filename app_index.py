# -*- coding: utf-8 -*-
"""Local application index: fast, offline, pinyin-aware lookup of installed apps."""
from __future__ import annotations

import difflib
import json
import logging
import os
import re
import threading
import time
from dataclasses import dataclass, field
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


def pinyin_flat(text: str) -> str:
    if lazy_pinyin is None or not text:
        return ""
    try:
        return "".join(lazy_pinyin(text, style=Style.NORMAL, errors="ignore")).lower()
    except Exception:
        return ""


def pinyin_syllables(text: str) -> list[str]:
    if lazy_pinyin is None or not text:
        return []
    try:
        return [p.lower() for p in lazy_pinyin(text, style=Style.NORMAL, errors="ignore")]
    except Exception:
        return []


def match_score(query: str, name: str) -> float:
    """How well a spoken/typed query matches an app name (0..1). Handles exact
    characters, pinyin homophones (夹夹/加加) and near-homophones (佳将/加加)."""
    q = clean_query(query)
    n = _norm(name)
    if not q or not n:
        return 0.0
    if q == n:
        return 1.0
    best = 0.0
    if n.startswith(q):
        best = max(best, 0.92)
    if q in n:
        best = max(best, 0.84)
    if n in q:
        best = max(best, 0.64)
    qp, np_ = pinyin_flat(q), pinyin_flat(n)
    if qp and np_:
        if qp == np_:
            best = max(best, 0.93)
        elif np_.startswith(qp):
            best = max(best, 0.86)
        elif qp in np_:
            best = max(best, 0.80)
        elif np_ in qp:
            best = max(best, 0.60)
    if _CJK.match(q) and _CJK.match(n) and len(q) == len(n) and len(q) >= 2:
        qs, ns = pinyin_syllables(q), pinyin_syllables(n)
        if len(qs) == len(ns) and len(qs) == len(q):
            sims = []
            for a, b in zip(qs, ns):
                if a == b:
                    sims.append(1.0)
                elif a.startswith(b) or b.startswith(a):
                    sims.append(0.86)
                else:
                    sims.append(difflib.SequenceMatcher(None, a, b).ratio())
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
}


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
    """Collects apps from Start Menu / Desktop shortcuts, App Paths and the
    installed-software registry, plus user-taught aliases."""

    def __init__(self, alias_path: Path | None = None, ttl: float = 300.0):
        self.alias_path = Path(alias_path) if alias_path else (DATA / "app_aliases.json")
        self.ttl = ttl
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

    def build(self, force: bool = False) -> None:
        with self._lock:
            now = time.time()
            if not force and self.entries and now - self._built_at < self.ttl:
                return
            entries = self._scan_shortcuts() + self._scan_app_paths() + self._scan_uninstall()
            # De-duplicate identical (name, path) pairs, keeping the best kind/source.
            best: dict[tuple[str, str], AppEntry] = {}
            for e in entries:
                key = (_norm(e.name), _norm(e.path))
                w = _KIND_WEIGHT.get(e.kind, 0.7) * _SOURCE_WEIGHT.get(e.source, 0.9)
                e.weight = w
                if key not in best or w > best[key].weight:
                    best[key] = e
            self.entries = list(best.values())
            self._built_at = now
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

