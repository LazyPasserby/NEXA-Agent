# -*- coding: utf-8 -*-
"""Create (or remove) the desktop, Start-menu and autostart shortcuts for NEXA Agent.

Run with the app's venv Python:
    .venv\\Scripts\\python.exe install_shortcuts.py
    .venv\\Scripts\\python.exe install_shortcuts.py --remove
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
PYTHONW = ROOT / ".venv" / "Scripts" / "pythonw.exe"
MAIN = ROOT / "main.py"
ICON = ROOT / "assets" / "icon.ico"
NAME = "NEXA Agent"
# Old visible names. Their shortcuts are migrated only after the new ones exist.
LEGACY_NAMES = ("红莉栖 AI 助手",)


def _paths_for(name: str) -> dict[str, Path]:
    import win32com.client

    shell = win32com.client.Dispatch("WScript.Shell")
    desktop = Path(shell.SpecialFolders("Desktop"))
    programs = Path(shell.SpecialFolders("Programs"))
    startup = Path(shell.SpecialFolders("Startup"))
    return {
        "desktop": desktop / f"{name}.lnk",
        "start_menu": programs / f"{name}.lnk",
        "startup": startup / f"{name}.lnk",
    }


def _shortcut_paths() -> dict[str, Path]:
    return _paths_for(NAME)


def _legacy_shortcut_paths() -> list[tuple[str, str, Path]]:
    return [(old, label, path) for old in LEGACY_NAMES for label, path in _paths_for(old).items()]


def _remove_legacy_paths(include_startup: bool = True) -> None:
    for old, label, link in _legacy_shortcut_paths():
        if not include_startup and label == "startup":
            continue
        if link.exists():
            link.unlink()
            print(f"removed legacy {label}: {link}")


def _create(link: Path) -> None:
    import win32com.client

    if not PYTHONW.exists():
        raise FileNotFoundError(f"找不到 {PYTHONW}，请检查 .venv 是否完整")
    link.parent.mkdir(parents=True, exist_ok=True)
    shell = win32com.client.Dispatch("WScript.Shell")
    sc = shell.CreateShortCut(str(link))
    sc.TargetPath = str(PYTHONW)
    sc.Arguments = f'"{MAIN}"'
    sc.WorkingDirectory = str(ROOT)
    sc.Description = "NEXA Agent：语音唤醒 / 快捷键呼叫"
    sc.IconLocation = f"{ICON},0"
    sc.Save()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="安装 NEXA Agent 的快捷方式和开机自启")
    parser.add_argument("--remove", action="store_true", help="删除快捷方式（包括开机自启）")
    parser.add_argument("--no-startup", action="store_true", help="不创建开机自启快捷方式")
    args = parser.parse_args(argv)
    paths = _shortcut_paths()
    if args.remove:
        for label, link in paths.items():
            if link.exists():
                link.unlink()
                print(f"removed {label}: {link}")
        _remove_legacy_paths()
        return 0
    cfg = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))
    targets = ["desktop", "start_menu"]
    if cfg.get("auto_start", True) and not args.no_startup:
        targets.append("startup")
    elif paths["startup"].exists():
        # auto_start is off (or --no-startup was passed): remove an older autostart entry too.
        paths["startup"].unlink()
        print(f"removed startup: {paths['startup']}")
    for label in targets:
        _create(paths[label])
        print(f"created {label}: {paths[label]}")
    # Only after the new shortcuts exist: remove the old visible entries.
    _remove_legacy_paths()
    return 0


if __name__ == "__main__":
    sys.exit(main())