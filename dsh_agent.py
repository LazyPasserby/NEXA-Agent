# -*- coding: utf-8 -*-
"""DeepSeek Harness (DSH) headless brain for the Kurisu voice assistant.

This module does not re-implement an agent loop.  It starts the locally
installed DeepSeek Harness runtime in its headless JSON mode, so the voice
assistant gets the same DeepSeek V4.1 Flash model, tool set, planning loop and
session history as DSH itself.
"""
from __future__ import annotations

import http.client
import json
import logging
import os
import queue
import re
import secrets
import shutil
import subprocess
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from config import DATA
from llm import LLMOutcome
from personas import DEFAULT_PERSONA, get_persona, normalize_persona
from token_usage import TokenUsage

log = logging.getLogger("kurisu.dsh")


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _strip_markdown(text: str) -> str:
    """Make a model reply comfortable to read aloud (no markdown noise)."""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    text = re.sub(r"```[^\n]*\n?", "", text)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"^\s{0,3}#{1,6}\s*", "", text, flags=re.M)
    text = re.sub(r"(\*\*|__)(.*?)\1", r"\2", text)
    text = re.sub(r"(?m)^\s*[-*+]\s+", "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{3,}", "\n\n", text).strip()
    return text


class DshAgent:
    """Adapter with the same ``chat(user_text, registry)`` interface as LLMClient."""

    def __init__(self, cfg: dict):
        d = cfg.get("dsh", {}) or {}
        self.enabled = bool(d.get("enabled", True))
        self.prefer_dsh = bool(d.get("prefer_dsh", True))
        self.persona = normalize_persona(cfg.get("active_voice")) or DEFAULT_PERSONA
        self.exe = str(d.get("runtime_exe", r"E:\DSH-NEXT\DSH NEXT.exe"))
        self.bin_js = str(d.get("bin_js", r"E:\DSH-NEXT\resources\app.asar\node_modules\@deepseek-ai\dsh\lib\bin.js"))
        self.install_dir = str(d.get("install_dir", r"E:\DSH-NEXT\resources\app.asar"))
        self.home = Path(str(d.get("home", str(DATA / "dsh_home"))))
        self.cwd = Path(str(d.get("workdir", str(DATA.parent))))
        self.permission_mode = str(d.get("permission_mode", "danger-full-access"))
        self.approval_policy = str(d.get("approval_policy", "never"))
        self.timeout = float(d.get("task_timeout_sec", 600))
        self.model_label = str(d.get("model_label", "DeepSeek V4.1 Flash"))
        self.state_file = Path(str(d.get("session_file", str(DATA / "dsh_session.json"))))
        self.on_progress: Callable[[str], None] | None = None
        self._lock = threading.Lock()
        self._state_lock = threading.Lock()
        self._running = False
        self._cancel = threading.Event()
        self._proc: subprocess.Popen | None = None
        self._steer_run: dict[str, Any] | None = None
        plugin = Path(__file__).resolve().parent / "dsh_steer_plugin.mjs"
        self.live_steering = bool(d.get("live_steering", True)) and plugin.is_file()
        self._steer_plugin = plugin
        self._steer_root = Path(str(d.get("steer_dir", str(DATA / "_runtime" / "steer"))))
        self._steer_ready_wait = max(0.0, float(d.get("steer_ready_wait_sec", 2.0)))
        self._steer_http_timeout = max(0.5, float(d.get("steer_http_timeout_sec", 2.5)))

    # ------------------------------ lifecycle ------------------------------
    def set_persona(self, value: str | None) -> str:
        """Switch the identity the brain answers as (voice + personality together)."""
        canonical = normalize_persona(value)
        if canonical:
            self.persona = canonical
        return self.persona

    def reset_history(self) -> None:
        try:
            self.state_file.unlink(missing_ok=True)
        except Exception:
            log.exception("Could not clear DSH session file")

    def begin_turn(self) -> None:
        """Called by the engine right before it asks the brain to plan."""
        with self._state_lock:
            if not self._running:
                self._cancel.clear()
                self._running = True

    def cancel(self) -> None:
        """Request cancellation from any thread (UI button / hotkey)."""
        with self._state_lock:
            if not self._running and self._proc is None:
                return
            self._cancel.set()
            proc = self._proc
        log.info("DSH task cancellation requested")
        if proc is not None:
            self._kill_tree(proc)

    @staticmethod
    def _kill_tree(proc: subprocess.Popen) -> None:
        try:
            if proc.poll() is not None:
                return
        except Exception:
            pass
        try:
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                    timeout=6, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                )
            else:
                proc.terminate()
        except Exception:
            log.warning("Could not terminate DSH process tree", exc_info=True)
        try:
            proc.wait(timeout=3)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass

    def _prepare_steer_overlay(self) -> dict[str, Any] | None:
        """Make a one-run DSH plugin overlay; it never touches the user's profiles."""
        if not self.live_steering:
            return None
        run_dir: Path | None = None
        try:
            self._steer_root.mkdir(parents=True, exist_ok=True)
            run_dir = Path(tempfile.mkdtemp(prefix="run-", dir=str(self._steer_root)))
            token = secrets.token_urlsafe(32)
            endpoint = run_dir / "endpoint.json"
            patch = run_dir / "patch.yml"
            patch.write_text(
                "- insert:\n"
                "    - id: nexa-voice-steer\n"
                f"      name: {json.dumps(self._steer_plugin.as_posix())}\n"
                "      config:\n"
                f"        token: {json.dumps(token)}\n"
                f"        endpoint: {json.dumps(endpoint.as_posix())}\n",
                encoding="utf-8",
            )
            return {"dir": run_dir, "patch": patch, "endpoint": endpoint, "token": token}
        except Exception:
            log.warning("Could not prepare DSH voice interjection; running without it", exc_info=True)
            if run_dir is not None:
                shutil.rmtree(run_dir, ignore_errors=True)
            return None

    @staticmethod
    def _cleanup_steer_overlay(ctx: dict[str, Any] | None) -> None:
        if ctx is not None:
            shutil.rmtree(ctx["dir"], ignore_errors=True)

    def steer(self, text: str) -> tuple[bool, str]:
        """Voice interjection -> the running DSH agent's real Agent.steer().

        Returns (accepted, reason). Accepted means the live agent queued it; it does
        not mean the current model call/tool stopped or that the task succeeded.
        """
        clean = re.sub(r"\s+", " ", str(text or "")).strip()
        if not clean:
            return False, "empty"
        if len(clean) > 2000:
            return False, "too-long"
        if not self.live_steering:
            return False, "unsupported"
        wait_until = time.monotonic() + self._steer_ready_wait
        endpoint: Path | None = None
        token = ""
        proc: subprocess.Popen | None = None
        while True:
            with self._state_lock:
                ctx, proc, running = self._steer_run, self._proc, self._running
            if ctx is None or proc is None or not running or proc.poll() is not None:
                return False, "not-running"
            try:
                info = json.loads(ctx["endpoint"].read_text(encoding="utf-8"))
            except (OSError, ValueError, TypeError):
                info = {}
            port = info.get("port") if isinstance(info, dict) else None
            if isinstance(port, int) and not isinstance(port, bool) and 1 <= port <= 65535:
                endpoint, token = ctx["endpoint"], ctx["token"]
                break
            if time.monotonic() >= wait_until:
                return False, "not-ready"
            time.sleep(0.05)
        with self._state_lock:
            if self._steer_run is not ctx or not self._running or self._proc is not proc or proc.poll() is not None:
                return False, "not-running"
        body = json.dumps({"text": clean}, ensure_ascii=False).encode("utf-8")
        headers = {
            "Authorization": f"Bearer {token}", "Content-Type": "application/json",
            "Content-Length": str(len(body)), "Connection": "close",
        }
        conn = None
        try:
            # HTTPConnection talks to loopback directly and ignores proxy variables.
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=self._steer_http_timeout)
            conn.request("POST", "/steer", body=body, headers=headers)
            response = conn.getresponse()
            status = response.status
            raw = response.read(65536)
        except (OSError, http.client.HTTPException) as exc:
            log.warning("DSH voice interjection not confirmed: %s", type(exc).__name__)
            return False, "unreachable"
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            payload = {}
        if status == 200 and isinstance(payload, dict) and payload.get("ok") is True:
            log.info("DSH voice interjection accepted (session=%s)", payload.get("sessionId"))
            return True, "accepted"
        if status == 409:
            err = str(payload.get("error") or "") if isinstance(payload, dict) else ""
            return False, ("not-running" if err in ("not-running", "no-agent") else "not-ready")
        log.warning("DSH voice interjection rejected: HTTP %s %s", status, payload.get("error") if isinstance(payload, dict) else "")
        return False, "rejected"

    def _emit(self, text: str) -> None:
        cb = self.on_progress
        if cb is not None:
            try:
                cb(text)
            except Exception:
                log.debug("progress callback failed", exc_info=True)

    # ------------------------------ session state ------------------------------
    def _load_session(self) -> str | None:
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            sid = str(data.get("session_id") or "")
            if (
                sid.startswith("session-")
                and data.get("cwd") == str(self.cwd)
                and data.get("home") == str(self.home)
            ):
                return sid
        except FileNotFoundError:
            return None
        except Exception:
            log.warning("Ignoring unreadable DSH session state", exc_info=True)
        return None

    def _save_session(self, session_id: str) -> None:
        try:
            self.state_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.state_file.with_suffix(".json.tmp")
            tmp.write_text(json.dumps({
                "session_id": session_id,
                "cwd": str(self.cwd),
                "home": str(self.home),
                "updated": _now_iso(),
                "model": self.model_label,
            }, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp.replace(self.state_file)
        except Exception:
            log.exception("Could not save DSH session state")

    # ------------------------------ process ------------------------------
    def _build_env(self) -> dict[str, str]:
        env = os.environ.copy()
        # Never let the assistant inherit the desktop DSH profile selection.
        for key in ("DSH_PROFILE", "DSH_PROFILE_DIR", "DSH_SESSION_ID", "DSH_SESSION"):
            env.pop(key, None)
        env.update({
            "ELECTRON_RUN_AS_NODE": "1",
            "DSH_HOME": str(self.home),
            "DSH_INSTALL_DIR": self.install_dir,
            "DSH_NODE_EXECUTABLE": self.exe,
            "PYTHONUTF8": "1",
        })
        return env

    def _build_task(self, user_text: str) -> str:
        persona = get_persona(self.persona)
        return (
            persona.system_prompt + "\n\n"
            "接下来这一次，你正在作为“NEXA Agent”的大脑和执行器工作，用户是通过电脑语音对你说话的。\n"
            "请直接完成用户这次交代的任务，不要只给出操作教程。需要查文件、运行命令、读写或修改文件、写代码、上网查资料或操作电脑时，请直接使用你可用的工具；"
            "可以分多步完成，并在每一步后检查结果。\n"
            "重要安全规则：如果任务涉及关机或重启、注销、睡眠、删除或覆盖重要文件、格式化磁盘、修改系统关键设置、卸载软件、关闭有未保存内容的应用、付款转账、发送消息或邮件给他人，或其他不可逆、高风险的操作，"
            "必须先停止执行，用一句简短的话说明将要做什么并询问用户是否确认；等用户下一条消息明确确认后才能执行。不要假设用户已经同意。\n"
            "你的最终答复会被语音朗读：请保持上面「" + persona.name + "」的身份和口吻，用自然、口语化的中文，先报结果，通常控制在三句话、一百二十个字以内；"
            "不要使用 Markdown、列表、表格、代码块或长网址。任务没做成时，也请简短说明原因和下一步建议。\n\n"
            "用户这次说：" + user_text
        )

    @staticmethod
    def _tool_base(tool: str) -> str:
        n = (tool or "").lower()
        if any(k in n for k in ("pwsh", "bash", "shell", "terminal", "command")):
            return "正在执行电脑命令"
        if any(k in n for k in ("write", "edit", "patch", "create")):
            return "正在修改文件"
        if any(k in n for k in ("read", "view_file")):
            return "正在读取文件"
        if any(k in n for k in ("glob", "grep", "find", "search_file", "list_dir")):
            return "正在查找文件"
        if any(k in n for k in ("web_search", "websearch", "search_web")):
            return "正在上网搜索"
        if any(k in n for k in ("web_fetch", "webfetch", "fetch")):
            return "正在读取网页"
        if any(k in n for k in ("computer", "screenshot", "mouse", "keyboard", "click", "cua")):
            return "正在操作电脑屏幕"
        if any(k in n for k in ("browser", "playwright")):
            return "正在使用浏览器"
        if "skill" in n:
            return "正在调用技能"
        return "正在使用工具"

    def _progress_for_tool(self, tool: str, args: dict[str, Any]) -> str:
        base = self._tool_base(tool)
        desc = ""
        if isinstance(args, dict):
            for key in ("description", "title", "query", "file_path", "path", "url"):
                val = args.get(key)
                if isinstance(val, str) and val.strip():
                    desc = val.strip()
                    break
            if not desc:
                cmd = args.get("command") or args.get("cmd")
                if isinstance(cmd, str):
                    desc = cmd.strip()
        desc = re.sub(r"\s+", " ", desc)
        if desc:
            return f"{base}：{desc[:28]}…" if len(desc) > 28 else f"{base}：{desc}…"
        return base + "…"

    def _run_attempt(self, task: str, session_id: str | None) -> dict[str, Any]:
        steer_ctx = self._prepare_steer_overlay()
        cmd = [
            self.exe, self.bin_js,
            "--profile", "headless",
        ]
        # The launcher stops parsing its own options at --json; --patch belongs to
        # the inner CLI and must come before it (verified against installed DSH).
        if steer_ctx is not None:
            cmd += ["--patch", str(steer_ctx["patch"])]
        cmd += ["--json", "--permission-mode", self.permission_mode, "--approval-policy", self.approval_policy]
        if session_id:
            cmd += ["--session-id", session_id]
        cmd.append(task)
        flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        result: dict[str, Any] = {
            "session_id": session_id, "final": None, "text": "", "error": "",
            "events": [], "saw_session": False, "cancelled": False,
            "timed_out": False, "unknown_session": False, "rc": None,
            "usage": None,
        }
        if steer_ctx is not None:
            with self._state_lock:
                self._steer_run = steer_ctx
        try:
            proc = subprocess.Popen(
                cmd, cwd=str(self.cwd), env=self._build_env(),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                stdin=subprocess.DEVNULL, text=True, encoding="utf-8",
                errors="replace", bufsize=1, creationflags=flags,
            )
        except Exception as exc:
            if steer_ctx is not None:
                with self._state_lock:
                    if self._steer_run is steer_ctx:
                        self._steer_run = None
                self._cleanup_steer_overlay(steer_ctx)
            log.exception("Could not start DSH runtime")
            result["error"] = f"could not start DSH: {exc}"
            return result
        with self._state_lock:
            self._proc = proc
        q: queue.Queue = queue.Queue()

        def pump(name: str, stream) -> None:
            try:
                for line in iter(stream.readline, ""):
                    q.put((name, line))
            except Exception:
                pass
            finally:
                try:
                    stream.close()
                except Exception:
                    pass
                q.put((name, None))

        threads = [
            threading.Thread(target=pump, args=("out", proc.stdout), daemon=True, name="kurisu-dsh-out"),
            threading.Thread(target=pump, args=("err", proc.stderr), daemon=True, name="kurisu-dsh-err"),
        ]
        for t in threads:
            t.start()
        deadline = time.monotonic() + self.timeout
        stderr_tail: deque[str] = deque(maxlen=40)
        closed = 0
        events_by_call: dict[str, dict[str, Any]] = {}
        try:
            while closed < 2:
                if self._cancel.is_set():
                    result["cancelled"] = True
                    self._kill_tree(proc)
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    result["timed_out"] = True
                    log.warning("DSH task timed out after %.0fs", self.timeout)
                    self._kill_tree(proc)
                    break
                try:
                    name, line = q.get(timeout=min(0.25, remaining))
                except queue.Empty:
                    continue
                if line is None:
                    closed += 1
                    continue
                if name == "err":
                    s = line.rstrip()
                    if s:
                        stderr_tail.append(s)
                        log.debug("dsh stderr: %s", s[:300])
                    continue
                s = line.strip()
                if not s:
                    continue
                try:
                    ev = json.loads(s)
                except Exception:
                    log.debug("dsh non-json stdout: %s", s[:300])
                    continue
                if not isinstance(ev, dict):
                    continue
                kind = ev.get("type")
                if kind == "session":
                    sid = str(ev.get("sessionId") or "")
                    if sid.startswith("session-"):
                        result["session_id"] = sid
                        result["saw_session"] = True
                        self._save_session(sid)
                        self._emit("已连接大脑，正在理解你的话…")
                elif kind == "status":
                    phase = ev.get("phase")
                    if phase == "step_start":
                        if result["events"]:
                            self._emit("这一步做完了，正在继续思考…")
                        elif not result["saw_session"]:
                            self._emit(f"正在让 {self.model_label} 想一想…")
                    elif phase == "step_end":
                        step_usage = TokenUsage.from_mapping(ev.get("usage"))
                        if step_usage is not None and not step_usage.is_zero:
                            previous = result.get("usage")
                            result["usage"] = step_usage if not isinstance(previous, TokenUsage) else previous + step_usage
                elif kind == "tool_call":
                    tool = str(ev.get("tool") or "")
                    args = ev.get("input") if isinstance(ev.get("input"), dict) else {}
                    entry = {"tool": tool, "args": args, "ok": False, "callId": ev.get("callId")}
                    result["events"].append(entry)
                    if ev.get("callId"):
                        events_by_call[str(ev["callId"])] = entry
                    log.info("DSH tool_call: %s %s", tool, json.dumps(args, ensure_ascii=False)[:500])
                    self._emit(self._progress_for_tool(tool, args))
                elif kind == "tool_result":
                    entry = events_by_call.get(str(ev.get("callId") or ""))
                    status = str(ev.get("status") or "")
                    if entry is not None:
                        entry["ok"] = status in ("completed", "ok", "success")
                        entry["status"] = status
                    log.info("DSH tool_result: status=%s result=%s", status, str(ev.get("result", ""))[:300])
                elif kind == "text":
                    txt = str(ev.get("text") or "")
                    if txt.strip():
                        result["text"] = txt
                elif kind == "final":
                    result["final"] = ev
                    if isinstance(ev.get("text"), str) and ev["text"].strip():
                        result["text"] = ev["text"]
                elif kind == "error":
                    result["error"] = str(ev.get("message") or "DSH error")
                    log.warning("DSH error event: %s", result["error"][:500])
            try:
                proc.wait(timeout=5)
            except Exception:
                self._kill_tree(proc)
            result["rc"] = proc.poll()
            if (result["error"] or proc.returncode not in (0, None) or not result["final"]) and not result["cancelled"]:
                log.warning(
                    "DSH attempt ended rc=%s final=%s error=%s stderr=%s",
                    result["rc"], bool(result["final"]), result["error"], " | ".join(stderr_tail)[-900:],
                )
            combined = (result["error"] + " " + " | ".join(stderr_tail)).lower()
            if (
                session_id and not result["saw_session"] and not result["events"]
                and not result["cancelled"] and not result["timed_out"]
                and session_id.lower() in combined
                and any(k in combined for k in ("does not exist", "not exist", "not found", "unknown session", "no such session"))
            ):
                result["unknown_session"] = True
            if not result["error"] and not result["final"]:
                result["error"] = "DSH ended without a final response"
            return result
        finally:
            with self._state_lock:
                if self._steer_run is steer_ctx:
                    self._steer_run = None
                self._proc = None
                self._running = False
                self._cancel.clear()
            self._cleanup_steer_overlay(steer_ctx)

    # ------------------------------ public API ------------------------------
    def chat(self, user_text: str, registry=None) -> LLMOutcome:
        """Run one user utterance through DSH and return a speech-ready answer."""
        persona = get_persona(self.persona)
        if not self.enabled:
            return LLMOutcome(reply=persona.line("brain_offline", "我的 DeepSeek 大脑现在被关掉了，只能使用本地快捷指令。"), error="disabled")
        if not self._lock.acquire(blocking=False):
            return LLMOutcome(reply=persona.line("task_busy", "上一个任务还在进行，等它结束再叫我吧。"), error="busy")
        usage = TokenUsage()

        def outcome(**kwargs: Any) -> LLMOutcome:
            return LLMOutcome(usage=usage if not usage.is_zero else None, **kwargs)

        try:
            with self._state_lock:
                if not self._running:
                    self._cancel.clear()
                    self._running = True
            self._emit(f"正在连接 {self.model_label}…")
            task = self._build_task(user_text)
            sid = self._load_session()
            final: dict[str, Any] = {}
            for attempt in range(2):
                if self._cancel.is_set():
                    return outcome(reply=persona.line("task_cancelled", "好的，已取消这个任务。"), provider="dsh", tool_events=self._events_from(final))
                final = self._run_attempt(task, sid)
                attempt_usage = final.get("usage")
                if isinstance(attempt_usage, TokenUsage):
                    usage = usage + attempt_usage
                if final.get("unknown_session") and sid and attempt == 0:
                    log.info("Saved DSH session %s was not found; starting a fresh one", sid)
                    self.reset_history()
                    sid = None
                    self._emit(f"正在为 {self.model_label} 开启新对话…")
                    # begin_turn was closed by the previous attempt's finally; reopen for the retry.
                    self.begin_turn()
                    continue
                break
            events = self._events_from(final)
            if final.get("cancelled") or self._cancel.is_set():
                return outcome(reply=persona.line("task_cancelled", "好的，已取消这个任务。"), provider="dsh", tool_events=events)
            if final.get("timed_out"):
                return outcome(
                    reply=persona.line("task_timeout", "这个任务花的时间有点长，我先停在这里了。你可以把任务拆小一点再叫我。"),
                    provider="dsh", tool_events=events, error="timeout",
                )
            fin = final.get("final") or {}
            reason = fin.get("reason") if isinstance(fin.get("reason"), dict) else {}
            kind = str(reason.get("kind") or "")
            text = _strip_markdown(str(fin.get("text") or final.get("text") or ""))
            if fin and kind == "completed" and text:
                return outcome(reply=text, provider="dsh", tool_events=events)
            if text and fin:
                # Agent returned a final answer but reported it was not completed (e.g. needs input).
                return outcome(reply=text, provider="dsh", tool_events=events, error=kind or "incomplete")
            log.error("DSH chat failed: %s", final.get("error") or "no final response")
            return outcome(
                reply=persona.line("brain_unreachable", "我的 DeepSeek 大脑暂时没连上。请检查网络，或者看看安装路径有没有变动。"),
                provider="dsh", tool_events=events, error=final.get("error") or "no_final",
            )
        except Exception as exc:
            log.exception("DSH chat raised an exception")
            return outcome(
                reply=persona.line("task_error", "我调用 DeepSeek 大脑时出了点小差错，再试一次看看。"),
                provider="dsh", error=str(exc),
            )
        finally:
            with self._state_lock:
                self._running = False
                self._cancel.clear()
                self._proc = None
            try:
                self._lock.release()
            except RuntimeError:
                pass

    @staticmethod
    def _events_from(final: dict[str, Any]) -> list[dict[str, Any]]:
        out = []
        for e in final.get("events", []):
            out.append({"tool": e.get("tool"), "args": e.get("args", {}), "ok": bool(e.get("ok"))})
        return out
