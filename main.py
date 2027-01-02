# -*- coding: utf-8 -*-
"""NEXA Agent —— 双唤醒词双音色 + 语音/快捷键操作电脑 + 语音回答。

主线程只负责界面；一个后台控制线程顺序处理"听到的话、按钮、热键、超时"，
因此不会出现两次命令同时执行的竞争问题。
"""
from __future__ import annotations

import argparse
import ctypes
import logging
import queue
import re
import sys
import threading
import time
from typing import Any, Callable

from config import ASSETS, DATA, load_config, save_config, setup_logging
from audio_guard import ListenVolumeDucker
from dsh_agent import DshAgent
from engine import AssistantEngine, EngineReply
from llm import LLMClient
from personas import WAKE_DISPLAY, line as persona_line, normalize_persona
from speech import SenseVoiceASR, Speaker, SpeechListener, is_hotword_echo, looks_like_name_list
from token_usage import TokenLedger
from tools import ToolRegistry
from ui import AssistantUI

log = logging.getLogger("kurisu.main")


_MANUAL_REASONS = ("manual", "followup", "continuation", "confirm", "steer_command")


def _build_asr(cfg: dict, controller: "Controller", speaker: Speaker):
    """Create the recognizer chain: SenseVoice fast path + optional Qwen3 refine.

    cfg["asr"]["engine"] = "auto" (default: Qwen3 when its model is present),
    "qwen3" (same, with a warning if the model is missing) or "sensevoice".
    """
    acfg = cfg.get("asr") if isinstance(cfg.get("asr"), dict) else {}
    mode = str(acfg.get("engine", "auto") or "auto").strip().lower()
    sense = SenseVoiceASR()
    log.info("SenseVoice loaded in %.2fs", sense.load_seconds)
    if mode in ("sensevoice", "sense", "off", "none"):
        return sense
    from speech import (
        Qwen3ASR, HybridASR, QWEN3_DEFAULT_DIR, build_hotwords, build_accept_judge,
        app_names_for_hotwords, qwen3_model_ready,
    )
    model_dir = acfg.get("qwen3_model") or QWEN3_DEFAULT_DIR
    if not qwen3_model_ready(model_dir):
        log.warning("Qwen3-ASR model not found at %s; using SenseVoice only", model_dir)
        return sense
    wake_cfg = cfg.get("wake_words") or {}
    wake_terms: list[str] = []
    if isinstance(wake_cfg, dict):
        for words in wake_cfg.values():
            if isinstance(words, (list, tuple)):
                wake_terms.extend(str(w) for w in words)
    elif isinstance(wake_cfg, (list, tuple)):
        wake_terms.extend(str(w) for w in wake_cfg)
    app_terms: list[str] = []
    try:
        import app_index
        idx = app_index.get_index()
        idx.build()
        app_terms = app_names_for_hotwords(idx.entries, limit=int(acfg.get("app_hotwords", 8)))
    except Exception:
        log.warning("App index unavailable for hotwords", exc_info=True)
    extra = acfg.get("hotwords") or ()
    if isinstance(extra, str):
        extra = [p for p in re.split(r"[,，]", extra) if p.strip()]
    hot = build_hotwords(wake_terms, app_terms, extra, limit=int(acfg.get("hotword_limit", 16)))
    try:
        qwen = Qwen3ASR(model_dir=model_dir, num_threads=int(acfg.get("num_threads", 8)), hotwords=hot)
    except Exception:
        log.exception("Qwen3-ASR failed to load; using SenseVoice only")
        return sense
    log.info("Qwen3-ASR loaded in %.2fs (hotwords=%s)", qwen.load_seconds, hot)

    def _is_manual() -> bool:
        return bool(controller.listening and controller.listen_reason in _MANUAL_REASONS)

    def _best_app(name: str) -> bool:
        try:
            from tools import APP_ALIASES
            from app_index import clean_query
            key = re.sub(r"\s+", "", name.lower())
            if key in APP_ALIASES or clean_query(name) in APP_ALIASES:
                return True
        except Exception:
            pass
        try:
            import app_index
            return app_index.get_index().best(name) is not None
        except Exception:
            return False

    from rules import local_parse
    judge = build_accept_judge(
        wake=controller.engine.wake, is_manual=_is_manual,
        best_app=_best_app, local_parse=local_parse,
    )
    return HybridASR(sense, qwen, accept=judge, hotwords=hot)


