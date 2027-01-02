# -*- coding: utf-8 -*-
"""Conversation state machine: standby -> listening -> acting / awaiting confirmation."""
from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from config import clean_text, norm_for_match, strip_punct
from llm import LLMClient
from personas import DEFAULT_PERSONA, get_persona, normalize_persona
from rules import local_parse
from token_usage import TokenUsage
from wake import WakeMatcher

log = logging.getLogger("kurisu.engine")


@dataclass
class EngineReply:
    kind: str  # no_wake | wake_only | command
    text: str = ""
    mode: str = "standby"
    wake: str | None = None
    used_llm: bool = False
    tool_events: list[dict[str, Any]] = field(default_factory=list)
    needs_confirmation: bool = False
    persona: str | None = None  # voice that should answer (set by wake word)
    usage: TokenUsage | None = None


YES_WORDS = {
    "确认", "确定", "是", "是的", "对", "对的", "好", "好的", "好吧", "可以", "行", "执行", "继续", "没问题", "嗯", "嗯嗯", "ok", "okay", "yes",
    "确认执行", "确认关闭", "确认删除", "确认吧", "确定吧", "执行吧", "继续吧", "同意", "关闭", "关吧", "删吧", "就关", "就删", "继续执行", "是的确认", "确认确认",
}
NO_WORDS = {
    "取消", "算了", "不用", "不用了", "不要", "不要了", "不可以", "不行", "不确认", "不确定", "不好", "不了", "别", "停", "停止", "不需要", "放弃", "没事", "没事了",
    "不", "no", "n", "否", "不要关", "不关", "不要删", "不删", "先不要", "先别", "不执行", "不继续", "别关", "别删", "取消吧", "算了取消",
}


def _is_yes(text: str) -> bool:
    n = norm_for_match(text)
    return n in YES_WORDS or any(n.startswith(p) for p in ("确认", "确定", "是的", "好的", "没问题", "可以执行", "继续执行", "执行吧", "继续吧"))


def _is_no(text: str) -> bool:
    n = norm_for_match(text)
    if n in NO_WORDS:
        return True
    if any(w in n for w in ("取消", "算了", "不用", "不要", "不可以", "不行", "不确认", "不确定", "别", "不执行", "不继续", "不关", "不删", "放弃")):
        return True
    return n.startswith("不") or n.endswith("不")


_REPLY_INVITATIONS = (
    "请告诉我", "告诉我", "跟我说", "你是想", "你是要", "你是指", "你指的是",
    "你想", "你希望", "需要我", "要不要我", "是否需要", "需不需要", "请选择",
)


def _asks_user_for_reply(text: str) -> bool:
    """Does a brain reply ask the user something (so the next turn has no wake word)?

    Chinese models do not always end a multi-sentence reply with a question mark:
    the real example ended in a statement while an earlier sentence asked a
    question, so scan the whole reply instead of only its last character.
    """
    if not text:
        return False
    if "?" in text or "？" in text:
        return True
    for sentence in re.split(r"[。！!；;\n]+", text):
        sentence = sentence.strip()
        if not sentence:
            continue
        if sentence.endswith("吗"):
            return True
        if any(marker in sentence for marker in _REPLY_INVITATIONS):
            return True
    return False


