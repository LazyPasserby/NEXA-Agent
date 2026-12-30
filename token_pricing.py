# -*- coding: utf-8 -*-
"""人民币费用估算：价格与峰谷时段移植自本机已安装的 dsh-cache-billing 插件。

NEXA 记录的是 DSH 回报的真实 token；DSH 的回报里没有逐条模型名，因此按该插件
唯一价目 DeepSeek-V4.1-Flash 的官方人民币价估算，仅用于参考，实际以账单为准。
"""
from __future__ import annotations

import math
import time
from datetime import date, datetime, timedelta, timezone

BEIJING = timezone(timedelta(hours=8))
MODEL_LABEL = "DeepSeek-V4.1-Flash"
PRICE_SOURCE = "dsh-cache-billing"

# 人民币元 / 每百万 token。cache_miss 同时用于未缓存输入和缓存写入（与插件一致）。
PRICES_CNY_PER_MILLION = {
    "off_peak": {"cache_read": 0.02, "cache_miss": 1.0, "output": 4.0},
    "peak": {"cache_read": 0.04, "cache_miss": 2.0, "output": 8.0},
}

_HOLIDAY_RANGES = (
    ("2026-01-01", "2026-01-03"),  # 元旦
    ("2026-02-15", "2026-02-23"),  # 春节
    ("2026-04-04", "2026-04-06"),  # 清明
    ("2026-05-01", "2026-05-05"),  # 劳动节
    ("2026-06-19", "2026-06-21"),  # 端午
    ("2026-09-25", "2026-09-27"),  # 中秋
    ("2026-10-01", "2026-10-07"),  # 国庆
    ("2027-01-01", "2027-01-03"),  # 元旦
    ("2027-02-05", "2027-02-13"),  # 春节
    ("2027-04-03", "2027-04-05"),  # 清明
    ("2027-05-01", "2027-05-05"),  # 劳动节
    ("2027-06-09", "2027-06-09"),  # 端午
    ("2027-09-15", "2027-09-15"),  # 中秋
    ("2027-10-01", "2027-10-07"),  # 国庆
)


def _expand(start: str, end: str):
    day = date.fromisoformat(start)
    last = date.fromisoformat(end)
    while day <= last:
        yield day
        day += timedelta(days=1)


HOLIDAYS = frozenset(day for start, end in _HOLIDAY_RANGES for day in _expand(start, end))


def is_peak_beijing(at: float | None = None) -> bool:
    """北京时间工作日 09:00–12:00、14:00–18:00 为高峰；周末与法定节假日全天低谷。"""
    if at is None:
        at = time.time()
    try:
        moment = datetime.fromtimestamp(float(at), tz=BEIJING)
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    if moment.weekday() >= 5 or moment.date() in HOLIDAYS:
        return False
    return 9 <= moment.hour < 12 or 14 <= moment.hour < 18


def estimate_cost(usage, at: float | None = None) -> float:
    """按 at（Unix 秒，默认现在）所在时段的官方价估算一条用量的费用（元）。"""
    row = PRICES_CNY_PER_MILLION["peak" if is_peak_beijing(at) else "off_peak"]
    try:
        input_tokens = max(0, int(usage.input_tokens))
        output_tokens = max(0, int(usage.output_tokens))
        cache_read_tokens = max(0, int(usage.cache_read_tokens))
        cache_write_tokens = max(0, int(usage.cache_write_tokens))
    except (AttributeError, TypeError, ValueError):
        return 0.0
    return ((input_tokens + cache_write_tokens) * row["cache_miss"]
            + cache_read_tokens * row["cache_read"]
            + output_tokens * row["output"]) / 1_000_000.0


def format_cny(amount: float | None) -> str:
    """人民币金额保留 4 位小数；无效或负数按 0 显示。"""
    try:
        value = float(amount) if amount is not None else 0.0
    except (TypeError, ValueError):
        value = 0.0
    if not math.isfinite(value) or value < 0:
        value = 0.0
    return "¥{:,.4f}".format(value)


__all__ = [
    "BEIJING", "MODEL_LABEL", "PRICE_SOURCE", "PRICES_CNY_PER_MILLION", "HOLIDAYS",
    "is_peak_beijing", "estimate_cost", "format_cny",
]
