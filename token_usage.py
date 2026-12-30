# -*- coding: utf-8 -*-
"""NEXA 的 token 用量：读取 DSH 回报的用量，并持久化本机累计。"""
from __future__ import annotations

import json
import logging
import math
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from token_pricing import estimate_cost, format_cny

log = logging.getLogger("kurisu.tokens")


def _nonneg_int(value: Any) -> int | None:
    """只接受非负的整数（以及整数值的有限浮点数），不接受 bool。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    if isinstance(value, float) and math.isfinite(value) and value >= 0 and value.is_integer():
        return int(value)
    return None


def _first_int(raw: Mapping[str, Any], *keys: str) -> int | None:
    for key in keys:
        if key in raw:
            value = _nonneg_int(raw.get(key))
            if value is not None:
                return value
    return None


def _nonneg_float(value: Any) -> float | None:
    """非负有限数字（估算金额）；不接受 bool / 字符串 / NaN / 无穷。"""
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0:
        return float(value)
    return None


def format_tokens(value: int | None) -> str:
    return "{:,}".format(max(0, int(value or 0)))


@dataclass(frozen=True)
class TokenUsage:
    """一次回复（可跨多个模型步骤）的 token 数；total 含缓存读取。"""

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    total_tokens: int = 0

    @classmethod
    def from_mapping(cls, raw: Any) -> "TokenUsage | None":
        """解析 DSH `status.step_end.usage`（camelCase）或落盘 JSON（snake_case）。"""
        if not isinstance(raw, Mapping):
            return None
        input_tokens = _first_int(raw, "inputTokens", "input_tokens") or 0
        output_tokens = _first_int(raw, "outputTokens", "output_tokens") or 0
        cache_read_tokens = _first_int(raw, "cacheReadTokens", "cache_read_tokens") or 0
        cache_write_tokens = _first_int(raw, "cacheWriteTokens", "cache_write_tokens") or 0
        reported_total = _first_int(raw, "totalTokens", "total_tokens")
        parts_total = input_tokens + output_tokens + cache_read_tokens + cache_write_tokens
        if reported_total == 0 and parts_total > 0:
            reported_total = parts_total
        return cls(input_tokens, output_tokens, cache_read_tokens, cache_write_tokens,
                   reported_total if reported_total is not None else parts_total)

    def __add__(self, other: Any) -> "TokenUsage":
        if not isinstance(other, TokenUsage):
            return NotImplemented
        return TokenUsage(
            self.input_tokens + other.input_tokens,
            self.output_tokens + other.output_tokens,
            self.cache_read_tokens + other.cache_read_tokens,
            self.cache_write_tokens + other.cache_write_tokens,
            self.total_tokens + other.total_tokens,
        )

    @property
    def is_zero(self) -> bool:
        return not (self.input_tokens or self.output_tokens or self.cache_read_tokens
                    or self.cache_write_tokens or self.total_tokens)

    def as_dict(self) -> dict[str, int]:
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
            "total_tokens": self.total_tokens,
        }

    def breakdown(self) -> str:
        return ("未缓存输入 {:,} · 输出 {:,} · 缓存读取 {:,} · 缓存写入 {:,}".format(
            self.input_tokens, self.output_tokens, self.cache_read_tokens, self.cache_write_tokens))


class TokenLedger:
    """跨重启保留的本机用量 ledger；文件损坏或不可写绝不会让助手崩溃。"""

    VERSION = 1

    def __init__(self, path: str | os.PathLike[str] | None = None):
        self.path = Path(path) if path is not None else None
        self.cumulative = TokenUsage()
        self.last: TokenUsage | None = None
        self.cost_cny = 0.0
        self.last_cost_cny: float | None = None
        self.turns = 0
        now = time.time()
        self.started_at = now
        self.updated_at = now
        self.imported: dict[str, Any] = {"sessions": 0, "messages": 0, "at": None}
        self.load_error: str | None = None
        self.save_error: str | None = None
        if self.path is not None:
            self.load()

    def load(self) -> None:
        """读有版本号的 JSON；格式坏了只记录错误并保留空白统计，不抛异常。"""
        self.load_error = None
        if self.path is None or not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict) or raw.get("version") != self.VERSION:
                raise ValueError("unsupported token ledger format")
            cumulative = TokenUsage.from_mapping(raw.get("cumulative"))
            if cumulative is None:
                raise ValueError("missing cumulative usage")
            last_raw = raw.get("last")
            if last_raw is None:
                last = None
            else:
                last = TokenUsage.from_mapping(last_raw)
                if last is None:
                    raise ValueError("bad last usage")
            turns = _nonneg_int(raw.get("turns", 0))
            if turns is None:
                raise ValueError("bad turn count")
            started_at = raw.get("started_at")
            if not isinstance(started_at, (int, float)) or isinstance(started_at, bool):
                started_at = time.time()
            updated_at = raw.get("updated_at")
            if not isinstance(updated_at, (int, float)) or isinstance(updated_at, bool):
                updated_at = started_at
            imported = raw.get("imported") if isinstance(raw.get("imported"), dict) else {}
            self.cumulative = cumulative
            self.last = last
            # v1 早期文件没有金额字段：按最后更新时间所在时段估算迁移，不改动 token 数。
            loaded_cost = _nonneg_float(raw.get("cost_cny"))
            self.cost_cny = loaded_cost if loaded_cost is not None else estimate_cost(cumulative, updated_at)
            loaded_last_cost = _nonneg_float(raw.get("last_cost_cny"))
            if last is None:
                self.last_cost_cny = None
            elif loaded_last_cost is not None:
                self.last_cost_cny = loaded_last_cost
            else:
                self.last_cost_cny = estimate_cost(last, updated_at)
            self.turns = turns
            self.started_at = float(started_at)
            self.updated_at = float(updated_at)
            self.imported = {
                "sessions": _nonneg_int(imported.get("sessions")) or 0,
                "messages": _nonneg_int(imported.get("messages")) or 0,
                "at": imported.get("at") if isinstance(imported.get("at"), (int, float)) and not isinstance(imported.get("at"), bool) else None,
            }
        except Exception as exc:
            self.load_error = str(exc)
            self.cumulative = TokenUsage()
            self.last = None
            self.cost_cny = 0.0
            self.last_cost_cny = None
            self.turns = 0
            self.imported = {"sessions": 0, "messages": 0, "at": None}
            log.warning("Could not read token ledger: %s", exc)

    def add(self, usage: TokenUsage | None, at: float | None = None) -> bool:
        """记录一条真实用量。None/全零/非 TokenUsage 被忽略。"""
        if not isinstance(usage, TokenUsage) or usage.is_zero:
            return False
        self.cumulative = self.cumulative + usage
        self.last = usage
        self.turns += 1
        now = time.time() if at is None else float(at)
        cost = estimate_cost(usage, now)
        self.cost_cny += cost
        self.last_cost_cny = cost
        self.updated_at = max(self.updated_at, now, self.started_at)
        self.save()
        return True

    def import_baseline(self, usage: TokenUsage | None, sessions: int = 0, messages: int = 0,
                        at: float | None = None, started_at: float | None = None,
                        cost_cny: float | None = None) -> bool:
        """一次性导入升级前的历史总量；只加累计，不算作最近一次或新的回复次数。"""
        if self.imported.get("at") is not None:
            return False
        if not isinstance(usage, TokenUsage) or usage.is_zero:
            return False
        now = time.time() if at is None else float(at)
        self.cumulative = self.cumulative + usage
        cost = _nonneg_float(cost_cny)
        self.cost_cny += cost if cost is not None else estimate_cost(usage, now)
        self.imported = {
            "sessions": max(0, int(sessions)),
            "messages": max(0, int(messages)),
            "at": now,
        }
        if started_at is not None:
            try:
                earliest = float(started_at)
            except (TypeError, ValueError):
                earliest = now
            if earliest > 0:
                self.started_at = min(self.started_at, earliest)
        self.updated_at = max(self.updated_at, now, self.started_at)
        self.save()
        return True

    def save(self) -> bool:
        self.save_error = None
        if self.path is None:
            return True
        tmp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": self.VERSION,
                "started_at": self.started_at,
                "updated_at": self.updated_at,
                "turns": self.turns,
                "cumulative": self.cumulative.as_dict(),
                "last": self.last.as_dict() if self.last is not None else None,
                "cost_cny": self.cost_cny,
                "last_cost_cny": self.last_cost_cny,
                "imported": self.imported,
            }
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(payload, fh, ensure_ascii=False, indent=2)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, self.path)
            return True
        except OSError as exc:
            self.save_error = str(exc)
            log.warning("Could not save token ledger: %s", exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def summary_text(self) -> str:
        lines = ["Token 用量（NEXA 本机统计）"]
        if self.last is not None:
            lines.append("最近一次：{} tokens".format(format_tokens(self.last.total_tokens)))
            lines.append("  " + self.last.breakdown())
            lines.append("折合人民币（估算）：{}".format(
                format_cny(self.last_cost_cny) if self.last_cost_cny is not None else "—"))
        else:
            lines.append("最近一次：尚无新的用量记录")
        lines.append("累计：{} tokens".format(format_tokens(self.cumulative.total_tokens)))
        lines.append("  " + self.cumulative.breakdown())
        lines.append("折合人民币（估算）：{}".format(format_cny(self.cost_cny)))
        if self.imported.get("messages"):
            lines.append("含历史 DSH 会话 {} 个 / {} 条模型回复".format(
                self.imported.get("sessions", 0), self.imported.get("messages", 0)))
        lines.append("升级后已统计 {} 次新回复".format(self.turns))
        lines.append("统计起点：{}".format(time.strftime("%Y-%m-%d %H:%M", time.localtime(self.started_at))))
        lines.append("说明：包含缓存读取；只显示 DSH 回报的用量。人民币按 DeepSeek-V4.1-Flash "
                     "官方峰谷价估算（按记入时价格，实际以账单为准）。"
                     "中途取消/没有收到用量回报的调用可能未计入。")
        return "\n".join(lines) + "\n"


__all__ = ["TokenUsage", "TokenLedger", "format_tokens"]
