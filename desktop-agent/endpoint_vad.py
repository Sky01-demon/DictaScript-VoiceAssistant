# -*- coding: utf-8 -*-
"""Silero VAD auto-endpoint state machine (pre-speech pad / short-pause tolerance).

Adapted from an earlier in-project AutoEndpointVAD prototype (2026-12-24)
which was tested with pauses: 350 ms pause does not split speech, 1200 ms does,
80 ms percussive blips are dropped, and no-speech timeout fires.  Silero VAD
works on 512-sample (32 ms) windows at 16 kHz.  Pure-stdlib audio math keeps
this independent from numpy.
"""
from __future__ import annotations

import array
import math
import threading
from pathlib import Path
from typing import Any


def create_silero_vad(model_path: str | Path):
    """Create the sherpa_onnx Silero VAD model (threshold 0.5; outer state handles timing)."""
    import sherpa_onnx
    cfg = sherpa_onnx.VadModelConfig()
    cfg.silero_vad.model = str(model_path)
    cfg.silero_vad.threshold = 0.5
    cfg.silero_vad.min_silence_duration = 0.1
    cfg.silero_vad.min_speech_duration = 0.1
    cfg.silero_vad.window_size = 512
    cfg.sample_rate = 16000
    cfg.num_threads = 1
    cfg.provider = "cpu"
    cfg.debug = False
    return sherpa_onnx.VadModel.create(cfg)


# Phase 5: creating a VadModel costs ~13 ms and native ONNX state. A model
# carries per-stream state, so one can be reset and reused after a recording
# ends. The pool keeps at most two idle models per model path and hands each
# caller an exclusive instance; callers must release it in a finally block.
# create_silero_vad remains the single construction seam (tests patch it).
_VAD_POOL: dict[str, list[Any]] = {}
_VAD_POOL_LOCK = threading.Lock()
_VAD_POOL_MAX = 2


def acquire_silero_vad(model_path: str | Path):
    """Borrow a reset Silero VAD for model_path, creating one on demand."""
    key = str(model_path)
    with _VAD_POOL_LOCK:
        bucket = _VAD_POOL.get(key)
        if bucket:
            return bucket.pop()
    return create_silero_vad(key)


def release_silero_vad(model_path: str | Path, vad_model) -> None:
    """Reset and return a borrowed Silero VAD; a failed reset discards it."""
    if vad_model is None:
        return
    try:
        vad_model.reset()
    except Exception:
        return
    key = str(model_path)
    with _VAD_POOL_LOCK:
        bucket = _VAD_POOL.setdefault(key, [])
        if len(bucket) < _VAD_POOL_MAX:
            bucket.append(vad_model)


