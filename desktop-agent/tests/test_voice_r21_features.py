#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""r21 tests: permanent grants, continuous mode state machine, long task and VAD default."""
from __future__ import annotations

import array
import json
import math
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import agent as agent_mod  # noqa: E402
import config  # noqa: E402
import endpoint_vad  # noqa: E402
import model_client  # noqa: E402
import safety_gate  # noqa: E402
import task_runner  # noqa: E402
import webui  # noqa: E402


def fake_exec(actions, run_stop, **kw):
    return {"screen": [1920, 1080], "executed": len(actions), "attempted": len(actions),
            "cancelled": False, "results": [{"index": i, "ok": True, "action": a, "detail": "ok"}
                                             for i, a in enumerate(actions)]}


class GrantTests(unittest.TestCase):
    def test_state_is_off_by_default_and_matches_categories(self):
        cfg = config.default_config()
        self.assertFalse(safety_gate.permanent_grant_state(cfg)["enabled"])
        self.assertFalse(safety_gate.permanent_grant_allows(cfg, ["send"]))
        cfg["safety"].update(permanent_grant_enabled=True, permanent_grant_categories=["send"])
        self.assertTrue(safety_gate.permanent_grant_allows(cfg, ["send"]))
        self.assertFalse(safety_gate.permanent_grant_allows(cfg, ["send", "delete"]))
        self.assertFalse(safety_gate.permanent_grant_allows(cfg, []))

    def test_webui_grant_persistence_and_old_config_default_off(self):
        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            cfg = config.default_config()
            cfg["data_dir"] = str(tdp / "data")
            cfg["config_path"] = str(tdp / "desktop-agent.json")
            api = webui.DesktopWebApi(cfg, cfg["config_path"])
            self.assertFalse(api.get_state()["permanent_grant"]["enabled"])
            self.assertTrue(api.set_permanent_grant(True, ["send"])["ok"])
            disk = json.loads((tdp / "desktop-agent.json").read_text(encoding="utf-8"))
            self.assertTrue(disk["safety"]["permanent_grant_enabled"])
            self.assertEqual(disk["safety"]["permanent_grant_categories"], ["send"])
            self.assertTrue(api.get_state()["permanent_grant"]["enabled"])
            self.assertTrue(api.set_permanent_grant(False, [])["ok"])
            self.assertFalse(api.get_state()["permanent_grant"]["enabled"])
            self.assertFalse(api.set_permanent_grant(True, ["not_a_category"])["ok"])
            oldp = tdp / "old.json"
            oldp.write_text('{"safety":{"enabled":true,"repeat_threshold":3}}', encoding="utf-8")
            oldcfg = config.load_config(oldp)
            self.assertFalse(oldcfg["safety"]["permanent_grant_enabled"])
            self.assertEqual(oldcfg["safety"]["permanent_grant_categories"], [])

    def test_agent_audits_permanent_grant_and_revocation_restores_confirmation(self):
        with tempfile.TemporaryDirectory() as td:
            cfg = config.default_config()
            cfg["data_dir"] = td
            cfg["auto_execute_fast"] = True
            cfg["confirm_vision"] = False
            seen = []
            hooks = agent_mod.RunHooks(confirm=lambda payload: (seen.append(payload), False)[1])
            ag = agent_mod.DesktopAgent(cfg, hooks=hooks)
            plan = {"route": "fast", "say": "发送", "actions": [
                {"action": "type", "text": "hello"}, {"action": "key", "keys": "enter"}]}
            with mock.patch.object(agent_mod, "route_fast", return_value=plan), \
                    mock.patch.object(agent_mod, "execute_actions", side_effect=fake_exec):
                r0 = ag.run("帮我发送消息", auto_confirm=True)
            self.assertTrue(r0.get("cancelled"))
            self.assertEqual(len(seen), 1, "auto_confirm alone must not bypass high-risk confirmation")
            cfg["safety"].update(permanent_grant_enabled=True, permanent_grant_categories=["send"])
            with mock.patch.object(agent_mod, "route_fast", return_value=plan), \
                    mock.patch.object(agent_mod, "execute_actions", side_effect=fake_exec):
                r1 = ag.run("帮我发送消息", auto_confirm=True)
            self.assertTrue(r1.get("ok"), r1)
            self.assertEqual(len(seen), 1, "permanent grant should skip confirmation")
            entries = [json.loads(line) for line in Path(ag.paths["audit"]).read_text(encoding="utf-8").splitlines() if line.strip()]
            decisions = [e.get("decision") for e in entries if e.get("phase") == "decision"]
            self.assertEqual(decisions[-1], "approved_by_permanent_grant")
            cfg["safety"].update(permanent_grant_enabled=False)
            with mock.patch.object(agent_mod, "route_fast", return_value=plan), \
                    mock.patch.object(agent_mod, "execute_actions", side_effect=fake_exec):
                r2 = ag.run("帮我发送消息", auto_confirm=True)
            self.assertTrue(r2.get("cancelled"))
            self.assertEqual(len(seen), 2, "revocation must immediately restore confirmation")


