# -*- coding: utf-8 -*-
"""Voice interjection while a DSH task is running (live steering, not cancel/retry)."""
from __future__ import annotations

import copy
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
from dsh_agent import DshAgent
from llm import LLMOutcome
from main import Controller


class FakeUI:
    def __init__(self):
        self.visible = True
        self.reply = ""
        self.status = None

    def schedule(self, fn, *args):
        fn(*args)

    def set_status(self, value):
        self.status = value

    def set_reply(self, value):
        self.reply = value

    def set_last_user(self, value):
        pass

    def set_voice_preset(self, value):
        pass

    def set_wake_enabled(self, value):
        pass

    def show(self):
        self.visible = True

    def hide(self):
        self.visible = False


class FakeSpeaker:
    last_engine = "fake"
    preset = "maohe"

    def __init__(self):
        self.spoken = []

    def voice_preset(self):
        return self.preset

    def speak(self, text):
        self.spoken.append(text)
        return True

    def close(self):
        pass


class FakeListener:
    def __init__(self):
        self.enabled = False
        self.enable_calls = 0
        self.disable_calls = 0

    def enable(self):
        self.enabled = True
        self.enable_calls += 1

    def disable(self):
        self.enabled = False
        self.disable_calls += 1

    def close(self):
        pass


class SteerBrain:
    enabled = True
    prefer_dsh = False
    model_label = "scripted"
    live_steering = True

    def __init__(self, tools_probe=None):
        self.steer_calls = []
        self.steer_result = (True, "accepted")
        self.chat_started = threading.Event()
        self.chat_release = threading.Event()
        self.blocking = False
        self.tools_probe = tools_probe

    def set_persona(self, persona):
        self.persona = persona

    def steer(self, text):
        self.steer_calls.append(text)
        return self.steer_result

    def cancel(self):
        self.cancel_calls = getattr(self, "cancel_calls", 0) + 1

    def chat(self, text, tools=None):
        self.chat_started.set()
        if self.blocking:
            self.chat_release.wait(5)
        return LLMOutcome(reply="原来的任务完成了。")


