# -*- coding: utf-8 -*-
"""Anti-aliased PCM16 resampling for the DictaScript microphone pipeline (r23).

Recording is captured at the microphone's native rate (WASAPI usually 48 kHz).
The entire clip is resampled once after stop (never real-time in the capture
loop): 48k -> 16k uses a windowed-sinc low-pass FIR + 3:1 decimation; other
rates use an FFT band-limited resampler (no scipy dependency).  This replaces
the old linear np.interp conversion that aliased high frequencies into the
speech band on real microphones.
"""
from __future__ import annotations

import math
import os
import wave
from functools import lru_cache
from typing import Any

import numpy as np

TARGET_RATE = 16000
MAX_WAV_BYTES = 40 * 1024 * 1024
MAX_WAV_SECONDS = 60


def validate_wav(w: wave.Wave_read) -> tuple[int, int, int]:
    """Bound the decoded sample count before reading PCM or allocating an FFT."""
    channels, rate, frames = w.getnchannels(), w.getframerate(), w.getnframes()
    if (w.getcomptype() != 'NONE' or w.getsampwidth() != 2 or channels not in (1, 2)
            or not 8000 <= rate <= 192000):
        raise ValueError('仅支持 8–192 kHz、单/双声道的 16 位 PCM WAV。')
    if not 0 < frames <= rate * MAX_WAV_SECONDS or frames * channels * 2 > MAX_WAV_BYTES:
        raise ValueError('语音指令不能为空、超过 60 秒或超过 40 MiB。')
    return channels, rate, frames


def _to_float(pcm: bytes) -> np.ndarray:
    raw = bytes(pcm or b"")
    if len(raw) % 2:
        raw = raw[:-1]
    if not raw:
        return np.zeros((0,), dtype=np.float64)
    return np.frombuffer(raw, dtype="<i2").astype(np.float64) / 32768.0


def _to_pcm16(x: np.ndarray) -> bytes:
    y = np.clip(np.asarray(x, dtype=np.float64), -1.0, 1.0)
    return (y * 32767.0).round().astype("<i2").tobytes()


def design_lowpass(numtaps: int = 127, cutoff: float = 0.15) -> np.ndarray:
    """Hamming-windowed sinc low-pass. cutoff is fraction of source sample rate."""
    n = int(numtaps) | 1
    k = np.arange(n, dtype=np.float64) - (n - 1) / 2.0
    h = 2.0 * cutoff * np.sinc(2.0 * cutoff * k)
    h *= np.hamming(n)
    s = float(h.sum())
    if s:
        h /= s
    return h


@lru_cache(maxsize=1)
def _filter_48k() -> np.ndarray:
    h = design_lowpass(127, 0.15)  # 0.15*48000 = 7200 Hz
    h.setflags(write=False)
    return h


def _decimate_3(x: np.ndarray) -> np.ndarray:
    """48k -> 16k: anti-alias low-pass (cutoff ~7.2 kHz) then take every 3rd sample."""
    if len(x) == 0:
        return x
    h = _filter_48k()
    y = np.convolve(x, h, mode="same")
    return y[::3]


def _fft_resample(x: np.ndarray, src_rate: int, dst_rate: int) -> np.ndarray:
    """Band-limited FFT resample; used for non-integer ratios such as 44.1k -> 16k."""
    n = len(x)
    if n == 0:
        return x
    m = max(1, int(round(n * float(dst_rate) / float(src_rate))))
    X = np.fft.rfft(x.astype(np.float64))
    bins = m // 2 + 1
    Y = np.zeros(bins, dtype=np.complex128)
    k = min(len(X), bins)
    Y[:k] = X[:k]
    y = np.fft.irfft(Y, n=m)
    # numpy's inverse is unnormalised: compensate for the changed FFT length.
    y *= float(m) / float(n)
    return y


def _normalise_gain(x: np.ndarray) -> tuple[np.ndarray, float, float]:
    """Gentle peak normalisation for quiet speech, never amplify pure noise."""
    if len(x) == 0:
        return x, 1.0, 0.0
    peak = float(np.max(np.abs(x)))
    if peak <= 0.0:
        return x, 1.0, 0.0
    gain = 1.0
    if 0.003 <= peak < 0.12:
        gain = min(8.0, 0.45 / peak)
    y = x * gain
    if float(np.max(np.abs(y))) > 0.98:
        y = np.tanh(y)
    return y, gain, peak


def resample_pcm16_16k(pcm: bytes, src_rate: int, *, target_rate: int = TARGET_RATE,
                       normalise: bool = True) -> tuple[bytes, dict[str, Any]]:
    """Return (16-bit mono PCM bytes at target_rate, info dict)."""
    rate = int(src_rate or 0)
    if rate < 8000 or rate > 192000:
        raise ValueError(f"不支持的采样率：{src_rate}")
    x = _to_float(pcm)
    if rate == target_rate:
        y = x.copy()
    elif rate == 48000 and target_rate == 16000:
        y = _decimate_3(x)
    else:
        y = _fft_resample(x, rate, target_rate)
    gain = 1.0
    peak = float(np.max(np.abs(y))) if len(y) else 0.0
    if normalise:
        y, gain, peak = _normalise_gain(y)
    info = {
        "src_rate": rate,
        "dst_rate": int(target_rate),
        "src_samples": int(len(x)),
        "dst_samples": int(len(y)),
        "gain": round(float(gain), 3),
        "src_peak": round(float(peak), 4),
        "method": ("fir-decimate-3" if rate == 48000 and target_rate == 16000
                   else ("passthrough" if rate == target_rate else "fft-bandlimited")),
    }
    return _to_pcm16(y), info


def wav_duration(pcm16: bytes, sample_rate: int = TARGET_RATE) -> float:
    return (len(pcm16) / 2.0) / float(sample_rate or TARGET_RATE)


def read_wav_to_float16k(path: str) -> tuple[np.ndarray, dict[str, Any]]:
    """Check and decode the same handle; reject truncated or oversized speech."""
    with open(path, 'rb') as source:
        if os.fstat(source.fileno()).st_size > MAX_WAV_BYTES:
            raise ValueError('语音文件超过 40 MiB。')
        with wave.open(source, 'rb') as w:
            ch, sr, frames = validate_wav(w)
            raw = w.readframes(frames)
    if len(raw) != frames * ch * 2:
        raise ValueError('语音文件不完整，请重新录制。')
    a = _to_float(raw)
    if ch > 1:
        a = a.reshape(-1, ch).mean(axis=1)
    if sr != 16000:
        a = (_decimate_3(a) if sr == 48000 else _fft_resample(a, sr, 16000))
    return a.astype(np.float32), {"rate": sr, "channels": ch, "samples": len(a)}
