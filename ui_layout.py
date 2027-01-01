# -*- coding: utf-8 -*-
"""NEXA Studio v7 的排版与文案（不导入 Tk，方便直接测）。

内容卡片的静态底图在 ui_stage.py；这一层只管文字从哪里起、限制几行、顶栏用量怎么显示。
所有坐标以逻辑像素表述，缩放交给 ui.AssistantUI。不要把 3 倍字号和 3 倍坐标相乘两次。
"""
from __future__ import annotations
from typing import Dict

# 卡片顶部：小眉题 -> 回复正文 -> 左下方留出你刚才说的话。主次倒过来，先看答案。
CARD_X = 36.0
CARD_RIGHT = 432.0
CARD_LABEL_TY = 183.0
CARD_LABEL_CY = 194.0
CARD_BODY_Y = 203.0
CARD_META_TY = 283.0
CARD_USER_Y = 283.0
CARD_TEXT_WIDTH = 379.0
REPLY_MAX_LINES = 3

# 只做轻量排版提示，不改变任何回复的全文、标点或身份。
HINTS_EXTRA: Dict[str, str] = {
    "typing": "把你的要求打在下面，按 Enter 发给我。",
}


def token_summary(ledger) -> str:
    """顶栏 Token 胶囊的文字：来自真实账本累计，0 或拿不到账本时只显示入口名。

    胶囊只有 56 逻辑像素宽，所以 1,000 以上用 K/M/G 缩写；精确数字在点开的 Token 窗里。
    绝不虚构用量：没有账本、读不到或为 0 一律不显示数字。
    """
    try:
        n = int(ledger.cumulative.total_tokens)
    except (AttributeError, TypeError, ValueError):
        return "Token"
    if n <= 0:
        return "Token"
    if n < 1000:
        return str(n)
    for unit, div in (("G", 1_000_000_000), ("M", 1_000_000), ("K", 1000)):
        if n >= div * 0.9995:
            s = "%.1f" % (n / float(div))
            return (s[:-2] if s.endswith(".0") else s) + unit
    return str(n)
