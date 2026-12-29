# -*- coding: utf-8 -*-
"""Client for the persistent Miku RVC converter (kept outside the app's Python env)."""
from __future__ import annotations

import atexit
import json
import logging
import os
import queue
import subprocess
import threading
import time
from pathlib import Path

from config import LOGS, ROOT

PREFIX = "@@RVC@@ "


class MikuVoiceError(RuntimeError):
    pass


class MikuVoiceConverter:
    """Starts the GPU worker lazily, converts one wav at a time and restarts it if needed."""

    def __init__(self, cfg: dict, logger: logging.Logger | None = None):
        self.cfg = cfg or {}
        self.log = logger or logging.getLogger("kurisu.miku")
        self.python = Path(self.cfg.get("python", ROOT / "rvc_venv" / "Scripts" / "python.exe"))
        self.script = Path(self.cfg.get("worker_script", ROOT / "miku_worker.py"))
        self.models_dir = Path(self.cfg.get("models_dir", ROOT / "models" / "miku_rvc"))
        self.flavor = str(self.cfg.get("model", "mellow")).lower()
        self.device = str(self.cfg.get("device", "cuda:0"))
        self.version = str(self.cfg.get("rvc_version", "v2"))
        self.load_timeout = float(self.cfg.get("load_timeout_sec", 120))
        self.timeout = float(self.cfg.get("timeout_sec", 90))
        # Production defaults to logs\miku_rvc.log; tests point this at a temporary file
        # so simulated worker output never contaminates the real RVC log.
        self.log_path = Path(self.cfg.get("log_file") or (LOGS / "miku_rvc.log"))
        self._proc: subprocess.Popen | None = None
        self._lines: queue.Queue[str] = queue.Queue()
        self._next_id = 0
        self._lock = threading.Lock()
        self.load_seconds: float | None = None
        self.last_error: str | None = None
        atexit.register(self.close)

    def _assets(self) -> tuple[Path, Path]:
        explicit_pth = self.cfg.get("pth")
        explicit_index = self.cfg.get("index")
        if explicit_pth:
            return Path(explicit_pth), Path(explicit_index or "")
        pths = [p for p in self.models_dir.rglob("*.pth") if self.flavor in p.name.lower() and "base_model" not in str(p).lower()]
        if not pths:
            raise MikuVoiceError(f"找不到初音声线模型 {self.flavor!r}")
        pth = pths[0]
        indexes = [p for p in self.models_dir.rglob("*.index") if self.flavor in p.name.lower()]
        return pth, (indexes[0] if indexes else Path(""))

    def available(self) -> tuple[bool, str]:
        if not self.python.is_file():
            return False, f"RVC Python 不存在：{self.python}"
        if not self.script.is_file():
            return False, f"RVC worker 不存在：{self.script}"
        try:
            pth, _ = self._assets()
        except MikuVoiceError as exc:
            return False, str(exc)
        if not pth.is_file():
            return False, f"RVC 模型不存在：{pth}"
        return True, "ok"

    def is_alive(self) -> bool:
        """True when the persistent GPU worker is still running."""
        proc = self._proc
        return proc is not None and proc.poll() is None

    def _reader(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stdout:
                line = line.rstrip("\r\n")
                if line.startswith(PREFIX):
                    self._lines.put(line[len(PREFIX):])
                elif line.strip():
                    self.log.debug("rvc stdout: %s", line[:300])
        except Exception as exc:
            self.log.debug("rvc reader stopped: %s", exc)

    def _start_locked(self) -> None:
        if self._proc is not None and self._proc.poll() is None:
            return
        ok, why = self.available()
        if not ok:
            raise MikuVoiceError(why)
        pth, index = self._assets()
        cmd = [str(self.python), "-u", str(self.script), "--pth", str(pth), "--index", str(index if index.is_file() else ""), "--device", self.device, "--models-dir", str(self.models_dir), "--version", self.version]
        LOGS.mkdir(parents=True, exist_ok=True)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        # Model caches live next to the model folder rather than on C:.
        env.setdefault("TORCH_HOME", str(ROOT / "models" / "torch_cache"))
        env.setdefault("HF_HOME", str(ROOT / "models" / "hf_cache"))
        log_handle = open(self.log_path, "a", encoding="utf-8", errors="replace")
        try:
            log_handle.write(f"\n===== start {time.strftime('%Y-%m-%d %H:%M:%S')} model={self.flavor} pth={pth.name} =====\n")
            log_handle.flush()
            # Drain stale lines from a previous process.
            while not self._lines.empty():
                try:
                    self._lines.get_nowait()
                except queue.Empty:
                    break
            self._proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=log_handle, text=True, encoding="utf-8", errors="replace", bufsize=1, cwd=str(ROOT), env=env, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        finally:
            log_handle.close()
        threading.Thread(target=self._reader, args=(self._proc,), name="kurisu-rvc-reader", daemon=True).start()
        try:
            result = self._wait_for(0, self._proc, self.load_timeout, what="加载初音声线")
        except Exception:
            self._kill_locked()
            raise
        if not result.get("ok"):
            self._kill_locked()
            raise MikuVoiceError(result.get("error") or "RVC 加载失败")
        self.load_seconds = float(result.get("load_sec") or 0)
        self.log.info("Miku RVC worker ready: device=%s load=%.2fs model=%s", result.get("device"), self.load_seconds, pth.name)

    def _wait_for(self, req_id: int, proc: subprocess.Popen, timeout: float, what: str = "转换") -> dict:
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise MikuVoiceError(f"{what}超时（{timeout:.0f} 秒）")
            try:
                line = self._lines.get(timeout=min(remaining, 0.5))
            except queue.Empty:
                if proc.poll() is not None:
                    # Give the reader a moment to deliver the last message.
                    try:
                        line = self._lines.get(timeout=0.2)
                    except queue.Empty:
                        raise MikuVoiceError(f"RVC 进程提前退出（code {proc.returncode}）")
                else:
                    continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if msg.get("id") == req_id:
                return msg

    def _kill_locked(self) -> None:
        proc = self._proc
        self._proc = None
        if proc is None:
            return
        try:
            if proc.poll() is None:
                # The venv python.exe is only a launcher; its child is the real CUDA
                # worker.  Kill the whole tree here (timeouts, crashes) so no stale
                # RVC worker keeps holding VRAM when we switch voice.
                try:
                    subprocess.run(
                        ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                        timeout=8, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                except Exception:
                    pass
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=1)
                    except subprocess.TimeoutExpired:
                        pass
            else:
                try:
                    proc.wait(timeout=1)
                except Exception:
                    pass
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout):
            try:
                if stream is not None:
                    stream.close()
            except Exception:
                pass

    def convert(self, src: str | Path, dst: str | Path) -> Path:
        """Convert an Edge TTS wav to the Miku voice; raises MikuVoiceError on failure."""
        with self._lock:
            self._start_locked()
            proc = self._proc
            if proc is None or proc.stdin is None:
                raise MikuVoiceError("RVC worker 未启动")
            self._next_id += 1
            req_id = self._next_id
            req = {
                "id": req_id, "input": str(src), "output": str(dst),
                "pitch": int(self.cfg.get("pitch", 8)),
                "index_rate": float(self.cfg.get("index_rate", 0.6)),
                "protect": float(self.cfg.get("protect", 0.33)),
                "rms_mix_rate": float(self.cfg.get("rms_mix_rate", 1.0)),
                "filter_radius": int(self.cfg.get("filter_radius", 3)),
                "f0method": str(self.cfg.get("f0method", "rmvpe")),
                "resample_sr": int(self.cfg.get("resample_sr", 0)),
            }
            try:
                proc.stdin.write(json.dumps(req, ensure_ascii=False) + "\n")
                proc.stdin.flush()
                result = self._wait_for(req_id, proc, self.timeout)
            except (BrokenPipeError, OSError) as exc:
                self._kill_locked()
                raise MikuVoiceError(f"RVC worker 写入失败：{exc}") from exc
            except Exception:
                # A timeout or dead worker must not block the next utterance.
                self._kill_locked()
                raise
            if not result.get("ok"):
                self.last_error = str(result.get("error") or "unknown")
                raise MikuVoiceError(self.last_error)
            if not Path(dst).is_file() or Path(dst).stat().st_size < 100:
                raise MikuVoiceError("转换输出为空")
            self.log.info("Miku RVC converted in %s ms -> %s Hz", result.get("ms"), result.get("sr"))
            return Path(dst)

    def ensure_started(self) -> None:
        """Start (or reuse) the GPU worker so cached greetings do not defer loading."""
        with self._lock:
            self._start_locked()
            if not self.is_alive():
                raise MikuVoiceError("RVC worker 启动后意外退出")

    def close(self) -> None:
        # Never hang application shutdown while a long synthesis/load is in flight.
        if not self._lock.acquire(timeout=0.2):
            self._kill_locked()
            return
        try:
            proc = self._proc
            if proc is None:
                return
            try:
                if proc.poll() is None and proc.stdin is not None:
                    proc.stdin.write(json.dumps({"cmd": "quit", "id": 999999}) + "\n")
                    proc.stdin.flush()
                    proc.wait(timeout=1.5)
            except Exception:
                pass
            self._kill_locked()
        finally:
            self._lock.release()
