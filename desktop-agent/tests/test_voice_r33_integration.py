"""No real pointer, desktop, browser, cloud, user documents or microphone."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
import agent
import app_launch
import config
import page_export
import router
import safety_gate
import webui


class LocalCommands(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = config.default_config()
        self.cfg['data_dir'] = tmp.name
        self.cfg['model']['cloud']['ai_config_path'] = str(self.root/'no-ai.json')
        self.cfg['confirm_vision'] = False
        # These r33 cases exercise the opt-in system pointer compatibility mode.
        self.cfg['safety'].update(pointer_mode='physical', permanent_grant_enabled=True,
                                  permanent_grant_categories=list(safety_gate.GRANTABLE_CATEGORIES))
        self.confirm = mock.Mock(return_value=True)
        self.ag = agent.DesktopAgent(self.cfg, agent.RunHooks(confirm=self.confirm))
        self.ag.capture_screen = mock.Mock(side_effect=AssertionError('no screenshots'))
        self.ag.stop.check = mock.Mock(return_value=False)
        self.ops = mock.Mock()
        self.ops.click.return_value = self.ops.hotkey.return_value = {'success':True}
        self.enterContext(mock.patch.object(actions, '_backend', return_value=(self.ops,None,None)))
        self.enterContext(mock.patch.object(agent, '_probe_coordinate_targets'))
        self.enterContext(mock.patch.object(agent, 'correct_transcript', side_effect=AssertionError('unexpected text model')))
        self.enterContext(mock.patch.object(agent, 'ask_vision', side_effect=AssertionError('unexpected vision')))
        for mod in (agent,actions):
            self.enterContext(mock.patch.object(mod,'screen_size',return_value=(1001,1001)))
        self.guard = self.enterContext(mock.patch.object(agent,'PointerGuard'))
        self.monitor = self.guard.return_value.__enter__.return_value
        self.monitor.taken_over.return_value = False

    def run_plan(self, batch, **kwargs):
        with mock.patch.object(agent,'route_fast',return_value={'actions':batch,'say':'已完成游戏'}):
            return self.ag.run('执行动作', **kwargs)

    def test_keyword_paths_and_non_commands(self):
        for phrase, key in [('帮我按下 W','w'),('按一下空格键','space'),('按右键盘上的W',None),('按向右键','right')]:
            r = router.route_fast(phrase, self.cfg)
            self.assertEqual((r or {}).get('actions'),[{'action':'key','keys':key}] if key else None)
        for phrase in ('我需要你现在帮我操控这个游戏，让我获胜','我让你操控','我现在要你赶紧操控',
                       '开始采集吧','TXT文本','采集了吗？给我看一下','不，你并没有帮我运行'):
            r = self.ag.run(phrase)
            self.assertEqual((r['executed'], r['actions']), (0, []), phrase)
        self.ag.capture_screen.assert_not_called()
        self.guard.assert_not_called()
        self.assertFalse(self.ops.mock_calls)

    def test_local_targets_are_never_model_actions(self):
        for name in ('app_launch','page_export'):
            self.cfg['safety']['allowed_actions'].append(name)
            with self.assertRaises(actions.ActionPlanError):
                actions.validate_action({'action':name,'app':'wechat','format':'txt'},self.cfg)
        self.cfg['safety']['allowed_open_apps']=['calc']
        self.assertEqual(router.route_fast('帮我运行微信',self.cfg)['actions'],[])

    def test_verified_app_launch_and_unverified_failure_are_honest(self):
        for ok in (True,False):
            detail='微信窗口已在前台。' if ok else '已请求启动，但未能确认切到前台。'
            with mock.patch.object(app_launch,'run',return_value={'ok':ok,'verified':ok,'detail':detail}) as execute:
                r=self.ag.run('帮我运行微信')
                self.assertEqual((r['ok'],r['route'],r['say']),(ok,'fast',detail))
                self.assertEqual(execute.call_args.args[0],{'action':'app_launch','app':'wechat','activate_only':False})
        self.ag.capture_screen.assert_not_called()
        self.guard.assert_not_called()
        self.assertFalse(self.ops.mock_calls)

    def test_export_pins_before_one_shot_consent_and_never_leaks_binding(self):
        cmd='然后采集这个页面的所有信息放在桌面的表格里'
        order=[]
        def bind(stop):
            order.append('bound')
            return {'ok':True,'target':('pinned-tab-private',)}
        def run(a,stop,*,target):
            self.assertEqual(target,('pinned-tab-private',))
            self.assertEqual(a,{'action':'page_export','format':'xlsx'})
            order.append('saved')
            return {'ok':True,'verified':True,'detail':'已核验桌面文件。'}
        def approve(plan):
            self.assertNotIn('pinned-tab-private',str(plan))
            self.assertTrue(plan['gate']['once'])
            order.append('consent')
            return True
        self.confirm.side_effect=approve
        with mock.patch.object(page_export,'bind_target',side_effect=bind),mock.patch.object(page_export,'run',side_effect=run):
            dry = self.ag.run(cmd,dry_run=True)
            self.assertEqual(order,[])
            self.assertTrue(dry['gate']['once'])
            res = self.ag.run(cmd,auto_confirm=True,allow_high_risk=True)
            self.assertEqual(order,['bound','consent','saved'])
            self.assertEqual(res['say'],'已核验桌面文件。')
        self.assertNotIn('pinned-tab-private',Path(self.ag.paths['audit']).read_text('utf8'))
        self.assertNotIn('pinned-tab-private',json.dumps(res))
        self.assertFalse(self.ops.mock_calls)
        self.guard.assert_not_called()

    def test_one_shot_cannot_be_skipped_by_grant_or_cli_flags(self):
        for kind in ('click','drag','move','scroll'):
            a={'action':kind,'x':15,'y':15,'x2':95,'y2':95,'target_label':'Button「前进」'}
            self.confirm.return_value=False
            r=self.run_plan([a],auto_confirm=True,allow_high_risk=True)
            self.assertTrue(r['cancelled'] and r['gate']['pointer'] and r['gate']['once'],r)
        self.assertEqual(self.confirm.call_count,4)
        self.guard.assert_not_called()
        self.assertFalse(self.ops.mock_calls)

    def test_hardware_motion_cancels_remainder_including_key(self):
        def click(*a,**kw):
            self.monitor.taken_over.return_value=True
            return {'success':True}
        self.ops.click.side_effect=click
        r=self.run_plan([{'action':'click','x':11,'y':15,'verify':False}, {'action':'key','keys':'space'}])
        self.assertEqual(r['stop_reason'],'takeover')
        self.assertNotIn('完成游戏',r['say'])
        self.ops.hotkey.assert_not_called()
        self.ops.click.assert_called_once()
        self.guard.return_value.__exit__.assert_called_once()

    def test_drag_stops_mid_stroke_and_does_not_replay(self):
        def drag(*args,should_stop,**kw):
            self.assertFalse(should_stop()); self.monitor.taken_over.return_value=True
            self.assertTrue(should_stop())
            return {'success':False,'stopped':True,'released':True,'down_sent':True}
        self.ops.drag.side_effect=drag
        r=self.run_plan([{'action':'drag','x':1,'y':1,'x2':50,'y2':70}, {'action':'move','x':8,'y':19}])
        self.assertTrue(r['cancelled'])
        self.assertEqual(r['stop_reason'],'takeover')
        self.assertTrue(r['execution']['results'][0]['released'])
        self.ops.click.assert_not_called()

    def test_unavailable_monitor_is_not_permission_to_move(self):
        self.guard.return_value.__enter__.side_effect=RuntimeError('保护不可用')
        r=self.run_plan([{'action':'move','x':1,'y':2}])
        self.assertFalse(r['ok']);self.assertEqual(r['error_code'],'E_POINTER_GUARD')
        self.assertFalse(self.ops.mock_calls)

    def test_pointer_block_setting_persists_and_ignores_old_grants(self):
        cfg=self.root/'settings.json';api=webui.DesktopWebApi(self.cfg,str(cfg))
        self.assertTrue(api.submit('不要抢鼠标')['ok'])
        self.assertTrue(config.load_config(cfg)['safety']['block_pointer'])
        r=self.run_plan([{'action':'move','x':1,'y':2}])
        self.assertEqual(r['error_code'],'E_POINTER_BLOCKED')
        self.confirm.assert_not_called();self.guard.assert_not_called()
        self.assertFalse(self.ops.mock_calls)
        self.assertFalse(safety_gate.needs_pointer([{'action':'scroll','amount':1}]))

    def test_weak_pixel_change_is_not_proof_or_a_second_click(self):
        with mock.patch.object(actions,'_wait_region_stable',return_value=True), \
                mock.patch.object(actions,'_foreground_sig',return_value=('2','target')), \
                mock.patch.object(actions,'_grab_gray_region',return_value=object()), \
                mock.patch.object(actions,'_wait_click_effect',return_value={'changed':True,'by':'region'}):
            r=self.run_plan([{'action':'click','x':50,'y':50}])
        self.ops.click.assert_called_once()
        self.assertFalse(r['execution']['results'][0]['verified'])
        self.assertTrue(r['execution']['unverified'])
        self.assertIn('尚未确认',r['say'])

    def test_readonly_edit_and_unsupported_invoke_never_fallback_to_mouse(self):
        fake=mock.Mock();fake._run_in_uia_thread.side_effect=lambda f,**kw:f()
        fake._resolve_control.return_value=SimpleNamespace(IsEnabled=True,IsOffscreen=False)
        for name,pattern in [('press',None),('settext',SimpleNamespace(IsReadOnly=True))]:
            fake._pattern.return_value=pattern
            with mock.patch.dict(sys.modules,{'rpa_backend':SimpleNamespace(uia=fake)}):
                r=actions.execute_actions([{'action':name,'element':{}},{'action':'key','keys':'space'}])
            self.assertEqual(r['error_code'],'E_UIA_UNCONFIRMED')
            self.assertEqual(r['attempted'],1)
        fake.click.assert_not_called();fake.set_value.assert_not_called()
        self.assertFalse(self.ops.mock_calls)


if __name__ == '__main__':
    unittest.main()
