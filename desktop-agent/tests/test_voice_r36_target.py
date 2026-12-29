"""No real windows, mouse, display capture, UIA provider, or model."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import model_client
import pointer_commands
import virtual_pointer as vp
import webui
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


class TargetTests(unittest.TestCase):
    def setUp(self):
        self.cfg=config.default_config()
        self.cfg.update(data_dir=self.enterContext(tempfile.TemporaryDirectory()),uia_snapshot=False,confirm_vision=False)
        self.cfg['safety'].update(permanent_grant_enabled=True, permanent_grant_categories=['coordinate_click','send','delete'])
        self.show=mock.Mock(return_value=True)
        self.confirm=mock.Mock(return_value=True)
        self.ag=agent.DesktopAgent(self.cfg,agent.RunHooks(show_pointer=self.show,confirm=self.confirm))
        self.ag.stop.check=mock.Mock(return_value=False)
        self.native=w=FakeWindows()
        self.enterContext(mock.patch.object(wp,'_native',return_value=(w,w,w)))
        self.enterContext(mock.patch.object(wp,'time',monotonic=lambda:w.now,sleep=w.sleep))
        self.enterContext(mock.patch.object(vp,'_root',return_value=w.root))
        for mod in (agent,actions,vp):
            self.enterContext(mock.patch.object(mod,'screen_size',return_value=(1001,801)))
        self.info=dict(name='确定',controlType='Edit',processId=w.pid,enabled=True,isPassword=False,offscreen=False)
        self.ctrl=mock.Mock(IsPassword=False)
        self.ctrl.GetRuntimeId.return_value=(1,2,3)
        self.pattern=mock.Mock()
        self.uia=SimpleNamespace(auto=SimpleNamespace(ControlFromPoint=mock.Mock(return_value=self.ctrl)),
            info=lambda *a,**kw:self.info, _run_in_uia_thread=lambda fn,timeout:fn(),_pattern=lambda *a:self.pattern)
        self.enterContext(mock.patch.dict(sys.modules,{'rpa_backend':SimpleNamespace(uia=self.uia)}))
        self.ops=mock.Mock()
        self.enterContext(mock.patch.object(actions,'_backend',return_value=(self.ops,None,None)))
        self.guard=self.enterContext(mock.patch.object(agent,'PointerGuard',side_effect=AssertionError('no physical route')))
        self.ag.capture_screen=mock.Mock(return_value={'jpeg':b'', 'jpeg_bytes':0,'sha256':'test-only',
            'model_width':1001,'model_height':801,'screen_width':1001,'screen_height':801,'retained_path':''})
        self.corr=self.enterContext(mock.patch.object(agent,'correct_transcript',return_value={}))
        self.ask=self.enterContext(mock.patch.object(agent,'ask_vision',return_value=self.response('click')))
        self.action={'action':'click','x':200,'y':300}

    def tearDown(self):
        self.guard.assert_not_called();self.assertFalse(self.ops.mock_calls)
        self.ctrl.SetFocus.assert_not_called()

    def response(self,kind):
        plan=[{'action':kind,'x':200,'y':300}]
        return SimpleNamespace(raw_text=json.dumps(plan),provider='mock',endpoint='mock',model='mock',route='local',elapsed_ms=0,prompt_chars=0)

    def test_cancelled_at_entry_wins_over_missing_target_or_size_change(self):
        for binding in (None, self.ag.pointer.bind(self.action,(1001,801))):
            with mock.patch.object(vp,'screen_size',side_effect=AssertionError('no measurement after stop')):
                r=self.ag.pointer.perform(self.action,(111,222),binding,lambda:True)
            self.assertTrue(r['cancelled']);self.assertFalse(r['ok']);self.assertNotIn('变化',r['detail'])
        self.assertFalse(self.native.sent);self.show.assert_not_called()

    def test_stop_during_measurement_revalidation_and_failed_inspection(self):
        b=self.ag.pointer.bind(self.action,(1001,801))
        for stage in ('window','fingerprint','error','during_paint'):
            stopped=[]
            def interrupt(*a,**kw):
                stopped.append(1)
                if stage=='error':raise RuntimeError('provider changed')
                return (self.info,(1,2,8)) if stage=='fingerprint' else False
            obj,attr={'window':(wp,'matches'),'fingerprint':(vp,'_inspect'),'error':(vp,'_inspect'),
                      'during_paint':(self.ag.pointer,'display')}[stage]
            with self.subTest(stage=stage),mock.patch.object(obj,attr,side_effect=interrupt):
                r=self.ag.pointer.perform(self.action,(1001,801),b,lambda:bool(stopped))
                self.assertTrue(r['cancelled']);self.assertFalse(r['ok']);self.assertNotIn('变化',r['detail'])
        self.assertFalse(self.native.sent)

    def test_no_subject_pointing_cannot_trigger_click_under_any_approval_policy(self):
        self.info.update(controlType='Button',patterns=['Invoke'])
        for text in ('指向确定按钮','移到确定按钮','point at OK','请你帮我指向确定按钮',
                     '移至确定按钮','把你的鼠标移到确定按钮','Please point to OK','move to OK',
                     'Hover over OK','指向关闭标签页按钮','指向刷新页面按钮'):
            for enabled in (False,True):
                with self.subTest(text=text,confirm=enabled):
                    self.cfg['confirm_vision']=enabled
                    r=self.ag.run(text,auto_confirm=not enabled,allow_high_risk=True)
                    self.assertEqual(r['executed'],0,r);self.assertEqual(r['actions'],[])
                    self.assertIn('只要求定位',r['say'])
        self.confirm.assert_not_called();self.pattern.Invoke.assert_not_called();self.uia.auto.ControlFromPoint.assert_not_called()
        self.assertFalse(self.native.sent)

    def test_unsafe_extras_are_not_silently_downgraded_to_partial_plan(self):
        self.corr.return_value={'ok':True,'text':'按下空格键'}
        for action in [{'action':'key','keys':'enter'},self.action,{'action':'scroll','direction':'down'},
                       {'action':'type','text':'NO'}, {'action':'open','app':'calc'}]:
            self.ask.return_value.raw_text=json.dumps([dict(self.action,action='move'),action])
            r=self.ag.run('指向确定按钮',auto_confirm=True,allow_high_risk=True)
            self.assertEqual((r['executed'],r['actions']),(0,[]),r)
        self.corr.assert_not_called();self.show.assert_not_called();self.confirm.assert_not_called()

    def test_task_step_cannot_turn_point_at_into_an_action(self):
        r=self.ag.run('【长任务 1/1】总目标：point at OK\n当前子步骤：点击确定按钮\n完成标志：对话框关闭',
                      task_step=True,auto_confirm=True,allow_high_risk=True)
        self.assertEqual(r['executed'],0)
        for goal,title in [('point at OK','点击确定按钮'), ('查看此项','指向确定按钮')]:
            with mock.patch.object(model_client,'plan_task_steps',return_value={'steps':[{'title':title,'kind':'action'}]}):
                r=self.ag.run_task(goal,max_retries=0)
            self.assertEqual(r['executed'],0);self.assertFalse(r['ok'])
        self.assertFalse(self.native.sent);self.confirm.assert_not_called()

    def test_retain_move_only_and_explicit_click_intents(self):
        self.ask.return_value=self.response('move')
        for text in ('指向确定按钮','移到确定按钮','point at OK'):
            r=self.ag.run(text);self.assertTrue(r['ok']);self.assertEqual(r['executed'],1)
        self.confirm.assert_not_called();self.assertFalse(self.native.sent)
        for t in ('点击确定按钮','输入文字：指向确定按钮','click OK','移动窗口','把这个文件移到桌面'):
            self.assertFalse(pointer_commands.pointing_only(t),t)

    def test_benign_named_press_instead_of_move_never_dispatches(self):
        self.cfg['uia_snapshot']=True
        snap={'window':{'hwnd':self.native.root},'elements':[{'num':1,'controlType':'Button','name':'确定',
              'isPassword':False,'patterns':['Invoke'],'descriptor':{'window':{'hwnd': self.native.root},'path':[]}}]}
        self.ask.return_value.raw_text=json.dumps([{'action':'press','target':1}])
        with mock.patch('uia_snapshot.capture',return_value=snap),mock.patch.object(agent,'execute_actions') as execute:
            for text in ('指向确定按钮','移到确定按钮','point at OK','请 只 指 向 确 定 按 钮'):
                r=self.ag.run(text,auto_confirm=True,allow_high_risk=True)
                self.assertEqual(r['executed'],0,r);self.assertEqual(r['actions'],[])
            execute.assert_not_called()
        self.confirm.assert_not_called()

    def test_cross_turn_control_change_same_window_rejected(self):
        for change in ('child','birth','name','rid','area','dpi'):
            with self.subTest(change=change):
                r=self.ag.run('鼠标移到200，250');self.assertTrue(r['ok'],r)
                if change=='child': self.native.child_id+=1
                if change=='birth': self.native.birth+=1
                if change=='name': self.info['name']='另一处正文'
                if change=='rid': self.ctrl.GetRuntimeId.return_value=(1,2,8)
                if change=='area': self.info['bounds']={'x':210,'y':260}
                if change=='dpi': self.native.dpi=120
                r=self.ag.run('点击这里');self.assertEqual(r.get('error_code'),'E_POINTER_TARGET',r)
        self.assertFalse(self.native.sent);self.confirm.assert_not_called()

    def test_unknown_identity_allows_position_but_not_future_press(self):
        with mock.patch.object(vp,'_mark',side_effect=TimeoutError):
            self.assertTrue(self.ag.run('鼠标移到200，250')['ok'])
        r=self.ag.run('点击这里');self.assertEqual(r.get('error_code'),'E_POINTER_TARGET')
        self.assertFalse(self.native.sent)

    def test_previous_control_is_usable_if_unchanged_and_different_app_is_active(self):
        self.info.update(controlType='Button',patterns=['Invoke'])
        self.assertTrue(self.ag.run('鼠标移到200，250')['ok'])
        self.native.active=self.native.focus=self.native.other
        r=self.ag.run('点击这里');self.assertTrue(r['ok'],r)
        self.pattern.Invoke.assert_called_once();self.assertEqual(self.native.focus,self.native.other)

    def test_window_switch_during_capture_or_model_wait_blocks_coordinate_plan(self):
        for phase in ('capture','model','replacement','resize'):
            self.native.active=self.native.root
            def change(*args,**kwargs):
                if phase=='replacement':self.native.birth+=1
                elif phase=='resize':self.native.origin[self.native.root]=(39,45)
                else:self.native.active=self.native.other
                return self.ag.capture_screen.return_value if phase=='capture' else self.response('click')
            self.ag.capture_screen.side_effect=change if phase=='capture' else None
            self.ask.side_effect=None if phase=='capture' else change
            r=self.ag.run('选择蓝色区域',auto_confirm=True)
            self.assertEqual(r.get('error_code'),'E_POINTER_TARGET',r);self.assertEqual(r['executed'],0)
        self.assertFalse(self.native.sent)

    def test_unchanged_model_target_executes_normally(self):
        r=self.ag.run('选择蓝色区域');self.assertTrue(r['ok'],r)
        self.assertEqual([m[1] for m in self.native.sent],[0x201,0x202]);self.confirm.assert_not_called()

    def test_gui_initializes_physical_pixels_before_webview(self):
        class StopBeforeWindow(BaseException):pass
        seen=[]
        def check(*a,**kw):
            seen.append('screen');raise StopBeforeWindow
        with mock.patch.object(actions,'_ensure_physical_pixels',side_effect=lambda:seen.append('dpi')), \
             mock.patch.object(webui,'_screen_size',side_effect=check), \
             mock.patch.dict(sys.modules,{'webview':SimpleNamespace()}),self.assertRaises(StopBeforeWindow):
            webui.run_web_ui(self.cfg,on_start=lambda *_:None)
        self.assertEqual(seen,['dpi','screen'])


if __name__=='__main__': unittest.main()
