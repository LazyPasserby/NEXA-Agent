# -*- coding: utf-8 -*-
"""Persistent RVC voice-conversion worker (runs in rvc_venv, Python 3.10).

Protocol: one JSON request per stdin line, responses on stdout prefixed with
@@RVC@@ so library chatter can never corrupt the messages.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import traceback

PREFIX = "@@RVC@@ "


def emit(real_stdout, **payload):
    real_stdout.write(PREFIX + json.dumps(payload, ensure_ascii=False) + "\n")
    real_stdout.flush()


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--pth", required=True)
    parser.add_argument("--index", default="")
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--models-dir", required=True)
    parser.add_argument("--version", default="v2")
    args = parser.parse_args()

    real_stdout = sys.stdout
    sys.stdout = sys.stderr  # keep library prints away from the protocol channel
    started = time.time()
    try:
        import torch
        from rvc_python.infer import RVCInference

        device = args.device if (args.device == "cpu" or torch.cuda.is_available()) else "cpu"
        rvc = RVCInference(models_dir=args.models_dir, device=device)
        rvc.load_model(args.pth, version=args.version, index_path=args.index)
        rvc.set_params(
            f0method="rmvpe", f0up_key=8, index_rate=0.6, protect=0.33,
            rms_mix_rate=1.0, filter_radius=3, resample_sr=0,
        )
        print(f"Miku RVC worker ready: device={device}, load={time.time()-started:.2f}s", file=sys.stderr, flush=True)
        emit(real_stdout, id=0, ok=True, ready=True, device=device, load_sec=round(time.time() - started, 2))
    except Exception as exc:
        traceback.print_exc(file=sys.stderr)
        emit(real_stdout, id=0, ok=False, ready=False, error=f"{type(exc).__name__}: {exc}")
        return 1

    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        req = {}
        try:
            req = json.loads(raw)
            req_id = req.get("id")
            if req.get("cmd") == "quit":
                emit(real_stdout, id=req_id, ok=True, bye=True)
                break
            src, dst = req["input"], req["output"]
            if not os.path.isfile(src):
                raise FileNotFoundError(src)
            params = {
                "f0up_key": int(req.get("pitch", 8)),
                "index_rate": float(req.get("index_rate", 0.6)),
                "protect": float(req.get("protect", 0.33)),
                "rms_mix_rate": float(req.get("rms_mix_rate", 1.0)),
                "filter_radius": int(req.get("filter_radius", 3)),
                "f0method": str(req.get("f0method", "rmvpe")),
                "resample_sr": int(req.get("resample_sr", 0)),
            }
            if params["f0method"] not in ("rmvpe", "harvest", "crepe", "mangio-crepe", "pm"):
                raise ValueError("unsupported f0 method")
            rvc.set_params(**params)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            part = dst + ".part.wav"
            t0 = time.time()
            rvc.infer_file(src, part)
            if not os.path.isfile(part) or os.path.getsize(part) < 100:
                raise RuntimeError("converter produced no audio")
            os.replace(part, dst)
            emit(real_stdout, id=req_id, ok=True, ms=round((time.time() - t0) * 1000), sr=int(rvc.vc.tgt_sr))
        except Exception as exc:
            traceback.print_exc(file=sys.stderr)
            emit(real_stdout, id=req.get("id"), ok=False, error=f"{type(exc).__name__}: {exc}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