class AssistantEngine:
    def __init__(self, cfg: dict, tools, llm: LLMClient | None = None, on_thinking: Callable | None = None):
        self.cfg = cfg
        self.tools = tools
        self.llm = llm or LLMClient(cfg)
        self.wake = WakeMatcher(cfg.get("wake_words", []))
        self.mode = "standby"
        self.awaiting_reply = False
        self.pending: dict | None = None
        self.pending_at = 0.0
        self.confirm_timeout = float(cfg.get("confirm_timeout_sec", 30))
        self.on_thinking = on_thinking
        self._last_reply = ""
        self.persona = normalize_persona(cfg.get("active_voice")) or DEFAULT_PERSONA
        self._sync_persona()

    def _line(self, key: str, default: str = "") -> str:
        """A canned reply spoken in the current persona's own voice."""
        return get_persona(self.persona).line(key, default)

    def _sync_persona(self) -> None:
        """Keep the brain (LLM or DSH) on the same identity as the speaker."""
        setter = getattr(self.llm, "set_persona", None)
        if callable(setter):
            try:
                setter(self.persona)
            except Exception:
                log.exception("Could not pass persona to the brain")

    def set_persona(self, value: str | None) -> str:
        """Change the speaking persona (called after a wake word or menu switch)."""
        persona = normalize_persona(value)
        if persona:
            self.persona = persona
            self._sync_persona()
        return self.persona

    def _tag(self, reply: EngineReply) -> EngineReply:
        if reply.persona is None:
            reply.persona = self.persona
        return reply

    def expect_command(self) -> None:
        self.pending = None
        self.pending_at = 0.0
        self.mode = "awaiting_command"
        self.awaiting_reply = False

    def cancel(self, include_pending: bool = True) -> None:
        self.mode = "standby"
        self.awaiting_reply = False
        if include_pending:
            self.pending = None
            self.pending_at = 0.0

    def expire_confirm(self) -> str | None:
        if self.mode == "confirm" and self.pending:
            self.pending = None
            self.pending_at = 0.0
            self.mode = "standby"
            return self._line("confirm_timeout", "等太久了，刚才的操作已经取消。")
        return None

    def expire_listening(self) -> str | None:
        if self.mode == "awaiting_command":
            self.mode = "standby"
            self.awaiting_reply = False
            return self._line("expire_listening", "没听到你说话，我先待命了。")
        return None

    # ------------------------------------------------------------------
    def handle_utterance(self, text: str, source: str = "voice") -> EngineReply:
        text = clean_text(text)
        if not text:
            return EngineReply(kind="no_wake", mode=self.mode)
        if source == "voice" and self._is_asr_hotword_echo(text):
            log.warning("Ignoring ASR hotword name-list transcript before wake match")
            return EngineReply(kind="no_wake", mode=self.mode)
        if self.mode == "awaiting_command":
            return self._tag(self._process_command(text, in_reply=self.awaiting_reply))
        if self.mode == "confirm":
            return self._tag(self._handle_confirm(text))
        match = self.wake.match(text)
        if not match:
            return EngineReply(kind="no_wake", mode=self.mode)
        # Every wake word selects its own voice for this and the following turns.
        self.set_persona(match.wake)
        if match.wake_only:
            self.mode = "awaiting_command"
            self.awaiting_reply = False
            text = self._line("wake", "我在，请说。")
            return self._tag(EngineReply(kind="wake_only", text=text, mode=self.mode, wake=match.wake))
        reply = self._process_command(match.remainder)
        reply.wake = match.wake
        return self._tag(reply)

    def _is_asr_hotword_echo(self, text: str) -> bool:
        """Reject ASR prompt echoes that mention wake words several times.

        The hotword string is the exact prompt given to Qwen3; a spoken command
        mentions at most one or two names, while an echoed prompt is largely
        made of them.  Keep this guard in the engine too so tests and callers
        that go through handle_utterance get the same protection.
        """
        hot = getattr(getattr(self.llm, "asr_hotwords", ""), "__str__", None)
        if not hot:
            wake_cfg = self.cfg.get("wake_words") if isinstance(self.cfg, dict) else {}
            terms: list[str] = []
            if isinstance(wake_cfg, dict):
                for words in wake_cfg.values():
                    if isinstance(words, (list, tuple)):
                        terms.extend(str(w) for w in words)
            elif isinstance(wake_cfg, (list, tuple)):
                terms.extend(str(w) for w in wake_cfg)
            hot = ",".join(terms)
        if not hot:
            return False
        try:
            from speech import is_hotword_echo, looks_like_name_list
            return is_hotword_echo(text, hot) or looks_like_name_list(text, hot)
        except Exception:
            return False

    def submit_text(self, text: str) -> EngineReply:
        text = clean_text(text)
        if self.mode == "confirm":
            return self._tag(self._handle_confirm(text))
        return self._tag(self._process_command(text, in_reply=self.awaiting_reply))

    # ------------------------------------------------------------------
    def _handle_confirm(self, text: str) -> EngineReply:
        if not self.pending or time.monotonic() - self.pending_at > self.confirm_timeout:
            self.expire_confirm()
            return EngineReply(kind="command", text=self._line("confirm_timeout_short", "刚才的操作已经取消，没有执行。"), mode=self.mode)
        if _is_no(text) and not _is_yes(text):
            self.pending = None
            self.pending_at = 0.0
            self.mode = "standby"
            return EngineReply(kind="command", text=self._line("confirm_cancel", "好的，已取消。"), mode=self.mode)
        if _is_yes(text) and not _is_no(text):
            pending = self.pending
            self.pending = None
            self.pending_at = 0.0
            self.mode = "standby"
            result = self.tools.execute(pending["tool"], pending.get("args", {}), confirmed=True)
            msg = result.get("message") or ("操作完成。" if result.get("ok") else "操作没有成功。")
            self._last_reply = msg
            return EngineReply(kind="command", text=msg, mode=self.mode, tool_events=[{"tool": pending["tool"], "args": pending.get("args", {}), "ok": bool(result.get("ok")), "message": msg}])
        # Unclear answer: keep waiting but refresh the countdown.
        self.pending_at = time.monotonic()
        return EngineReply(kind="command", text=self._line("confirm_unclear", "请说确认，或者取消。"), mode=self.mode, needs_confirmation=True)

    def _process_command(self, text: str, in_reply: bool = False) -> EngineReply:
        text = strip_punct(clean_text(text))
        self.pending = None
        self.pending_at = 0.0
        self.mode = "standby"
        self.awaiting_reply = False
        if not text:
            return EngineReply(kind="command", text=self._line("listening", "我在听，请说。"), mode=self.mode)
        n = norm_for_match(text)
        if n in {"嗯", "嗯嗯", "啊", "呃", "哦", "唔", "额", "那个", "这个", "就是", "然后", "呃呃", "啊哦"}:
            return EngineReply(kind="command", text=self._line("listening_manual", "嗯？我在听，请说。"), mode=self.mode)
        if in_reply:
            # The user is answering a question from the brain. Only that brain
            # knows what the short answer refers to, so skip context-free local
            # shortcuts and continue the same conversation.
            return self._finish_with_brain(text)
        parsed = local_parse(text, persona=self.persona)
        if parsed.kind == "chat":
            return EngineReply(kind="command", text=parsed.reply, mode=self.mode)
        # When the DSH brain is active, queries that need reading web pages or
        # synthesising real answers are delegated instead of only opening a
        # search page.  Simple deterministic actions stay local and instant.
        # Actions whose answer is purely local (an app name, a folder): never hand
        # a failure to the cloud brain just to have it say the same thing slower.
        LOCAL_ONLY_ACTIONS = {"open_app", "open_folder"}
        delegate_search = (
            parsed.kind == "actions"
            and self._dsh_preferred()
            and any(a.name == "search_web" for a in parsed.actions)
        )
        if parsed.kind == "actions" and not delegate_search:
            events: list[dict[str, Any]] = []
            reply = ""
            succeeded = 0
            fallback = False
            for action in parsed.actions:
                result = self.tools.execute(action.name, action.args, confirmed=False)
                events.append({"tool": action.name, "args": action.args, "ok": bool(result.get("ok")), "message": result.get("message", "")})
                reply = result.get("message") or ("操作完成。" if result.get("ok") else "操作没有成功。")
                if result.get("needs_confirmation"):
                    self.pending = {"tool": action.name, "args": action.args, "message": reply}
                    self.pending_at = time.monotonic()
                    self.mode = "confirm"
                    self._last_reply = reply
                    return EngineReply(kind="command", text=reply, mode=self.mode, tool_events=events, needs_confirmation=True)
                if not result.get("ok"):
                    # Nothing was changed yet: let the full agent try a smarter route,
                    # except for plain "open this app/folder" requests. Those are
                    # answered by the local index in milliseconds; bouncing them to
                    # the cloud brain just to hear "not found" is slow and wasteful.
                    if succeeded == 0 and self._dsh_preferred() and action.name not in LOCAL_ONLY_ACTIONS:
                        log.info("Local action %s failed; delegating to DSH brain", action.name)
                        fallback = True
                    break
                succeeded += 1
            if fallback:
                # Fall through to the cloud brain with the original user text.
                pass
            else:
                self._last_reply = reply
                return EngineReply(kind="command", text=reply, mode=self.mode, tool_events=events)
        # Unknown locally (or delegated): let the tool-calling LLM plan.
        return self._finish_with_brain(text)

    def _finish_with_brain(self, text: str) -> EngineReply:
        if self.on_thinking:
            try:
                self.on_thinking()
            except Exception:
                pass
        outcome = self.llm.chat(text, self.tools)
        events = outcome.tool_events
        if outcome.pending:
            msg = outcome.pending.get("message") or "这个操作需要确认。请说确认或取消。"
            self.pending = {"tool": outcome.pending.get("tool"), "args": outcome.pending.get("args", {}), "message": msg}
            self.pending_at = time.monotonic()
            self.mode = "confirm"
            self._last_reply = msg
            return EngineReply(kind="command", text=msg, mode=self.mode, used_llm=True, tool_events=events, needs_confirmation=True, usage=outcome.usage)
        if outcome.reply:
            self._last_reply = outcome.reply
            error = str(outcome.error or "").strip().lower().replace("-", "_").replace(" ", "_")
            wants_reply = _asks_user_for_reply(outcome.reply) or any(
                tag in error
                for tag in (
                    "needs_input", "needs_user_input", "awaiting_input",
                    "awaiting_user_input", "waiting_for_input", "input_required",
                )
            )
            if wants_reply:
                # Wait for the user's answer without making them say a wake word.
                self.mode = "awaiting_command"
                self.awaiting_reply = True
            log.info(
                "Brain reply mode=%s awaiting_reply=%s error=%s",
                self.mode, self.awaiting_reply, outcome.error,
            )
            return EngineReply(kind="command", text=outcome.reply, mode=self.mode, used_llm=True, tool_events=events, usage=outcome.usage)
        if outcome.error == "disabled":
            reply = self._line("offline_unknown", "这个我本地还不会。我可以帮你打开应用、搜索网页、打字、按快捷键、截图和调节音量，换个说法试试看。")
        else:
            reply = self._line("cloud_error", "我的云端大脑暂时没连上。不过本地的打开应用、搜索网页、打字、截图和调节音量还能用，你可以换个说法。")
        self._last_reply = reply
        return EngineReply(kind="command", text=reply, mode=self.mode, used_llm=True, tool_events=events, usage=outcome.usage)

    def _dsh_preferred(self) -> bool:
        return bool(getattr(self.llm, "prefer_dsh", False) and getattr(self.llm, "enabled", False))
