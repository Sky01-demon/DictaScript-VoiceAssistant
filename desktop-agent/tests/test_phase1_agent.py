"""Offline contracts for routing, execution and cancellation, not model acceptance.

Only local waits run for real. Other calls stop at a boundary, use receipt
structures as test inputs, or deliberately exercise exceptions/cancellation.
"""
from __future__ import annotations

from contextlib import redirect_stderr, redirect_stdout
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / 'desktop-agent'), str(ROOT / 'src-python')]

import actions
import agent
import config
import model_client
import router
import safety_gate
import script_recorder
import task_runner


class RouteAndGate(unittest.TestCase):
    def test_negated_commands_do_not_capture_or_dispatch(self):
        for instruction in ('不要截图', '请先别刷新页面', '别切换窗口', '不要在画布上画圆',
                            '为什么刷新页面？', '别放大窗口', '不需要按删除键', '不要再输入了'):
            with self.subTest(instruction=instruction):
                self.assertEqual(router.route_fast(instruction)['actions'], [])
        self.assertEqual(router.route_fast('截图')['actions'][0]['action'], 'screenshot')
        self.assertEqual(router.route_fast('刷新页面')['actions'][0]['keys'], 'ctrl+r')

    def test_long_close_title_must_not_become_an_implicit_target(self):
        target = '很长的文档标题' * 4
        self.assertEqual(router.route_fast(f'关闭{target}窗口')['actions'],
                         [{'action':'window_close', 'title':target}])
        self.assertFalse(router.route_fast(f'关闭{target * 5}窗口')['actions'])

    def test_disabled_fast_command_is_not_a_vision_fallback(self):
        for instruction in ('按回车', '复制', '打开计算器', '截图', '等待 300 毫秒'):
            with self.subTest(instruction=instruction):
                result = router.route_fast(instruction, {'safety': {'allowed_actions':['ask']}})
                self.assertEqual(result['actions'], [])
                self.assertEqual(result['error_code'], 'E_FAST_DISALLOWED')

    def test_multiline_dictation_is_data_not_a_second_command(self):
        content = '第一行\n不要截图\n刷新页面'
        raw = '输入文字：' + content
        plan = router.route_fast(raw)
        self.assertEqual(plan['actions'], [{'action':'type', 'text':content}])
        self.assertIn('send', safety_gate.assess(raw, plan['actions']).categories)

    def test_modifier_order_does_not_hide_sensitive_keys(self):
        for keys, risk in [('shift+delete','delete'), ('ctrl+backspace','delete'),
                           ('ctrl+shift+w','close'), ('shift+ctrl+s','save_write'),
                           ('shift+control+return','send')]:
            with self.subTest(keys=keys):
                gate = safety_gate.assess('执行', [{'action':'hotkey','keys':keys}],
                                          {'safety':{'enabled':False}})
                self.assertIn(risk, gate.categories)
                self.assertTrue(gate.requires_confirmation)
        self.assertFalse(safety_gate.assess('复制', [{'action':'hotkey','keys':'ctrl+c'}]).requires_confirmation)

    def test_credential_labels_and_invalid_permanent_grant(self):
        a = {'action':'settext', 'target_label':'Edit「一次性验证码」', 'text':'placeholder'}
        self.assertIn('credential', safety_gate.assess('写入', [a]).categories)
        cfg = {'safety':{'permanent_grant_enabled':'false', 'permanent_grant_categories':['send']}}
        self.assertFalse(safety_gate.permanent_grant_allows(cfg, ['send']))

    def test_old_grants_never_cover_payment_or_credential_even_in_a_mixed_batch(self):
        cfg = {'safety':{'enabled':False, 'permanent_grant_enabled':True,
                         'permanent_grant_categories':['credential', 'payment', 'send']}}
        state = safety_gate.permanent_grant_state(cfg)
        self.assertEqual(state['categories'], ['send'])
        self.assertTrue(safety_gate.permanent_grant_allows(cfg, ['send']))
        for category, name in [('payment','确认付款'), ('credential','输入验证码')]:
            with self.subTest(category=category):
                self.assertNotIn(category, state['grantable'])
                self.assertFalse(safety_gate.permanent_grant_allows(cfg, ['send', category]))
                gate = safety_gate.assess('开始', [{'action':'press', 'target_label':f'Button「{name}」'}], cfg)
                self.assertIn(category, gate.categories)
                self.assertTrue(gate.once and gate.requires_confirmation)