class Controller:
    def __init__(self, cfg: dict, ui: AssistantUI, tools: ToolRegistry, llm: LLMClient, speaker: Speaker, mute: bool = False, listen_ducker: ListenVolumeDucker | None = None):
        self.cfg = cfg
        self.ui = ui
        self.tools = tools
        self.llm = llm
        self.speaker = speaker
        self.mute = mute
        self.listener: SpeechListener | None = None
        self.engine = AssistantEngine(cfg, tools, llm=llm)
        self.engine.set_persona(self.speaker.voice_preset())
        self.engine.on_thinking = self._on_thinking
        if hasattr(llm, "on_progress"):
            llm.on_progress = lambda text: self._ui("set_reply", text)
        self.wake_enabled = bool(cfg.get("wake_enabled", True))
        self.listen_timeout = float(cfg.get("listen_timeout_sec", 12))
        self.followup_timeout = float(cfg.get("followup_timeout_sec", 30))
        self.confirm_timeout = float(cfg.get("confirm_timeout_sec", 30))
        self.control: queue.Queue = queue.Queue()
        self.worker: threading.Thread | None = None
        self.listening = False
        self.listen_reason: str | None = None
        # main() injects the configured Windows guard; embedded/test controllers
        # stay inert unless explicitly supplied a ducker.
        self.listen_ducker = listen_ducker if listen_ducker is not None else ListenVolumeDucker(enabled=False)
        self.armed_at = 0.0
        self.busy = False
        self.working = False
        self.shutdown = False
        self.mic_error: str | None = None
        # Voice interjections are handled beside the controller thread, because that
        # thread is deliberately blocked inside llm.chat() for the whole DSH task.
        self.steer_events: queue.Queue = queue.Queue()
        self.steer_worker: threading.Thread | None = None
        self._steer_lock = threading.RLock()
        self._steer_active = False
        self._steer_phase: str | None = None
        self._steer_deadline = 0.0
        self._text_draft: str | None = None
        self._typing_ui_open = False

    # ------------------------------ plumbing ------------------------------
    def attach_listener(self, listener: SpeechListener | None) -> None:
        self.listener = listener

    def _release_listen_volume(self) -> None:
        try:
            self.listen_ducker.release()
        except Exception:
            log.warning("Could not release listening volume", exc_info=True)

    def submit(self, event: str, *payload: Any) -> None:
        self.control.put((event, payload))

    def _ui(self, method: str, *args: Any) -> None:
        self.ui.schedule(getattr(self.ui, method), *args)

    def _line(self, key: str, default: str = "") -> str:
        """Copy spoken by the persona that is active right now."""
        return persona_line(getattr(self.engine, "persona", None) or self.speaker.voice_preset(), key, default)

    def _record_transcript(self, role: str, text) -> None:
        """可选界面能力：真实对话/系统提示写入记录窗；旧测试替身没有此方法也能继续跑。"""
        method = getattr(self.ui, "record_transcript", None)
        if callable(method):
            self.ui.schedule(method, role, text)

    def _set_typing_visual(self, typing: bool) -> None:
        """可选界面能力：旧测试替身没有 set_typing 也能继续跑控制器流程。"""
        method = getattr(self.ui, "set_typing", None)
        if callable(method):
            self._ui("set_typing", typing)

    def _record_token_usage(self, usage) -> None:
        """可选界面能力：这次回复真实回报的 token 数交给界面记账；没有回报就不记。"""
        if usage is None:
            return
        method = getattr(self.ui, "record_token_usage", None)
        if callable(method):
            self.ui.schedule(method, usage)

    def start(self) -> None:
        self.worker = threading.Thread(target=self._loop, name="kurisu-controller", daemon=True)
        self.worker.start()
        self.steer_worker = threading.Thread(target=self._steer_loop, name="kurisu-voice-steer", daemon=True)
        self.steer_worker.start()

    def stop(self) -> None:
        self.shutdown = True
        cancel = getattr(self.llm, "cancel", None)
        if callable(cancel):
            try:
                cancel()
            except Exception:
                pass
        self.control.put(("shutdown", ()))
        self.steer_events.put(("stop", None))
        worker = self.worker
        if worker is not None and worker is not threading.current_thread():
            worker.join(timeout=2.0)
        steer_worker = self.steer_worker
        if steer_worker is not None and steer_worker is not threading.current_thread():
            steer_worker.join(timeout=1.0)
        if self.listener is not None:
            try:
                self.listener.close()
            except Exception:
                pass
        self._release_listen_volume()

    def begin(self) -> None:
        """Called once before the Tk main loop starts."""
        if self.listener is None:
            log.info("Starting without microphone input")
            self._ui("set_status", "error")
            self._ui("set_reply", self.mic_error or self._line("mic_error", "麦克风没有准备好，语音暂时不可用。请检查麦克风后重启。"))
            return
        if self.wake_enabled:
            self._arm_listen("wake")
        else:
            self._ui("set_status", "paused")

    def _loop(self) -> None:
        while not self.shutdown:
            try:
                event, payload = self.control.get(timeout=0.2)
            except queue.Empty:
                event, payload = "", ()
            try:
                if event:
                    self._dispatch(event, payload)
                if not self.shutdown:
                    self._tick()
            except Exception:
                log.exception("controller error while handling %s", event or "tick")
                self.busy = False
                self._ui("set_status", "error")
                self._ui("set_reply", self._line("unexpected_error", "我刚才出了点小差错，再叫我一次试试。"))

    def _dispatch(self, event: str, payload: tuple) -> None:
        if event == "shutdown":
            self.shutdown = True
        elif event == "utterance":
            self._on_utterance(str(payload[0]) if payload else "")
        elif event == "button":
            self._manual_start()
        elif event == "cancel":
            self._manual_cancel()
        elif event == "toggle_wake":
            self._toggle_wake()
        elif event == "hide":
            self._ui("hide")
        elif event == "show":
            self._ui("show")
        elif event == "error":
            self._on_listener_error(str(payload[0]) if payload else "")
        elif event == "voice":
            self._switch_voice(str(payload[0]) if payload else "")
        elif event == "text":
            self._on_typed_text(str(payload[0]) if payload else "")
        elif event == "typing":
            self._typing_changed(bool(payload[0]) if payload else False)

    # ------------------------------ microphone state ------------------------------
    def _arm_listen(self, reason: str, armed_at: float | None = None) -> bool:
        if self.listener is None:
            self._ui("set_status", "error")
            return False
        if reason == "confirm" and self.engine.mode == "confirm":
            # The confirmation countdown starts when we actually begin listening for it.
            self.engine.pending_at = time.monotonic()
        if reason != "wake" and not self.ui.visible:
            self._ui("show")
        self.listening = True
        self.listen_reason = reason
        self.armed_at = armed_at if armed_at is not None else time.monotonic()
        if reason not in ("wake", "steer_wake"):
            # Only prompt/answer/confirmation capture is ducked, never passive wake.
            self.listen_ducker.duck()
        visual = {
            "wake": "standby",
            "manual": "listening",
            "followup": "listening",
            "continuation": "listening",
            "confirm": "confirm",
        }.get(reason, "listening")
        self._ui("set_status", visual)
        try:
            self.listener.enable()
            return True
        except Exception as exc:
            log.exception("Failed to enable microphone: %s", exc)
            self.listening = False
            self.listen_reason = None
            self._release_listen_volume()
            self._ui("set_status", "error")
            self._ui("set_reply", self._line("mic_error", "麦克风没有准备好，请检查麦克风后重启我。"))
            return False

    def _stop_listening(self) -> None:
        self._release_listen_volume()
        if self.listener is not None:
            try:
                self.listener.disable()
            except Exception:
                pass
        self.listening = False
        self.listen_reason = None

    def _go_idle(self) -> None:
        self._stop_listening()
        if self.listener is None:
            self._ui("set_status", "error")
            return
        if self.wake_enabled:
            self._arm_listen("wake")
        else:
            self._ui("set_status", "paused")

    def _followup_reason(self) -> str:
        """Longer listening window when the user is answering our own question."""
        return "continuation" if self.engine.awaiting_reply else "followup"

    def _manual_start(self) -> None:
        if self.busy:
            return
        log.info("Manual activation (%s)", "hotkey/button/mouse")
        if self.listening:
            if self.listen_reason == "wake":
                # Already passively listening: switch to a direct command without the wake word.
                self.engine.expect_command()
                self.listen_reason = "manual"
                self.armed_at = time.monotonic()
                if not self.ui.visible:
                    self._ui("show")
                self._ui("set_last_user", None)
                self._ui("set_reply", self._line("listening_manual", "请说，我在听。"))
                self._ui("set_status", "listening")
                self.listen_ducker.duck()
            return
        if self.listener is None:
            self._ui("set_status", "error")
            return
        if self.engine.mode == "confirm":
            self._arm_listen("confirm")
            return
        if self.engine.mode == "awaiting_command":
            self._arm_listen(self._followup_reason())
            return
        self.engine.expect_command()
        self._ui("set_last_user", None)
        self._ui("set_reply", self._line("listening_manual", "请说，我在听。"))
        if not self._arm_listen("manual"):
            self.engine.cancel()

    def _manual_cancel(self) -> None:
        if self.busy:
            if self.working:
                self.cancel_current()
            return
        if not self.listening:
            return
        if self.listen_reason in ("manual", "followup", "continuation"):
            self._stop_listening()
            if self.engine.mode == "awaiting_command":
                self.engine.cancel(include_pending=False)
            self._go_idle()
        elif self.listen_reason == "wake":
            # Clicking the button while idling means "stop the passive wake listener".
            self._toggle_wake(force_off=True)

    # ------------------------------ voice preset ------------------------------
    def _switch_voice(self, preset: str) -> None:
        canonical = normalize_persona(preset)
        if canonical is None:
            self._ui("set_reply", self._line("voice_invalid", "没有这个声音选项，我保留原来的声音。"))
            return
        if self.busy or self.working:
            self._ui("set_reply", self._line("voice_busy", "我还在处理刚才的事，等这一步结束再换声音。"))
            return
        self.busy = True
        try:
            self._stop_listening()
            self.engine.cancel()
            ok, detail = self.speaker.set_voice(canonical)
            if not ok:
                log.warning("Voice switch failed: %s", detail)
                self._ui("set_reply", self._line("voice_failed", "声音没有切换成功，我先保留原来的声音。"))
                return
            try:
                save_config(self.cfg)
            except Exception as exc:
                log.warning("Could not save voice preference: %s", exc)
            self.engine.set_persona(canonical)
            self._ui("set_voice_preset", canonical)
            text = self._line("voice_preview", f"你好，我是{canonical}。")
            self._ui("set_last_user", None)
            self._ui("set_reply", f"已切换为{detail}。正在试听……")
            self._ui("set_status", "speaking")
            if not self.mute:
                ok_speak = self.speaker.speak(text)
                log.info("Voice preview persona=%s engine=%s ok=%s", canonical, getattr(self.speaker, "last_engine", None), ok_speak)
                if ok_speak:
                    self._ui("set_reply", self._line("voice_ready", f"已切换为{detail}。之后我都会用这个声音回答你。"))
                elif getattr(self.speaker, "was_interrupted", False):
                    # The user stopped the preview on purpose: the switch itself succeeded.
                    self._ui("set_reply", self._line("voice_ready", f"已切换为{detail}。之后我都会用这个声音回答你。"))
                else:
                    self._ui("set_reply", self._line("voice_play_failed", f"已切换为{detail}，但试听没有播出来。可稍后再叫我一次。"))
        finally:
            self.busy = False
            self._go_idle()

    def _apply_persona(self, persona: Any) -> None:
        """Switch the speaker to the persona selected by the latest wake word."""
        canonical = normalize_persona(persona)
        if canonical is None or canonical == self.speaker.voice_preset():
            return
        ok, detail = self.speaker.set_voice(canonical)
        log.info("Persona switched by wake word: %s ok=%s detail=%s", canonical, ok, detail)
        if not ok:
            return
        self.cfg["active_voice"] = canonical
        self.engine.set_persona(canonical)
        try:
            save_config(self.cfg)
        except Exception as exc:
            log.warning("Could not save voice preference: %s", exc)
        self._ui("set_voice_preset", canonical)

    # ------------------------------ deep brain ------------------------------
    def _on_thinking(self) -> None:
        begin = getattr(self.llm, "begin_turn", None)
        if callable(begin):
            begin()
        self._ui("set_status", "thinking")
        self._ui("set_reply", self._line("thinking", "让我想想……"))
        self._begin_steer_watch()

    # ------------------------------ voice interjection ------------------------------
    def _supports_live_steering(self) -> bool:
        return bool(
            self.listener is not None
            and getattr(self.llm, "live_steering", False)
            and callable(getattr(self.llm, "steer", None))
        )

    def _drain_steer_events(self) -> None:
        while True:
            try:
                self.steer_events.get_nowait()
            except queue.Empty:
                return

    def _begin_steer_watch(self) -> None:
        """Keep the microphone available (wake-only) while a live DSH task runs."""
        if not self.working or not self._supports_live_steering() or not self.wake_enabled:
            return
        with self._steer_lock:
            if self.shutdown or not self.working or not self.wake_enabled:
                return
            self._drain_steer_events()
            self._steer_active = True
            self._steer_phase = "wake"
            self._steer_deadline = 0.0
            try:
                self.listener.enable()
            except Exception:
                self._steer_active = False
                self._steer_phase = None
                self.listening = False
                self.listen_reason = None
                log.warning("Could not arm wake listening during a task", exc_info=True)
                return
            self.listening = True
            self.listen_reason = "steer_wake"
            self.armed_at = time.monotonic()
        log.info("DSH task running; wake word remains available for voice interjection")

    def _end_steer_watch(self) -> None:
        """The task is returning to normal reply handling; detach the mic route."""
        with self._steer_lock:
            if not self._steer_active:
                return
            self._steer_active = False
            self._steer_phase = None
            self._steer_deadline = 0.0
            if self.listening and self.listen_reason in ("steer_wake", "steer_command"):
                self._stop_listening()

    def _arm_steer_locked(self, phase: str, deadline: float | None = None) -> bool:
        if not self._steer_active or self.listener is None:
            return False
        if phase != "command":
            self._release_listen_volume()
        # The steer lock also serializes timed duck/release work in this worker.
        try:
            self.listener.enable()
        except Exception:
            self.listening = False
            self.listen_reason = None
            log.warning("Could not re-arm listening for voice interjection", exc_info=True)
            return False
        now = time.monotonic()
        self._steer_phase = phase
        self.listening = True
        self.listen_reason = "steer_command" if phase == "command" else "steer_wake"
        self.armed_at = now
        if phase == "command":
            self._steer_deadline = deadline if deadline is not None else now + max(1.0, self.listen_timeout)
            self.listen_ducker.duck()
        else:
            self._steer_deadline = 0.0
        return True

    def _on_mic_utterance(self, text: str) -> None:
        """SpeechListener callback: steer directly while a task is running."""
        with self._steer_lock:
            if self._steer_active:
                self.steer_events.put(("utterance", text))
                return
        self.submit("utterance", text)

    def _on_mic_error(self, message: str) -> None:
        with self._steer_lock:
            if self._steer_active:
                self.steer_events.put(("error", message))
                return
        self.submit("error", message)

    def _steer_loop(self) -> None:
        while not self.shutdown:
            try:
                kind, payload = self.steer_events.get(timeout=0.1)
            except queue.Empty:
                self._expire_steer_command()
                continue
            if kind == "stop":
                return
            try:
                if kind == "utterance":
                    self._handle_steer_utterance(str(payload or ""))
                elif kind == "error":
                    with self._steer_lock:
                        if self._steer_active:
                            self.listening = False
                            self.listen_reason = None
                            self._steer_phase = "wake"
                            self._steer_deadline = 0.0
                            self._ui("set_reply", "刚才没听清插话。你可以再喊我一次。")
                            self._arm_steer_locked("wake")
            except Exception:
                log.exception("Voice interjection handler failed")
            self._expire_steer_command()

    def _expire_steer_command(self) -> None:
        with self._steer_lock:
            if not (self._steer_active and self._steer_phase == "command" and self._steer_deadline):
                return
            if time.monotonic() < self._steer_deadline:
                return
            self._stop_listening()
            self._steer_deadline = 0.0
            self._ui("set_reply", "没听到要改什么，我继续刚才的任务。需要改还可以再喊我。")
            self._arm_steer_locked("wake")

    def _handle_steer_utterance(self, text: str) -> None:
        text = (text or "").strip()
        with self._steer_lock:
            if not self._steer_active:
                return
            phase = self._steer_phase or "wake"
            deadline = self._steer_deadline
            self.listening = False
            self.listen_reason = None
            self._release_listen_volume()
        if not text:
            with self._steer_lock:
                if self._steer_active:
                    self._arm_steer_locked(phase, deadline if phase == "command" else None)
            return
        match = self.engine.wake.match(text)
        if phase == "command":
            # After a bare wake word the next sentence needs no second wake word.
            # If the user says it again anyway, strip the repeated wake word.
            if match is not None:
                if match.wake_only:
                    with self._steer_lock:
                        if self._steer_active:
                            self._arm_steer_locked("command", deadline)
                    return
                command = match.remainder.strip()
            else:
                command = text
        elif match is None:
            log.info("Speech during task has no wake word; ignored while task continues")
            with self._steer_lock:
                if self._steer_active:
                    self._arm_steer_locked("wake")
            return
        elif match.wake_only:
            log.info("Bare wake word during task; waiting for an interjection")
            with self._steer_lock:
                if self._steer_active:
                    self._arm_steer_locked("command")
                    self._ui("set_reply", "我在听。你要我改什么？直接说就好。")
            return
        else:
            command = match.remainder.strip()
        if not command:
            with self._steer_lock:
                if self._steer_active:
                    self._arm_steer_locked("wake")
            return
        log.info("Voice interjection for running DSH task: %s", command[:240])
        steer = getattr(self.llm, "steer", None)
        try:
            result = steer(command) if callable(steer) else (False, "unsupported")
            ok, reason = result if isinstance(result, tuple) and len(result) == 2 else (False, "unsupported")
        except Exception:
            log.exception("Steering call failed")
            ok, reason = False, "unreachable"
        log.info("Voice interjection result: accepted=%s reason=%s", bool(ok), reason)
        with self._steer_lock:
            if not self._steer_active:
                return  # The task finished and its normal reply took over the screen.
            if ok:
                self._record_transcript("user", command)
                self._record_transcript("notice", f"已把插话转告给它：「{command}」。做完眼下这一步，它就会看到。")
                self._ui("set_reply", f"已把插话转告给它：「{command[:80]}」。做完眼下这一步，它就会看到。")
            elif reason == "too-long":
                self._ui("set_reply", "这次插话太长了，我一次记不住。请说短一点，再喊我一次。")
            elif reason == "not-running":
                self._ui("set_reply", "它刚刚结束这一步了，插话没有送出去。可以再叫我。")
            else:
                self._ui("set_reply", "插话这次没有送到。等它过了启动这一步，再喊我一次试试。")
            # Brief visual acknowledgement only: no TTS here, so it cannot be picked
            # up by our own microphone or overlap the task's spoken final reply.
            self._arm_steer_locked("wake")

    def cancel_current(self) -> None:
        """Stop a running deep-brain task immediately (called from UI/hotkey thread)."""
        if not self.working:
            return
        cancel = getattr(self.llm, "cancel", None)
        if callable(cancel):
            log.info("Stop requested while deep brain is working")
            self._ui("set_reply", self._line("stopping_task", "正在停止这个任务…"))
            cancel()

    def request_button(self) -> None:
        """Hotkey/button entry point: start listening, or stop a running task."""
        if self.working:
            self.cancel_current()
        elif self.busy:
            # While an answer (or a system notice / voice preview) is being read
            # aloud the same button/global shortcut means “stop speaking”.
            self.stop_speaking()
        else:
            self.submit("button")

    def stop_speaking(self) -> bool:
        """Interrupt the current spoken utterance only (UI thread / hotkey thread).

        The reply text, its transcript entry and any pending confirmation stay
        untouched; the controller's own speak() call then returns and performs
        its usual post-reply bookkeeping.  Old speakers without stop() are ignored.
        """
        stop = getattr(self.speaker, "stop", None)
        if not callable(stop):
            return False
        try:
            return bool(stop())
        except Exception:
            log.warning("Could not stop speech", exc_info=True)
            return False

    # ------------------------------ wake switch ------------------------------
    def _toggle_wake(self, force_off: bool = False) -> None:
        new_value = False if force_off else not self.wake_enabled
        if new_value == self.wake_enabled:
            return
        self.wake_enabled = new_value
        self.cfg["wake_enabled"] = new_value
        try:
            save_config(self.cfg)
        except Exception as exc:
            log.warning("Could not save wake preference: %s", exc)
        self._ui("set_wake_enabled", new_value)
        if self.wake_enabled:
            if self.busy:
                return
            if self.listening:
                if self.listen_reason == "wake":
                    self._ui("set_status", "standby")
                elif self.listen_reason in ("manual", "followup", "continuation"):
                    self._ui("set_status", "listening")
                elif self.listen_reason == "confirm":
                    self._ui("set_status", "confirm")
            elif self.engine.mode == "awaiting_command":
                self._arm_listen(self._followup_reason())
            elif self.engine.mode == "confirm":
                self._arm_listen("confirm")
            else:
                self._arm_listen("wake")
        else:
            if self.listening and self.listen_reason == "wake":
                self._stop_listening()
                self._ui("set_status", "paused")
            elif self.listening and self.listen_reason in ("manual", "followup", "continuation"):
                self._ui("set_status", "listening")
            elif self.listening and self.listen_reason == "confirm":
                self._ui("set_status", "confirm")
            elif not self.busy:
                self._ui("set_status", "paused")

    # ------------------------------ keyboard / same conversation ------------------------------
    def _typing_changed(self, active: bool) -> None:
        """Typing never mutates the conversation; closing the editor leaves voice workflows intact."""
        if active:
            self._typing_ui_open = True
            if not (self.busy or self.working):
                self._set_typing_visual(True)
            return
        if not self._typing_ui_open:
            return
        self._typing_ui_open = False
        if self.working or self._text_draft is not None:
            return  # A close event arrived just after Enter; do not cancel a task already sent.
        self._set_typing_visual(False)

    def _on_typed_text(self, text: str) -> None:
        """Enter sends exactly one non-empty message without needing the microphone.

        Uses the same engine rules as speech: the current conversation mode is kept
        (a pending confirmation only executes on an explicit yes, never on arbitrary text),
        busy/working refuses the new message, and no auto-confirm path is added.
        """
        text = str(text or "").strip()
        if not text or self.shutdown:
            return
        if self.busy or self.working:
            self._set_typing_visual(False)
            self._ui("set_reply", self._line("typing_busy", "我还在处理刚才的事。等这一轮结束，再发一次。"))
            return
        self._typing_ui_open = False
        if self.listening:
            # Stop only the microphone capture; do not discard a pending confirmation or follow-up context.
            self._stop_listening()
        was_visible = self.ui.visible
        self.working = True
        self._set_typing_visual(False)
        self._ui("set_status", "thinking")
        try:
            reply = self.engine.submit_text(text)
        except Exception:
            log.exception("Keyboard text request failed")
            self._ui("set_status", "error")
            self._ui("set_reply", self._line("unexpected_error", "刚才出了点小差错，再试一次试试。"))
            self._go_idle()
            return
        finally:
            self.working = False
            self._end_steer_watch()
        if not was_visible:
            self._ui("show")
        self._ui("set_last_user", text)
        self._record_transcript("user", text)
        if not reply.text:
            reply.text = self._line("empty_reply", "好的。")
        self._record_token_usage(getattr(reply, "usage", None))
        log.info("Typed request: %d chars -> mode=%s used_llm=%s", len(text), self.engine.mode, reply.used_llm)
        self._speak_result(reply)

    # ------------------------------ utterances ------------------------------
    def _on_utterance(self, text: str) -> None:
        if not self.listening:
            log.info("Ignored stale microphone result")
            return
        reason = self.listen_reason or "wake"
        old_armed_at = self.armed_at
        was_visible = self.ui.visible
        self.listening = False
        self.listen_reason = None
        self._release_listen_volume()
        if self.listener is not None:
            self.listener.disable()
        text = (text or "").strip()
        if not text:
            log.info("Empty transcription; re-arming (%s)", reason)
            if self.engine.mode == "confirm":
                self._arm_listen("confirm")
            elif self.engine.mode == "awaiting_command":
                if self.engine.awaiting_reply:
                    next_reason = "continuation"
                else:
                    next_reason = reason if reason in ("manual", "followup") else "followup"
                self._arm_listen(next_reason, armed_at=old_armed_at)
            else:
                self._go_idle()
            return
        self.working = True
        try:
            # Wake-stage echo gate: a repeated list of hotword names is an ASR
            # artifact, never a spoken command.  It must die before wake.match()
            # can select a voice or forward text to the cloud brain.
            try:
                hm = self.listener.asr.hotwords if self.listener is not None else ""
                if hm and (looks_like_name_list(text, hm) or is_hotword_echo(text, hm)):
                    log.warning("Discarding hotword name-list transcript before wake match (%d chars)", len(text))
                    self._go_idle()
                    return
            except Exception:
                log.warning("Wake-stage echo check failed", exc_info=True)
            reply = self.engine.handle_utterance(text)
        finally:
            self.working = False
            self._end_steer_watch()
        if reply.kind == "no_wake":
            log.info("Heard speech without wake word; ignored")
            self._go_idle()
            return
        log.info(
            "Heard (%s): %s -> mode=%s persona=%s used_llm=%s tools=%s reply=%s",
            reason, text, self.engine.mode, getattr(reply, "persona", None), reply.used_llm,
            [e.get("tool") for e in reply.tool_events],
            reply.text[:160],
        )
        # A real wake word or an active follow-up turns on the overlay if the user hid it.
        if not was_visible:
            self._ui("show")
        display = text
        self._ui("set_last_user", display)
        self._record_transcript("user", text)
        if not reply.text:
            reply.text = self._line("empty_reply", "好的。")
        self._record_token_usage(getattr(reply, "usage", None))
        self._speak_result(reply)

    def _speak_result(self, reply: EngineReply) -> None:
        self.busy = True
        self._apply_persona(getattr(reply, "persona", None))
        self._ui("set_reply", reply.text)
        self._record_transcript("assistant", reply.text)
        self._ui("set_status", "speaking")
        # Optional UI capability: only a real final answer becomes copyable.
        if callable(getattr(self.ui, "mark_reply_final", None)):
            self._ui("mark_reply_final")
        if not self.mute:
            self._release_listen_volume()
            ok = self.speaker.speak(reply.text)
            log.info(
                "Spoke reply persona=%s voice=%s engine=%s ok=%s",
                getattr(reply, "persona", None), self.speaker.voice_preset(),
                getattr(self.speaker, "last_engine", None), ok,
            )
            if not ok:
                if getattr(self.speaker, "was_interrupted", False):
                    log.info("Reply speech interrupted by user")
                else:
                    log.warning("Speech output failed for reply")
        else:
            log.info("Muted; reply text: %s", reply.text[:80])
        self.busy = False
        self._resume_after_reply()

    def _resume_after_reply(self) -> None:
        if self.engine.mode == "confirm":
            self._arm_listen("confirm")
        elif self.engine.mode == "awaiting_command":
            self._arm_listen(self._followup_reason())
        else:
            self._go_idle()

    def _on_listener_error(self, message: str) -> None:
        if not self.listening:
            return
        self.listening = False
        self.listen_reason = None
        self._release_listen_volume()
        self.engine.cancel()
        self.busy = True
        msg = message or self._line("listener_error", "我刚才没听清，可以再说一遍吗？")
        self._ui("set_reply", msg)
        self._record_transcript("notice", msg)
        self._ui("set_status", "speaking")
        if not self.mute:
            self.speaker.speak(msg)
        self.busy = False
        self._ui("set_status", "error")

    # ------------------------------ timers ------------------------------
    def _tick(self) -> None:
        if self.busy or self.shutdown:
            return
        now = time.monotonic()
        if self.engine.mode == "awaiting_command":
            if self.listening and self.listen_reason in ("manual", "followup", "continuation"):
                limit = self.followup_timeout if self.listen_reason == "continuation" else self.listen_timeout
                if now - self.armed_at > limit:
                    self._stop_listening()
                    msg = self.engine.expire_listening() or self._line("expire_listening", "没听到你说话，我先待命了。")
                    self._speak_system(msg)
            elif not self.listening:
                msg = self.engine.expire_listening()
                if msg:
                    self._ui("set_reply", msg)
                self._go_idle()
        elif self.engine.mode == "confirm":
            if now - self.engine.pending_at > self.confirm_timeout:
                self._stop_listening()
                msg = self.engine.expire_confirm() or self._line("confirm_timeout", "等太久了，刚才的操作已经取消。")
                self._speak_system(msg)

    def _speak_system(self, msg: str) -> None:
        log.info("System message: %s", msg)
        self.busy = True
        self._release_listen_volume()
        self._ui("set_reply", msg)
        self._record_transcript("notice", msg)
        self._ui("set_status", "speaking")
        if not self.mute:
            self.speaker.speak(msg)
        self.busy = False
        self._go_idle()


