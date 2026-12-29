# -*- coding: utf-8 -*-
"""Offline Windows SAPI Chinese speech recognition (no network/key/quota).

Uses the built-in Windows Speech Recognizer through pywin32 COM.  Runs in a
dedicated worker thread with its own COM apartment so pywebview's thread and
the rest of the agent are not affected.  Only ``Dispatch`` is used (never
``gencache.EnsureDispatch``) so a frozen PyInstaller build never writes gen_py.
"""
from __future__ import annotations

import threading
import time
import wave
from pathlib import Path


class SapiAsrError(RuntimeError):
    pass


def transcribe_wav_sapi(wav_path: str, timeout_sec: float = 30.0) -> dict:
    p = Path(wav_path).expanduser()
    if not p.is_file():
        raise SapiAsrError(f"语音文件不存在：{p}")
    from audio_resample import MAX_WAV_BYTES, validate_wav
    size = p.stat().st_size
    if not 0 < size <= MAX_WAV_BYTES:
        raise SapiAsrError("语音文件为空或超过 40 MiB。")
    try:
        with wave.open(str(p), 'rb') as wav:
            channels, _, remaining = validate_wav(wav)
            audible = False
            while remaining:
                count = min(remaining, 16384)
                pcm = wav.readframes(count)
                if len(pcm) != count * channels * 2:
                    raise SapiAsrError('语音文件不完整，请重新录制。')
                audible = audible or bool(pcm.strip(b'\0'))
                remaining -= count
            if not audible:
                raise SapiAsrError('没有听到说话声，未发送指令。')
    except (wave.Error, EOFError, ValueError) as exc:
        raise SapiAsrError(f'无法识别该 WAV 文件：{exc}') from exc

    box: dict = {}
    t0 = time.time()

    def _worker() -> None:
        pythoncom = None
        ctx = None
        fs = None
        initialized = False
        try:
            import pythoncom as _pythoncom
            import win32com.client
            pythoncom = _pythoncom
            pythoncom.CoInitialize()
            initialized = True
            cat = win32com.client.Dispatch("SAPI.SpObjectTokenCategory")
            cat.SetId(r"HKEY_LOCAL_MACHINE\SOFTWARE\Microsoft\Speech\Recognizers", False)
            toks = cat.EnumerateTokens()
            if toks.Count <= 0:
                raise SapiAsrError("本机没有安装 Windows 中文语音识别器（SAPI Recognizer）。")
            chosen = toks.Item(0)
            desc = chosen.GetDescription()
            for i in range(toks.Count):
                cand = toks.Item(i)
                cd = cand.GetDescription()
                if ("中文" in cd) or ("Chinese" in cd):
                    chosen = cand
                    desc = cd
                    break

            rec = win32com.client.Dispatch("SAPI.SpInprocRecognizer")
            rec.Recognizer = chosen
            ctx = rec.CreateRecoContext()

            segments: list[str] = []
            state = {"done": False}

            class CtxSink:
                def OnRecognition(self, StreamNumber, StreamPosition, RecognitionType, Result):  # noqa: N802
                    try:
                        pi = win32com.client.Dispatch(Result).PhraseInfo
                        el = pi.Elements
                        # Zero-based Elements: use LexicalForm, not PhraseInfo.GetText(),
                        # which applies ITN and can turn "点一下" into "点.1".
                        parts = []
                        for idx in range(el.Count):
                            lf = el.Item(idx).LexicalForm
                            if lf:
                                parts.append(str(lf))
                        txt = "".join(parts).strip()
                        if txt:
                            segments.append(txt)
                    except Exception as exc:  # noqa: BLE001
                        box.setdefault("cb_errors", []).append(str(exc)[:120])

                def OnEndStream(self, *args):  # noqa: N802
                    state["done"] = True

                def OnStreamEnd(self, *args):  # noqa: N802
                    state["done"] = True

            sink = win32com.client.WithEvents(ctx, CtxSink)  # noqa: F841  keep callback alive
            grammar = ctx.CreateGrammar(1)
            grammar.DictationLoad("", 0)
            grammar.DictationSetState(1)

            fs = win32com.client.Dispatch("SAPI.SpFileStream")
            fs.Open(str(p), 0, False)
            rec.AudioInputStream = fs
            ctx.State = 1
            try:
                rec.State = 1
            except Exception:
                pass

            deadline = time.time() + float(timeout_sec)
            while time.time() < deadline:
                pythoncom.PumpWaitingMessages()
                if state["done"]:
                    break
                time.sleep(0.01)
            if not state["done"]:
                raise SapiAsrError(f"本机离线语音识别超时（>{int(timeout_sec)}s）。")
            # Let the final recognition event flush before closing the stream.
            grace_end = time.time() + 0.25
            while time.time() < grace_end:
                pythoncom.PumpWaitingMessages()
                time.sleep(0.01)

            box["text"] = " ".join(s for s in segments if s).strip()
            box["engine"] = desc
        except Exception as exc:  # noqa: BLE001
            box["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            try:
                if fs is not None:
                    fs.Close()
            except Exception:
                pass
            try:
                if ctx is not None:
                    ctx.State = 0
            except Exception:
                pass
            if initialized and pythoncom is not None:
                try:
                    pythoncom.CoUninitialize()
                except Exception:
                    pass

    th = threading.Thread(target=_worker, name="dictascript-sapi-asr", daemon=True)
    th.start()
    th.join(timeout=timeout_sec + 5)
    if th.is_alive():
        raise SapiAsrError(f"本机离线语音识别线程超时（>{int(timeout_sec)}s）。")
    if box.get("error"):
        raise SapiAsrError(str(box.get("error"))[:400])
    if "text" not in box or box.get("cb_errors"):
        raise SapiAsrError("本机离线语音识别结果不完整，未发送指令。")

    text = str(box.get("text") or "").strip()
    if not text:
        raise SapiAsrError("没有听清语音内容，请靠近麦克风重说一遍（或改用文字输入）。")
    return {
        "text": text,
        "route": "sapi",
        "endpoint": "local-sapi",
        "model": box.get("engine") or "Windows SAPI Recognizer",
        "engine": box.get("engine"),
        "elapsed_ms": int((time.time() - t0) * 1000),
        "bytes": size,
    }
