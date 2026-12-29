"""Exercise the real SDK protocol in an isolated subprocess. No model/network/GUI."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import queue
import subprocess
import sys
import tempfile
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT/'vendor/tauri-plugin-py-runtime/python-sdk'))
from tauri_runtime import protocol as wire


def require(test, label):
    if not test:
        raise RuntimeError(label)


class Child:
    def __init__(self, root, engine):
        env = {k:v for k,v in os.environ.items() if k.upper() in {
            'WINDIR','SYSTEMROOT','SYSTEMDRIVE','COMSPEC','PATHEXT','PROGRAMDATA','PROGRAMFILES',
            'PROGRAMW6432','PROGRAMFILES(X86)','NUMBER_OF_PROCESSORS','PROCESSOR_ARCHITECTURE'}}
        system = Path(os.environ['SystemRoot'])
        env.update(PATH=os.pathsep.join(map(str,(system/'System32',system))), PYTHONIOENCODING='utf-8',
                   DICTASCRIPT_NO_HOTKEY='1',DICTASCRIPT_HEADLESS_CHECK='1',PYTHONDONTWRITEBYTECODE='1')
        for k, d in {'APPDATA':'roaming','LOCALAPPDATA':'local','USERPROFILE':'home','TEMP':'tmp','TMP':'tmp'}.items():
            (root/d).mkdir(exist_ok=True)
            env[k] = str(root/d)
        self.args = [str(engine.resolve(strict=True))] if engine else [
            sys.executable,'-I','-B',str(ROOT/'desktop-agent/tauri_sidecar.py')]
        self.number = 0
        self.frames = queue.Queue()
        self.process = subprocess.Popen(self.args, env=env, cwd=root, stdin=subprocess.PIPE,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.writer = wire.Writer(self.process.stdin)
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        try:
            while frame := wire.read_frame(self.process.stdout):
                self.frames.put(frame.message)
        finally:
            self.frames.put(None)

    def receive(self):
        response = self.frames.get(timeout=40)
        if response is None:
            self.process.wait(timeout=6)
            # Child runs in a synthetic, network-free profile with no secrets.
            raise RuntimeError('sidecar exited: '+self.process.stderr.read().decode('utf-8','replace')[-1600:])
        return response

    def call(self, method, *args, denied=False, hwnd='0', window='main', req_id=None, error_code=None):
        if req_id is None:
            self.number += 1
            req_id = self.number
        self.writer.write(wire.Request(id=req_id,cmd='dispatch',window=window,
                                       value={'method':method,'hwnd':hwnd,'args':list(args)}))
        response = self.receive()
        require(response.id == req_id, 'bad correlation')
        if denied:
            require(isinstance(response,wire.Error) and response.code == 'forbidden', 'method was not denied: '+method)
            return
        if error_code is not None:
            require(isinstance(response,wire.Error) and response.code == error_code,
                    f'{method}: expected {error_code}, got {getattr(response,"code",None)}')
            return None
        require(isinstance(response,wire.Response),f'{method}: {getattr(response,"code",None)}')
        return response.value

    def wait(self, phase):
        end = time.monotonic()+10
        while time.monotonic() < end:
            state = self.call('get_state')
            if state['phase'] == phase and not state['script_generating']:
                return state
            if state['phase'] == 'error':
                raise RuntimeError('unexpected error: '+str((state.get('result') or {}).get('error_code')))
            time.sleep(.015)
        raise TimeoutError('did not reach '+phase)

    def exercise(self, root):
        hello = self.receive()
        require(isinstance(hello,wire.Hello) and hello.protocol == 2 and hello.commands == ['dispatch'], 'unexpected SDK surface')
        self.writer.write(wire.Ready(protocol=2, app=wire.AppInfo(name='DictaScript',version='1.0.0')))
        self.call('get_state',denied=True)
        self.call('ready',{},denied=True,hwnd='1')
        ready = self.call('ready',{})
        require(ready['ready'] and not ready['voice_enabled'] and not ready['model']['ok'], 'unexpected initial state')
        require(Path(ready['data_dir']).is_relative_to(root) and Path(ready['config_path']).is_relative_to(root), 'profile not isolated')
        self.call('get_state',denied=True,hwnd='1')
        self.call('get_state',denied=True,window='other')
        self.call('_public_state',denied=True)
        self.call('voice_start',denied=True)
        self.call('test_model_profile',{},denied=True)
        self.call('submit','打开计算器',denied=True)
        print('PASS plugin v2 handshake, empty profile, owner and command restrictions')
        draft = {'route':'local','provider':'openai_compatible','base_url':'http://127.0.0.1:1234/v1',
                 'model':'offline-check-id','api_key':'','timeout_sec':30}
        saved = self.call('save_model_profile',draft)
        require(saved['ok'] and saved['state']['model_profiles']['local']['model'] == draft['model'], 'save profile')
        profile = Path(ready['config_path'])
        require(json.loads(profile.read_text(encoding='utf8'))['model']['base_url'] == draft['base_url'], 'profile file')
        require(self.call('set_execution_style','fluid')['ok'], 'execution style')
        print('PASS save local model ID and URL without connecting, credential-free persistence')
        require(self.call('submit','等待 200 毫秒')['ok'], 'wait submission')
        state = self.wait('done')
        result = state['result']
        require(result['can_save_script'] and result['executed'] == 1 and result['route'] == 'fast', 'missing real receipt')
        require(self.call('script_save_result', result['run_id'])['ok'], 'quick save')
        sid = self.wait('done')['script_last']['id']
        require(not self.call('script_save_result', result['run_id'])['ok'], 'duplicate save')
        require(len(self.call('script_list')['scripts']) == 1, 'one script expected')
        preview = self.call('script_preview',sid)
        require(preview['actions'] == ['等待 200 毫秒'] and preview['runnable'], 'wrong preview')
        revoked = preview['review_id']
        self.call('stop')
        require(not self.call('script_replay',sid,{},revoked)['ok'], 'stop did not revoke preview ticket')
        preview = self.call('script_preview',sid)
        require(preview['review_id'] != revoked, 'fresh preview must issue a fresh ticket')
        require(self.call('script_replay',sid,{},preview['review_id'])['ok'],'replay')
        replay = self.wait('done')['result']
        require(replay['ok'] and replay['executed'] == 1 and replay['run_id'] != result['run_id'],'replay receipt')
        require(not self.call('script_replay',sid,{},preview['review_id'])['ok'],'review token reused')
        print('PASS real wait, save once, preview, confirmed replay, stale token rejection')
        require(self.call('script_record_start','两步等待')['ok'], 'recording start')
        for ms in (300,400):
            require(self.call('submit',f'等待 {ms} 毫秒')['ok'], 'recorded submit')
            require(self.wait('done')['result']['executed']==1, 'recorded execution')
        require(self.call('script_record_stop')['ok'],'recording stop')
        sid = self.wait('done')['script_last']['id']
        require(self.call('script_preview',sid)['actions'] == ['等待 300 毫秒','等待 400 毫秒'], 'multi-step preview')
        folder = Path(ready['data_dir'])/'scripts'/sid
        require(all((folder/file).is_file() for file in ('manifest.json','recording.json','plan.json','workflow.json','replay.py')), 'artifacts')
        print('PASS named recording, two real actions and five artifacts')
        require(self.call('submit','等待 4000 毫秒')['ok'], 'long wait submission')
        self.wait('executing')
        start = time.perf_counter()
        require(self.call('emergency_stop')['ok'], 'stop')
        interrupted = self.wait('cancelled')['result']
        elapsed = time.perf_counter()-start
        require(elapsed < 2 and interrupted['cancelled'] and not interrupted.get('can_save_script'), 'stop did not interrupt')
        print(f'PASS emergency stop across IPC ({elapsed*1000:.1f} ms observed, 15 ms poll)')
        # Simulate an older frame whose worker reaches Python only after a newer
        # stop has already run. Raw protocol IDs are deterministic here; the Rust
        # plugin assigns monotonically increasing IDs in production.
        last_run = interrupted.get('run_id')
        self.call('emergency_stop', req_id=50000)
        self.call('submit', '等待 200 毫秒', req_id=49999, error_code='cancelled')
        after = self.call('get_state')
        require(not after['busy'] and (after.get('result') or {}).get('run_id') == last_run,
                'late lower-id submission executed after emergency stop')
        require(self.call('submit', '等待 100 毫秒', req_id=50001)['ok'], 'fresh submission after stop rejected')
        self.wait('done')
        print('PASS out-of-order late submission fenced; fresh post-stop work succeeds')
        self.writer.write(wire.Shutdown(timeout_ms=5000))
        require(self.process.wait(timeout=8)==0 and not profile.exists(),'shutdown or cleanup failed')
        print('PASS graceful shutdown and temporary-profile removal')

    def close(self):
        if self.process.poll() is None:
            self.process.kill()
        self.process.wait(timeout=8)
        self.reader.join(2)
        for stream in (self.process.stdin,self.process.stdout,self.process.stderr):
            stream.close()


if __name__=='__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('--engine',type=Path)
    options = parser.parse_args()
    with tempfile.TemporaryDirectory(prefix='ds-ipc-') as temp:
        base = Path(temp).resolve()
        child = Child(base, options.engine)
        try:
            child.exercise(base)
        finally:
            child.close()
