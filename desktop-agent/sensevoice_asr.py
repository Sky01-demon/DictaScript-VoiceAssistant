# -*- coding: utf-8 -*-
"""Local high-accuracy Chinese speech recognition using SenseVoice Small (int8 ONNX).

Why this exists: the referenced desktop assistants use Whisper-class local
models rather than the older Windows SAPI recognizer, whose Mandarin accuracy
is poor for free-form commands.  SenseVoice Small runs fully offline on CPU via
sherpa-onnx + ONNX Runtime; typical short Chinese commands decode in ~0.2-0.5 s
after the one-time ~2-3 s model load.  No audio ever leaves the machine.

The source project and the frozen package each contain their own
``models/sensevoice-int8``. Explicit overrides can be supplied through
voice.sensevoice_model_dir or DICTASCRIPT_SENSEVOICE_DIR.
"""
from __future__ import annotations

import os
import re
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any


class SenseVoiceAsrError(RuntimeError):
    pass


_LOCK = threading.RLock()
_RECOGNIZER: Any = None
_RECOGNIZER_KEY: tuple[str, int, bool] | None = None


def _candidate_dirs(cfg: dict[str, Any] | None = None) -> list[Path]:
    out: list[Path] = []
    if '__compiled__' in globals():
        base = resources = Path(__file__).resolve().parent
    elif getattr(sys, "frozen", False):
        base = Path(sys.executable).resolve().parent
        resources = Path(getattr(sys, "_MEIPASS", base / "_internal"))
    else:
        base = resources = Path(__file__).resolve().parents[1]

    def add(v: Any) -> None:
        if v:
            # Relative overrides follow the project/executable, never the caller's CWD.
            p = base / Path(str(v)).expanduser()
            if p not in out:
                out.append(p)

    voice = (cfg or {}).get("voice") if isinstance(cfg, dict) else {}
    if isinstance(voice, dict):
        add(voice.get("sensevoice_model_dir"))
        s = voice.get("sherpa") if isinstance(voice.get("sherpa"), dict) else {}
        add((s or {}).get("model_dir"))
    add(os.environ.get("DICTASCRIPT_SENSEVOICE_DIR"))
    add(os.environ.get("DICTASCRIPT_SHERPA_MODEL_DIR"))
    add(resources / "models" / "sensevoice-int8")
    return out


def resolve_model_dir(cfg: dict[str, Any] | None = None) -> Path:
    """Locate a directory containing model.int8.onnx and tokens.txt."""
    tried: list[str] = []
    for d in _candidate_dirs(cfg):
        tried.append(str(d))
        if (d / "model.int8.onnx").is_file() and (d / "tokens.txt").is_file():
            return d
    raise SenseVoiceAsrError(
        "未找到本机 SenseVoice 语音模型（model.int8.onnx + tokens.txt）。"
        "请使用最新语音助手包，或设置 voice.sensevoice_model_dir。"
        "已尝试：" + "；".join(tried[:4])
    )


def default_threads() -> int:
    """Logical CPUs clamped to 1..8 (Phase 5: 4 -> 8 on this 4C/8T host)."""
    return max(1, min(8, os.cpu_count() or 4))


def _check_cancelled(cfg):
    cancelled = (cfg or {}).get('_asr_cancelled')
    if callable(cancelled) and cancelled():
        raise SenseVoiceAsrError('语音识别已取消。')


@contextmanager
def _recognizer_lock(cfg):
    # The native decoder itself is not interruptible. Do not make an obsolete
    # request queue behind a cold load, or let it start another decode.
    if not callable((cfg or {}).get('_asr_cancelled')):
        with _LOCK:
            yield
        return
    while not _LOCK.acquire(timeout=.025):
        _check_cancelled(cfg)
    try:
        _check_cancelled(cfg)
        yield
    finally:
        _LOCK.release()