class AutoEndpointVAD:
    """Feed 16 kHz mono int16 PCM bytes; feed() returns start/end/timeout events.

    Events:
      {"type": "start", ...}
      {"type": "end", "pcm": bytes, "reason": "silence"|"max_seconds", ...}
      {"type": "timeout", "reason": "no_speech", ...}
    """

    def __init__(self, vad_model, *, silence_ms: int = 650, start_ms: int = 120,
                 min_speech_ms: int = 250, pre_speech_pad_ms: int = 320,
                 start_timeout_ms: int = 10000, max_seconds: float = 20.0,
                 adaptive: bool = False):
        self.vad = vad_model
        self.win = int(vad_model.window_size())  # 512 samples = 32 ms @ 16 kHz
        self.win_ms = self.win / 16.0
        self.silence_ms = int(silence_ms)
        # Phase 4 natural endpoint: opt-in only. Default False keeps every
        # legacy caller and its exact fixed-threshold timing unchanged.
        self.adaptive = bool(adaptive)
        self.last_threshold_ms = self.silence_ms
        self.start_ms = int(start_ms)
        self.min_speech_ms = int(min_speech_ms)
        self.pre_windows = max(1, int(pre_speech_pad_ms / self.win_ms))
        self.start_timeout_ms = int(start_timeout_ms)
        self.max_ms = int(max_seconds * 1000)
        self.level = 0.0
        self.last_is_speech = False
        self.reset()

    def reset(self, *, keep_clock: bool = False) -> None:
        self.vad.reset()
        if not keep_clock or not hasattr(self, "t_ms"):
            self.t_ms = 0.0
        self.listen_start_ms = self.t_ms
        self.acc = array.array("h")
        self.pre: list[array.array] = []
        self.speaking = False
        self.buf = array.array("h")
        self.consec_voiced_ms = 0.0
        self.silent_ms = 0.0
        self.voiced_ms = 0.0

    def _silence_threshold(self) -> int:
        """Adaptive endpoint threshold derived from this utterance's real voiced time.

        Short commands (e.g. "打开计算器") finish sooner; long dictations keep a
        slightly longer pause tolerance so natural mid-sentence pauses do not
        split one instruction. Never shorter than 320 ms and never longer than
        max(base, 1.5 s). Returns the configured base when adaptive is off.
        """
        base = max(200, int(self.silence_ms))
        if not self.adaptive:
            return base
        voiced = float(self.voiced_ms)
        if voiced < 700:
            th = int(round(base * 0.70 / 10.0)) * 10
            return max(320, min(base, th))
        if voiced >= 2000:
            th = int(round(base * 1.25 / 10.0)) * 10
            return max(base, min(1500, th))
        return base

    def feed(self, pcm: bytes) -> list[dict[str, Any]]:
        if not pcm:
            return []
        s = array.array("h")
        s.frombytes(pcm[: len(pcm) // 2 * 2])
        self.acc.extend(s)
        events: list[dict[str, Any]] = []
        while len(self.acc) >= self.win:
            w = self.acc[: self.win]
            del self.acc[: self.win]
            self.t_ms += self.win_ms
            farr = array.array("f", (x / 32768.0 for x in w))
            is_sp = bool(self.vad.is_speech(farr))
            self.last_is_speech = is_sp
            # 0..1 level for the UI (RMS normalized, mild visual boost)
            rms = math.sqrt(sum(x * x for x in farr) / max(1, len(farr)))
            self.level = max(0.0, min(1.0, rms * 4.0))
            if not self.speaking:
                self.pre.append(w)
                if len(self.pre) > self.pre_windows:
                    self.pre.pop(0)
                if is_sp:
                    self.consec_voiced_ms += self.win_ms
                else:
                    self.consec_voiced_ms = 0.0
                if self.consec_voiced_ms >= self.start_ms:
                    self.speaking = True
                    self.buf = array.array("h")
                    for pw in self.pre:
                        self.buf.extend(pw)
                    self.silent_ms = 0.0
                    self.voiced_ms = self.consec_voiced_ms
                    events.append({"type": "start", "t_ms": round(self.t_ms, 1)})
                    self.consec_voiced_ms = 0.0
                    continue
                if self.start_timeout_ms and (self.t_ms - self.listen_start_ms) >= self.start_timeout_ms:
                    events.append({"type": "timeout", "t_ms": round(self.t_ms, 1), "reason": "no_speech"})
                    self.reset(keep_clock=True)
                    return events
            else:
                self.buf.extend(w)
                if is_sp:
                    self.silent_ms = 0.0
                    self.voiced_ms += self.win_ms
                else:
                    self.silent_ms += self.win_ms
                dur_ms = len(self.buf) / 16.0
                if dur_ms >= self.max_ms:
                    events.append({"type": "end", "pcm": self.buf.tobytes(), "reason": "max_seconds",
                                   "t_ms": round(self.t_ms, 1), "voiced_ms": round(self.voiced_ms)})
                    self.reset(keep_clock=True)
                    return events
                threshold = self._silence_threshold()
                self.last_threshold_ms = threshold
                if self.silent_ms >= threshold:
                    if self.voiced_ms >= self.min_speech_ms:
                        pcm_out = self.buf.tobytes()
                        dur = round(len(self.buf) / 16.0, 1)
                        voiced = round(self.voiced_ms)
                        sil_seen = round(self.silent_ms)
                        events.append({"type": "end", "pcm": pcm_out, "reason": "silence",
                                       "t_ms": round(self.t_ms, 1), "voiced_ms": voiced,
                                       "audio_ms": dur, "silence_ms_seen": sil_seen,
                                       "threshold_ms": threshold})
                    # Too little voiced energy: noise blip, drop it and keep listening.
                    self.speaking = False
                    self.pre = []
                    self.buf = array.array("h")
                    self.consec_voiced_ms = 0.0
                    self.silent_ms = 0.0
                    self.voiced_ms = 0.0
        return events

    def flush(self) -> list[dict[str, Any]]:
        """Manual stop: return the captured speech if enough voiced audio exists."""
        if self.speaking and self.voiced_ms >= self.min_speech_ms:
            pcm = self.buf.tobytes()
            self.reset(keep_clock=True)
            return [{"type": "end", "pcm": pcm, "reason": "manual", "t_ms": round(self.t_ms, 1)}]
        self.reset(keep_clock=True)
        return []

    @property
    def phase(self) -> str:
        if not self.speaking:
            return "listening"
        return "silence_wait" if self.silent_ms > 0 else "speaking"
