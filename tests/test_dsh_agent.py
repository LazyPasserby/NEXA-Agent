# -*- coding: utf-8 -*-
"""Tests for the DSH headless brain adapter (no real model calls are made)."""
from __future__ import annotations

import json
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from config import load_config
from dsh_agent import DshAgent, _strip_markdown
from engine import AssistantEngine
from llm import LLMOutcome
from tools import ToolRegistry


class DshAgentTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def make_agent(self, script: str, timeout: float = 15.0) -> DshAgent:
        fake = self.dir / "fake_dsh.py"
        fake.write_text(textwrap.dedent(script), encoding="utf-8")
        cfg = {"dsh": {
            "enabled": True, "prefer_dsh": True,
            "runtime_exe": sys.executable, "bin_js": str(fake),
            "install_dir": str(self.dir), "home": str(self.dir / "home"),
            "workdir": str(self.dir), "session_file": str(self.dir / "session.json"),
            "task_timeout_sec": timeout, "model_label": "测试模型",
        }}
        return DshAgent(cfg)

    def test_markdown_is_cleaned_for_speech(self):
        self.assertEqual(_strip_markdown("**完成了**，见 [文档](https://example.com)"), "完成了，见 文档")
        self.assertEqual(_strip_markdown("```python\nprint(1)\n```\n- 第一项"), "print(1)\n第一项")

    def test_chat_tracks_tools_and_remembers_session(self):
        agent = self.make_agent("""
            import sys, json
            args = sys.argv[1:]
            sid = args[args.index("--session-id") + 1] if "--session-id" in args else "session-11111111-1111-1111-1111-111111111111"
            print(json.dumps({"type": "session", "sessionId": sid}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_start"}), flush=True)
            print(json.dumps({"type": "tool_call", "callId": "c1", "tool": "pwsh", "input": {"description": "算一下", "command": "1+1"}}), flush=True)
            print(json.dumps({"type": "tool_result", "callId": "c1", "status": "completed", "result": "2"}), flush=True)
            print(json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "**结果是 2**"}), flush=True)
        """)
        progress: list[str] = []
        agent.on_progress = progress.append
        r = agent.chat("算一下 1+1", None)
        self.assertEqual(r.reply, "结果是 2")
        self.assertIsNone(r.error)
        self.assertEqual([(e["tool"], e["ok"]) for e in r.tool_events], [("pwsh", True)])
        self.assertTrue(any("执行电脑命令" in p for p in progress))
        state = json.loads((self.dir / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(state["session_id"], "session-11111111-1111-1111-1111-111111111111")
        # Second turn must pass the saved session id to DSH.
        agent.on_progress = None
        r2 = agent.chat("继续", None)
        self.assertEqual(r2.error, None)
        # The fake script echoes the supplied id as the session id.
        self.assertEqual(json.loads((self.dir / "session.json").read_text(encoding="utf-8"))["session_id"], "session-11111111-1111-1111-1111-111111111111")

    def test_stale_session_is_replaced_and_retried(self):
        agent = self.make_agent("""
            import sys, json
            args = sys.argv[1:]
            if "--session-id" in args:
                sid = args[args.index("--session-id") + 1]
                msg = 'session "%s" does not exist; omit --session-id to start a new Session' % sid
                print(json.dumps({"type": "error", "message": msg}), flush=True)
                print("dsh: " + msg, file=sys.stderr, flush=True)
                sys.exit(1)
            print(json.dumps({"type": "session", "sessionId": "session-22222222-2222-2222-2222-222222222222"}), flush=True)
            print(json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "新对话已开始"}), flush=True)
        """)
        (self.dir / "session.json").write_text(json.dumps({
            "session_id": "session-missing", "cwd": str(self.dir), "home": str(self.dir / "home"),
        }), encoding="utf-8")
        r = agent.chat("你好", None)
        self.assertEqual(r.reply, "新对话已开始")
        self.assertIsNone(r.error)
        self.assertEqual(json.loads((self.dir / "session.json").read_text(encoding="utf-8"))["session_id"], "session-22222222-2222-2222-2222-222222222222")

    def test_cancel_stops_running_task(self):
        agent = self.make_agent("""
            import sys, json, time
            print(json.dumps({"type": "session", "sessionId": "session-cancel"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_start"}), flush=True)
            time.sleep(30)
        """, timeout=25)
        connected = threading.Event()
        agent.on_progress = lambda text: connected.set() if "已连接大脑" in text else None
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("r", agent.chat("做一个很久的任务", None)))
        thread.start()
        self.assertTrue(connected.wait(8), "fake DSH did not start in time")
        time.sleep(0.2)
        agent.cancel()
        thread.join(10)
        self.assertFalse(thread.is_alive(), "chat did not stop after cancel")
        self.assertEqual(result["r"].error, None)
        self.assertIn("已取消", result["r"].reply)

    def test_timeout_returns_friendly_message(self):
        agent = self.make_agent("""
            import sys, json, time
            print(json.dumps({"type": "session", "sessionId": "session-slow"}), flush=True)
            print(json.dumps({"type": "status", "phase": "step_start"}), flush=True)
            time.sleep(30)
        """, timeout=0.8)
        start = time.monotonic()
        r = agent.chat("慢慢来", None)
        self.assertLess(time.monotonic() - start, 12)
        self.assertEqual(r.error, "timeout")
        self.assertIn("花的时间有点长", r.reply)


class FakeBrain:
    def __init__(self):
        self.enabled = True
        self.prefer_dsh = True
        self.calls: list[str] = []

    def chat(self, text, registry=None):
        self.calls.append(text)
        return LLMOutcome(reply="云端回答", provider="dsh")


class EngineDelegationTests(unittest.TestCase):
    def test_broad_query_goes_to_dsh(self):
        cfg = load_config()
        brain = FakeBrain()
        eng = AssistantEngine(cfg, ToolRegistry(dry_run=True), llm=brain)
        r = eng.submit_text("帮我查一下明天上海的天气怎么样")
        self.assertTrue(r.used_llm)
        self.assertEqual(r.text, "云端回答")
        self.assertEqual(brain.calls, ["帮我查一下明天上海的天气怎么样"])

    def test_simple_action_stays_local(self):
        cfg = load_config()
        brain = FakeBrain()
        eng = AssistantEngine(cfg, ToolRegistry(dry_run=True), llm=brain)
        r = eng.submit_text("打开记事本")
        self.assertFalse(r.used_llm)
        self.assertEqual(brain.calls, [])
        self.assertTrue(r.tool_events and r.tool_events[0]["tool"] == "open_app")

    def test_failed_open_app_stays_local_without_calling_dsh(self):
        cfg = load_config()
        brain = FakeBrain()
        tools = ToolRegistry(dry_run=True)
        tools.execute = lambda name, args=None, confirmed=False: {"ok": False, "message": "本地没找到这个应用"}
        eng = AssistantEngine(cfg, tools, llm=brain)
        r = eng.submit_text("打开一个不存在的应用")
        self.assertFalse(r.used_llm)
        self.assertEqual(r.text, "本地没找到这个应用")
        self.assertEqual(brain.calls, [])

    def test_failed_other_action_still_falls_back_to_dsh(self):
        cfg = load_config()
        brain = FakeBrain()
        tools = ToolRegistry(dry_run=True)
        tools.execute = lambda name, args=None, confirmed=False: {"ok": False, "message": "本地没做成"}
        eng = AssistantEngine(cfg, tools, llm=brain)
        r = eng.submit_text("截个图")
        self.assertTrue(r.used_llm)
        self.assertEqual(r.text, "云端回答")
        self.assertEqual(brain.calls, ["截个图"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
