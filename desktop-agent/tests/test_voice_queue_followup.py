"""Experimental task-time voice follow-up: opt-in queueing, steering, cancel and drain.

No live microphone, model, speaker, GUI or desktop input is used. Recorders and
TTS are deterministic fixtures; the queue/driver paths are real.
"""
from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
REPO = ROOT.parent
for p in (str(ROOT), str(REPO / "src-python"),
          str(REPO / "vendor/tauri-plugin-py-runtime/python-sdk")):
    if p not in sys.path:
        sys.path.insert(0, p)

import config  # noqa: E402
import model_client  # noqa: E402
import webui  # noqa: E402


class _FakeRecorder:
    def __init__(self, *args, **kwargs):
        self.args, self.kwargs = args, kwargs
        self.level = 0.0
        self.vad_phase = "listening"
        self.auto_evt = threading.Event()
        self._done_evt = threading.Event()
        self.started = threading.Event()
        self.cancelled = 0

    def start(self, path):
        self.started.set()

    def cancel(self):
        self.cancelled += 1
        self._done_evt.set()
        self.auto_evt.set()

    def stop(self):
        return {"path": "", "duration_sec": 0.0}


class VoiceQueueTestCase(unittest.TestCase):
    queue_enabled = True

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(prefix="voice-queue-")
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        cfg = config.default_config()
        cfg["data_dir"] = str(self.root / "data")
        cfg["voice"]["queue_while_busy"] = self.queue_enabled
        self.settings = self.root / "settings.json"
        self.api = webui.DesktopWebApi(cfg, str(self.settings))
        for name in ("_win_show", "_resolve_hwnd", "_sync_overlay_anchor", "_bubble"):
            self.enterContext(mock.patch.object(self.api, name, return_value=None))
        self.enterContext(mock.patch.object(self.api.agent.stop, "check", return_value=False))
        self.addCleanup(self._cleanup)

    def _cleanup(self):
        with self.api.lock:
            self.api._clear_voice_queue_locked()
            self.api._clear_voice_followup_locked()
            self.api._voice_followup_task = None
            self.api._voice_queue_drain_pending = False
        if self.api.state.get("voice_recording") or self.api.state.get("voice_busy"):
            try:
                self.api.voice_cancel()
            except Exception:
                pass
        try:
            self.api.agent.stop.request_stop("test_teardown")
        except Exception:
            pass
        worker = getattr(self.api, "worker", None)
        if worker is not None and worker.is_alive():
            worker.join(timeout=4.0)

    def _busy_followup(self, text, *, review=False):
        api = self.api
        with api.lock:
            api.state.update(busy=True, phase="executing", status="正在执行当前任务…",
                             status_kind="executing")
            api._voice_followup_mode = True
            api.state.update(voice_busy=True, voice_followup_busy=True)
            generation = api._voice_generation
        api._accept_transcript({"route": "sensevoice", "model": "fixture"},
                               1.0, review, text, {}, generation)

    def _task_ok(self, text):
        return {"ok": True, "route": "fast", "say": "完成：" + text, "actions": [],
                "executed": 1, "execution": {"results": [], "unverified": False}}


class DisabledByDefaultTests(VoiceQueueTestCase):
    queue_enabled = False

    def test_default_off_keeps_old_busy_rejection_and_state(self):
        api = self.api
        self.assertIs(config.default_config()["voice"]["queue_while_busy"], False)
        api._voice_followup_task = threading.current_thread()
        api.state.update(busy=True, phase="thinking", status="正在执行…")
        r = api.voice_start()
        self.assertFalse(r["ok"])
        self.assertEqual(r["error"], "上一条指令还在执行，请稍候或先停止")
        r2 = api.hotkey_toggle_voice()
        self.assertFalse(r2["ok"])
        self.assertIn("正在处理上一条指令/语音", r2["error"])
        st = api.get_state()
        self.assertFalse(st["voice_queue_enabled"])
        self.assertFalse(st["voice_followup_allowed"])
        self.assertFalse(st["voice_recording"])