def _get_recognizer(cfg: dict[str, Any] | None = None):
    global _RECOGNIZER, _RECOGNIZER_KEY
    model_dir = resolve_model_dir(cfg)
    voice = (cfg or {}).get("voice") if isinstance(cfg, dict) else {}
    raw_threads = (voice or {}).get("sensevoice_threads")
    try:
        threads = int(raw_threads) if raw_threads not in (None, "", 0) else default_threads()
    except Exception:
        threads = default_threads()
    threads = max(1, min(8, threads))
    use_itn = bool((voice or {}).get("sensevoice_use_itn", True))
    key = (str(model_dir.resolve()), threads, use_itn)
    with _recognizer_lock(cfg):
        if _RECOGNIZER is not None and _RECOGNIZER_KEY == key:
            return _RECOGNIZER
        try:
            import sherpa_onnx
        except Exception as exc:  # noqa: BLE001
            raise SenseVoiceAsrError(f"sherpa-onnx 运行时不可用：{type(exc).__name__}: {exc}") from exc
        try:
            rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=str(model_dir / "model.int8.onnx"),
                tokens=str(model_dir / "tokens.txt"),
                num_threads=threads,
                language="zh",
                # r23: ITN fixes "f d e" -> "FDE" at zero extra latency.
                use_itn=use_itn,
                debug=False,
            )
        except Exception as exc:  # noqa: BLE001
            raise SenseVoiceAsrError(f"SenseVoice 模型加载失败：{type(exc).__name__}: {str(exc)[:200]}") from exc
        _RECOGNIZER = rec
        _RECOGNIZER_KEY = key
        return rec


def warmup(cfg: dict[str, Any] | None = None) -> bool:
    """Best-effort preload so the first user utterance is fast; never raises."""
    try:
        _get_recognizer(cfg)
        return True
    except Exception:
        return False


def resolve_vad_model_path(cfg: dict[str, Any] | None = None) -> Path:
    """Locate silero_vad.onnx next to the ASR model (or in the same search dirs)."""
    for d in _candidate_dirs(cfg):
        p = d / "silero_vad.onnx"
        if p.is_file():
            return p
    raise SenseVoiceAsrError("未找到 silero_vad.onnx（应与 SenseVoice 模型同目录随包提供）。")


def _load_wav_16k_mono(p: Path):
    """Read WAV via the shared anti-aliased resampler (no linear np.interp)."""
    try:
        from audio_resample import read_wav_to_float16k
        a, _info = read_wav_to_float16k(str(p))
        if len(a) == 0:
            raise SenseVoiceAsrError("语音文件为空。")
        return a.astype("float32", copy=False)
    except SenseVoiceAsrError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SenseVoiceAsrError(f"无法读取 WAV 语音文件：{type(exc).__name__}: {exc}") from exc


def normalize_sensevoice_text(text: str) -> str:
    """Trim end punctuation and conservative leading interjections; keep ITN."""
    s = str(text or "").strip()
    s = re.sub(r"[\s。.!！?？,，、;；:：]+$", "", s).strip()
    s = re.sub(r"^(?:嗯+|嗯哼|呃+|额+|啊+|哦+|噢+|唔+|哎+|唉+)[\s，,、]*", "", s).strip()
    return s


def transcribe_wav_sensevoice(wav_path: str, cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Decode one WAV file locally with SenseVoice Small; CPU-only, zero network."""
    started = time.perf_counter()
    _check_cancelled(cfg)
    p = Path(wav_path).expanduser()
    if not p.is_file():
        raise SenseVoiceAsrError(f"语音文件不存在：{p}")
    samples = _load_wav_16k_mono(p)
    # The model can return words on digital silence; never route these as
    # user instructions, even when this entry point is called from the CLI.
    if not samples.any():
        raise SenseVoiceAsrError('没有听到说话声，未发送指令。')
    _check_cancelled(cfg)
    rec = _get_recognizer(cfg)
    # Shared recognizer: stream creation, accept, decode and result must all
    # happen inside the lock (sherpa-onnx native decode is not thread-safe).
    with _recognizer_lock(cfg):
        decode_started = time.perf_counter()
        stream = rec.create_stream()
        stream.accept_waveform(16000, samples)
        _check_cancelled(cfg)
        rec.decode_stream(stream)
        _check_cancelled(cfg)
        result = stream.result
        raw_text = str(getattr(result, "text", "") or "").strip()
        lang = str(getattr(result, "lang", "") or "")
        decode_ms = round((time.perf_counter() - decode_started) * 1000)
    text = normalize_sensevoice_text(raw_text)
    if not text:
        raise SenseVoiceAsrError("没有听清语音内容，请靠近麦克风重说一遍（或改用文字输入）。")
    return {
        "text": text,
        "route": "sensevoice",
        "endpoint": "local-sensevoice",
        "model": "SenseVoiceSmall int8 (sherpa-onnx)",
        "engine": "sherpa-onnx/SenseVoiceSmall",
        "language": lang,
        "raw_text_len": len(raw_text), "use_itn": bool(((cfg or {}).get("voice") or {}).get("sensevoice_use_itn", True)),
        "elapsed_ms": round((time.perf_counter() - started) * 1000),
        "decode_ms": decode_ms,
        "audio_samples": int(len(samples)),
        "bytes": p.stat().st_size,
    }