def _single_instance_guard():
    try:
        import win32event
        handle = win32event.CreateMutex(None, False, "Local\\KurisuAssistant_SingleInstance_v1")
        import win32api
        if win32api.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            return handle, False
        return handle, True
    except Exception:
        return None, True


def _start_hotkeys(controller: Controller, cfg: dict, enabled: bool = True):
    if not enabled:
        return []
    started = []
    try:
        from pynput import keyboard
        spec = cfg.get("hotkey", "<ctrl>+<alt>+<space>")
        # Track modifier state ourselves. GlobalHotKeys ignores injected key events
        # and has left/right modifier quirks on Windows; a plain Listener is reliable
        # for real keys and can also be exercised by remote-control/automation tools.
        aliases = {
            "ctrl_l": "ctrl", "ctrl_r": "ctrl", "ctrl": "ctrl",
            "alt_l": "alt", "alt_r": "alt", "alt_gr": "alt", "alt": "alt",
            "shift_l": "shift", "shift_r": "shift", "shift": "shift",
            "cmd_l": "win", "cmd_r": "win", "cmd": "win", "win": "win",
        }
        required = {aliases.get(p.strip().strip("<>").lower(), p.strip().strip("<>").lower()) for p in spec.split("+") if p.strip()}
        pressed: set[str] = set()
        hk_state = {"triggered": False}

        def _token(key) -> str | None:
            if isinstance(key, keyboard.Key):
                return aliases.get((key.name or "").lower(), (key.name or "").lower())
            if isinstance(key, keyboard.KeyCode):
                if key.char:
                    return "space" if key.char == " " else key.char.lower()
                if key.vk is not None:
                    if key.vk == 0x20:
                        return "space"
                    try:
                        return chr(key.vk).lower()
                    except Exception:
                        return None
            return None

        def on_press(key):
            tok = _token(key)
            if tok is None:
                return
            pressed.add(tok)
            if not hk_state["triggered"] and required and required.issubset(pressed):
                hk_state["triggered"] = True
                controller.request_button()

        def on_release(key):
            tok = _token(key)
            if tok is not None:
                pressed.discard(tok)
            if not required.issubset(pressed):
                hk_state["triggered"] = False

        hk = keyboard.Listener(on_press=on_press, on_release=on_release)
        hk.daemon = True
        hk.start()
        started.append(hk)
        log.info("Registered global hotkey: %s", spec)
    except Exception:
        log.exception("Could not register keyboard hotkey; overlay button still works")
    if cfg.get("mouse_double_middle", True):
        try:
            from pynput import mouse
            state = {"last": 0.0}
            def on_click(x, y, button, pressed):
                if button == mouse.Button.middle and pressed:
                    now = time.monotonic()
                    if now - state["last"] <= 0.5:
                        state["last"] = 0.0
                        controller.request_button()
                    else:
                        state["last"] = now
            ml = mouse.Listener(on_click=on_click)
            ml.daemon = True
            ml.start()
            started.append(ml)
            log.info("Registered double-middle-click shortcut")
        except Exception:
            log.exception("Could not register mouse shortcut")
    return started


