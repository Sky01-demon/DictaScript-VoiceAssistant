"""Independent pointer end-to-end with synthetic displays, controls, and window messages."""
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
import config
import safety_gate
import script_recorder
import virtual_pointer as vp
import webui
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


class IndependentPointerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg = config.default_config()
        self.cfg.update(data_dir=str(self.root), uia_snapshot=False)
        self.cfg['model']['cloud']['ai_config_path'] = str(self.root/'unused.json')
        self.cfg['safety'].update(permanent_grant_enabled=True, permanent_grant_categories=list(safety_gate.GRANTABLE_CATEGORIES))
        self.ops = mock.Mock()
        self.native = w = FakeWindows()
        self.enterContext(mock.patch.object(wp,'_native', return_value=(w,w,w)))
        self.enterContext(mock.patch.object(wp,'time',monotonic=lambda:w.now,sleep=w.sleep))
        self.enterContext(mock.patch.object(vp,'_root',return_value=w.root))
        self.enterContext(mock.patch.object(vp,'_center',return_value=(202,308)))
        self.info = {'name':'正文','controlType':'Edit','enabled':True,'isPassword':False,'processId':w.pid}
        self.inspect = self.enterContext(mock.patch.object(vp,'_inspect',return_value=(self.info,(1,20))))
        # r36 remembers a non-actionable local identity at the end of a move.
        # Use the same synthetic window, never a live accessibility provider.
        def mark(point):
            token = wp.bind(*point,kind='click')
            return vp._pin(token, vp._fingerprint(self.info,(1,20),token))
        self.mark = self.enterContext(mock.patch.object(vp,'_mark',side_effect=mark))
        self.enterContext(mock.patch.object(actions,'_backend',return_value=(self.ops,None,None)))
        self.guard = self.enterContext(mock.patch.object(agent,'PointerGuard',side_effect=AssertionError('physical takeover monitor')))
        self.enterContext(mock.patch.object(actions,'cursor_pos',side_effect=AssertionError('real cursor read')))
        self.size=(1001,801)
        for mod in (actions,agent,vp):
            self.enterContext(mock.patch.object(mod,'screen_size',side_effect=lambda:self.size))
        self.display=mock.Mock(return_value=True)
        self.confirm=mock.Mock(return_value=False)
        self.ag=agent.DesktopAgent(self.cfg,agent.RunHooks(confirm=self.confirm,show_pointer=self.display))
        self.ag.stop.check=mock.Mock(return_value=False)
        self.ag.capture_screen=mock.Mock(side_effect=AssertionError('screen capture'))
        self.enterContext(mock.patch.object(agent,'correct_transcript',return_value={}))
        self.model=self.enterContext(mock.patch.object(agent,'ask_vision',side_effect=AssertionError('model')))

    def tearDown(self):
        self.assertFalse(self.ops.mock_calls,'a virtual action used physical input')
        self.guard.assert_not_called()

    def test_move_is_local_and_never_prompts_under_any_ordinary_confirmation_setting(self):
        self.cfg['auto_execute_fast']=False
        self.cfg['safety']['block_pointer']=True
        for cmd,expected in [('把鼠标移到屏幕中间',(500,400)),('鼠标向左移一百像素',(400,400)),
                             ('鼠标移到 311，276',(311,276)),('鼠标移到右上角',(1000,0))]:
            r=self.ag.run(cmd)
            self.assertTrue(r['ok'],r)
            self.assertEqual(r['route'],'fast')
            self.assertEqual(self.ag.pointer.position(self.size),expected)
            self.assertEqual(self.display.call_args,mock.call(*expected,kind='move'))
            self.assertTrue(r['execution']['results'][0]['verified'])
        self.assertFalse(self.native.sent)
        self.confirm.assert_not_called();self.model.assert_not_called();self.inspect.assert_not_called()
        self.ag.capture_screen.assert_not_called()

    def test_no_cursor_borrow_or_position_leak_between_sessions(self):
        for cmd in ('点击这里','鼠标移到 4000，20','移动鼠标','移动个鼠标就跳个确认','不要用鼠标向下滚'):
            self.assertEqual(self.ag.run(cmd)['executed'],0,cmd)
        self.ag.run('鼠标移到 200，250')
        self.assertIsNone(agent.DesktopAgent(self.cfg).pointer.position(self.size))
        self.size=(801,601)
        self.assertEqual(self.ag.run('点击这里')['executed'],0)
        self.inspect.assert_not_called();self.confirm.assert_not_called()

    def test_move_only_vision_never_uses_mouse_takeover_or_clicks(self):
        self.ag.capture_screen=mock.Mock(return_value={'jpeg':b'', 'jpeg_bytes':0,'sha256':'fixture',
          'model_width':1001,'model_height':801,'screen_width':1001,'screen_height':801,'retained_path':''})
        self.model.side_effect=None
        for kind in ('move','click','press'):
            a={'action':kind,'x':200,'y':300} if kind!='press' else {'action':'key','keys':'enter'}
            self.model.return_value=SimpleNamespace(raw_text=json.dumps([a]),provider='mock',endpoint='mock',model='mock',
                                                     route='local',elapsed_ms=0,prompt_chars=0)
            r=self.ag.run('鼠标移到保存按钮')
            self.assertEqual(r['executed'],int(kind=='move'),r)
        self.assertFalse(any(c.kwargs.get('watch_takeover') for c in self.ag.stop.check.call_args_list))
        self.assertFalse(self.native.sent);self.confirm.assert_not_called()

    def test_current_location_rechecks_target_before_any_message(self):
        self.ag.run('鼠标移到200，250')
        self.native.root += 99
        r=self.ag.run('点击这里')
        self.assertFalse(r['ok']);self.assertEqual(r['error_code'],'E_POINTER_TARGET')
        self.assertFalse(self.native.sent)

    def test_ordinary_background_wheel_while_other_window_is_active(self):
        w=self.native; w.active=w.focus=w.other
        self.ag.run('鼠标移到200，250')
        r=self.ag.run('用你的鼠标往下滚三格')
        self.assertTrue(r['ok'],r);self.assertTrue(r['execution']['unverified'])
        self.assertEqual(w.sent,[(w.leaf,0x20a,(-120&0xffff)<<16,(250<<16)|200)]*3)
        self.assertEqual(w.focus,w.other);self.confirm.assert_not_called()

    def test_direct_control_click_no_mouse_no_focus_no_second_method(self):
        self.info.update(name='展开',controlType='Button',patterns=['Invoke'])
        w=self.native; w.active=w.focus=w.other
        ctrl=mock.Mock();ctrl.GetRuntimeId.return_value=(1,20)
        pattern=mock.Mock()
        uia=SimpleNamespace(_run_in_uia_thread=lambda fn,timeout:fn(),auto=SimpleNamespace(ControlFromPoint=lambda x,y:ctrl),
                            info=lambda *a,**k:self.info,_pattern=lambda *a:pattern)
        with mock.patch.dict(sys.modules,{'rpa_backend':SimpleNamespace(uia=uia)}):
            r=self.ag.run('点击坐标200，250')
            self.assertTrue(r['ok'],r);pattern.Invoke.assert_called_once();ctrl.SetFocus.assert_not_called()
            pattern.Invoke.side_effect=RuntimeError('ambiguous dispatch')
            r=self.ag.run('点击坐标250，260')
            self.assertEqual(r['error_code'],'E_UIA_UNCONFIRMED')
            self.assertEqual(pattern.Invoke.call_count,2)
        self.assertFalse(w.sent);self.assertEqual(w.focus,w.other);self.confirm.assert_not_called()

    def test_risky_click_one_shot_and_no_click_if_control_changed(self):
        self.info.update(name='删除全部',controlType='Button',patterns=['Invoke'])
        def approve(plan):
            self.assertIn('delete',plan['gate']['categories'])
            self.assertTrue(plan['gate']['once'] and plan['gate']['independent'])
            self.assertFalse(plan['gate']['pointer'])
            self.info.update(name='支付')
            return True
        self.confirm.side_effect=approve
        r=self.ag.run('点击200，250',auto_confirm=True,allow_high_risk=True)
        self.assertFalse(r['ok']);self.confirm.assert_called_once()
        self.assertFalse(self.native.sent)

    def test_dry_run_and_stop_do_not_change_position(self):
        r=self.ag.run('指针移到屏幕中央',dry_run=True)
        self.assertTrue(r['dry_run']);self.display.assert_not_called()
        def halt(*args,**kwargs):
            self.ag.stop.request_stop('user_stop');return True
        self.display.side_effect=halt
        self.assertTrue(self.ag.run('指针移到左上角')['cancelled'])
        self.assertIsNone(self.ag.pointer.position(self.size))

    def test_no_replay_or_real_fallback_for_failed_gesture(self):
        self.native.focus=self.native.other
        r=self.ag.run('点击200，250')
        self.assertFalse(r['ok']);self.assertFalse(self.native.sent)
        r=self.ag.run('鼠标移到200，250')
        self.assertTrue(r['ok'])
        steps,failures=script_recorder._build_steps(r['actions'],r['execution'],{},0,{})
        self.assertFalse(steps);self.assertTrue(failures)

    def test_window_drag_interpolates_without_physical_device(self):
        r=self.ag.run('从200，250拖到300，290')
        self.assertTrue(r['ok'],r)
        self.assertEqual((self.native.sent[0][1],self.native.sent[-1][1]),(0x201,0x202))
        self.assertEqual(self.ag.pointer.position(self.size),(300,290))
        self.assertTrue(r['execution']['unverified']);self.confirm.assert_not_called()

    def test_mode_switch_is_deliberate_persistent_and_not_speech_opt_in(self):
        file=self.root/'prefs.json';api=webui.DesktopWebApi(self.cfg,str(file))
        self.assertEqual(api.get_state()['pointer_mode'],'independent')
        self.assertFalse(api.set_pointer_mode('system')['ok'])
        self.assertTrue(api.set_pointer_mode('physical')['ok'])
        self.assertFalse(safety_gate.independent(config.load_config(file)))
        self.assertTrue(api.submit('开启独立指针')['ok'])
        self.assertTrue(safety_gate.independent(config.load_config(file)))
        self.assertIsNone(api._handle_local_ui_command('开启系统鼠标'))

    def test_mixed_global_input_and_background_gesture_denied(self):
        d=safety_gate.assess('在这里点击再输入', [{'action':'click'},{'action':'type','text':'hello'}], self.cfg)
        self.assertTrue(d.blocked and d.independent)
        self.assertEqual(d.block_code,'E_POINTER_MIXED_INPUT')


if __name__=='__main__':
    unittest.main()
