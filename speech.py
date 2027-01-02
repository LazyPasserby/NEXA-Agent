# -*- coding: utf-8 -*-
"""Microphone capture, local SenseVoice ASR, Edge TTS with SAPI fallback."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import wave
from collections import deque
from pathlib import Path

import numpy as np
import sounddevice as sd

from audio_guard import OutputVolumeGuard
from config import CACHE, ROOT
from miku_voice import MikuVoiceConverter, MikuVoiceError
from personas import DEFAULT_PERSONA, PERSONA_ORDER, label as persona_label, normalize_persona

log = logging.getLogger("kurisu.speech")


def tighten_pauses(samples: np.ndarray, sample_rate: int, *, max_pause_ms: int = 240,
                   lead_ms: int = 90, tail_ms: int = 180, threshold: float = 0.03) -> np.ndarray:
    """Shorten long silent gaps in mono PCM without changing any voiced frames.

    Edge TTS inserts roughly 0.5-0.8 s of silence after commas and full stops.
    That is why a reply can feel slow even when its speaking rate is normal.
    We look at 10 ms RMS frames, leave short gaps inside words untouched, and
    cap every long silent run at max_pause_ms. Head and tail silence are
    capped too, so playback returns to listening sooner.
    """
    x = np.asarray(samples)
    if x.ndim > 1:
        x = x.mean(axis=1)
    if x.size == 0 or sample_rate <= 0:
        return x
    frame = max(1, int(round(sample_rate * 0.01)))
    n_frames = x.size // frame
    if n_frames < 4:
        return x
    frames = x[: n_frames * frame].reshape(n_frames, frame).astype(np.float64)
    rms = np.sqrt(np.mean(frames * frames, axis=1) + 1e-18)
    peak = float(rms.max())
    if not np.isfinite(peak) or peak < 1e-6:
        return x
    voiced = rms >= peak * max(0.0, float(threshold))
    voiced_idx = np.flatnonzero(voiced)
    if voiced_idx.size == 0:
        return x
    first, last = int(voiced_idx[0]), int(voiced_idx[-1])

    max_frames = max(0, int(round(max_pause_ms / 10.0)))
    lead_frames = max(0, int(round(lead_ms / 10.0)))
    tail_frames = max(0, int(round(tail_ms / 10.0)))
    start_frame = max(0, first - lead_frames)
    end_frame = min(n_frames, last + 1 + tail_frames)
    end_sample = x.size if end_frame >= n_frames else end_frame * frame

    cuts: list[tuple[int, int]] = []
    i = first
    while i <= last:
        if voiced[i]:
            i += 1
            continue
        a = i
        while i <= last and not voiced[i]:
            i += 1
        b = i
        if b - a > max_frames:
            # Keep half the pause before and half after the removed middle.
            head = max_frames // 2
            tail = max_frames - head
            cuts.append(((a + head) * frame, (b - tail) * frame))

    pieces = []
    cursor = start_frame * frame
    for cut_start, cut_end in cuts:
        if cut_start > cursor:
            pieces.append(x[cursor:cut_start])
        cursor = cut_end
    if end_sample > cursor:
        pieces.append(x[cursor:end_sample])
    if not pieces:
        return x
    out = np.concatenate(pieces)
    return out if out.size else x

VOICE_LABELS = {
    "miku": "初音未来",
    "luotianyi": "洛天依",
    "maohe": "猫河",
}



def resolve_input_device(setting, logger=log) -> int | None:
    """Resolve 'auto' to the physical array microphone, skipping virtual/loopback devices."""
    devices = list(sd.query_devices())
    hostapis = list(sd.query_hostapis())
    inputs = [(i, d) for i, d in enumerate(devices) if d.get("max_input_channels", 0) > 0]
    if isinstance(setting, int):
        return setting
    if isinstance(setting, str) and setting not in ("", "auto", "default"):
        q = setting.lower()
        candidates = []
        for i, d in inputs:
            ha = hostapis[d["hostapi"]]["name"]
            if q in d["name"].lower():
                score = 0 if "MME" in ha else 1
                candidates.append((score, i, d["name"]))
        if candidates:
            candidates.sort()
            logger.info("Selected configured microphone: [%s] %s", candidates[0][1], candidates[0][2])
            return candidates[0][1]
        logger.warning("Configured microphone '%s' not found; falling back to auto", setting)
    if setting in (None, "default"):
        try:
            default = sd.default.device[0]
            if default is not None and default >= 0:
                return int(default)
        except Exception:
            pass
    blocked = ("cable", "vb-audio", "voicemeeter", "stereo mix", "映射器", "mapper", "line in", "虚拟", "virtual", "waves link", "aux")
    best = None
    for i, d in inputs:
        name = d["name"].lower()
        ha = hostapis[d["hostapi"]]["name"]
        if any(b in name for b in blocked):
            continue
        if "MME" not in ha:
            continue
        score = 10
        if "阵列麦克风" in name or "array microphone" in name or "microphone array" in name:
            score = 0
        elif "麦克风" in name or "microphone" in name or "mic" in name:
            score = 2
        if score < 10:
            best = (score, i, d["name"])
            break
    if best:
        logger.info("Auto-selected physical microphone: [%s] %s", best[1], best[2])
        return best[1]
    try:
        default = sd.default.device[0]
        if default is not None and default >= 0:
            logger.warning("No physical microphone matched; using system default input [%s]", default)
            return int(default)
    except Exception:
        pass
    return None


class SenseVoiceASR:
    def __init__(self, model: Path | None = None, tokens: Path | None = None, num_threads: int = 4):
        import sherpa_onnx
        model = model or (ROOT / "models" / "sensevoice" / "model.int8.onnx")
        tokens = tokens or (ROOT / "models" / "sensevoice" / "tokens.txt")
        t = time.time()
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_sense_voice(
            model=str(model), tokens=str(tokens), num_threads=num_threads, use_itn=True, language="zh", debug=False, provider="cpu",
        )
        self.load_seconds = time.time() - t

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        stream = self.recognizer.create_stream()
        stream.accept_waveform(sample_rate, audio)
        self.recognizer.decode_stream(stream)
        return (stream.result.text or "").strip()


QWEN3_DEFAULT_DIR = ROOT / "models" / "qwen3_asr"


def qwen3_model_ready(model_dir: Path | None = None) -> bool:
    """True when all files needed by the Qwen3-ASR recognizer exist."""
    d = Path(model_dir) if model_dir else QWEN3_DEFAULT_DIR
    names = ("conv_frontend.onnx", "encoder.int8.onnx", "decoder.int8.onnx")
    return all((d / n).is_file() for n in names) and (d / "tokenizer").exists()


class Qwen3ASR:
    """Qwen3-ASR 0.6B (int8) via sherpa-onnx. Slower than SenseVoice but much
    more accurate on app / game names, especially when given hotwords."""

    def __init__(self, model_dir: Path | None = None, num_threads: int = 8, hotwords: str | list[str] = ""):
        import sherpa_onnx
        d = Path(model_dir) if model_dir else QWEN3_DEFAULT_DIR
        if isinstance(hotwords, (list, tuple)):
            hotwords = ",".join(str(h).strip() for h in hotwords if str(h).strip())
        t = time.time()
        kwargs = dict(
            conv_frontend=str(d / "conv_frontend.onnx"),
            encoder=str(d / "encoder.int8.onnx"),
            decoder=str(d / "decoder.int8.onnx"),
            tokenizer=str(d / "tokenizer"),
            num_threads=max(1, int(num_threads)),
            provider="cpu",
            max_total_len=1024,
        )
        if hotwords:
            kwargs["hotwords"] = hotwords
        self.recognizer = sherpa_onnx.OfflineRecognizer.from_qwen3_asr(**kwargs)
        self.hotwords = hotwords
        self.load_seconds = time.time() - t

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        stream = self.recognizer.create_stream()
        stream.accept_waveform(sample_rate, audio)
        self.recognizer.decode_stream(stream)
        text = (stream.result.text or "").strip()
        if text and (is_hotword_echo(text, self.hotwords) or looks_like_name_list(text, self.hotwords)):
            # On noisy/music-heavy background audio Qwen3 sometimes echoes its
            # hotword prompt (which contains wake words) instead of transcribing.
            # That looks like a real wake phrase and would trigger cloud replies.
            log.warning("Qwen3 echoed its hotword prompt; discarding transcript")
            return ""
        return text


class HybridASR:
    """Fast SenseVoice first; re-decode with Qwen3 only when the text is not trusted.

    accept(text) decides whether the fast transcript is good enough.  If it
    raises, or the accurate model fails, the fast text is still returned so a
    microphone command never gets lost because of the refinement step.
    """

    def __init__(self, fast, accurate=None, accept=None, hotwords=None):
        self.fast = fast
        self.accurate = accurate
        self.accept = accept
        self.hotwords = hotwords if hotwords is not None else getattr(accurate, "hotwords", "")
        self.last_used = "fast"
        self.last_ms = 0
        self.refined = 0

    def transcribe(self, audio: np.ndarray, sample_rate: int = 16000) -> str:
        t0 = time.time()
        fast_text = (self.fast.transcribe(audio, sample_rate) or "").strip()
        self.last_used = "fast"
        ok = False
        if self.hotwords and looks_like_name_list(fast_text, self.hotwords):
            log.warning("SenseVoice echoed hotword prompt; discarding transcript")
            fast_text = ""
        if self.hotwords and is_hotword_echo(fast_text, self.hotwords):
            log.warning("SenseVoice echoed hotword prompt; discarding transcript")
            fast_text = ""
        if self.accurate is not None and self.accept is not None:
            try:
                ok = bool(self.accept(fast_text))
            except Exception as exc:
                log.warning("ASR accept check failed (%s); refining", exc)
                ok = False
        if ok or self.accurate is None:
            self.last_ms = int((time.time() - t0) * 1000)
            return fast_text
        try:
            text = (self.accurate.transcribe(audio, sample_rate) or "").strip()
        except Exception as exc:
            log.exception("Qwen3 refinement failed: %s", exc)
            self.last_ms = int((time.time() - t0) * 1000)
            return fast_text
        if not text:
            self.last_ms = int((time.time() - t0) * 1000)
            return fast_text
        if self.hotwords and looks_like_name_list(text, self.hotwords):
            log.warning("Qwen3 echoed hotword prompt; discarding transcript")
            self.last_ms = int((time.time() - t0) * 1000)
            return fast_text
        if self.hotwords and is_hotword_echo(text, self.hotwords):
            log.warning("Qwen3 echoed hotword prompt; discarding transcript")
            self.last_ms = int((time.time() - t0) * 1000)
            return fast_text
        self.last_used = "qwen3"
        self.refined += 1
        self.last_ms = int((time.time() - t0) * 1000)
        return text


def build_hotwords(wake_words=(), app_names=(), extra=(), limit: int = 24) -> str:
    """Comma separated hotword string for Qwen3 (short, deduplicated, bounded)."""
    terms: list[str] = []
    for item in list(wake_words) + list(app_names) + list(extra):
        term = str(item).strip().strip("，。,.!！?？、；;:：\"'“”《》<> ")
        if not term or term in terms or len(term) > 12:
            continue
        terms.append(term)
        if len(terms) >= limit:
            break
    return ",".join(terms)


def _echo_norm(text: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]+", "", str(text or "").lower())


def is_hotword_echo(text: str, hotwords, min_hits: int = 4) -> bool:
    """True when a transcript is just the ASR hotword prompt read back.

    Genuine commands mention one or two names ("猫河，打开绝区零"), whereas a
    prompt echo lists most of them in prompt order.  Require several distinct
    non-contained hotwords covering the majority of the text."""
    s = _echo_norm(text)
    if not s:
        return False
    if isinstance(hotwords, (list, tuple)):
        raw = list(hotwords)
    else:
        raw = re.split(r"[,，]", str(hotwords or ""))
    terms: list[str] = []
    for item in raw:
        t = _echo_norm(item)
        if t and t not in terms:
            terms.append(t)
    matched = [t for t in terms if t in s]
    keys = [t for t in matched if not any(t != o and t in o for o in matched)]
    if len(keys) < min_hits:
        return False
    # A prompt echo usually lists the hotwords in prompt order, possibly followed
    # by hallucinated speech picked up from background audio/music.  Commands,
    # by contrast, mention one or two names in whatever order the user chose.
    positions = [s.find(t) for t in keys]
    in_prompt_order = all(positions[i] < positions[i + 1] for i in range(len(positions) - 1))
    covered = sum(len(t) for t in keys)
    if in_prompt_order and (len(keys) >= min_hits + 1 or covered >= int(len(s) * 0.5)):
        return True
    return len(keys) >= 6 and covered >= int(len(s) * 0.6)


def _hotword_terms(hotwords) -> list[str]:
    if isinstance(hotwords, (list, tuple)):
        raw = list(hotwords)
    else:
        raw = re.split(r"[,，]", str(hotwords or ""))
    terms: list[str] = []
    for item in raw:
        t = _echo_norm(item)
        if t and t not in terms:
            terms.append(t)
    return terms


def looks_like_name_list(text: str, hotwords, min_distinct: int = 3) -> bool:
    """True when a transcript is mostly a repeated list of hotword names.

    Qwen3 sometimes returns a truncated copy of its prompt instead of speech,
    e.g. "猫河同学 豆包 初音未来 初音 miku 洛天依 天依 luotianyi 猫河 猫河同学...".
    Such lists are not spoken by a person as a command, but they contain wake
    names and would otherwise pass the ordinary wake matcher.
    """
    s = _echo_norm(text)
    if not s:
        return False
    terms = _hotword_terms(hotwords)
    if not terms:
        return False
    # Count every occurrence (a prompt echo repeats names), not just distinct
    # names; pick the longest term at each position so 猫河同学 counts once,
    # not once as 猫河同学 and again as 猫河.
    terms_by_len = sorted(terms, key=len, reverse=True)
    i = 0
    hits = 0
    covered = 0
    while i < len(s):
        matched = next((t for t in terms_by_len if s.startswith(t, i)), None)
        if matched:
            hits += 1
            covered += len(matched)
            i += len(matched)
        else:
            i += 1
    distinct = len({t for t in terms if t in s})
    if distinct >= min_distinct and hits >= 4 and covered >= int(len(s) * 0.5):
        return True
    # Even a partially truncated list usually starts with several hotwords in
    # prompt order; covering most of such a transcript is enough to reject it.
    return hits >= min_distinct + 1 and covered >= int(len(s) * 0.7)


_JUDGE_STRIP = " \t\r\n，,。.！!？?、：:；;…~～\"'“”‘’()（）《》【】[]"


def build_accept_judge(wake=None, is_manual=None, best_app=None, local_parse=None):
    """Build the SenseVoice trust check used by HybridASR.

    Rules (conservative: anything uncertain goes to Qwen3):
      * too short / no meaningful characters -> not trusted;
      * no wake word and not in manual dictation mode -> not trusted;
      * wake word only -> trusted;
      * the remainder must be understood locally; for "open app" commands the
        app name must resolve in the local app index (or system aliases).
    """

    def judge(text: str) -> bool:
        s = (text or "").strip()
        if len(re.sub(r"[^\w\u4e00-\u9fff]", "", s)) < 2:
            return False
        manual = False
        if is_manual is not None:
            try:
                manual = bool(is_manual())
            except Exception:
                manual = False
        match = None
        if wake is not None:
            try:
                match = wake.match(s)
            except Exception:
                match = None
        if match is None and not manual:
            return False
        remainder = (match.remainder if match is not None else s).strip(_JUDGE_STRIP)
        if not remainder:
            return True
        if local_parse is None:
            return False
        try:
            parsed = local_parse(remainder)
        except Exception:
            return False
        kind = getattr(parsed, "kind", "none")
        if kind in ("none", "", None):
            return False
        actions = getattr(parsed, "actions", None) or []
        for act in actions:
            if getattr(act, "name", "") == "open_app":
                app = str((getattr(act, "args", None) or {}).get("name", "") or "").strip()
                ok = False
                if app and best_app is not None:
                    try:
                        ok = bool(best_app(app))
                    except Exception:
                        ok = False
                if not ok:
                    return False
        return True

    return judge


def app_names_for_hotwords(entries, limit: int = 16) -> list[str]:
    """Pick short Chinese app display names from AppIndex entries (weight order)."""
    best: dict[str, tuple[int, float]] = {}
    for e in entries or []:
        name = str(getattr(e, "name", "") or "").strip()
        if not name or len(name) > 10 or not re.search(r"[\u4e00-\u9fff]", name):
            continue
        if re.search(r"[A-Za-z]{4,}|[0-9]{4,}", name):
            continue
        try:
            weight = float(getattr(e, "weight", 0.9) or 0.9)
        except Exception:
            weight = 0.9
        # Builtin names are hand-picked game/app names that ASR most often
        # mishears (绝区零, 终末地...); common/desktop shortcuts are real apps,
        # while start_user folders are mostly tools. Keep the prompt short.
        source = str(getattr(e, "source", "") or "")
        prio = {"builtin": 0, "start_common": 1, "desktop_common": 1,
                "steam": 2, "desktop_user": 2}.get(source, 3)
        rank = (prio, -weight)
        if name not in best or rank < best[name]:
            best[name] = rank
    ordered = sorted(best.items(), key=lambda kv: (kv[1][0], kv[1][1], len(kv[0]), kv[0]))
    return [n for n, _ in ordered[: max(0, int(limit))]]


class SpeechListener:
    """Always-on energy+WebRTC VAD endpointing; transcribes one utterance after each enable()."""

    def __init__(self, cfg: dict, asr, on_utterance, on_error=None, input_device=None):
        self.cfg = cfg
        vcfg = cfg.get("vad", {})
        self.sr = 16000
        self.min_threshold = float(vcfg.get("min_threshold", 0.006))
        self.vad_mode = max(0, min(3, int(vcfg.get("vad_mode", 2))))
        self.preferred_capture_sr = int(vcfg.get("capture_sr", 44100) or 44100)
        # 620 ms cut people off mid-sentence (fragments like "打开…" / "游戏加加"); 1000 ms
        # waits through a natural short breath while still feeling responsive.
        self.end_silence_ms = int(vcfg.get("end_silence_ms", 1000))
        self.max_utterance_sec = float(vcfg.get("max_utterance_sec", 15))
        self.min_speech_ms = int(vcfg.get("min_speech_ms", 260))
        self.asr = asr
        self.on_utterance = on_utterance
        self.on_error = on_error
        self.device = resolve_input_device(input_device if input_device is not None else cfg.get("mic_device", "auto"))
        self.enabled = threading.Event()
        self.stop_event = threading.Event()
        self.q: queue.Queue = queue.Queue(maxsize=400)
        self._capturing = False
        self._reset_needed = True
        self.level = 0.0
        self.capture_sr = self.sr
        self.stream: sd.InputStream | None = None
        self._thread: threading.Thread | None = None
        self._vad = None
        self._last_asr_ms = 0
        self._error_reported = False

    def start(self) -> None:
        try:
            import webrtcvad
            self._vad = webrtcvad.Vad(self.vad_mode)
        except Exception as exc:
            log.warning("WebRTC VAD unavailable (%s); using energy-only VAD", exc)
            self._vad = None
        params = sd.query_devices(self.device) if self.device is not None else sd.query_devices(kind="input")
        name = params.get("name", "默认输入")
        # At 16 kHz the MME array microphone picks up noticeably less room sound
        # than at its native 44.1/48 kHz rate.  Capture at 44.1 kHz and resample
        # each 30 ms block to 16 kHz for WebRTC VAD + SenseVoice.
        self.capture_sr = 0
        for candidate in (self.preferred_capture_sr, self.sr, int(params.get("default_samplerate", 48000))):
            try:
                sd.check_input_settings(device=self.device, channels=1, dtype="float32", samplerate=candidate)
                self.capture_sr = int(candidate)
                break
            except Exception:
                continue
        if not self.capture_sr:
            raise RuntimeError("No supported microphone sample rate found")
        self._frame_out = int(round(self.capture_sr * 0.03))
        self._frame_in = int(round(self.sr * 0.03))
        self.stream = sd.InputStream(
            device=self.device, channels=1, dtype="float32", samplerate=self.capture_sr, blocksize=self._frame_out,
            callback=self._callback, finished_callback=self._on_finished,
        )
        self.stream.start()
        self._thread = threading.Thread(target=self._run, name="speech-listener", daemon=True)
        self._thread.start()
        log.info("Microphone ready: [%s] %s at %s Hz", self.device, name, self.capture_sr)

    def _on_finished(self) -> None:
        if not self.stop_event.is_set() and self.on_error and not self._error_reported:
            self._error_reported = True
            self.on_error("麦克风好像断开了，请检查输入设备后重启助手。")

    def _callback(self, indata, frames, time_info, status) -> None:
        if status:
            pass
        if not self.enabled.is_set() or not self._capturing:
            return
        try:
            mono = indata[:, 0]
            rms = float(np.sqrt(np.mean(np.square(mono)))) if len(mono) else 0.0
            self.level = min(1.0, rms * 14.0)
            if self.capture_sr != self.sr:
                # Linear resampling of each 30 ms block to 16 kHz.
                mono = np.interp(np.arange(self._frame_in) * (len(mono) / self._frame_in), np.arange(len(mono)), mono).astype(np.float32)
            # PortAudio reuses its callback buffer: always keep an owned copy in the queue.
            frame = np.array(mono[: self._frame_in], dtype=np.float32, copy=True)
            if len(frame) == self._frame_in:
                self.q.put_nowait(frame)
        except queue.Full:
            pass
        except Exception as exc:
            log.debug("audio callback error: %s", exc)

    def enable(self) -> None:
        while True:
            try:
                self.q.get_nowait()
            except queue.Empty:
                break
        self._reset_needed = True
        self._capturing = True
        self.level = 0.0
        self.enabled.set()

    def disable(self) -> None:
        self.enabled.clear()
        self._capturing = False
        self.level = 0.0

    def close(self) -> None:
        self.stop_event.set()
        self.disable()
        if self.stream is not None:
            try:
                self.stream.stop()
                self.stream.close()
            except Exception:
                pass
        if self._thread is not None:
            self._thread.join(timeout=1.0)

    def _run(self) -> None:
        end_frames = max(5, int(self.end_silence_ms / 30))
        max_frames = int(self.max_utterance_sec * 1000 / 30)
        prebuffer: deque[np.ndarray] = deque(maxlen=9)
        audio: list[np.ndarray] = []
        voiced_run = 0
        speech_voiced = 0
        silence_run = 0
        speaking = False
        while not self.stop_event.is_set():
            try:
                frame = self.q.get(timeout=0.1)
            except queue.Empty:
                continue
            if not self.enabled.is_set() or not self._capturing:
                prebuffer.clear()
                audio.clear()
                voiced_run = speech_voiced = silence_run = 0
                speaking = False
                continue
            if self._reset_needed:
                self._reset_needed = False
                prebuffer.clear()
                audio.clear()
                voiced_run = speech_voiced = silence_run = 0
                speaking = False
            rms = float(np.sqrt(np.mean(np.square(frame))))
            is_voice = rms >= self.min_threshold
            if is_voice and self._vad is not None:
                try:
                    pcm = (np.clip(frame, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
                    is_voice = bool(self._vad.is_speech(pcm, self.sr))
                except Exception:
                    pass
            prebuffer.append(frame)
            if not speaking:
                if is_voice:
                    voiced_run += 1
                else:
                    voiced_run = 0
                if voiced_run >= 3:
                    speaking = True
                    audio = list(prebuffer)
                    silence_run = 0
                    speech_voiced = voiced_run
            else:
                audio.append(frame)
                if is_voice:
                    speech_voiced += 1
                    silence_run = 0
                else:
                    silence_run += 1
                if silence_run >= end_frames or len(audio) >= max_frames:
                    voiced_ms = speech_voiced * 30
                    if voiced_ms < self.min_speech_ms:
                        # Too short: treat as a cough/click, keep listening.
                        speaking = False
                        audio = []
                        prebuffer.clear()
                        voiced_run = speech_voiced = silence_run = 0
                        continue
                    self._capturing = False
                    self.enabled.clear()
                    self.level = 0.0
                    try:
                        pcm_audio = np.concatenate(audio).astype(np.float32)
                        t0 = time.time()
                        text = self.asr.transcribe(pcm_audio, self.sr)
                        self._last_asr_ms = int((time.time() - t0) * 1000)
                        log.info("Heard (%sms, %.1fs): %s", self._last_asr_ms, len(pcm_audio) / self.sr, text)
                        if self.on_utterance:
                            # Also report empty results so the controller can re-arm the microphone.
                            self.on_utterance(text or "")
                    except Exception as exc:
                        log.exception("ASR failed: %s", exc)
                        if self.on_error:
                            self.on_error("我刚才没听清，可以再说一遍吗？")
                    speaking = False
                    audio = []
                    prebuffer.clear()
                    voiced_run = speech_voiced = silence_run = 0


class Speaker:
    """Three selectable voices: Miku / Luo Tianyi (RVC) and Maohe (Edge), with SAPI fallback."""

    def __init__(self, cfg: dict, on_speaking=None, output_device=None, cache_dir: Path | None = None):
        tcfg = cfg.get("tts", {})
        self.cfg = cfg
        self.engine = tcfg.get("engine", "edge")
        self.voice = tcfg.get("voice", "zh-CN-XiaoyiNeural")
        self.rate = tcfg.get("rate", "+0%")
        self.pitch = tcfg.get("pitch", "+0Hz")
        self.volume = tcfg.get("volume", "+0%")
        self.max_chars = int(tcfg.get("max_chars", 180))
        self.fallback_sapi = bool(tcfg.get("fallback_sapi", True))
        guard_cfg = tcfg.get("volume_guard") or {}
        self.volume_guard = OutputVolumeGuard(
            output_device=(cfg.get("tts_output_device") if output_device is None else output_device),
            enabled=bool(guard_cfg.get("enabled", True)),
            min_level=float(guard_cfg.get("min_level", 0.45)),
        )
        self.on_speaking = on_speaking
        self.output_device = cfg.get("tts_output_device") if output_device is None else output_device
        self.cache_dir = cache_dir or (CACHE / "tts")
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.ffmpeg = self._find_ffmpeg()
        self._synth_lock = threading.Lock()
        self._speaking = False
        # A user can interrupt playback while speak() is waiting on audio.  Each
        # utterance owns its own event so a late click cannot cancel the next one.
        self._speak_state_lock = threading.Lock()
        self._stop_event: threading.Event | None = None
        self.was_interrupted = False
        self.last_engine: str | None = None
        self.last_error: str | None = None

        # Delivery pacing: keep the voice's rhythm but shorten long TTS silences.
        # Every value is optional; configs without a pacing block get these defaults.
        pcfg = tcfg.get("pacing") if isinstance(tcfg.get("pacing"), dict) else {}

        def _pacing_int(key: str, default: int) -> int:
            try:
                value = int(pcfg.get(key, default))
            except (TypeError, ValueError):
                value = default
            return max(0, min(2000, value))

        try:
            pause_threshold = float(pcfg.get("threshold", 0.03))
        except (TypeError, ValueError):
            pause_threshold = 0.03
        self.pacing = {
            "enabled": bool(pcfg.get("enabled", True)),
            "max_pause_ms": _pacing_int("max_pause_ms", 240),
            "lead_ms": _pacing_int("lead_ms", 90),
            "tail_ms": _pacing_int("tail_ms", 180),
            "threshold": max(0.001, min(0.5, pause_threshold)),
        }

        # ---- voice configurations -------------------------------------------------
        tts = cfg.setdefault("tts", {})
        # RVC voices. Any legacy kurisu_sovits entry is ignored; Maohe is configured below.
        self.voice_cfgs: dict[str, dict] = {"miku": dict(tts.get("miku_rvc") or {})}
        # Luo Tianyi reuses the RVC runtime settings of Miku and only overrides model/pitch.
        luo = dict(self.voice_cfgs["miku"])
        luo.pop("enabled", None)
        luo.pop("pth", None)
        luo.pop("index", None)
        luo.update(tts.get("luotianyi_rvc") or {})
        luo.setdefault("model", "luotianyi")
        luo.setdefault("models_dir", str(ROOT / "models" / "luotianyi_rvc"))
        luo.setdefault("pitch", 4)
        self.voice_cfgs["luotianyi"] = luo
        # Maohe is an Edge-only voice: no RVC model or GPU worker is needed.
        # Keep its own recommended delivery settings so the other voices are untouched.
        maohe = {
            "voice": "zh-CN-YunxiNeural",
            "rate": "-8%",
            "pitch": "-3Hz",
            "volume": "+0%",
        }
        maohe.update(tts.get("maohe_edge") or {})
        self.edge_cfgs: dict[str, dict] = {"maohe": maohe}

        # Removed/unknown active_voice values fall back to the default Miku voice.
        chosen = normalize_persona(cfg.get("active_voice")) or DEFAULT_PERSONA
        self.persona = chosen
        self.miku: MikuVoiceConverter | None = None
        self.miku_enabled = False
        self.miku_cfg = self.voice_cfgs["miku"]
        self._install(self.persona, announce=False)

    # ---- converter bookkeeping -------------------------------------------------
    def _new_converter(self, persona: str) -> MikuVoiceConverter:
        return MikuVoiceConverter(self.voice_cfgs[persona], logger=logging.getLogger("kurisu.miku"))

    def _edge_params(self, persona: str | None = None) -> tuple[str, str, str, str]:
        """Return the Edge voice, rate, pitch and volume for the active persona."""
        persona = persona or self.persona
        cfg = self.edge_cfgs.get(persona)
        if cfg:
            return (
                str(cfg.get("voice", self.voice)),
                str(cfg.get("rate", self.rate)),
                str(cfg.get("pitch", self.pitch)),
                str(cfg.get("volume", self.volume)),
            )
        return self.voice, self.rate, self.pitch, self.volume

    def _install(self, persona: str, announce: bool = True) -> tuple[bool, str]:
        """Create the RVC converter for persona (the heavy model still loads lazily)."""
        if persona not in self.voice_cfgs:
            self._close_converters()
            self.miku = None
            self.miku_enabled = False
            self.miku_cfg = {}
            self.persona = persona
            self.last_error = None
            if announce:
                log.info("Voice switched to %s (%s, Edge voice only)", persona_label(persona), persona)
            return True, "edge"
        cfg = self.voice_cfgs[persona]
        candidate = self._new_converter(persona)
        ok, why = candidate.available()
        if not ok:
            self.last_error = f"{persona} unavailable: {why}"
            log.warning("Voice %s unavailable, will use Edge/SAPI voice: %s", persona, why)
        self.miku = candidate
        self.miku_enabled = True
        self.miku_cfg = cfg
        cfg["enabled"] = True
        self.persona = persona
        if announce:
            log.info("Voice switched to %s (%s)", persona_label(persona), persona)
        return ok, why

    def _close_converters(self) -> None:
        old = self.miku
        self.miku = None
        self.miku_enabled = False
        if old is not None:
            try:
                old.close()
            except Exception:
                pass

    def voice_preset(self) -> str:
        return self.persona

    def set_voice(self, preset: str) -> tuple[bool, str]:
        """Switch voice live. Returns (ok, label-or-reason). Never raises for a bad preset."""
        persona = normalize_persona(preset)
        if persona is None:
            return False, "这个声音已经停用或不存在"
        with self._synth_lock:
            if persona == self.persona:
                if persona not in self.voice_cfgs:
                    return True, persona_label(persona)
                if self.miku is not None and self.miku.is_alive():
                    return True, persona_label(persona)
            # Edge-only personas do not load a GPU model. Verify the preset,
            # release any RVC worker, then make the lightweight switch.
            if persona not in self.voice_cfgs:
                candidate_cfg = self.edge_cfgs.get(persona)
                if not candidate_cfg or not str(candidate_cfg.get("voice") or "").strip():
                    self.last_error = f"{persona} unavailable: no Edge voice configured"
                    return False, "这个声音缺少可用的语音配置"
                self._close_converters()
                self.miku = None
                self.miku_enabled = False
                self.miku_cfg = {}
                self.persona = persona
                self.last_error = None
                self.cfg["active_voice"] = persona
                tts = self.cfg.setdefault("tts", {})
                tts["maohe_edge"] = candidate_cfg
                log.info("Voice switched to %s (%s, Edge voice only)", persona_label(persona), persona)
                return True, persona_label(persona)
            # Verify the new assets before touching the voice that is currently working.
            candidate = self._new_converter(persona)
            ok, why = candidate.available()
            if not ok:
                self.last_error = f"{persona} unavailable: {why}"
                try:
                    candidate.close()
                except Exception:
                    pass
                return False, why
            # Only one heavy TTS converter may hold the 8 GB GPU: close the old one first.
            self._close_converters()
            candidate_cfg = self.voice_cfgs[persona]
            candidate_cfg["enabled"] = True
            self.miku = candidate
            self.miku_enabled = True
            self.miku_cfg = candidate_cfg
            self.persona = persona
            self.last_error = None
            self.cfg["active_voice"] = persona
            tts = self.cfg.setdefault("tts", {})
            tts["miku_rvc"] = self.voice_cfgs["miku"]
            tts["luotianyi_rvc"] = self.voice_cfgs["luotianyi"]
            log.info("Voice switched to %s (%s)", persona_label(persona), persona)
            return True, persona_label(persona)

    def _apply_pacing(self, wav_path: Path) -> bool:
        """Rewrite a 16-bit wav in place with shortened long pauses.

        Never raises: if an unusual audio file cannot be processed, the original
        audio is kept so the reply is still spoken.
        """
        if not self.pacing["enabled"]:
            return False
        tmp = wav_path.with_name(wav_path.stem + ".pace.tmp.wav")
        try:
            with wave.open(str(wav_path), "rb") as wf:
                channels = wf.getnchannels()
                width = wf.getsampwidth()
                sr = wf.getframerate()
                raw = wf.readframes(wf.getnframes())
            if width != 2 or sr <= 0 or not raw:
                return False
            data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
            if channels > 1:
                data = data.reshape(-1, channels).mean(axis=1)
            paced = tighten_pauses(
                data, sr,
                max_pause_ms=self.pacing["max_pause_ms"],
                lead_ms=self.pacing["lead_ms"],
                tail_ms=self.pacing["tail_ms"],
                threshold=self.pacing["threshold"],
            )
            if paced.size >= data.size:
                return False
            pcm = np.clip(np.round(paced * 32768.0), -32768, 32767).astype("<i2")
            with wave.open(str(tmp), "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(sr)
                out.writeframes(pcm.tobytes())
            tmp.replace(wav_path)
            return True
        except Exception as exc:
            log.debug("Audio pacing skipped (%s): %s", type(exc).__name__, exc)
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return False

    def _cache_paths(self, text: str) -> tuple[Path, Path]:
        """Cache key must include the persona and its RVC voice parameters."""
        voice, rate, pitch, volume = self._edge_params()
        parts = [self.engine, voice, rate, pitch, volume, "persona", self.persona]
        mc = self.voice_cfgs.get(self.persona)
        if mc is not None:
            parts += ["rvc", mc.get("model", "mellow"), mc.get("pitch", 8), mc.get("index_rate", 0.6), mc.get("protect", 0.33), mc.get("rms_mix_rate", 1.0), mc.get("filter_radius", 3), mc.get("f0method", "rmvpe"), mc.get("resample_sr", 0)]
        else:
            parts.append("edge-only")
        pacing = self.pacing
        if pacing["enabled"]:
            parts += ["pacing", pacing["max_pause_ms"], pacing["lead_ms"], pacing["tail_ms"], f"{pacing['threshold']:.4f}"]
        else:
            parts.append("pacing-off")
        parts.append(text)
        key = "|".join(str(x) for x in parts)
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()[:24]
        return self.cache_dir / f"{digest}.wav", self.cache_dir / f"{digest}.mp3"

    def synthesize(self, text: str) -> Path:
        """Return a cached/created mono 16-bit wav for the given text. Raises on failure."""
        text = self._clean_for_speech(text)
        if not text:
            raise ValueError("empty speech text")
        wav_path, mp3_path = self._cache_paths(text)
        with self._synth_lock:
            if wav_path.exists() and wav_path.stat().st_size > 100:
                self.last_engine = f"{self.persona}-cache"
                return wav_path
            if self.engine == "edge":
                try:
                    import edge_tts
                    voice, rate, pitch, volume = self._edge_params()

                    async def _make():
                        comm = edge_tts.Communicate(text, voice, rate=rate, pitch=pitch, volume=volume)
                        await comm.save(str(mp3_path))

                    asyncio.run(asyncio.wait_for(_make(), timeout=14))
                    if not mp3_path.exists() or mp3_path.stat().st_size < 500:
                        raise RuntimeError("empty edge-tts audio")
                    if not self.ffmpeg:
                        raise RuntimeError("ffmpeg not found")
                    # Keep a .wav extension so ffmpeg can infer the output muxer.
                    tmp = wav_path.with_suffix(".tmp.wav")
                    proc = subprocess.run(
                        [self.ffmpeg, "-y", "-loglevel", "error", "-i", str(mp3_path), "-ar", "24000", "-ac", "1", "-sample_fmt", "s16", "-f", "wav", str(tmp)],
                        capture_output=True, timeout=20, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                    )
                    if proc.returncode != 0 or not tmp.exists() or tmp.stat().st_size < 100:
                        raise RuntimeError("ffmpeg decode failed")
                    edge_wav = wav_path.with_name(wav_path.stem + ".edge.wav")
                    tmp.replace(edge_wav)
                    try:
                        mp3_path.unlink()
                    except OSError:
                        pass
                    if self.persona in self.voice_cfgs and self.miku_enabled and self.miku is not None:
                        try:
                            self.miku.convert(edge_wav, wav_path)
                            self.last_engine = f"{self.persona}-rvc"
                            self.last_error = None
                        except Exception as exc:
                            # Never leave the assistant mute: keep the original Edge voice as fallback.
                            self.last_error = f"rvc: {type(exc).__name__}: {exc}"
                            log.warning("RVC voice conversion failed, falling back to Edge voice: %s", self.last_error)
                            shutil.copyfile(edge_wav, wav_path)
                            self.last_engine = "edge-fallback"
                    else:
                        edge_wav.replace(wav_path)
                        self.last_engine = "edge"
                        self.last_error = None
                    # Apply pacing after the final voice (RVC or plain Edge) is ready.
                    self._apply_pacing(wav_path)
                    self._prune_cache()
                    return wav_path
                except Exception as exc:
                    self.last_error = f"edge: {type(exc).__name__}: {exc}"
                    log.warning("Edge TTS failed, will use SAPI fallback: %s", self.last_error)
                    try:
                        mp3_path.unlink()
                    except OSError:
                        pass
            elif self.engine != "sapi":
                self.last_error = "unknown tts engine"
            if not self.fallback_sapi:
                raise RuntimeError(self.last_error or "TTS unavailable")
            raise SapiFallback(self._clean_for_speech(text))

    @property
    def is_speaking(self) -> bool:
        return self._speaking

    @staticmethod
    def _find_ffmpeg() -> str | None:
        found = shutil.which("ffmpeg")
        if found:
            return found
        local = Path(os.environ.get("LOCALAPPDATA", ""))
        base = local / "Microsoft" / "WinGet" / "Packages"
        if base.exists():
            for p in base.glob("yt-dlp.FFmpeg*/**/ffmpeg.exe"):
                return str(p)
        return None

    def _clean_for_speech(self, text: str) -> str:
        text = (text or "").strip()
        text = re.sub(r"```.*?```", "", text, flags=re.S)
        text = re.sub(r"`([^`]*)`", r"\1", text)
        text = text.replace("**", "").replace("__", "").replace("###", "").replace("##", "").replace("#", "")
        text = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text)
        text = re.sub(r"https?://\S+", "网页链接", text)
        text = re.sub(r"[\U0001F300-\U0001FAFF\u2600-\u27BF]", "", text)
        text = re.sub(r"\s+", " ", text).strip()
        if len(text) > self.max_chars:
            cut = text[: self.max_chars]
            m = list(re.finditer(r"[。！？!?；;，,]", cut))
            if m and m[-1].start() >= self.max_chars * 0.55:
                cut = cut[: m[-1].end()]
            text = cut.rstrip("，,、；;：: ") + "。"
        return text

    def _prune_cache(self) -> None:
        try:
            files = sorted(self.cache_dir.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[140:]:
                old.unlink(missing_ok=True)
        except OSError:
            pass

    def _sapi_speak(self, text: str, stop_event: threading.Event | None = None) -> bool:
        """Speak through Windows SAPI asynchronously so stop() can silence it.

        Returns True when the utterance finished, False when it was interrupted.
        """
        import pythoncom
        import win32com.client
        pythoncom.CoInitialize()
        try:
            voice = win32com.client.Dispatch("SAPI.SpVoice")
            try:
                voices = voice.GetVoices()
                chosen = None
                for i in range(voices.Count):
                    tok = voices.Item(i)
                    desc = str(tok.GetDescription())
                    if any(k in desc.lower() for k in ("chinese", "中文", "huihui", "yaoyao", "kangkang", "xiaoxiao", "xiaoyi")):
                        chosen = tok
                        break
                if chosen is not None:
                    voice.Voice = chosen
            except Exception:
                pass
            # SVSFlagsAsync: return immediately, then poll so a stop request is
            # noticed while SAPI is still speaking.  SVSFPurgeBeforeSpeak (3)
            # flushes the current utterance.
            voice.Speak(text, 1)
            while True:
                if stop_event is not None and stop_event.is_set():
                    voice.Speak("", 3)
                    try:
                        voice.WaitUntilDone(500)
                    except Exception:
                        pass
                    return False
                if voice.WaitUntilDone(50):
                    break
            self.last_engine = "sapi"
            return True
        finally:
            pythoncom.CoUninitialize()

    def stop(self) -> bool:
        """Ask the current speech to stop now without waiting for it to end.

        Safe to call from the UI thread while speak() runs in the controller
        thread.  Returns True when there was an active utterance to interrupt.
        """
        with self._speak_state_lock:
            event = self._stop_event
            if event is None or not self._speaking:
                return False
            self.was_interrupted = True
            event.set()
            return True

    def speak(self, text: str) -> bool:
        text = self._clean_for_speech(text)
        if not text:
            return False
        stop_event = threading.Event()
        with self._speak_state_lock:
            self._stop_event = stop_event
            self.was_interrupted = False
            self._speaking = True
        if self.on_speaking:
            try:
                self.on_speaking(True)
            except Exception:
                pass
        ok = False
        try:
            with self.volume_guard:
                try:
                    wav_path = self.synthesize(text)
                    if stop_event.is_set():
                        self.was_interrupted = True
                        return False
                    with wave.open(str(wav_path), "rb") as wf:
                        sr = wf.getframerate()
                        channels = wf.getnchannels()
                        raw = wf.readframes(wf.getnframes())
                    data = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
                    if channels > 1:
                        data = data.reshape(-1, channels).mean(axis=1)
                    sd.play(data, sr, device=self.output_device, blocking=False)
                    # Poll instead of sd.wait(): stream.abort() is owned by this
                    # same thread, and a stop click unblocks the wait in ~20 ms.
                    stream = sd.get_stream()
                    try:
                        while True:
                            if stop_event.is_set():
                                try:
                                    stream.abort(ignore_errors=True)
                                except Exception:
                                    pass
                                self.was_interrupted = True
                                ok = False
                                break
                            try:
                                active = bool(stream.active)
                            except Exception:
                                active = False
                            if not active:
                                ok = True
                                break
                            stop_event.wait(0.02)
                    finally:
                        try:
                            stream.close(ignore_errors=True)
                        except Exception:
                            pass
                except SapiFallback as fallback:
                    if stop_event.is_set():
                        self.was_interrupted = True
                        ok = False
                    else:
                        ok = self._sapi_speak(fallback.text, stop_event)
                        if not ok:
                            self.was_interrupted = True
                except Exception as exc:
                    if stop_event.is_set():
                        # Interrupted: do not log a playback failure or start SAPI.
                        self.was_interrupted = True
                        ok = False
                    else:
                        self.last_error = f"{type(exc).__name__}: {exc}"
                        log.error("TTS playback failed: %s", self.last_error)
                        if self.fallback_sapi:
                            try:
                                ok = self._sapi_speak(text, stop_event)
                                if not ok:
                                    self.was_interrupted = True
                            except Exception as exc2:
                                log.error("SAPI fallback also failed: %s", type(exc2).__name__)
        finally:
            with self._speak_state_lock:
                if self._stop_event is stop_event:
                    self._stop_event = None
                self._speaking = False
            if self.on_speaking:
                try:
                    self.on_speaking(False)
                except Exception:
                    pass
        return ok

    def warmup(self, texts: list[str] | None = None) -> None:
        for t in texts or ["我在，请说。"]:
            try:
                self.synthesize(t)
            except Exception:
                pass
        # Cached greetings above return before touching the voice model. Start the
        # active worker explicitly so the first new sentence does not pay the load cost.
        persona = getattr(self, "persona", None)
        # A missing persona belongs to lightweight legacy test doubles; real Speakers
        # always set it. Edge-only Maohe has no RVC worker to warm.
        uses_rvc = persona is None or persona in getattr(self, "voice_cfgs", {})
        if uses_rvc and getattr(self, "miku_enabled", False) and getattr(self, "miku", None) is not None:
            try:
                self.miku.ensure_started()
            except Exception as exc:
                self.last_error = f"rvc warmup: {type(exc).__name__}: {exc}"
                log.warning("RVC voice worker warmup failed, will retry on first use: %s", self.last_error)

    def close(self) -> None:
        try:
            self.stop()
        except Exception:
            pass
        self._close_converters()


class SapiFallback(Exception):
    """Raised when only the native Windows SAPI voice can be used."""

    def __init__(self, text: str):
        super().__init__(text)
        self.text = text
