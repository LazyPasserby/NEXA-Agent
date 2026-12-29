# -*- coding: utf-8 -*-
"""OpenAI-compatible tool-calling planner with graceful offline degradation."""
from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

import requests

from personas import DEFAULT_PERSONA, get_persona, normalize_persona
from token_usage import TokenUsage
from tools import TOOL_SCHEMAS

log = logging.getLogger("kurisu.llm")

SYSTEM_PROMPT = """你在用户这台 Windows 11 电脑上，用当前的人格身份充当语音助手。说完身份之后，下面是你的工作方式：
1. 用户让你操作电脑时，必须调用提供的工具真正去做，不能只口头答应。可以分多步调用工具。
2. 工具返回的结果是唯一事实依据。成功了再汇报成功；失败就诚实说没做到、简短说原因或给一个可行替代。不要编造你没看到的东西。
3. 回答会被朗读出来，所以不要用列表、Markdown、表情符号、代码或长网址，口语化即可。
4. 只能使用提供的工具。没有打开终端执行任意命令、删除文件、付款、改密码的能力；遇到这类要求，礼貌说明做不到或请用户自己处理。
5. 涉及关闭窗口、删除选中内容、关机、重启、注销、睡眠时，直接调用工具即可，系统会自动让用户确认，不要说已经完成。
6. 用户说“打字/输入”时用 type_text；说“按保存/复制/回车”等用 press_keys。除非用户要求，不要随意切换窗口或点击。
7. 只有在完成操作后才用过去式回复。对于纯聊天或知识问答，用你自己的知识简短回答，不必调用工具。
8. 当前日期时间：{now}。当前前台窗口标题：{foreground}。"""


@dataclass
class LLMOutcome:
    reply: str = ""
    pending: dict | None = None
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    error: str | None = None
    provider: str | None = None
    usage: TokenUsage | None = None


