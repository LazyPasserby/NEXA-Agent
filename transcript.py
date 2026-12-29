# -*- coding: utf-8 -*-
"""NEXA 对话记录：完整原文、仅保存在本机。不依赖 Tk，方便单测。"""
from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

log = logging.getLogger("kurisu.transcript")
ROLES = ("user", "assistant", "notice")
LABELS = {"user": "你", "assistant": "NEXA", "notice": "提示"}


@dataclass(frozen=True)
class TranscriptEntry:
    id: int
    role: str
    text: str
    ts: float


def format_time(ts: float) -> str:
    return time.strftime("%m-%d %H:%M", time.localtime(float(ts)))


def format_transcript(entries) -> str:
    """导出/复制的纯文本；不改动正文里的换行、Markdown 或代码。"""
    blocks = []
    for e in entries:
        role = getattr(e, "role", None) if not isinstance(e, dict) else e.get("role")
        text = getattr(e, "text", "") if not isinstance(e, dict) else e.get("text", "")
        ts = getattr(e, "ts", 0) if not isinstance(e, dict) else e.get("ts", 0)
        blocks.append("[%s] %s\n%s" % (format_time(ts), LABELS.get(role, "NEXA"), text))
    return "\n\n".join(blocks) + ("\n" if blocks else "")


class TranscriptStore:
    """按时间追加、可在重启后恢复的本地记录；保留每轮完整文本。"""

    def __init__(self, path: Optional[os.PathLike | str] = None, max_entries: int = 400):
        self.path = Path(path) if path is not None else None
        self.max_entries = max(20, int(max_entries))
        self._lock = threading.RLock()
        self._listeners: list[Callable[[str, Optional[TranscriptEntry]], None]] = []
        self._entries: list[TranscriptEntry] = []
        self._next_id = 1
        self.load_error: Optional[str] = None
        self.save_error: Optional[str] = None
        self._load()

    @property
    def entries(self) -> tuple[TranscriptEntry, ...]:
        with self._lock:
            return tuple(self._entries)

    def __len__(self) -> int:
        return len(self.entries)

    def subscribe(self, fn: Callable[[str, Optional[TranscriptEntry]], None]) -> None:
        with self._lock:
            if fn not in self._listeners:
                self._listeners.append(fn)

    def _notify(self, event: str, entry: Optional[TranscriptEntry]) -> None:
        for fn in tuple(self._listeners):
            try:
                fn(event, entry)
            except Exception:
                log.exception("Transcript listener failed")

    def add(self, role: str, text, ts: Optional[float] = None) -> Optional[TranscriptEntry]:
        if role not in ROLES:
            raise ValueError("unknown transcript role: %r" % (role,))
        body = str(text or "").strip()
        if not body:
            return None
        stamp = time.time() if ts is None else float(ts)
        if not math.isfinite(stamp):
            stamp = time.time()
        with self._lock:
            entry = TranscriptEntry(self._next_id, role, body, stamp)
            self._next_id += 1
            self._entries.append(entry)
            if len(self._entries) > self.max_entries:
                self._entries = self._entries[-self.max_entries:]
            self._save_locked()
        self._notify("add", entry)
        return entry

    def clear(self) -> None:
        with self._lock:
            if not self._entries:
                return
            self._entries.clear()
            self._save_locked()
        self._notify("clear", None)

    def _load(self) -> None:
        if self.path is None:
            return
        try:
            if not self.path.exists():
                return
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("entries", []) if isinstance(raw, dict) else []
            if not isinstance(items, list):
                raise ValueError("entries is not a list")
            loaded: list[TranscriptEntry] = []
            for it in items:
                try:
                    role, text, ts, ident = it["role"], str(it["text"]).strip(), float(it["ts"]), int(it["id"])
                    if role not in ROLES or not text or not math.isfinite(ts) or ident < 1:
                        continue
                    loaded.append(TranscriptEntry(ident, role, text, ts))
                except (KeyError, TypeError, ValueError):
                    continue
            # id 必须唯一；若文件被手工改坏，只留首次出现且合法的条目。
            seen = set()
            clean = []
            for e in loaded:
                if e.id not in seen:
                    seen.add(e.id)
                    clean.append(e)
            self._entries = clean[-self.max_entries:]
            self._next_id = max((e.id for e in self._entries), default=0) + 1
        except Exception as exc:
            self.load_error = str(exc)
            log.warning("Could not read local transcript: %s", exc)
            self._entries = []

    def _save_locked(self) -> None:
        if self.path is None:
            return
        tmp: Optional[Path] = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            payload = {"version": 1, "entries": [{"id": e.id, "role": e.role, "text": e.text, "ts": e.ts} for e in self._entries]}
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=1)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            self.save_error = None
        except Exception as exc:
            self.save_error = str(exc)
            log.warning("Could not save local transcript: %s", exc)
            if tmp is not None:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
