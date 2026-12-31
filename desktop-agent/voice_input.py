#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""Microphone capture for the desktop agent — 16 kHz mono WAV with silence endpointing.

The WebView2 UI calls this to record a short 16 kHz / mono / 16-bit WAV clip.
Recording is local; the WAV is then transcribed by the configured voice route
(local SenseVoice / SAPI by default, or an explicitly selected cloud/loopback
endpoint) and the text is sent through the normal instruction router.

Capture uses sounddevice's low-latency PortAudio stream (bundled in the voice
exe).  Silero watches 32 ms frames, with a 30 ms WebRTC fallback. After speech
starts a silent gap ends the recording; manual click / hotkey / Esc still
work.  A separate thread owns the stream and WAV write; all state is behind a
lock because pywebview calls JS-API methods on worker threads.
"""
from __future__ import annotations

import ctypes
import sys
import math
import threading
import wave
from ctypes import wintypes
from pathlib import Path

from audio_resample import MAX_WAV_SECONDS, resample_pcm16_16k

if sys.platform == "win32":
    _winmm = ctypes.WinDLL("winmm", use_last_error=True)
    _MCI_SEND = _winmm.mciSendStringW
    _MCI_SEND.argtypes = [wintypes.LPCWSTR, wintypes.LPWSTR, wintypes.UINT, wintypes.HWND]
    _MCI_SEND.restype = wintypes.UINT
    _MCI_ERR = _winmm.mciGetErrorStringW
    _MCI_ERR.argtypes = [wintypes.UINT, wintypes.LPWSTR, wintypes.UINT]
    _MCI_ERR.restype = wintypes.BOOL
else:
    _winmm = None
    _MCI_SEND = None
    _MCI_ERR = None


class VoiceRecordError(RuntimeError):
    """User-facing microphone / recording error (Chinese message)."""


def input_device_candidates(sd, preferred: str | int = "") -> list[dict]:
    """Return ordered input devices: WASAPI same-name first, native rate always.

    ``preferred`` may be a device index or a name substring.  Auto mode first
    looks for a WASAPI input with the same name as the default microphone
    (avoids the MME 44.1k -> 16k aliasing path), then falls back to the same
    device through DirectSound/MME at its NATIVE sample rate — never 16k on an
    MME device.  All returned entries carry the device's default_samplerate.
    """
    # Test doubles from older unit tests only stub InputStream. Treat them as
    # a single native-rate default device rather than touching real hardware.
    if not hasattr(sd, "query_devices"):
        return [{"index": 0, "rate": 16000, "name": "default", "hostapi": "", "is_wasapi": False}]
    try:
        devs = list(sd.query_devices())
        hosts = list(sd.query_hostapis())
    except Exception as exc:  # noqa: BLE001
        raise VoiceRecordError(f"无法读取录音设备列表：{type(exc).__name__}: {exc}") from exc

    def host_name(d: dict) -> str:
        try:
            return str((hosts[int(d.get("hostapi", 0))] or {}).get("name") or "")
        except Exception:
            return ""

    def ok(d: dict) -> bool:
        try:
            return (int(d.get("max_input_channels") or 0) > 0
                    and 8000 <= float(d.get("default_samplerate") or 0) <= 192000)
        except Exception:
            return False

    def pack(i: int, d: dict) -> dict:
        h = host_name(d)
        return {"index": int(i), "rate": int(round(float(d.get("default_samplerate") or 44100))),
                "name": str(d.get("name") or ""), "hostapi": h,
                "is_wasapi": "wasapi" in h.lower()}

    pref = str(preferred if preferred is not None else "").strip()
    indices: list[int] = []
    if pref:
        if pref.isdigit():
            i = int(pref)
            if 0 <= i < len(devs) and ok(devs[i]):
                indices = [i]
        else:
            p = pref.casefold()
            indices = [i for i, d in enumerate(devs) if ok(d) and p in str(d.get("name") or "").casefold()]
        if not indices:
            raise VoiceRecordError(f"找不到指定麦克风：{pref}")
        indices.sort(key=lambda i: (not pack(i, devs[i])["is_wasapi"], i))
        return [pack(i, devs[i]) for i in indices]

    default_idx = -1
    try:
        dd = sd.default.device
        # sounddevice.default.device is an indexable _InputOutputPair, NOT
        # a list or tuple. int(pair) used to fall through to the first mic.
        default_idx = int(dd if isinstance(dd, (int, str)) else dd[0])
    except Exception:
        default_idx = -1
    if not (0 <= default_idx < len(devs) and ok(devs[default_idx])):
        raise VoiceRecordError("没有找到可用的默认麦克风，请在设置中选择录音设备。")
    default_name = str(devs[default_idx].get("name") or "").casefold()
    same = [i for i, d in enumerate(devs) if ok(d) and str(d.get("name") or "").casefold() == default_name]
    wasapi_same = [i for i in same if pack(i, devs[i])["is_wasapi"]]
    other_same = [i for i in same if i not in wasapi_same]
    ordered: list[int] = []
    # Do not silently open an unrelated camera mic, monitor or loopback
    # input if the user's default device is unavailable.
    for i in [*wasapi_same, default_idx, *other_same]:
        if i not in ordered and ok(devs[i]):
            ordered.append(i)
    return [pack(i, devs[i]) for i in ordered[:8]]


def _mci_send(command: str) -> None:
    buf = ctypes.create_unicode_buffer(512)
    code = int(_MCI_SEND(command, buf, len(buf) - 1, 0))
    if code != 0:
        err = ctypes.create_unicode_buffer(512)
        try:
            _MCI_ERR(code, err, len(err) - 1)
        except Exception:
            pass
        detail = (err.value or buf.value or "").strip()
        raise VoiceRecordError(f"录音设备命令失败（MCI {code}）：{detail or command[:80]}")


class SpeechEndpointDetector:
    """Pure 16-bit PCM frame detector: WebRTC VAD + silence endpoint (unit-testable)."""

    def __init__(self, *, sample_rate: int = 16000, frame_ms: int = 30,
                 silence_ms: int = 800, min_speech_ms: int = 150,
                 no_speech_timeout_s: float = 8.0, max_seconds: float = 20.0,
                 is_voiced=None, adaptive: bool = False):
        self.sample_rate = int(sample_rate)
        self.frame_ms = int(frame_ms)
        self.silence_ms = max(200, int(silence_ms))
        self.adaptive = bool(adaptive)
        self.last_threshold_ms = self.silence_ms
        self.min_speech_ms = max(self.frame_ms, int(min_speech_ms))
        self.no_speech_timeout_ms = max(0, int(float(no_speech_timeout_s) * 1000))
        self.max_ms = max(self.frame_ms, int(float(max_seconds) * 1000))
        self._is_voiced_cb = is_voiced
        self._vad = None
        if is_voiced is None:
            try:
                import webrtcvad
                self._vad = webrtcvad.Vad(2)
            except Exception:
                self._vad = None
        self.speech_started = False
        self.speech_ms = 0
        self.silence_ms_seen = 0
        self.elapsed_ms = 0
        self._voiced_run_ms = 0
        self._noise_rms = 300.0

    def _voiced(self, frame: bytes) -> bool:
        if self._is_voiced_cb is not None:
            return bool(self._is_voiced_cb(frame))
        if self._vad is not None:
            try:
                return bool(self._vad.is_speech(frame, self.sample_rate))
            except Exception:
                pass
        # Fallback for dev machines without webrtcvad: adaptive noise-floor RMS
        # (a fixed threshold would stay "voiced" forever in a noisier room).
        try:
            n = len(frame) // 2
            if not n:
                return False
            s = 0
            for i in range(0, len(frame), 2):
                v = int.from_bytes(frame[i:i + 2], "little", signed=True)
                s += v * v
            rms = math.sqrt(s / n)
            threshold = max(300.0, self._noise_rms * 2.5)
            voiced = rms >= threshold
            if not voiced:
                self._noise_rms = self._noise_rms * 0.92 + rms * 0.08
            return voiced
        except Exception:
            return False

    def feed(self, frame: bytes) -> str | None:
        """Return 'endpoint' / 'max' / 'no_speech' when recording should stop."""
        self.elapsed_ms += self.frame_ms
        voiced = self._voiced(frame)
        if not self.speech_started:
            self._voiced_run_ms = (self._voiced_run_ms + self.frame_ms) if voiced else 0
            if self._voiced_run_ms >= self.min_speech_ms:
                self.speech_started = True
                self.speech_ms = self._voiced_run_ms
                self.silence_ms_seen = 0
                return None
            if self.no_speech_timeout_ms and self.elapsed_ms >= self.no_speech_timeout_ms:
                return "no_speech"
            if self.elapsed_ms >= self.max_ms:
                return "no_speech"
            return None
        # speech has started: count the trailing silent gap, reset on any voiced frame
        if voiced:
            self.silence_ms_seen = 0
            self.speech_ms += self.frame_ms
        else:
            self.silence_ms_seen += self.frame_ms
        threshold = self.silence_ms
        if self.adaptive:
            if self.speech_ms < 700:
                threshold = max(320, min(self.silence_ms,
                                          int(round(self.silence_ms * 0.70 / 10.0)) * 10))
            elif self.speech_ms >= 2000:
                threshold = max(self.silence_ms,
                                min(1500, int(round(self.silence_ms * 1.25 / 10.0)) * 10))
        self.last_threshold_ms = threshold
        if self.silence_ms_seen >= threshold:
            return "endpoint"
        if self.elapsed_ms >= self.max_ms:
            return "max"
        return None


class MicRecorder:
    """One-shot microphone recorder (sounddevice PortAudio) with automatic silence stop.

    ``auto_stop=True`` records from the click, waits for real speech, then ends
    ~``silence_ms`` after the speaker stops. Manual stop/cancel and the longest
    ``max_seconds`` cap still work. The caller's watcher can wait on
    ``recorder.auto_evt`` and then call ``stop()`` from its own thread.
    """

    def __init__(self, sample_rate: int = 16000, max_seconds: float = 20.0, *,
                 auto_stop: bool = True, silence_ms: int = 650, min_speech_ms: int = 250,
                 no_speech_timeout_s: float = 10.0, frame_ms: int = 32,
                 vad_model_path: str | None = None, input_device: str | int = "",
                 endpoint_adaptive: bool = False):
        self.sample_rate = int(sample_rate)
        self.max_seconds = float(max_seconds)
        self.auto_stop = bool(auto_stop)
        self.silence_ms = int(silence_ms)
        self.endpoint_adaptive = bool(endpoint_adaptive)
        self.min_speech_ms = int(min_speech_ms)
        self.no_speech_timeout_s = float(no_speech_timeout_s)
        self.frame_ms = int(frame_ms)
        if not 1 <= self.frame_ms <= 100:
            raise VoiceRecordError('麦克风采样帧长度无效。')
        self._vad_model_path = str(vad_model_path or "")
        self.input_device = input_device
        self._input_info: dict = {}
        self._level = 0.0
        self._phase = "idle"
        self._vad_error = ""
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._stop_evt: threading.Event | None = None
        self._done_evt: threading.Event | None = None
        self._started_evt: threading.Event | None = None
        self.auto_evt = threading.Event()
        self._auto_reason = ""
        self._cancel_requested = False
        self._error: BaseException | None = None
        self._info: dict | None = None
        self._path: Path | None = None
        self._created = False

    @property
    def recording(self) -> bool:
        with self._lock:
            return (self._thread is not None and self._thread.is_alive()
                    and self._stop_evt is not None and not self._stop_evt.is_set())

    @property
    def level(self) -> float:
        return float(self._level)

    @property
    def vad_phase(self) -> str:
        return str(self._phase)

    def _write_wav(self, path: Path, pcm: bytes) -> None:
        # A collision must never overwrite (or on cancellation delete) a
        # pre-existing recording. Clean up partial writes in _session.
        with path.open('xb') as output:
            self._created = True
            with wave.open(output, 'wb') as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(self.sample_rate)
                w.writeframes(pcm)

    def _session(self, path: Path) -> None:
        """Own the native-rate PortAudio stream; resample once at stop.

        r23: choose a WASAPI microphone at its native 48k (or 44.1k) rate and
        feed VAD 16k frames produced by the anti-aliased resampler.  The final
        WAV is a single high-quality resample of the entire raw native clip,
        never MME 16k capture and never np.interp.
        """
        if self._started_evt is None or self._stop_evt is None or self._done_evt is None:
            raise VoiceRecordError('录音会话尚未初始化。')
        auto_reason = ""
        endpoint_event = None
        vad = None
        vad_model = None
        vad_model_path = ""
        detector = None
        raw_chunks: list[bytes] = []
        native_rate = self.sample_rate
        self._level = 0.0
        self._phase = "listening" if self.auto_stop else "recording"
        try:
            import sounddevice as sd
            candidates = input_device_candidates(sd, self.input_device)
            if self.auto_stop:
                try:
                    from endpoint_vad import AutoEndpointVAD, acquire_silero_vad, release_silero_vad
                    mp = self._vad_model_path
                    if not mp:
                        from sensevoice_asr import resolve_vad_model_path
                        mp = str(resolve_vad_model_path())
                    vad_model_path = str(mp)
                    vad_model = acquire_silero_vad(vad_model_path)
                    vad = AutoEndpointVAD(
                        vad_model, silence_ms=self.silence_ms, start_ms=120,
                        min_speech_ms=self.min_speech_ms, pre_speech_pad_ms=320,
                        start_timeout_ms=int(self.no_speech_timeout_s * 1000.0),
                        max_seconds=self.max_seconds, adaptive=self.endpoint_adaptive)
                except Exception as exc:  # noqa: BLE001
                    self._vad_error = f"{type(exc).__name__}: {exc}"
                    vad = None
                    # Fallback if the Silero model is unavailable in a dev checkout.
                    detector = SpeechEndpointDetector(
                        sample_rate=self.sample_rate, frame_ms=30,
                        silence_ms=self.silence_ms, min_speech_ms=self.min_speech_ms,
                        no_speech_timeout_s=self.no_speech_timeout_s,
                        max_seconds=self.max_seconds, adaptive=self.endpoint_adaptive)

            opened = False
            last_exc: Exception | None = None
            for cand in candidates:
                if self._stop_evt.is_set():
                    break
                native_rate = int(cand["rate"])
                frame_ms = detector.frame_ms if detector else self.frame_ms
                frame_samples = max(1, int(round(native_rate * frame_ms / 1000.0)))
                remaining = int(native_rate * self.max_seconds)
                extra = None
                if cand.get("is_wasapi"):
                    try:
                        extra = sd.WasapiSettings()
                    except Exception:
                        extra = None
                try:
                    stream = sd.InputStream(device=cand["index"], samplerate=native_rate,
                                            channels=1, dtype="int16", blocksize=frame_samples,
                                            extra_settings=extra)
                    with stream:
                        opened = True
                        self._input_info = dict(cand)
                        self._stream_opened = True
                        self._started_evt.set()
                        while not self._stop_evt.is_set():
                            # Cap the whole capture (including pre-speech), not
                            # just the VAD's voiced buffer. Never submit audio
                            # with missing frames as a complete instruction.
                            count = min(frame_samples, remaining)
                            data, overflowed = stream.read(count)
                            raw = data.tobytes() if hasattr(data, "tobytes") else bytes(data)
                            if overflowed or len(raw) < 2 * count:
                                raise VoiceRecordError('录音不完整，未发送指令。请检查麦克风并重试。')
                            raw = raw[:2 * count]
                            raw_chunks.append(raw)
                            remaining -= count
                            if not remaining:
                                # No partial final frame goes into a fixed-size
                                # VAD. Its evidence up to now must be sufficient.
                                enough = (bool(vad.flush()) if vad is not None else
                                          detector.speech_started if detector else True)
                                auto_reason = 'max' if enough else 'no_speech'
                                break
                            vad_pcm, _ri = resample_pcm16_16k(raw, native_rate, normalise=False)
                            if not vad_pcm:
                                raise VoiceRecordError('录音转换失败，未发送指令。')
                            if vad is not None:
                                evs = vad.feed(vad_pcm)
                                self._level = float(vad.level)
                                self._phase = vad.phase
                                done = False
                                for ev in evs:
                                    et = ev.get("type")
                                    if et == "start":
                                        self._phase = "speaking"
                                    elif et == "end":
                                        auto_reason = "endpoint" if ev.get("reason") == "silence" else "max"
                                        endpoint_event = ev
                                        self._phase = "finishing"
                                        done = True
                                    elif et == "timeout":
                                        auto_reason = "no_speech"
                                        self._phase = "finishing"
                                        done = True
                                if done:
                                    break
                            else:
                                # Manual recording has no endpoint detector but still
                                # needs the same real input-level feedback as auto.
                                try:
                                    import numpy as _np
                                    arr = _np.frombuffer(vad_pcm, dtype="<i2").astype(_np.float32)
                                    rms = float(_np.sqrt(_np.mean(arr * arr))) / 32768.0 if len(arr) else 0.0
                                    self._level = max(0.0, min(1.0, rms * 4.0))
                                except Exception:
                                    pass
                                ev = detector.feed(vad_pcm) if detector is not None else None
                                if ev:
                                    auto_reason = ev
                                    endpoint_event = {
                                        "reason": ev,
                                        "silence_ms_seen": round(detector.silence_ms_seen),
                                        "threshold_ms": int(detector.last_threshold_ms),
                                    }
                                    self._phase = "finishing"
                                    break
                                if detector is not None and detector.speech_started:
                                    self._phase = "silence_wait" if detector.silence_ms_seen else "speaking"
                    break
                except Exception as exc:  # try next native-rate device on open failure
                    last_exc = exc
                    if opened:
                        raise
                    continue
            if not opened:
                detail = f"{type(last_exc).__name__}: {str(last_exc)[:160]}" if last_exc else "没有可用输入设备"
                raise VoiceRecordError(f"无法打开麦克风：{detail}")
            if self._cancel_requested:
                return
            if auto_reason == "no_speech":
                self._auto_reason = auto_reason
                raise VoiceRecordError("没有听到说话声或说话太短，已自动取消（没有发送指令）。请点击麦克风后再说一次")
            if detector is not None and not detector.speech_started:
                raise VoiceRecordError('没有听到说话声或说话太短，已取消（没有发送指令）。')
            if vad is not None and auto_reason not in ("endpoint", "max"):
                # Manual stop: flush validates that real speech was captured.
                evs = vad.flush()
                if not (evs and evs[0].get("type") == "end" and evs[0].get("pcm")):
                    raise VoiceRecordError("没有听到说话声或说话太短，已取消（没有发送指令）。请点击麦克风后再说一次")
            raw_pcm = b"".join(raw_chunks)
            if not raw_pcm:
                raise VoiceRecordError("没有录到音频，请再点击麦克风说一次")
            pcm, rinfo = resample_pcm16_16k(raw_pcm, native_rate, normalise=True)
            duration = len(pcm) / float(2 * self.sample_rate)
            if duration < 0.25:
                raise VoiceRecordError("录音太短，请再点击麦克风说一次")
            if duration > self.max_seconds + 1 / self.sample_rate:
                raise VoiceRecordError(f"录音超过最长 {self.max_seconds:.0f} 秒，已丢弃")
            if not pcm.strip(b'\0'):
                # A muted input can return digital silence in manual mode.
                # Some recognizers generate words even for all-zero samples.
                raise VoiceRecordError('没有听到说话声，已取消（没有发送指令）。请检查麦克风是否静音。')
            if self._cancel_requested:
                return
            self._write_wav(path, pcm)
            if not path.is_file():
                raise VoiceRecordError("录音没有保存成功（未找到 WAV 文件）")
            self._auto_reason = auto_reason
            stop_reason = ("endpoint" if auto_reason == "endpoint"
                           else "max" if auto_reason == "max" else "manual")
            detection_path = ("silero" if vad is not None else "fallback" if detector is not None
                              else "none")
            endpoint_diag = {"stop_reason": stop_reason}
            if detection_path != "none":
                endpoint_diag["detection_path"] = detection_path
            if stop_reason == "endpoint" and isinstance(endpoint_event, dict):
                try:
                    threshold_ms = int(round(float(endpoint_event.get("threshold_ms"))))
                    tail_ms = int(round(float(endpoint_event.get("silence_ms_seen"))))
                except (TypeError, ValueError):
                    threshold_ms = tail_ms = None
                if threshold_ms is not None and threshold_ms > 0:
                    endpoint_diag["threshold_ms"] = threshold_ms
                    endpoint_diag["adaptive"] = bool(self.endpoint_adaptive)
                if tail_ms is not None and tail_ms >= 0:
                    endpoint_diag["tail_silence_ms"] = tail_ms
            self._info = {"path": str(path), "duration_sec": round(duration, 2),
                          "max_seconds": round(self.max_seconds, 2),
                          "bytes": path.stat().st_size,
                          "auto_stop": auto_reason in ("endpoint", "max"),
                          "truncated": auto_reason == 'max',
                          "vad_fallback": bool(self._vad_error),
                          "input_device": self._input_info.get("name", ""),
                          "input_device_index": self._input_info.get("index"),
                          "input_hostapi": self._input_info.get("hostapi", ""),
                          "input_rate": native_rate, "output_rate": self.sample_rate,
                          "resample_method": rinfo.get("method"),
                          "gain": rinfo.get("gain"),
                          "endpoint": endpoint_diag}
            self._phase = "finishing"
        except BaseException as exc:  # noqa: BLE001
            # Even on timeout/error paths (where no WAV is written) the watcher
            # must be released so the UI never stays stuck in "正在录音".
            if auto_reason:
                self._auto_reason = auto_reason
            self._error = exc
        finally:
            if vad_model is not None:
                try:
                    release_silero_vad(vad_model_path, vad_model)
                except Exception:
                    pass
            if self._created and (self._cancel_requested or self._error is not None):
                try:
                    path.unlink()
                except Exception:
                    pass
            self._phase = "idle"
            self._started_evt.set()
            self._done_evt.set()
            if self._auto_reason:
                self.auto_evt.set()

    def start(self, wav_path: str | Path) -> Path:
        """Open the default microphone and start recording to ``wav_path``."""
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                raise VoiceRecordError("已经在录音了")
            if self.sample_rate != 16000 or not .25 <= self.max_seconds <= MAX_WAV_SECONDS:
                raise VoiceRecordError('录音仅支持 16 kHz 输出，时长须为 0.25 至 60 秒。')
            p = Path(wav_path)
            p.parent.mkdir(parents=True, exist_ok=True)
            if p.exists():
                raise VoiceRecordError('录音文件已存在，未覆盖。请重新录音。')
            self._path = p
            self._created = False
            self._vad_error = ''
            self._error = None
            self._info = None
            self._auto_reason = ""
            self.auto_evt = threading.Event()
            self._cancel_requested = False
            self._stop_evt = threading.Event()
            self._done_evt = threading.Event()
            self._started_evt = threading.Event()
            self._stream_opened = False
            self._thread = threading.Thread(target=self._session, args=(p,),
                                             name="desktop-voice-recorder", daemon=True)
            self._thread.start()
            started_evt = self._started_evt
            thread = self._thread
        if not started_evt.wait(8.0):
            self.cancel()
            raise VoiceRecordError("打开麦克风超时，请检查系统录音设备")
        # When a very short recording has already ended, stop()/auto-watch
        # owns its result. Only an actual device-open failure belongs here.
        if not self._stream_opened:
            with self._lock:
                if self._thread is thread:
                    self._thread = None
            raise VoiceRecordError(str(self._error or '未能打开麦克风。'))
        return p

    def stop(self) -> dict:
        """Stop, save and close; returns {path, duration_sec, bytes}."""
        with self._lock:
            thread, stop_evt, done_evt = self._thread, self._stop_evt, self._done_evt
        if thread is None or stop_evt is None or done_evt is None:
            raise VoiceRecordError("当前没有在录音")
        stop_evt.set()
        if not done_evt.wait(10.0):
            self.cancel()
            raise VoiceRecordError("停止录音超时")
        thread.join(timeout=1.0)
        with self._lock:
            if self._thread is not thread or self._cancel_requested:
                raise VoiceRecordError('已取消录音。')
            err, info = self._error, self._info
            self._thread = None
            self._path = None
        if err is not None:
            raise VoiceRecordError(str(err))
        if not info:
            raise VoiceRecordError("录音没有保存成功")
        return dict(info)

    def cancel(self) -> None:
        """Stop and throw away the current recording."""
        with self._lock:
            thread, stop_evt, done_evt = self._thread, self._stop_evt, self._done_evt
            self._cancel_requested = True
            path = self._path
        if thread is None or stop_evt is None or done_evt is None:
            return
        stop_evt.set()
        # Cancellation can run on the emergency lane while holding a UI lock.
        # Do not block it for 6 seconds on a stalled driver. The owning worker
        # also removes its own output in finally if it finishes after this call.
        done_evt.wait(.1)
        if path is not None and self._created:
            try:
                path.unlink()
            except Exception:
                pass
        with self._lock:
            if self._thread is thread and not thread.is_alive():
                self._thread = None
                self._path = None


def wav_duration(path: str | Path) -> float:
    try:
        with wave.open(str(path), "rb") as w:
            return w.getnframes() / float(w.getframerate() or 16000)
    except Exception:
        return 0.0