class FakeAutoRecorder:
    """Records a tiny wav and fires auto_evt after ~30ms, enough for full voice state-machine tests."""
    instances = []
    auto_delay = 0.03

    def __init__(self, *args, **kwargs):
        self.auto_evt = threading.Event()
        self._done_evt = threading.Event()
        self.path = None
        self.cancelled = False
        FakeAutoRecorder.instances.append(self)

    def start(self, wav_path):
        self.path = Path(wav_path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_bytes(b"RIFFfake")
        threading.Timer(self.auto_delay, self.auto_evt.set).start()

    def stop(self):
        self._done_evt.set()
        return {"path": str(self.path), "duration_sec": 1.0, "auto_stop": True}

    def cancel(self):
        self.cancelled = True
        self._done_evt.set()
        self.auto_evt.set()
        try:
            self.path.unlink()
        except Exception:
            pass


class ContinuousModeTests(unittest.TestCase):
    def _api(self, td):
        cfg = config.default_config()
        cfg["data_dir"] = str(Path(td) / "data")
        cfg["voice"]["route"] = "sensevoice"
        return webui.DesktopWebApi(cfg)

    def test_continuous_two_rounds_without_manual_voice_start_then_stop_epoch_blocks_rearm(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            calls = []

            def fake_run(text, **kw):
                calls.append(text)
                return {"ok": True, "route": "fast", "say": "ok", "actions": [], "executed": 0,
                        "cancelled": False}

            texts = ["第一轮指令", "第二轮指令"]
            def fake_transcribe(*a, **k):
                return {"text": texts.pop(0), "route": "sensevoice"}
            # After the two scripted utterances, leave the mic open for stop.
            # Otherwise a third 30 ms timer races the assertion and consumes
            # a nonexistent transcript while the temp directory is removed.
            class TwoUtterances(FakeAutoRecorder):
                def start(self, wav_path):
                    if texts:
                        return super().start(wav_path)
                    self.path = Path(wav_path)
                    self.path.write_bytes(b'RIFFwaiting')

            with mock.patch.object(webui, "MicRecorder", TwoUtterances), \
                    mock.patch.object(model_client, "transcribe_wav", side_effect=fake_transcribe), \
                    mock.patch.object(api.agent, "run", side_effect=fake_run):
                r = api.set_continuous(True)
                self.assertTrue(r["ok"], r)
                deadline = time.time() + 5.0
                while len(calls) < 2 and time.time() < deadline:
                    time.sleep(0.02)
                self.assertEqual(calls, ["第一轮指令", "第二轮指令"])
                self.assertTrue(api.get_state()["continuous"])
                deadline = time.time() + 2.0
                while not api.get_state()["voice_recording"] and time.time() < deadline:
                    time.sleep(0.02)
                self.assertTrue(api.get_state()["voice_recording"])
                waiting = api._recorder
                api.set_continuous(False)
                self.assertTrue(waiting.cancelled)
                time.sleep(0.15)
                n_after_stop = len(calls)
                time.sleep(0.5)
                self.assertEqual(len(calls), n_after_stop, "late rearm worker must not restart the mic")
                self.assertFalse(api.get_state()["continuous"])
                self.assertFalse(api.get_state()["voice_recording"])

    def test_confirm_or_busy_never_schedules_mic_rearm(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            with api.lock:
                api.state.update({"continuous": True, "busy": True, "phase": "confirm"})
                api._continuous_epoch = 7
            with mock.patch.object(api, "voice_start") as vs:
                api._schedule_continuous_relisten(7)
                time.sleep(0.05)
                self.assertFalse(api._continuous_rearm_pending)
                vs.assert_not_called()

    def test_local_exit_phrase_leaves_continuous_without_model_or_submit(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)
            wav = Path(td) / "v.wav"; wav.write_bytes(b"x")
            with api.lock:
                api.state.update({"continuous": True, "voice_busy": True, "voice_transcript": ""})
                api._continuous_epoch = 4
                epoch = api._continuous_epoch
            with mock.patch.object(model_client, "transcribe_wav", return_value={"text": "退出对话"}), \
                    mock.patch.object(api.agent, "run") as run:
                api._voice_worker(str(wav), 1.0)
            run.assert_not_called()
            self.assertFalse(api.get_state()["continuous"])
            self.assertEqual(api.get_state()["mode"], "single")
            self.assertFalse(api._continuous_rearm_pending)

    def test_quiet_no_speech_in_continuous_is_info_and_reschedules(self):
        with tempfile.TemporaryDirectory() as td:
            api = self._api(td)

            class QuietRecorder:
                def stop(self):
                    raise RuntimeError("没有听到说话声或说话太短")

            with api.lock:
                api.state.update({"continuous": True, "voice_recording": True, "voice_busy": False})
                api._continuous_epoch = 3
                api._recorder = QuietRecorder()
                api._voice_stopping = False
            with mock.patch.object(api, "_schedule_continuous_relisten") as sr:
                r = api.voice_stop()
            self.assertTrue(r.get("ok"))
            self.assertTrue(r.get("cancelled"))
            self.assertEqual(api.get_state()["status_kind"], "info")
            self.assertNotEqual(api.get_state()["phase"], "error")
            sr.assert_called_once_with(3)


class LongTaskTests(unittest.TestCase):
    def _make_agent(self, td):
        cfg = config.default_config()
        cfg["data_dir"] = td
        cfg["auto_execute_fast"] = True
        cfg["confirm_vision"] = False
        return agent_mod.DesktopAgent(cfg)

    def _ok_result(self, text):
        return {"ok": True, "route": "fast", "say": "step " + text, "actions": [{"action": "key", "keys": "tab"}],
                "executed": 1, "execution": {"results": [{"index": 0, "ok": True,
                                                             "action": {"action": "key", "keys": "tab"}, "detail": "ok"}]},
                "cancelled": False, "stop_reason": ""}

    def test_three_steps_done_one_call_per_step_and_persisted(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [{"title": "step one", "success": "s1"},
                                           {"title": "step two", "success": "s2"},
                                           {"title": "step three", "success": "s3"}]}
            calls = []
            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=lambda instr, **kw: (calls.append(instr) or self._ok_result(instr))):
                r = ag.run_task("完成一个三小步任务")
            self.assertTrue(r["ok"], r)
            task = r["task"]
            self.assertEqual(task["status"], "done")
            self.assertEqual([s["status"] for s in task["steps"]], ["done", "done", "done"])
            self.assertEqual(len(calls), 3)
            tf = Path(r["task_file"])
            self.assertTrue(tf.is_file())
            on_disk = json.loads(tf.read_text(encoding="utf-8"))
            self.assertEqual(on_disk["id"], task["id"])
            audit = Path(ag.paths["audit"]).read_text(encoding="utf-8")
            for phase in ("task_plan", "task_step", "task_done"):
                self.assertIn('"phase": "' + phase + '"', audit)

    def test_stop_during_step_discards_followups(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [{"title": "a", "success": ""}, {"title": "b", "success": ""}]}
            calls = []

            def fake_run(instr, **kw):
                calls.append(instr)
                ag.stop.request_stop("user_stop")
                return self._ok_result(instr)

            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=fake_run):
                r = ag.run_task("g")
            self.assertTrue(r["cancelled"], r)
            self.assertEqual(len(calls), 1)
            self.assertEqual(r["task"]["steps"][0]["status"], "cancelled")
            self.assertNotEqual(r["task"]["steps"][1]["status"], "done")

    def test_empty_ask_retries_then_marks_failed(self):
        with tempfile.TemporaryDirectory() as td:
            ag = self._make_agent(td)
            plan = {"goal": "g", "steps": [{"title": "a", "success": ""}]}
            n = {"n": 0}

            def fake_run(instr, **kw):
                n["n"] += 1
                if n["n"] == 1:
                    return {"ok": True, "route": "vision", "say": "问一下", "actions": [{"action": "ask", "text": "?"}],
                            "executed": 1, "execution": {"results": [{"index": 0, "ok": True,
                                                                         "action": {"action": "ask", "text": "?"}}]}}
                return self._ok_result(instr)

            with mock.patch.object(model_client, "plan_task_steps", return_value=plan), \
                    mock.patch.object(ag, "run", side_effect=fake_run):
                r = ag.run_task("g")
            self.assertTrue(r["ok"], r)
            self.assertEqual(r["task"]["steps"][0]["attempts"], 2)


class DefaultSilenceTests(unittest.TestCase):
    def test_default_silence_at_least_450ms_and_400ms_pause_does_not_split(self):
        self.assertGreaterEqual(config.default_config()["voice"]["silence_ms"], 450)

        class FakeVad:
            def window_size(self): return 512
            def reset(self): pass
            def is_speech(self, samples):
                return max((abs(float(x)) for x in samples), default=0.0) > 0.02

        det = endpoint_vad.AutoEndpointVAD(FakeVad(), silence_ms=500, start_ms=120, min_speech_ms=250,
                                           pre_speech_pad_ms=320, start_timeout_ms=10000, max_seconds=20.0)
        def frame(voiced):
            if voiced:
                vals = array.array("h", [int(1400 * math.sin(2 * math.pi * 440 * i / 16000)) for i in range(512)])
                return vals.tobytes()
            return (b"\0\0" * 512)
        def feed(ms, voiced):
            evs = []
            for _ in range(max(1, round(ms / 32.0))):
                evs.extend(det.feed(frame(voiced)))
            return evs
        feed(640, True)
        evs = feed(400, False)
        self.assertFalse(any(e["type"] == "end" for e in evs), evs)
        feed(640, True)
        evs = feed(800, False)
        self.assertEqual(len([e for e in evs if e["type"] == "end"]), 1, evs)


if __name__ == "__main__":
    unittest.main(verbosity=2)