class InterjectionControllerTests(unittest.TestCase):
    def setUp(self):
        self.cfg = copy.deepcopy(load_config())
        self.cfg["active_voice"] = "maohe"
        self.cfg["wake_enabled"] = True
        self.cfg["listen_timeout_sec"] = 12
        self.brain = SteerBrain()
        self.ui = FakeUI()
        self.speaker = FakeSpeaker()
        self.ctrl = Controller(self.cfg, self.ui, None, self.brain, self.speaker)
        self.listener = FakeListener()
        self.ctrl.attach_listener(self.listener)
        self.ctrl.working = True
        self.ctrl._on_thinking()

    def tearDown(self):
        self.ctrl.shutdown = True
        self.ctrl._end_steer_watch()

    def test_wake_during_thinking_re_enables_mic_for_steering(self):
        self.assertTrue(self.ctrl._steer_active)
        self.assertEqual(self.ctrl._steer_phase, "wake")
        self.assertTrue(self.ctrl.listening)
        self.assertTrue(self.listener.enabled)
        self.assertEqual(self.ctrl.listen_reason, "steer_wake")
        self.ctrl.working = False
        self.ctrl._end_steer_watch()
        self.assertFalse(self.ctrl._steer_active)
        self.assertFalse(self.ctrl.listening)
        self.assertFalse(self.listener.enabled)
        self.assertIsNone(self.ctrl.listen_reason)

    def test_task_speech_without_wake_is_not_steered(self):
        self.ctrl._handle_steer_utterance("我觉得这个颜色不好看")
        self.assertEqual(self.brain.steer_calls, [])
        self.assertEqual(self.ctrl._steer_phase, "wake")
        self.assertTrue(self.ctrl.listening)
        self.assertTrue(self.listener.enabled)

    def test_wake_plus_instruction_steers_without_stopping_task(self):
        self.ctrl._handle_steer_utterance("猫河，改成蓝色的")
        self.assertEqual(self.brain.steer_calls, ["改成蓝色的"])
        self.assertEqual(getattr(self.brain, "cancel_calls", 0), 0)
        self.assertIn("已把插话转告给它", self.ui.reply)
        self.assertEqual(self.speaker.spoken, [])
        self.assertEqual(self.ctrl._steer_phase, "wake")
        self.assertTrue(self.ctrl.listening)
        self.assertTrue(self.listener.enabled)

    def test_bare_wake_then_followup_without_second_wake(self):
        self.ctrl._handle_steer_utterance("猫河。")
        self.assertEqual(self.ctrl._steer_phase, "command")
        self.assertEqual(self.ctrl.listen_reason, "steer_command")
        self.assertGreater(self.ctrl._steer_deadline, time.monotonic())
        self.assertEqual(self.brain.steer_calls, [])
        self.assertIn("我在听", self.ui.reply)
        self.ctrl._handle_steer_utterance("把汇总改成三句话")
        self.assertEqual(self.brain.steer_calls, ["把汇总改成三句话"])
        self.assertEqual(self.ctrl._steer_phase, "wake")
        self.assertEqual(self.ctrl.listen_reason, "steer_wake")
        self.assertTrue(self.listener.enabled)

    def test_repeated_wake_in_command_phase_is_not_sent_as_text(self):
        self.ctrl._handle_steer_utterance("猫河")
        self.ctrl._handle_steer_utterance("猫河，再补一句说明")
        self.assertEqual(self.brain.steer_calls, ["再补一句说明"])

    def test_command_window_timeout_resumes_wake_not_cancel(self):
        self.ctrl._handle_steer_utterance("猫河")
        self.ctrl._steer_deadline = time.monotonic() - 0.01
        self.ctrl._expire_steer_command()
        self.assertEqual(self.brain.steer_calls, [])
        self.assertIn("我继续刚才的任务", self.ui.reply)
        self.assertTrue(self.ctrl._steer_active)
        self.assertEqual(self.ctrl._steer_phase, "wake")
        self.assertEqual(self.ctrl.listen_reason, "steer_wake")
        self.assertTrue(self.listener.enabled)
        self.assertTrue(self.ctrl.working)

    def test_rejected_steer_shows_failure_and_keeps_watching(self):
        self.brain.steer_result = (False, "not-running")
        self.ctrl._handle_steer_utterance("猫河，改成蓝色的")
        self.assertEqual(len(self.brain.steer_calls), 1)
        self.assertIn("没有送出去", self.ui.reply)
        self.assertTrue(self.ctrl._steer_active)
        self.assertEqual(self.ctrl._steer_phase, "wake")
        self.assertTrue(self.ctrl.listening)

    def test_mic_callbacks_use_steer_queue_only_while_task_is_running(self):
        self.ctrl._on_mic_utterance("猫河，改成蓝色的")
        self.ctrl._on_mic_error("没听清")
        self.assertTrue(self.ctrl.control.empty())
        self.assertEqual(self.ctrl.steer_events.get_nowait(), ("utterance", "猫河，改成蓝色的"))
        self.assertEqual(self.ctrl.steer_events.get_nowait(), ("error", "没听清"))
        self.ctrl._end_steer_watch()
        self.ctrl._on_mic_utterance("猫河，打开记事本")
        self.assertEqual(self.ctrl.control.get_nowait(), ("utterance", ("猫河，打开记事本",)))

    def test_task_can_run_worker_thread_and_accept_interjection(self):
        self.ctrl._end_steer_watch()
        self.ctrl.working = False
        self.brain.blocking = True
        self.ctrl._arm_listen("wake")
        self.ctrl.start()
        try:
            self.ctrl.submit("utterance", "猫河，帮我处理一下这份文件。")
            self.assertTrue(self.brain.chat_started.wait(3))
            # Wait until the worker thread has passed control into chat() and armed steering.
            deadline = time.monotonic() + 3
            while not self.ctrl._steer_active and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.ctrl._steer_active)
            self.ctrl._on_mic_utterance("猫河，顺便改成三句话")
            deadline = time.monotonic() + 3
            while not self.brain.steer_calls and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(self.brain.steer_calls, ["顺便改成三句话"])
            self.brain.chat_release.set()
            deadline = time.monotonic() + 3
            while (self.ctrl.working or self.ctrl.busy) and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertFalse(self.ctrl._steer_active)
            self.assertEqual(self.speaker.spoken[-1], "原来的任务完成了。")
        finally:
            self.brain.chat_release.set()
            self.ctrl.stop()


class InterjectionAdapterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.script = self.dir / "fake_dsh.py"
        self.script.write_text(textwrap.dedent("""
            import json, os, re, sys, threading
            from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

            args = sys.argv[1:]
            assert args[args.index("--profile") + 1] == "headless"
            assert args.index("--patch") < args.index("--json"), args
            patch = open(args[args.index("--patch") + 1], encoding="utf-8").read()
            token = json.loads(re.search(r"^        token: (.*)$", patch, re.M).group(1))
            endpoint = json.loads(re.search(r"^        endpoint: (.*)$", patch, re.M).group(1))
            seen = {}

            class Handler(BaseHTTPRequestHandler):
                def do_POST(self):
                    body = self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    ok = self.headers.get("Authorization") == "Bearer " + token and self.path == "/steer"
                    if ok:
                        seen["text"] = json.loads(body.decode("utf-8"))["text"]
                    payload = {"ok": True, "id": "m-test", "sessionId": "session-steer"} if ok else {"ok": False, "error": "forbidden"}
                    raw = json.dumps(payload).encode("utf-8")
                    self.send_response(200 if ok else 401)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(raw)))
                    self.end_headers()
                    self.wfile.write(raw)
                    if ok:
                        threading.Thread(target=server.shutdown, daemon=True).start()

                def log_message(self, *a):
                    pass

            server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
            tmp = endpoint + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump({"port": server.server_address[1], "pid": os.getpid()}, f)
            os.replace(tmp, endpoint)
            print(json.dumps({"type": "session", "sessionId": "session-steer"}), flush=True)
            print(json.dumps({"type": "tool_call", "callId": "c1", "tool": "pwsh", "input": {"command": "slow step"}}), flush=True)
            server.serve_forever()
            server.server_close()
            print(json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "已收到：" + seen.get("text", "没有")}), flush=True)
        """), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def make_agent(self, **extra) -> DshAgent:
        d = {
            "enabled": True, "prefer_dsh": True,
            "runtime_exe": sys.executable, "bin_js": str(self.script),
            "install_dir": str(self.dir), "home": str(self.dir / "home"),
            "workdir": str(self.dir), "session_file": str(self.dir / "session.json"),
            "task_timeout_sec": 15, "model_label": "测试模型",
            "steer_dir": str(self.dir / "steer"),
        }
        d.update(extra)
        return DshAgent({"dsh": d})

    def test_steer_reaches_running_process_then_overlay_is_removed(self):
        agent = self.make_agent()
        self.assertTrue(agent.live_steering)
        armed = threading.Event()
        agent.on_progress = lambda text: armed.set() if "执行电脑命令" in text else None
        result = {}
        thread = threading.Thread(target=lambda: result.setdefault("outcome", agent.chat("先慢慢做第一步", None)))
        thread.start()
        try:
            self.assertTrue(armed.wait(8), "fake runtime did not reach its tool call")
            self.assertEqual(agent.steer("把颜色改成橙色"), (True, "accepted"))
            thread.join(10)
            self.assertFalse(thread.is_alive())
            self.assertIn("已收到：把颜色改成橙色", result["outcome"].reply)
            self.assertEqual(agent.steer("太迟了"), (False, "not-running"))
            self.assertEqual(list((self.dir / "steer").glob("run-*")), [])
            self.assertIsNone(agent._steer_run)
        finally:
            thread.join(2)

    def test_input_validation_and_not_running(self):
        agent = self.make_agent()
        self.assertEqual(agent.steer("   "), (False, "empty"))
        self.assertEqual(agent.steer("长" * 2001), (False, "too-long"))
        self.assertEqual(agent.steer("改成蓝色"), (False, "not-running"))

    def test_disabled_steering_does_not_add_patch_argument(self):
        other = self.dir / "other_dsh.py"
        other.write_text(textwrap.dedent("""
            import sys, json
            assert "--patch" not in sys.argv, sys.argv
            print(json.dumps({"type": "session", "sessionId": "session-plain"}), flush=True)
            print(json.dumps({"type": "final", "reason": {"kind": "completed"}, "text": "普通任务完成"}), flush=True)
        """), encoding="utf-8")
        agent = self.make_agent(bin_js=str(other), live_steering=False)
        self.assertFalse(agent.live_steering)
        self.assertEqual(agent.steer("改成蓝色"), (False, "unsupported"))
        self.assertEqual(agent.chat("做件小事", None).reply, "普通任务完成")


if __name__ == "__main__":
    unittest.main()
