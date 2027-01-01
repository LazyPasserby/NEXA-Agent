# -*- coding: utf-8 -*-
"""NEXA Studio v7 的排版与文案（不导入 Tk，方便直接测）。

内容卡片的静态底图在 ui_stage.py；这一层只管文字从哪里起、限制几行、卡片随正文行数长多高、
顶栏「用量」怎么显示。所有坐标以逻辑像素表述，缩放交给 ui.AssistantUI。
"""
from __future__ import annotations
from typing import Dict, Tuple

# 对话卡片：顶边固定；底边跟着正文行数伸缩——一行问候不空一大块，三行也不会挤到按钮。
CARD_LEFT_EDGE = 22.0
CARD_RIGHT_EDGE = 446.0
CARD_X = 36.0
CARD_RIGHT = 432.0
CARD_TEXT_WIDTH = 379.0
CARD_TOP = 176.0
CARD_LABEL_DY = 8.0        # 「猫河 / 已截短…」一行距卡顶
CARD_BODY_DY = 28.0        # 正文第一行距卡顶
CARD_LINE_STEP = 21.6      # 正文行距（逻辑像素，三档缩放共用）
CARD_META_GAP = 34.5       # 最后一行正文 →「你说」一行
CARD_BOTTOM_PAD = 26.0     # 「你说」一行 → 卡底
REPLY_MAX_LINES = 3

CARD_LABEL_TY = CARD_TOP + CARD_LABEL_DY
CARD_LABEL_CY = 194.0
CARD_BODY_Y = CARD_TOP + CARD_BODY_DY

# 标题下方提示语的起点（1 行或 2 行都落在卡片上方，不贴卡顶）。
HINT_Y = 127.0

# 卡片右上角两个小按钮：图标在左、文字在右，留出清楚空隙；图标框与文字中心都按逻辑像素写。
COPY_ICON_BOX = (314.0, 187.4, 325.2, 199.4)
TYPE_ICON_BOX = (384.0, 188.0, 399.0, 199.4)
COPY_TEXT_X = 346.0
TYPE_TEXT_X = 417.5

# 只做轻量排版提示，不改变任何回复的全文、标点或身份。
HINTS_EXTRA: Dict[str, str] = {
    "typing": "把你的要求打在下面，按 Enter 发给我。",
}

# 顶栏「用量」入口的前缀：单看「42.2M」不知道是什么，所以带上中文标签。
TOKEN_LABEL = "用量"


def _clamped_lines(n_lines) -> int:
    try:
        n = int(n_lines)
    except (TypeError, ValueError):
        n = 1
    return max(1, min(n, REPLY_MAX_LINES))


def reply_meta_y(n_lines: int = REPLY_MAX_LINES) -> float:
    """「你说 …」这一行的起点：正文行数不同，它跟着往上/往下走。"""
    n = _clamped_lines(n_lines)
    return CARD_TOP + CARD_BODY_DY + (n - 1) * CARD_LINE_STEP + CARD_META_GAP


def reply_card_rect(n_lines: int = REPLY_MAX_LINES) -> Tuple[float, float, float, float]:
    """当前正文行数对应的卡片矩形；行数越多卡片越高（最多 REPLY_MAX_LINES 行）。"""
    n = _clamped_lines(n_lines)
    return (CARD_LEFT_EDGE, CARD_TOP, CARD_RIGHT_EDGE, reply_meta_y(n) + CARD_BOTTOM_PAD)


CARD_META_TY = reply_meta_y(REPLY_MAX_LINES)
CARD_USER_Y = CARD_META_TY


def token_value(ledger) -> str:
    """账本累计 token 的紧凑写法（K/M/G 一位小数）；没有账本、读不到或为 0 返回空串。"""
    try:
        n = int(ledger.cumulative.total_tokens)
    except (AttributeError, TypeError, ValueError):
        return ""
    if n <= 0:
        return ""
    if n < 1000:
        return str(n)
    for unit, div in (("G", 1_000_000_000), ("M", 1_000_000), ("K", 1000)):
        if n >= div * 0.9995:
            s = "%.1f" % (n / float(div))
            return (s[:-2] if s.endswith(".0") else s) + unit
    return str(n)


def token_summary(ledger) -> str:
    """顶栏「用量」胶囊的文字：来自真实账本累计；没有数据时只写入口名「用量」。

    精确数字在点开的用量窗里。绝不虚构用量：没有账本、读不到或为 0 一律不显示数字。
    """
    value = token_value(ledger)
    return (TOKEN_LABEL + " " + value) if value else TOKEN_LABEL
