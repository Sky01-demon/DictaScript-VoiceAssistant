"""Offline dependency check for a moved installation. No user settings or desktop reads."""
from __future__ import annotations

from pathlib import Path
import sys
import tempfile
import time


def check():
    compiled = '__compiled__' in globals()
    status = {'ok':False, 'standalone':compiled or bool(getattr(sys, 'frozen', False)), 'bridge_ready':False,
              'uia_loaded':False, 'asr_loaded':False, 'audio_input_opened':False, 'step':'bridge'}
    try:
        import config
        import webui
        if compiled:
            from native_bridge import install
            from tauri_runtime import App, __version__
            session = install(App(stdio=False))
            session.close()
            status['runtime'] = 'tauri-runtime ' + __version__
        else:
            import webview
            if not callable(webview.create_window) or not (webui.WEB_DIR / 'index.html').is_file():
                raise RuntimeError('webview')
        from scriptgen import render_python_script
        cfg = config.default_config()
        with tempfile.TemporaryDirectory(prefix='dictascript-check-') as td:
            cfg['data_dir'] = td
            api = webui.DesktopWebApi(cfg, str(Path(td) / 'settings.json'))
            methods = {'script_preview','script_save_result','script_replay','save_model_profile','submit'}
            if not methods.issubset(dir(api)) or not api.get_state()['voice_enabled']:
                raise RuntimeError('bridge')
            render_python_script({'id': 'check'})
            status['bridge_ready'] = True
        status['step'] = 'UIAutomation'
        from rpa_backend import uia, windows
        if not callable(uia._resolve_from_window) or not callable(windows.active_window):
            raise RuntimeError('uia')
        status['uia_loaded'] = True
        status['step'] = 'audio'
        import numpy as np
        import sounddevice
        import webrtcvad
        import sensevoice_asr
        if not callable(sounddevice.InputStream) or webrtcvad.Vad(2).is_speech(bytes(960),16000):
            raise RuntimeError('audio')
        sensevoice_asr.resolve_vad_model_path(cfg)
        status['step'] = 'SenseVoice'
        start = time.perf_counter()
        recognizer = sensevoice_asr._get_recognizer(cfg)
        status['asr_load_ms'] = round((time.perf_counter() - start)*1000)
        # Exercise ONNX runtime with silence only. This never goes to the command router.
        stream = recognizer.create_stream()
        stream.accept_waveform(16000, np.zeros(16000, dtype='float32'))
        start = time.perf_counter()
        recognizer.decode_stream(stream)
        status['silence_decode_ms'] = round((time.perf_counter() - start)*1000)
        status.update(asr_loaded=True, ok=True, step='complete')
    except Exception as exc:
        status['error_type'] = type(exc).__name__
        if isinstance(exc, ImportError):
            status['missing_module'] = exc.name
    return status
