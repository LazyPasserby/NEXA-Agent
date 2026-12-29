# -*- coding: utf-8 -*-
"""Configuration, paths, logging and small utilities for Kurisu Assistant."""
from __future__ import annotations

import json
import logging
import logging.handlers
import os
import re
import sys
import threading
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
CACHE = DATA / "cache"
LOGS = ROOT / "logs"
ASSETS = ROOT / "assets"
SCREENSHOTS = ROOT / "screenshots"
ENV_FILE = ROOT / ".env"
CONFIG_FILE = ROOT / "config.json"
_CONFIG_LOCK = threading.Lock()


def load_env(path: Path = ENV_FILE) -> None:
    """Load local secrets without ever logging values or overriding real env vars."""
    if not path.exists():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = value


def load_config() -> dict:
    load_env()
    for directory in (DATA, CACHE, LOGS, ASSETS, SCREENSHOTS, DATA / "notes"):
        directory.mkdir(parents=True, exist_ok=True)
    cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    return cfg


def save_config(cfg: dict) -> None:
    # UI preferences (orb mode/position) and the controller's voice preference
    # share this file from different threads. Serialize the atomic replace so
    # neither writer can remove the other's temporary file mid-save.
    with _CONFIG_LOCK:
        tmp = CONFIG_FILE.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(CONFIG_FILE)


def setup_logging(verbose: bool = False) -> logging.Logger:
    LOGS.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("kurisu")
    logger.setLevel(logging.DEBUG if verbose else logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s", "%Y-%m-%d %H:%M:%S")
        fh = logging.handlers.RotatingFileHandler(LOGS / "assistant.log", maxBytes=1_500_000, backupCount=3, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
        # pythonw.exe (used by the desktop shortcut / autostart) has no console:
        # sys.stderr is None there, so only attach a console handler when one exists.
        if sys.stderr is not None:
            sh = logging.StreamHandler()
            sh.setFormatter(fmt)
            logger.addHandler(sh)
    return logger


def strip_punct(text: str) -> str:
    """Remove leading/trailing whitespace and common punctuation while keeping inner punctuation."""
    return re.sub(r"^[\s，。！？、,.!?;；:：\"'“”‘’（）()【】\[\]…—\-]+|[\s，。！？、,.!?;；:：\"'“”‘’（）()【】\[\]…—\-]+$", "", (text or "").strip())


def clean_text(text: str) -> str:
    """Normalize ASR text lightly for matching and display."""
    text = (text or "").strip()
    text = re.sub(r"[ \t\u3000]+", " ", text)
    return text


def norm_for_match(text: str) -> str:
    """Keep only letters/digits/CJK for comparisons."""
    return re.sub(r"[^0-9a-zA-Z\u4e00-\u9fff]+", "", text or "").lower()