def _warm_app_index() -> None:
    """Build the local application index in the background so the first
    "open X" is instant instead of paying the scan cost."""
    try:
        import app_index
        idx = app_index.get_index()
        idx.build()
        log.info("App index ready: %d entries", len(idx.entries))
    except Exception:
        log.warning("App index warm-up failed", exc_info=True)


def _handle_ui_speak(controller: Controller, cmd: str) -> None:
    """Route one command from the overlay's primary button / menu."""
    if cmd == "cancel":
        if controller.working:
            controller.cancel_current()
        else:
            controller.submit("cancel")
    elif cmd == "stop_speaking":
        # UI thread: interrupt the voice immediately without waiting for the
        # controller's speak() call to finish naturally.
        controller.stop_speaking()
    else:
        controller.request_button()


def _tray_speak_label(controller: Controller) -> str:
    """Text of the one speak/stop tray item, evaluated whenever the menu is built."""
    if getattr(controller, "working", False):
        return "停止任务"
    if getattr(controller, "busy", False):
        return "停止说话"
    return "开始说话"


def _start_tray(ui: AssistantUI, controller: Controller, on_quit: Callable[[], None]):
    """Small notification-area icon with a menu for show / listen / wake / quit."""
    try:
        import pystray
        from PIL import Image

        with Image.open(ASSETS / "icon.png") as im:
            image = im.convert("RGBA").copy()

        def action(fn):
            return lambda icon, item: fn()

        def speak_item_text(_item) -> str:
            # pystray evaluates callable labels whenever the tray menu is rebuilt.
            return _tray_speak_label(controller)

        menu = pystray.Menu(
            pystray.MenuItem("显示助手", action(lambda: ui.schedule(controller.submit, "show")), default=True),
            pystray.MenuItem("打开对话记录", action(lambda: ui.schedule(ui.open_history))),
            pystray.MenuItem("Token 用量", action(lambda: ui.schedule(ui.open_token_usage))),
            pystray.MenuItem("切换悬浮球 / 完整面板", action(lambda: ui.schedule(ui.toggle_compact))),
            pystray.MenuItem(speak_item_text, action(lambda: ui.schedule(controller.request_button))),
            pystray.MenuItem("键盘输入…", action(lambda: ui.schedule(ui.open_composer))),
            pystray.MenuItem("暂停 / 恢复语音唤醒", action(lambda: ui.schedule(controller.submit, "toggle_wake"))),
            pystray.MenuItem("隐藏到后台", action(lambda: ui.schedule(controller.submit, "hide"))),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("退出助手", action(lambda: ui.schedule(on_quit))),
        )
        icon = pystray.Icon("kurisu_assistant", image, "NEXA Agent", menu)
        icon.run_detached()
        log.info("Tray icon started")
        return icon
    except Exception:
        log.exception("Could not start tray icon; right-click menu remains available")
        return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NEXA Agent（初音未来 / 洛天依 / 猫河）")
    parser.add_argument("--no-mic", action="store_true", help="仅显示界面，不启动麦克风（调试用）")
    parser.add_argument("--mute", action="store_true", help="不播放语音（调试用）")
    parser.add_argument("--no-hotkeys", action="store_true", help="不注册全局快捷键（调试用）")
    parser.add_argument("--no-single-instance", action="store_true", help="调试时允许多开")
    args = parser.parse_args(argv)

    logger = setup_logging()
    cfg = load_config()
    log.info("========== NEXA Agent starting ==========")

    mutex, is_first = (None, True)
    if not args.no_single_instance:
        mutex, is_first = _single_instance_guard()
        if not is_first:
            log.info("Another instance is already running")
            ctypes.windll.user32.MessageBoxW(None, "NEXA Agent 已经在运行啦。\n看看屏幕右下角，或按 Ctrl+Alt+Space 叫她。", "NEXA Agent", 0x40)
            return 2

    asr = None
    listener: SpeechListener | None = None
    controller: Controller | None = None
    hotkeys: list = []
    tray = None
    try:
        tools = ToolRegistry(dry_run=False)
        llm = DshAgent(cfg) if cfg.get("dsh") else LLMClient(cfg)
        speaker = Speaker(cfg)
        token_ledger = TokenLedger(DATA / "token_usage.json")
        if token_ledger.load_error:
            log.warning("Token usage file could not be read: %s", token_ledger.load_error)
        log.info("Token ledger loaded: total=%s turns=%s imported_sessions=%s",
                 token_ledger.cumulative.total_tokens, token_ledger.turns,
                 token_ledger.imported.get("sessions", 0))
        ui = AssistantUI(cfg, on_speak=lambda cmd: None, on_toggle_wake=lambda: None, on_hide=lambda: None,
                         token_ledger=token_ledger, on_text=lambda text: None,
                         on_compose_open=lambda: None, on_compose_close=lambda: None)
        listen_ducker = ListenVolumeDucker.from_config(cfg)
        log.info("Listening volume duck: enabled=%s ratio=%.0f%% floor=%.0f%%",
                 listen_ducker.enabled, listen_ducker.factor * 100, listen_ducker.floor * 100)
        controller = Controller(cfg, ui, tools, llm, speaker, mute=args.mute, listen_ducker=listen_ducker)
        # Wire UI buttons now that the controller exists.
        def on_speak(cmd: str) -> None:
            _handle_ui_speak(controller, cmd)

        ui.on_speak = on_speak
        ui.on_toggle_wake = lambda: controller.submit("toggle_wake")
        ui.on_hide = lambda: controller.submit("hide")
        ui.on_voice = lambda preset: controller.submit("voice", preset)
        ui.on_text = lambda text: controller.submit("text", text)
        ui.on_compose_open = lambda: controller.submit("typing", True)
        ui.on_compose_close = lambda: controller.submit("typing", False)

        if not args.no_mic:
            try:
                asr = _build_asr(cfg, controller, speaker)
                listener = SpeechListener(
                    cfg, asr,
                    on_utterance=controller._on_mic_utterance,
                    on_error=controller._on_mic_error,
                )
                listener.start()
                log.info("Continuous wake listening started (wake=%s, voice=%s, mic=%s)", WAKE_DISPLAY, speaker.voice_preset(), listener.device)
            except Exception as exc:
                log.exception("Voice input unavailable: %s", exc)
                listener = None
                controller.mic_error = persona_line(speaker.voice_preset(), "mic_error", "麦克风或语音识别没有准备好，语音暂时不可用。请检查麦克风后重启。")
        else:
            # A debug/UI-only run must not quietly alter the user's playback level.
            controller.listen_ducker.close()
        controller.attach_listener(listener)
        controller.start()
        controller.begin()
        hotkeys = _start_hotkeys(controller, cfg, enabled=not args.no_hotkeys)

        closing = {"done": False}

        def on_close() -> None:
            log.info("Closing requested from UI/tray")
            shutdown()

        def shutdown() -> None:
            if closing["done"]:
                return
            closing["done"] = True
            try:
                controller.stop()
            except Exception:
                pass
            try:
                controller.listen_ducker.close()
            except Exception:
                pass
            for h in hotkeys:
                try:
                    h.stop()
                except Exception:
                    pass
            if tray is not None:
                try:
                    tray.stop()
                except Exception:
                    pass
            try:
                speaker.close()
            except Exception:
                pass
            ui.quit()

        ui.on_quit = on_close
        tray = _start_tray(ui, controller, on_close)

        # Pre-synthesize the wake acknowledgement in the background to make the first reply snappy.
        threading.Thread(target=_warm_app_index, name="kurisu-app-index-warm", daemon=True).start()
        if not args.mute:
            warm_texts = [persona_line(speaker.voice_preset(), key) for key in ("listening", "cancel")]
            warm_texts = [t for t in warm_texts if t]
            threading.Thread(target=speaker.warmup, args=(warm_texts,), name="kurisu-tts-warmup", daemon=True).start()

        # Close via Tk's WM_DELETE_WINDOW if it ever arrives (overrideredirect windows normally don't).
        ui.root.protocol("WM_DELETE_WINDOW", on_close)
        try:
            ui.root.mainloop()
        finally:
            shutdown()
        log.info("========== NEXA Agent stopped ==========")
        return 0
    except Exception:
        log.exception("Fatal startup error")
        if controller is not None:
            try:
                controller.stop()
            except Exception:
                pass
        raise
    finally:
        try:
            if mutex is not None:
                import win32api
                win32api.CloseHandle(mutex)
        except Exception:
            pass


if __name__ == "__main__":
    sys.exit(main())