class BusyRecordingTests(VoiceQueueTestCase):
    def test_busy_voice_start_is_opt_in_and_preserves_running_task(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        api.state.update(busy=True, phase="executing", status="正在执行当前任务…",
                         status_kind="executing")
        created = []

        def factory(*args, **kwargs):
            rec = _FakeRecorder(*args, **kwargs)
            created.append(rec)
            return rec

        with mock.patch.object(webui, "MicRecorder", side_effect=factory), \
                mock.patch.object(api.agent.stop, "reset") as reset:
            r = api.voice_start()
            self.assertTrue(r["ok"], r)
            st = r["state"]
            self.assertTrue(st["voice_recording"])
            self.assertTrue(st["voice_followup_recording"])
            self.assertTrue(st["busy"])
            self.assertEqual(st["phase"], "executing")
            self.assertIn("正在听下一句", st["status"])
            reset.assert_not_called()
            self.assertEqual(len(created), 1)
        self.assertTrue(created[0].started.is_set())
        self.assertEqual(created[0].kwargs.get("endpoint_adaptive"), True)

        with mock.patch.object(api, "stop") as stop_mock:
            r2 = api.voice_cancel()
        self.assertTrue(r2["ok"])
        self.assertEqual(created[0].cancelled, 1)
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertFalse(st["voice_recording"])
        self.assertFalse(st["voice_followup_recording"])
        self.assertFalse(st["voice_followup_busy"])
        self.assertIn("当前任务继续", st["status"])
        stop_mock.assert_not_called()

    def test_hotkey_during_busy_opens_followup_and_again_stops_it(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
        rec = _FakeRecorder()
        with mock.patch.object(webui, "MicRecorder", return_value=rec):
            r = api.hotkey_toggle_voice()
            self.assertTrue(r["ok"], r)
            self.assertTrue(api.state["voice_followup_recording"])
        with mock.patch.object(api, "_finish_recording", return_value={"ok": True}) as finish:
            r2 = api.hotkey_toggle_voice()
        self.assertTrue(r2["ok"])
        finish.assert_called_once_with()

    def test_review_mode_confirmation_and_unsupported_task_refuse_followup(self):
        api = self.api
        api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
        api._voice_followup_task = threading.current_thread()
        with mock.patch.object(webui, "MicRecorder", side_effect=AssertionError("mic must not open")):
            api.cfg["voice"]["review_before_send"] = True
            r = api.voice_start()
            self.assertFalse(r["ok"])
            self.assertIn("先看文字", r["error"])
            api.cfg["voice"]["review_before_send"] = False
            api._voice_followup_task = None
            r = api.voice_start()
            self.assertFalse(r["ok"])
            self.assertIn("任务类型暂不支持", r["error"])
            api._voice_followup_task = threading.current_thread()
            api.state["phase"] = "confirm"
            r = api.voice_start()
            self.assertFalse(r["ok"])
            self.assertIn("待确认", r["error"])
        api.state["phase"] = "executing"

    def test_stop_during_followup_recording_only_cancels_the_recording(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
        rec = _FakeRecorder()
        with mock.patch.object(webui, "MicRecorder", return_value=rec):
            self.assertTrue(api.voice_start()["ok"])
        with mock.patch.object(api.agent.stop, "request_stop") as request:
            r = api.stop()
            r2 = api.stop()  # second click of a double-click must not stop the task
        self.assertTrue(r["ok"])
        self.assertTrue(r.get("busy"))
        self.assertEqual(r.get("phase"), "executing")
        self.assertTrue(r2["ok"])
        self.assertTrue(r2.get("busy"))
        request.assert_not_called()
        self.assertEqual(rec.cancelled, 1)
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertFalse(st["voice_recording"])
        self.assertIn("当前任务继续", st["status"])

    def test_finish_recording_followup_transcribes_and_queues(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
        rec = _FakeRecorder()
        with mock.patch.object(webui, "MicRecorder", return_value=rec):
            self.assertTrue(api.voice_start()["ok"])
        wav = self.root / "followup.wav"
        wav.parent.mkdir(parents=True, exist_ok=True)
        wav.write_bytes(b"RIFF-test")
        rec.stop = mock.Mock(return_value={"path": str(wav), "duration_sec": 1.2})
        with mock.patch.object(model_client, "transcribe_wav",
                               return_value={"text": "关闭当前标签页", "route": "sensevoice"}), \
                mock.patch.object(api, "_handle_busy_agent_submit", return_value=None), \
                mock.patch.object(api, "submit") as submit:
            r = api._finish_recording()
            self.assertTrue(r["ok"], r)
            deadline = time.time() + 3
            while time.time() < deadline and api._voice_queue is None:
                time.sleep(0.02)
        submit.assert_not_called()
        self.assertEqual(api._voice_queue["text"], "关闭当前标签页")
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertTrue(st["voice_queue_pending"])
        self.assertFalse(st["voice_followup_recording"])
        self.assertFalse(st["voice_followup_busy"])
        self.assertIn("已排队", st["status"])

    def test_finish_recording_quiet_error_preserves_task(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
        rec = _FakeRecorder()
        with mock.patch.object(webui, "MicRecorder", return_value=rec):
            self.assertTrue(api.voice_start()["ok"])
        rec.stop = mock.Mock(side_effect=RuntimeError("没有听到说话声"))
        with mock.patch.object(api, "submit") as submit:
            r = api._finish_recording()
        self.assertTrue(r["ok"] and r.get("cancelled"))
        submit.assert_not_called()
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertIn("当前任务继续", st["status"])
        self.assertIsNone(api._voice_queue)
        self.assertFalse(api._voice_followup_mode)

    def test_queue_allows_only_one_and_cancel_keeps_task_running(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        with mock.patch.object(api, "_handle_busy_agent_submit", return_value=None), \
                mock.patch.object(api, "submit") as submit:
            self._busy_followup("把表格保存到桌面")
        submit.assert_not_called()
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertTrue(st["voice_queue_pending"])
        self.assertIn("把表格保存到桌面", st["voice_queue_text"])
        self.assertFalse(st["voice_followup_recording"])
        self.assertFalse(st["voice_followup_busy"])
        self.assertEqual(api._voice_queue["text"], "把表格保存到桌面")
        # A second follow-up is refused until the queue item is cancelled.
        r = api.voice_start()
        self.assertFalse(r["ok"])
        self.assertIn("已有一句语音在排队", r["error"])
        self.assertFalse(api.hotkey_toggle_voice()["ok"])

        c = api.voice_queue_cancel()
        self.assertTrue(c["ok"] and c["cancelled"])
        st = c["state"]
        self.assertFalse(st["voice_queue_pending"])
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertIn("当前任务继续", st["status"])
        self.assertFalse(api.voice_queue_cancel()["cancelled"])

    def test_agent_core_followup_reuses_steering_not_the_queue(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        steer = {"ok": True, "agent_control": "steered", "steered": True,
                 "message": "已收到追加/纠正要求，会在下一个安全检查点纳入执行。"}
        with mock.patch.object(api, "_handle_busy_agent_submit", return_value=steer) as handler, \
                mock.patch.object(api, "submit") as submit:
            self._busy_followup("别点那个按钮，改成先保存")
        handler.assert_called_once_with("别点那个按钮，改成先保存")
        submit.assert_not_called()
        st = api.get_state()
        self.assertIsNone(api._voice_queue)
        self.assertFalse(st["voice_queue_pending"])
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertIn("追加/纠正", st["status"])
        self.assertFalse(api._voice_followup_mode)

    def test_agent_core_pause_phrase_uses_pause_while_stop_still_stops(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        rt = types.SimpleNamespace(context=types.SimpleNamespace(state="running"), cancel=mock.Mock())
        api.agent._agent_runtime = rt
        pause = {"ok": True, "agent_control": "paused",
                 "message": "已暂停，当前步骤安全检查点停住，不再继续后续动作。"}
        with mock.patch.object(api, "_handle_busy_agent_submit", return_value=pause) as handler, \
                mock.patch.object(api, "stop") as stop_mock, \
                mock.patch.object(api, "submit") as submit:
            self._busy_followup("暂停")
        stop_mock.assert_not_called()
        submit.assert_not_called()
        handler.assert_called_once_with("暂停")
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertIn("已暂停", st["status"])
        self.assertEqual(st["status_kind"], "info")
        with mock.patch.object(api, "_handle_busy_agent_submit") as handler2, \
                mock.patch.object(api, "stop", return_value={"ok": True}) as stop_mock2, \
                mock.patch.object(api, "submit") as submit2:
            self._busy_followup("停止")
        handler2.assert_not_called()
        submit2.assert_not_called()
        stop_mock2.assert_called_once_with()
        st = api.get_state()
        self.assertIn("正在停止当前任务", st["status"])
        self.assertEqual(st["status_kind"], "cancelled")

    def test_stop_word_stops_task_instead_of_queueing(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        with mock.patch.object(api, "stop", return_value={"ok": True}) as stop_mock, \
                mock.patch.object(api, "_handle_busy_agent_submit") as handler, \
                mock.patch.object(api, "submit") as submit:
            self._busy_followup("停一下")
        stop_mock.assert_called_once_with()
        handler.assert_not_called()
        submit.assert_not_called()
        self.assertIsNone(api._voice_queue)
        st = api.get_state()
        self.assertIn("正在停止当前任务", st["status"])
        self.assertEqual(st["status_kind"], "cancelled")

    def test_review_or_truncated_followup_never_bypasses_review(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        with mock.patch.object(api, "_handle_busy_agent_submit") as handler, \
                mock.patch.object(api, "submit") as submit:
            self._busy_followup("这是一段被截断的语音", review=True)
        handler.assert_not_called()
        submit.assert_not_called()
        self.assertIsNone(api._voice_queue)
        st = api.get_state()
        self.assertIn("录音过长", st["status"])
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertFalse(api._voice_followup_mode)

    def test_followup_error_preserves_running_task_phase_and_result(self):
        api = self.api
        with api.lock:
            api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
            api._voice_followup_mode = True
            api.state.update(voice_busy=True, voice_followup_busy=True)
        api._voice_error("ignored.wav", RuntimeError("recognition failed"), owned=False)
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertEqual(st["status_kind"], "info")
        self.assertIn("未加入排队", st["status"])
        self.assertFalse(st["voice_followup_busy"])
        self.assertFalse(api._voice_followup_mode)

    def test_filler_followup_preserves_task_phase_and_result(self):
        api = self.api
        with api.lock:
            api.state.update(busy=True, phase="executing", status="正在执行…", status_kind="executing")
            api._voice_followup_mode = True
            api.state.update(voice_busy=True, voice_followup_busy=True)
            generation = api._voice_generation
        api._accept_transcript({"route": "sensevoice"}, 0.4, False, "嗯", {}, generation)
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "executing")
        self.assertIn("未加入排队", st["status"])
        self.assertIsNone(api._voice_queue)
        self.assertFalse(api._voice_followup_mode)

    def test_followup_overlapping_confirmation_is_ignored(self):
        api = self.api
        api._voice_followup_task = threading.current_thread()
        with api.lock:
            api.state.update(busy=True, phase="confirm", status="等待确认", status_kind="waiting")
            api._voice_followup_mode = True
            api.state.update(voice_busy=True, voice_followup_busy=True)
            generation = api._voice_generation
        with mock.patch.object(api, "_handle_busy_agent_submit") as handler, \
                mock.patch.object(api, "stop") as stop_mock, \
                mock.patch.object(api, "submit") as submit:
            api._accept_transcript({"route": "sensevoice"}, 1.0, False, "确认执行", {}, generation)
        handler.assert_not_called()
        stop_mock.assert_not_called()
        submit.assert_not_called()
        self.assertIsNone(api._voice_queue)
        st = api.get_state()
        self.assertTrue(st["busy"])
        self.assertEqual(st["phase"], "confirm")
        self.assertIn("等待确认", st["status"])
        self.assertFalse(api._voice_followup_mode)


class QueueLifecycleTests(VoiceQueueTestCase):
    def test_successful_task_keeps_queue_and_schedules_after_tts(self):
        api = self.api
        api.state.update(busy=True, phase="thinking")
        api._voice_queue = {"text": "下一句", "ts": time.time(), "generation": api._voice_generation}
        with mock.patch.object(api.agent, "run", return_value=self._task_ok("第一句")) as run, \
                mock.patch.object(api, "_schedule_voice_queue_drain", return_value=True) as drain, \
                mock.patch.object(api, "_schedule_continuous_relisten") as relisten:
            api._run_worker("第一句")
        run.assert_called_once()
        drain.assert_called_once_with()
        relisten.assert_called_once()
        self.assertEqual(api._voice_queue["text"], "下一句")
        self.assertEqual(api.state["phase"], "done")
        self.assertFalse(api.state["busy"])

    def test_failed_task_drops_queue_and_never_schedules_it(self):
        api = self.api
        api.state.update(busy=True, phase="thinking")
        api._voice_queue = {"text": "下一句", "ts": time.time(), "generation": api._voice_generation}
        failure = {"ok": False, "error": "boom", "route": "fast", "actions": [], "executed": 0}
        with mock.patch.object(api.agent, "run", return_value=failure), \
                mock.patch.object(api, "_schedule_voice_queue_drain") as drain, \
                mock.patch.object(api, "_schedule_continuous_relisten"):
            api._run_worker("第一句")
        drain.assert_not_called()
        self.assertIsNone(api._voice_queue)
        self.assertEqual(api.state["phase"], "error")
        self.assertIn("boom", api.state["status"])
        self.assertEqual(api.state["result"]["error"], "boom")
        self.assertIn("排队语音未执行", api.state["status"])

    def test_tts_completion_triggers_drain_and_blocks_continuous_relisten(self):
        api = self.api
        api.state.update(phase="done", busy=False, continuous=True, mode="continuous")
        api._voice_queue = {"text": "下一句", "ts": time.time(), "generation": api._voice_generation}
        api._tts_speaking = True
        with mock.patch.object(api, "_schedule_voice_queue_drain") as drain, \
                mock.patch.object(api, "_schedule_continuous_relisten") as relisten:
            api._tts_finished(api._continuous_epoch)
        self.assertFalse(api._tts_speaking)
        drain.assert_called_once_with()
        relisten.assert_called_once()
        # Real continuous re-listen must not race a pending queued sentence.
        api._tts_speaking = True
        with mock.patch.object(webui.threading, "Thread") as thread:
            api._schedule_continuous_relisten(api._continuous_epoch)
        thread.assert_not_called()
        api._tts_speaking = False

    def test_drain_worker_submits_once_from_queue_and_clears_pending(self):
        api = self.api
        with api.lock:
            api.state.update(phase="done", busy=False, continuous=False)
            api._voice_queue = {"text": "执行下一句", "ts": time.time(), "generation": api._voice_generation}
            api._voice_queue_epoch += 1
            epoch = api._voice_queue_epoch
            item = dict(api._voice_queue)
            api._voice_queue_drain_pending = True
        seen = {}

        def fake_submit(text):
            seen["text"] = text
            seen["from_queue"] = getattr(api._submission_source, "from_voice_queue", False)
            return {"ok": True}

        with mock.patch.object(api, "submit", side_effect=fake_submit) as submit, \
                mock.patch.object(api, "_schedule_continuous_relisten") as relisten:
            api._voice_queue_drain_worker(item, epoch)
        self.assertEqual(submit.call_count, 1)
        self.assertEqual(seen, {"text": "执行下一句", "from_queue": True})
        self.assertIsNone(api._voice_queue)
        self.assertFalse(api._voice_queue_drain_pending)
        relisten.assert_called_once()

    def test_submit_blocks_typed_input_while_voice_queue_is_pending_or_draining(self):
        api = self.api
        api.state.update(phase="done", busy=False)
        api._voice_queue = {"text": "排队中", "ts": time.time(), "generation": api._voice_generation}
        with mock.patch.object(api, "_flow_precheck_submit") as flow_precheck, \
                mock.patch.object(api.agent, "run") as run:
            r = api.submit("直接打字")
            self.assertFalse(r["ok"])
            self.assertIn("排队", r["error"])
            run.assert_not_called()
            flow_precheck.assert_not_called()
        with api.lock:
            api._voice_queue = None
            api._voice_queue_drain_pending = True
        with mock.patch.object(api, "_flow_precheck_submit") as flow_precheck, \
                mock.patch.object(api.agent, "run") as run:
            r = api.submit("直接打字")
            self.assertFalse(r["ok"])
            self.assertIn("排队语音", r["error"])
            run.assert_not_called()
            flow_precheck.assert_not_called()
        with api.lock:
            api._voice_queue_drain_pending = False

    def test_other_task_entrypoints_refuse_to_start_while_voice_is_queued(self):
        api = self.api
        api.state.update(phase="done", busy=False)
        api._voice_queue = {"text": "排队中", "ts": time.time(), "generation": api._voice_generation}
        flow = api._start_flow_async_locked("flow-fixture", {})
        self.assertFalse(flow["ok"])
        self.assertIn("排队", flow["error"])
        script = api.script_replay("script-fixture", {}, "review-fixture")
        self.assertFalse(script["ok"])
        self.assertIn("排队", script["error"])
        plan = api.agent_plan_replay("plan-fixture", {}, "review-fixture")
        self.assertFalse(plan["ok"])
        self.assertIn("排队", plan["error"])

    def test_stop_and_global_stop_clear_queue(self):
        api = self.api
        api.state.update(busy=True, phase="executing", continuous=True, mode="continuous")
        api._voice_queue = {"text": "下一句", "ts": time.time(), "generation": api._voice_generation}
        with mock.patch.object(api.agent.stop, "request_stop") as request:
            r = api.stop()
        self.assertTrue(r["ok"])
        request.assert_called_once_with("user_stop")
        self.assertIsNone(api._voice_queue)

        api.state.update(busy=False, phase="done", continuous=True, mode="continuous", mini=False)
        api._voice_queue = {"text": "下一句", "ts": time.time(), "generation": api._voice_generation}
        with mock.patch.object(api.agent.stop, "request_stop"):
            api._on_stop_request("hotkey")
        self.assertIsNone(api._voice_queue)
        self.assertFalse(api.state["continuous"])
        self.assertEqual(api.state["mode"], "single")

    def test_preferences_persist_and_disabling_or_review_clears_pending_queue(self):
        api = self.api
        self.assertFalse(api.set_voice_preferences(False, 500, True, "yes")["ok"])
        r = api.set_voice_preferences(False, 500, True, True)
        self.assertTrue(r["ok"], r)
        self.assertTrue(r["state"]["voice_queue_enabled"])
        self.assertIs(json.loads(self.settings.read_text(encoding="utf-8"))["voice"]["queue_while_busy"], True)
        api.state.update(busy=False, phase="done")
        api._voice_queue = {"text": "待取消", "ts": time.time(), "generation": api._voice_generation}
        r = api.set_voice_preferences(False, 500, True, False)
        self.assertTrue(r["ok"], r)
        self.assertIsNone(api._voice_queue)
        self.assertFalse(r["state"]["voice_queue_enabled"])
        # Turning on transcript review also cancels an already pending follow-up.
        api.set_voice_preferences(False, 500, True, True)
        api._voice_queue = {"text": "待取消", "ts": time.time(), "generation": api._voice_generation}
        r = api.set_voice_preferences(True, 500, True, True)
        self.assertTrue(r["ok"], r)
        self.assertIsNone(api._voice_queue)
        self.assertTrue(r["state"]["voice_followup_allowed"] is False)

    def test_queued_followup_runs_after_first_task_and_tts_finishes(self):
        api = self.api
        api.cfg["voice"]["tts_enabled"] = True
        calls, tts_calls = [], []

        def fake_run(text, **kwargs):
            calls.append(text)
            if text == "第一句":
                with api.lock:
                    api._voice_followup_mode = True
                    api.state.update(voice_busy=True, voice_followup_busy=True)
                    generation = api._voice_generation
                api._accept_transcript({"route": "sensevoice"}, 1.0, False, "第二句", {}, generation)
            return self._task_ok(text)

        def fake_speak(text, on_done=None):
            tts_calls.append((text, on_done))
            return True

        with mock.patch.object(api.agent, "run", side_effect=fake_run), \
                mock.patch("sapi_tts.speak", side_effect=fake_speak):
            self.assertTrue(api.submit("第一句")["ok"])
            deadline = time.time() + 5
            while time.time() < deadline and not (calls == ["第一句"] and len(tts_calls) == 1
                                                  and api._voice_queue is not None):
                time.sleep(0.02)
            self.assertEqual(calls, ["第一句"])
            self.assertEqual(len(tts_calls), 1)
            self.assertTrue(api.get_state()["voice_queue_pending"])
            self.assertFalse(api.state["busy"])
            # The queued sentence must wait for the real TTS completion callback.
            tts_calls[0][1]()
            deadline = time.time() + 5
            while time.time() < deadline and not (len(calls) == 2 and len(tts_calls) == 2):
                time.sleep(0.02)
            self.assertEqual(calls, ["第一句", "第二句"])
            self.assertTrue(tts_calls[1][1] is not None)
            tts_calls[1][1]()
            deadline = time.time() + 5
            while time.time() < deadline and api.state.get("busy"):
                time.sleep(0.02)
        self.assertIsNone(api._voice_queue)
        self.assertFalse(api.get_state()["voice_queue_pending"])
        self.assertEqual(api.state["phase"], "done")
        self.assertEqual(api.state["result"]["say"], "完成：第二句")


class LateFollowUpOrderingTests(VoiceQueueTestCase):
    """Issue #22: a follow-up recording must stay bound to the task it served."""

    def _wait_for(self, predicate, timeout=5.0):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.02)
        return False

    def _start_late_followup(self, asr_text, asr_release, asr_error=None):
        api = self.api
        asr_started = threading.Event()

        def fake_transcribe(_cfg, _wav):
            asr_started.set()
            if not asr_release.wait(5.0):
                raise model_client.VoiceUnavailable("test ASR timeout")
            if asr_error is not None:
                raise asr_error
            return {"text": asr_text, "route": "sensevoice"}

        self.enterContext(mock.patch.object(model_client, "transcribe_wav", side_effect=fake_transcribe))
        rec = _FakeRecorder()
        self.enterContext(mock.patch.object(webui, "MicRecorder", return_value=rec))
        wav = self.root / "followup-late.wav"
        wav.write_bytes(b"RIFF-test")
        rec.stop = mock.Mock(return_value={"path": str(wav), "duration_sec": 0.5})
        self.assertTrue(api.voice_start()["ok"], "voice_start")
        self.assertTrue(api.state["voice_followup_recording"])
        r = api._finish_recording()
        self.assertTrue(r["ok"], r)
        self.assertTrue(asr_started.wait(3.0), "ASR did not start")

    def _launch_first_task(self, first_result, release_task, started, calls):
        api = self.api

        def fake_run(text, **kwargs):
            calls.append(text)
            if text == "第一句":
                started.set()
                if not release_task.wait(5.0):
                    raise RuntimeError("task release timeout")
                return first_result
            return self._task_ok(text)

        self.enterContext(mock.patch.object(api.agent, "run", side_effect=fake_run))
        self.assertTrue(api.submit("第一句")["ok"])
        self.assertTrue(started.wait(3.0), "task did not start")

    def test_task_finishes_before_late_transcript_success_runs_exactly_once(self):
        api = self.api
        release_task, release_asr = threading.Event(), threading.Event()
        self.addCleanup(release_task.set)
        self.addCleanup(release_asr.set)
        calls, started = [], threading.Event()
        self._launch_first_task(self._task_ok("第一句"), release_task, started, calls)
        self._start_late_followup("第二句", release_asr)

        release_task.set()
        self.assertTrue(self._wait_for(lambda: not api.state.get("busy")
                                       and api._last_task_outcome is not None))
        self.assertEqual(api.state["phase"], "done")
        self.assertEqual(calls, ["第一句"])
        release_asr.set()

        self.assertTrue(self._wait_for(lambda: calls == ["第一句", "第二句"]
                                       and not api.state.get("busy")
                                       and api.state.get("phase") == "done"))
        time.sleep(0.35)
        self.assertEqual(calls, ["第一句", "第二句"])
        self.assertIsNone(api._voice_queue)
        self.assertFalse(api._voice_followup_mode)
        self.assertEqual(api.state["result"]["say"], "完成：第二句")

    def test_task_finishes_before_late_transcript_failure_keeps_error_and_skips_next(self):
        api = self.api
        release_task, release_asr = threading.Event(), threading.Event()
        self.addCleanup(release_task.set)
        self.addCleanup(release_asr.set)
        calls, started = [], threading.Event()
        failure = {"ok": False, "error": "boom", "route": "fast", "actions": [], "executed": 0}
        self._launch_first_task(failure, release_task, started, calls)
        self._start_late_followup("第二句", release_asr)

        release_task.set()
        self.assertTrue(self._wait_for(lambda: not api.state.get("busy")
                                       and api._last_task_outcome is not None))
        self.assertEqual(api.state["phase"], "error")
        self.assertEqual(calls, ["第一句"])
        original_result = api.state.get("result")
        original_status = api.state["status"]
        self.assertIn("boom", original_status)
        release_asr.set()
        self.assertTrue(self._wait_for(lambda: not api._voice_followup_mode
                                       and not api.state.get("voice_busy")))
        time.sleep(0.35)
        self.assertEqual(calls, ["第一句"])
        self.assertEqual(api.state["phase"], "error")
        self.assertIs(api.state.get("result"), original_result)
        self.assertIn("boom", api.state["status"])
        self.assertIn("下一句未执行", api.state["status"])
        self.assertIn(original_status, api.state["status"])

    def test_unattributable_late_transcript_is_not_executed(self):
        api = self.api
        release_task, release_asr = threading.Event(), threading.Event()
        self.addCleanup(release_task.set)
        self.addCleanup(release_asr.set)
        calls, started = [], threading.Event()
        self._launch_first_task(self._task_ok("第一句"), release_task, started, calls)
        self._start_late_followup("第二句", release_asr)

        release_task.set()
        self.assertTrue(self._wait_for(lambda: not api.state.get("busy")
                                       and api._last_task_outcome is not None))
        with api.lock:
            api._voice_followup_task_id = 99999
        release_asr.set()
        self.assertTrue(self._wait_for(lambda: not api._voice_followup_mode
                                       and not api.state.get("voice_busy")))
        time.sleep(0.35)
        self.assertEqual(calls, ["第一句"])
        self.assertIsNone(api._voice_queue)
        self.assertIn("无法确认所属任务", api.state["status"])

    def test_task_finishes_before_late_asr_error_keeps_error_and_skips_next(self):
        api = self.api
        release_task, release_asr = threading.Event(), threading.Event()
        self.addCleanup(release_task.set)
        self.addCleanup(release_asr.set)
        calls, started = [], threading.Event()
        failure = {"ok": False, "error": "boom", "route": "fast", "actions": [], "executed": 0}
        self._launch_first_task(failure, release_task, started, calls)
        self._start_late_followup("第二句", release_asr,
                                  asr_error=model_client.VoiceUnavailable("asr boom"))

        release_task.set()
        self.assertTrue(self._wait_for(lambda: not api.state.get("busy")
                                       and api._last_task_outcome is not None))
        original_result = api.state.get("result")
        release_asr.set()
        self.assertTrue(self._wait_for(lambda: not api._voice_followup_mode
                                       and not api.state.get("voice_busy")))
        time.sleep(0.35)
        self.assertEqual(calls, ["第一句"])
        self.assertEqual(api.state["phase"], "error")
        self.assertIs(api.state.get("result"), original_result)
        self.assertIn("boom", api.state["status"])
        self.assertIn("下一句未执行", api.state["status"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