class LLMClient:
    def __init__(self, cfg: dict, max_history: int = 12):
        lcfg = cfg.get("llm", {})
        self.enabled = bool(lcfg.get("enabled", True))
        self.prefer_dsh = False
        self.persona = normalize_persona(cfg.get("active_voice")) or DEFAULT_PERSONA
        self.providers = list(lcfg.get("providers", []))
        self.timeout = float(lcfg.get("timeout_sec", 45))
        self.max_rounds = int(lcfg.get("max_rounds", 6))
        self.max_history = max_history
        self.history: list[dict[str, str]] = []
        self._session = requests.Session()
        self._session.trust_env = False

    def reset_history(self) -> None:
        self.history.clear()

    def set_persona(self, value: str | None) -> str:
        """Change whose personality, identity and voice colour the answers carry."""
        canonical = normalize_persona(value)
        if canonical:
            self.persona = canonical
        return self.persona

    def _api_key(self, provider: dict) -> str:
        env = provider.get("api_key_env", "")
        return os.environ.get(env, "") if env else ""

    def _request(self, provider: dict, messages: list[dict], tools: list[dict]) -> tuple[dict | None, str | None]:
        key = self._api_key(provider)
        if not key:
            return None, "missing_key"
        url = provider.get("base_url", "").rstrip("/") + "/chat/completions"
        payload: dict[str, Any] = {
            "model": provider.get("model", ""),
            "messages": messages,
            "tools": tools,
            "tool_choice": "auto",
            "temperature": 0.2,
            "max_tokens": 900,
            "stream": False,
        }
        if provider.get("reasoning_effort"):
            payload["reasoning_effort"] = provider["reasoning_effort"]
        if provider.get("extra"):
            payload.update(provider["extra"])
        headers = {"Authorization": "Bearer " + key, "Content-Type": "application/json"}
        for attempt in range(2):
            try:
                r = self._session.post(url, headers=headers, json=payload, timeout=self.timeout)
                if r.status_code == 200:
                    return r.json(), None
                # Retry once without optional reasoning parameter if the provider rejects it.
                if attempt == 0 and r.status_code == 400 and "reasoning_effort" in payload and "reasoning" in r.text.lower():
                    payload.pop("reasoning_effort", None)
                    continue
                code = r.status_code
                try:
                    err = r.json().get("error", {})
                    detail = err.get("message", "") if isinstance(err, dict) else str(err)
                except Exception:
                    detail = r.text[:120]
                return None, f"http_{code}: {detail[:160]}"
            except requests.Timeout:
                return None, "timeout"
            except Exception as exc:
                return None, f"{type(exc).__name__}"
        return None, "unknown"

    def _system_message(self) -> dict:
        persona = get_persona(self.persona)
        foreground = ""
        try:
            import win32gui
            hwnd = win32gui.GetForegroundWindow()
            title = win32gui.GetWindowText(hwnd) if hwnd else ""
            foreground = title.strip() or "（桌面或没有标题）"
        except Exception:
            foreground = "未知"
        now = datetime.now().strftime("%Y年%m月%d日 %H:%M，%A")
        now = now.replace("Monday", "星期一").replace("Tuesday", "星期二").replace("Wednesday", "星期三").replace("Thursday", "星期四").replace("Friday", "星期五").replace("Saturday", "星期六").replace("Sunday", "星期日")
        content = persona.system_prompt + "\n\n" + SYSTEM_PROMPT.format(now=now, foreground=foreground)
        return {"role": "system", "content": content}

    def chat(self, user_text: str, registry) -> LLMOutcome:
        """Run a bounded tool-calling loop. Tools execute only through the guarded registry."""
        if not self.enabled or not self.providers:
            return LLMOutcome(error="disabled")
        working: list[dict] = [self._system_message()] + list(self.history) + [{"role": "user", "content": user_text}]
        tools = TOOL_SCHEMAS
        events: list[dict[str, Any]] = []
        last_error = None
        for round_index in range(self.max_rounds):
            data, error, used_provider = None, None, None
            for provider in self.providers:
                data, error = self._request(provider, working, tools)
                if data is not None:
                    used_provider = provider.get("name") or provider.get("model")
                    break
                last_error = f"{provider.get('name', 'provider')}: {error}"
                log.warning("LLM provider unavailable: %s", last_error)
            if data is None:
                return LLMOutcome(error=last_error or "all_providers_failed", tool_events=events, reply="")
            try:
                choice = data["choices"][0]
                message = choice.get("message") or {}
            except Exception:
                return LLMOutcome(error="bad_response", tool_events=events, reply="")
            content = (message.get("content") or "").strip()
            if isinstance(content, list):
                content = "".join(str(part.get("text", "")) for part in content if isinstance(part, dict))
            tool_calls = message.get("tool_calls") or []
            if not tool_calls:
                if not content:
                    content = "嗯，我这边没有想出合适的回答，可以换个说法吗？"
                content = _clean_reply(content)
                self._remember(user_text, content)
                return LLMOutcome(reply=content, tool_events=events, provider=used_provider)
            # Keep the exact tool_call ids from the provider in the working transcript.
            assistant_msg: dict[str, Any] = {"role": "assistant", "content": content or "", "tool_calls": tool_calls}
            working.append(assistant_msg)
            for call in tool_calls:
                fn = call.get("function") or {}
                name = str(fn.get("name") or "")
                raw_args = fn.get("arguments") or "{}"
                try:
                    args = json.loads(raw_args) if isinstance(raw_args, str) else raw_args
                    if not isinstance(args, dict):
                        raise ValueError("arguments must be object")
                except Exception:
                    args = {}
                    result = {"ok": False, "message": "工具参数格式不对，没有执行。请重新给出正确参数。"}
                else:
                    risk = registry.policy(name, args)
                    if risk == "confirm":
                        pending = registry.execute(name, args, confirmed=False)
                        # Do not persist a half-finished transcript: after confirmation we finish directly.
                        events.append({"tool": name, "args": args, "needs_confirmation": True})
                        return LLMOutcome(pending=pending, tool_events=events, provider=used_provider)
                    if risk == "blocked":
                        result = {"ok": False, "message": "出于安全考虑，这个按键组合不能执行。"}
                    else:
                        result = registry.execute(name, args, confirmed=False)
                log.info("LLM tool %s args=%s -> ok=%s", name, _redact_args(args), result.get("ok"))
                events.append({"tool": name, "args": args, "ok": bool(result.get("ok")), "message": result.get("message", "")})
                tool_payload = {k: v for k, v in result.items() if k not in ("needs_confirmation",)}
                working.append({"role": "tool", "tool_call_id": call.get("id", "call_" + str(len(events))), "content": json.dumps(tool_payload, ensure_ascii=False)})
        return LLMOutcome(reply="这件事我试了几步，但还没完全做完。你可以说得更具体一点吗？", tool_events=events, provider=used_provider, error="max_rounds")

    def _remember(self, user_text: str, reply: str) -> None:
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": reply})
        if len(self.history) > self.max_history:
            self.history = self.history[-self.max_history:]


def _redact_args(args: dict) -> dict:
    out = dict(args)
    if "text" in out:
        text = str(out["text"])
        out["text"] = text[:30] + ("…" if len(text) > 30 else "")
    return out


def _clean_reply(text: str) -> str:
    text = text.strip()
    text = text.replace("**", "").replace("__", "").replace("`", "")
    text = text.replace("\r", " ").replace("\n", "，")
    import re
    text = re.sub(r"^[#>\-\*\s]+", "", text)
    return text.strip()
