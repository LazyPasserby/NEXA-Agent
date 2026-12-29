# -*- coding: utf-8 -*-
"""Protocol-compatible stand-in for miku_worker.py used by unit tests (no GPU/RVC)."""
import argparse
import json
import shutil
import sys
import time

PREFIX = "@@RVC@@ "
parser = argparse.ArgumentParser()
parser.add_argument("--pth", required=True)
parser.add_argument("--index", default="")
parser.add_argument("--device", default="cuda:0")
parser.add_argument("--models-dir", required=True)
parser.add_argument("--version", default="v2")
args = parser.parse_args()
real = sys.stdout
sys.stdout = sys.stderr
print("fake chatter that must not reach the protocol", flush=True)
real.write(PREFIX + json.dumps({"id": 0, "ok": True, "ready": True, "device": "fake", "load_sec": 0.01}) + "\n")
real.flush()
for raw in sys.stdin:
    req = json.loads(raw)
    if req.get("cmd") == "quit":
        real.write(PREFIX + json.dumps({"id": req.get("id"), "ok": True, "bye": True}) + "\n")
        real.flush()
        break
    try:
        if "FAIL" in str(req.get("input", "")) or "fail" in str(req.get("input", "")):
            raise RuntimeError("simulated conversion failure")
        shutil.copyfile(req["input"], req["output"])
        real.write(PREFIX + json.dumps({"id": req["id"], "ok": True, "ms": 5, "sr": 40000}) + "\n")
        real.flush()
    except Exception as exc:
        real.write(PREFIX + json.dumps({"id": req["id"], "ok": False, "error": str(exc)}) + "\n")
        real.flush()