class AgentBoundaries(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        cfg = config.default_config()
        cfg.update(data_dir=str(self.root), uia_snapshot=False)
        self.ag = agent.DesktopAgent(cfg)
        self.ag.stop.check = Mock(side_effect=lambda **kw: self.ag.stop.event.is_set())
        for mod in (agent, actions):
            self.enterContext(patch.object(mod, 'screen_size', return_value=(900, 600)))
        self.enterContext(patch.object(actions, '_backend', return_value=(None,None,None)))
        self.enterContext(patch.object(agent.window_pointer, 'scene_window', return_value=None))
        self.enterContext(patch('uia_snapshot.parse_local_click_text', return_value=''))
        for obj, attr in [(model_client, '_local_post'), (model_client, '_post_cloud'),
                          (agent, 'ask_vision'), (model_client, 'answer_text'), ('PIL.ImageGrab', 'grab')]:
            stub = patch(f'{obj}.{attr}') if isinstance(obj, str) else patch.object(obj, attr)
            forbidden = self.enterContext(stub)
            forbidden.side_effect = AssertionError(attr)
            self.addCleanup(forbidden.assert_not_called)

    def test_wait_receipt_verifies_only_a_wait(self):
        result = self.ag.run('等待 100 毫秒')
        self.assertTrue(result['ok'], result)
        self.assertEqual(result['executed'], 1)
        self.assertTrue(task_runner._action_completion({'kind':'action','title':'等待 100 毫秒'}, result))
        for title in ('保存文件', '打开记事本', '等待 500 毫秒'):
            self.assertFalse(task_runner._action_completion({'kind':'action', 'title':title}, result))
        self.assertFalse(task_runner._action_completion({'kind':'observe', 'title':'等待 100 毫秒'}, result))

    def test_partial_receipts_and_explicit_verify_failures_are_not_success(self):
        result = self.ag.run('等待 100 毫秒')
        receipt = result['execution']
        self.assertTrue(result['ok'])
        for change in ({'results': []}, {'verify_failed':True}, {'error_code':'E_UNCONFIRMED'}):
            with self.subTest(change=change), patch.object(agent, 'execute_actions', return_value=dict(receipt, **change)):
                self.assertFalse(self.ag.run('等待 100 毫秒')['ok'])
        row = receipt['results'][0]
        for change in ({'verified':False}, {'index':3}, {'action':{'action':'open'}}, {'partial':True}):
            modified = dict(result, execution=dict(receipt, results=[dict(row, **change)]))
            self.assertFalse(task_runner._action_completion({'kind':'action','title':'等待 100 毫秒'}, modified))

    def test_read_only_step_cannot_execute_even_an_allowed_local_wait(self):
        with patch.object(agent, 'execute_actions') as execute:
            for kind in ('observe', 'reply', 'invalid'):
                result = self.ag.run('等待 100 毫秒', task_step=True, task_kind=kind, auto_confirm=True)
                self.assertEqual(result['error_code'], 'E_TASK_READ_ONLY')
                self.assertFalse(result['actions'])
        execute.assert_not_called()

    def test_literal_read_only_request_rejects_embedded_shortcut(self):
        with patch.object(agent, 'execute_actions') as execute:
            result = self.ag.run('只查看刷新页面按钮')
            self.assertEqual(result['error_code'], 'E_TASK_READ_ONLY')
            self.assertEqual(result['executed'], 0)
        execute.assert_not_called()

    def test_sensitive_task_fields_do_not_reach_disk(self):
        runner = task_runner.TaskRunner(self.ag)
        self.addCleanup(self.ag.stop.remove_listener, runner._listener)
        private = '验证码：测试占位符'
        task = dict(id='TASK-test', goal=private, steps=[{'title':'步骤','answer':private}], say=private)
        file = Path(runner._save(task))
        self.assertNotIn(private, file.read_text('utf-8'))
        self.assertEqual(task['goal'], private)
        self.assertEqual(task['steps'][0]['answer'], private)

    def test_stop_after_correction_before_capture(self):
        def stop(*args):
            self.ag.stop.request_stop('user_stop')
            return {}
        with patch.object(agent, 'correct_transcript', side_effect=stop), patch.object(self.ag, 'capture_screen') as grab:
            self.assertTrue(self.ag.run('观察当前画面')['cancelled'])
        grab.assert_not_called()

    def test_stop_during_capture_never_submits_a_frame_or_corrects_typed_input(self):
        self.ag._submission.is_voice = False
        def stop(*args):
            self.ag.stop.request_stop('hotkey')
            return {}
        with patch.object(agent, 'correct_transcript') as correction, patch.object(self.ag, 'capture_screen', side_effect=stop):
            self.assertTrue(self.ag.run('观察当前画面')['cancelled'])
        correction.assert_not_called()

    def test_stop_while_task_is_being_published_prevents_planning(self):
        self.ag._submission.armed = True
        self.ag.stop.request_stop('hotkey')
        with patch.object(model_client, 'plan_task_steps') as plan:
            result = self.ag.run_task('检查当前状态')
        self.assertTrue(result['cancelled'])
        self.assertTrue(self.ag._submission.armed)
        plan.assert_not_called()

    def test_stop_during_blocking_planning_drops_late_error_and_recorded_prefix(self):
        self.ag.record_start('任务保护')
        self.assertTrue(self.ag.run('等待 100 毫秒')['ok'])
        entered, release, exited = threading.Event(), threading.Event(), threading.Event()
        def unavailable(*args):
            entered.set()
            try:
                release.wait(5)
                raise TimeoutError('private service detail')
            finally:
                exited.set()
        result = {}
        with patch.object(model_client, 'plan_task_steps', side_effect=unavailable), patch.object(self.ag, 'run') as execute:
            t = threading.Thread(target=lambda: result.update(self.ag.run_task('检查当前状态')))
            t.start()
            try:
                self.assertTrue(entered.wait(2))
                self.ag.stop.request_stop('user_stop')
                t.join(1)
                self.assertFalse(t.is_alive())
                self.assertTrue(result['cancelled'])
            finally:
                release.set()
                t.join(2)
                self.assertTrue(exited.wait(2))
        execute.assert_not_called()
        session = script_recorder.read_session(self.ag.paths)
        self.assertTrue(session['failures'])
        self.assertNotIn('private service detail', repr(result))
        self.assertEqual(json.loads(Path(result['task_file']).read_text('utf-8'))['status'], 'cancelled')

    def test_deadline_is_enforced_within_a_wait(self):
        result = self.ag.run('等待 500 毫秒', task_step=True, task_deadline=time.monotonic() + .1)
        self.assertTrue(result['cancelled'])
        self.assertEqual(result['stop_reason'], 'task_timeout')
        self.assertEqual(result['executed'], 0)

    def test_native_focus_change_during_confirmation_cannot_retarget_keys(self):
        self.ag.hooks.confirm = Mock(return_value=True)
        with patch.object(agent.host_window, 'bound', return_value=True), \
                patch.object(agent.window_pointer, 'work_hwnd', side_effect=[111,111,222]), \
                patch.object(agent, 'execute_actions') as dispatch:
            res = self.ag.run('保存')
        self.assertEqual(res['stop_reason'], 'input_target_changed')
        self.ag.hooks.confirm.assert_called_once()
        dispatch.assert_not_called()

    def test_planner_does_not_inherit_sensitive_grants(self):
        self.ag.cfg['safety'].update(permanent_grant_enabled=True, permanent_grant_categories=['save_write'])
        with patch.object(agent, 'execute_actions') as dispatch:
            result = self.ag.run('保存', task_step=True)
        self.assertTrue(result['gate']['once'])
        self.assertEqual(result['error_code'], 'E_CONFIRM_REQUIRED')
        dispatch.assert_not_called()

    def test_no_backdoor_through_internal_auto_confirm_for_sensitive_input(self):
        self.ag.cfg['safety'].update(permanent_grant_enabled=True, permanent_grant_categories=['credential','payment'])
        with patch.object(agent, 'execute_actions') as dispatch:
            for phrase in ('输入密码', '输入确认付款'):
                result = self.ag.run(phrase, auto_confirm=True, allow_high_risk=True)
                self.assertTrue(result['gate']['once'])
                self.assertEqual(result['error_code'], 'E_CONFIRM_REQUIRED')
        dispatch.assert_not_called()

    def test_noninteractive_cli_rejects_piped_consent_or_external_audio(self):
        with patch.object(agent, '_install_diagnostics'), patch.object(agent, 'load_config', return_value=self.ag.cfg), \
                patch.object(agent, 'transcribe_wav') as transcribe, patch.object(agent, 'execute_actions') as execute:
            for argv in (['--json','保存'], ['--json','--wav','untrusted.wav']):
                with self.subTest(argv=argv), patch.object(sys, 'stdin', io.StringIO('y\n')), \
                        redirect_stdout(io.StringIO()) as out, redirect_stderr(io.StringIO()):
                    self.assertEqual(agent.main(argv), 1)
                    self.assertEqual(json.loads(out.getvalue())['error_code'], 'E_CONFIRM_REQUIRED')
        execute.assert_not_called()
        transcribe.assert_not_called()


if __name__ == '__main__':
    unittest.main()
