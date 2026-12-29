"""Test the production dispatch path with a simulated desktop, never a user window."""
import json
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import model_client
import quick_intents
import safety_gate
import wechat_session as wx
import wechat_uia
import wechat_window
import window_pointer as wp
from test_voice_r38_wechat_window import WindowFake


class Routing(unittest.TestCase):
    def setUp(self):
        self.cfg=config.default_config()
        self.cfg.update(data_dir=self.enterContext(tempfile.TemporaryDirectory()),uia_snapshot=False)
        self.cfg['safety'].update(permanent_grant_enabled=True,permanent_grant_categories=['send','coordinate_click'])
        self.ag=agent.DesktopAgent(self.cfg)
        self.ag.stop.check=Mock(return_value=False)
        self.ag.capture_screen=Mock(side_effect=AssertionError('no real capture'))
        self.correct=self.enterContext(patch.object(agent,'correct_transcript',return_value={}))
        self.model=self.enterContext(patch.object(agent,'ask_vision',side_effect=AssertionError('no network')))
        self.backend=self.enterContext(patch.object(actions,'_backend',side_effect=AssertionError('no system input')))
        for m in (agent,actions):self.enterContext(patch.object(m,'screen_size',return_value=(1920,1080)))
        self.w=w=WindowFake();w.styles[w.root]=0x90000000
        self.enterContext(patch.object(wp,'_native',return_value=(w,w,w)))
        self.enterContext(patch.object(wechat_window,'_window_api',return_value=w))
        self.image=r'c:\program files\tencent\weixin\weixin.exe'
        self.api=api=Mock();api.foreground.side_effect=lambda:w.active
        api.window.side_effect=lambda h:types.SimpleNamespace(pid=w.pid,image=self.image,minimized=False) if h==w.root else None
        self.enterContext(patch.object(wx.app_launch,'_Windows',return_value=api))
        self.installations=self.enterContext(patch.object(wx.app_launch,'_installations',return_value={self.image:'wechat'}))
        self.select=self.enterContext(patch.object(wechat_uia,'select_session',return_value={
            'ok':True,'verified':True,'attempted':True,'detail':'已核对当前微信会话标题。','method':'wechat_uia'}))
        self.enterContext(patch.object(wx,'_crop',side_effect=AssertionError('no real pixels')))

    def tearDown(self):
        self.ag.capture_screen.assert_not_called();self.model.assert_not_called();self.correct.assert_not_called()
        self.backend.assert_not_called();self.api.activate.assert_not_called()

    def test_direct_name_in_verified_wechat_is_not_a_cloud_click(self):
        for name in ('周报','软件测试群','季度合同核对'):
            r=self.ag.run('帮我点开'+name)
            self.assertTrue(r['ok'],r);self.assertEqual(r['route'],'fast')
            self.assertEqual(self.select.call_args.args[:3],(self.w.root,self.w.pid,name))
            self.assertTrue(self.select.call_args.args[3]())
            self.assertNotIn(name,Path(self.ag.paths['audit']).read_text('utf8'))
        self.assertEqual(self.installations.call_count,3)  # not repeated on each UIA validation
        self.assertEqual(self.select.call_count,3);self.assertFalse(self.w.sent)

    def test_only_own_bar_can_delegate_to_its_nearest_work_window(self):
        w=self.w;w.active=w.focus=w.assistant
        r=self.ag.run('点开测试会话')
        self.assertTrue(r['ok'],r);self.assertTrue(self.select.call_args.args[3]())
        w.next_hwnd=0
        self.assertFalse(self.select.call_args.args[3]())
        self.assertFalse(self.ag.run('点开微信左侧的测试会话')['ok'])
        self.select.assert_called_once();self.assertFalse(w.sent)

    def test_zoom_is_one_local_verified_command_and_never_a_click(self):
        for phrase,op in [('放大微信',0xF030),('帮我放大微信',0xF030),('还原微信窗口',0xF120),('微信全屏',0xF030)]:
            self.ag._batch_history.clear();self.w.sent.clear();self.w.zoomed=op==0xF120
            r=self.ag.run(phrase);self.assertTrue(r['ok'],r)
            self.assertEqual(self.w.sent,[(self.w.root,0x112,op,0)])
            self.assertTrue(r['execution']['results'][0]['verified']);self.assertEqual(r['route'],'fast')
        self.select.assert_not_called()

    def test_wrong_app_untrusted_path_and_user_disabled_stop(self):
        self.w.active=self.w.other
        r=self.ag.run('放大微信');self.assertEqual(r['error_code'],'E_WECHAT_FOREGROUND')
        self.w.active=self.w.root;self.installations.return_value={}
        r=self.ag.run('帮我点开周报');self.assertEqual(r['executed'],0);self.assertIn('安装位置',r['say'])
        self.installations.return_value={self.image:'wechat'}
        self.cfg['safety']['allowed_actions']=['click','screenshot','key']
        for phrase in ('放大微信','帮我点开周报'):
            r=self.ag.run(phrase);self.assertIn('禁用',r['say']);self.assertEqual(r['executed'],0)
        self.assertFalse(self.w.sent);self.select.assert_not_called()

    def test_font_phrases_are_inert_even_outside_the_web_view(self):
        for phrase in ('放大这个文字太小了','继续放大放大文字','不要把字体放大','小窗文字调到20号','放大微信的字'):
            r=self.ag.run(phrase,auto_confirm=True,allow_high_risk=True)
            self.assertEqual(r['actions'],[]);self.assertEqual(r['route'],'fast')
        self.assertFalse(self.w.sent);self.installations.assert_not_called()

    def test_short_greetings_never_reach_vision(self):
        for phrase in ('小蓝你好','小蓝，你好！','你好','你是谁','你这个还不是全屏','能听见吗'):
            r=self.ag.run(phrase);self.assertTrue(r['say']);self.assertEqual(r['route'],'fast');self.assertEqual(r['actions'],[])
        for phrase in ('帮我发你好','输入你好','你是谁的联系人','如何放大微信','你好，点开测试'):
            self.assertIsNone(quick_intents.reply(phrase))
        self.assertFalse(self.w.sent);self.select.assert_not_called()

    def test_cancel_before_handoff_and_name_scope(self):
        self.cfg['auto_execute_fast']=False
        self.ag.hooks.confirm=lambda plan:False
        for text in ('最大化微信','帮我点开周末计划'):
            r=self.ag.run(text);self.assertTrue(r['cancelled']);self.assertFalse(r['executed'])
        self.assertFalse(self.w.sent);self.select.assert_not_called()
        op={'action':'wechat_window','operation':'maximize'}
        with self.assertRaises(actions.ActionPlanError):actions.validate_action(op,self.cfg)
        self.assertNotEqual(safety_gate.action_signature(op),safety_gate.action_signature(dict(op,operation='restore')))

    def test_one_state_change_cannot_bypass_verification(self):
        self.cfg['auto_execute_fast']=False
        def change(_):
            self.w.birth+=1
            return True
        self.ag.hooks.confirm=change
        for text in ('最大化微信','帮我点开周末计划'):
            r=self.ag.run(text);self.assertFalse(r['ok']);self.assertEqual(r['executed'],0)
        self.assertFalse(self.w.sent);self.select.assert_not_called()


class CorrectionBudget(unittest.TestCase):
    def test_short_text_timeout_survives_provider_config_and_socket(self):
        cfg=config.default_config();cfg['model']['route']='cloud';cfg['voice']['hotwords']=[]
        cfg['network']['mode']='online';cfg['voice']['llm_correction_timeout_s']=4
        with patch.object(model_client,'_cloud_target',return_value=('https://example.invalid/v1','test','',90.,'')), \
                patch.object(model_client.urllib.request,'build_opener') as op:
            op.return_value.open.side_effect=TimeoutError()
            r=model_client.correct_transcript(cfg,'选择蓝色区域')
            self.assertFalse(r['ok']);self.assertEqual(r['text'],'选择蓝色区域')
            self.assertEqual(op.return_value.open.call_args.kwargs['timeout'],1.5)
            cfg['voice']['hotwords']=['已配置的词']
            model_client.correct_transcript(cfg,'需要校对的名称')
            self.assertEqual(op.return_value.open.call_args.kwargs['timeout'],4.)


class ReasonTests(unittest.TestCase):
    def test_reason_is_not_derived_from_a_window_title(self):
        a=(1,2,3,4,'private.exe',(1,'private',0),(10,20,800,600,120,0,0))
        with patch.object(wp,'scene_failure',return_value='微信自绘窗口不支持通用视觉点击。'):
            self.assertEqual(agent._scene_issue(None,None,'initial')[0],'initial_unavailable')
        self.assertEqual(agent._scene_issue(a,a,'capture'),('',''))
        self.assertEqual(agent._scene_issue(a,(802,)+a[1:],'planning')[0],'planning_identity')
        self.assertEqual(agent._scene_issue(a,a[:6]+((10,20,800,600,96,0,0),),'capture')[0],'capture_geometry')

    def test_rejection_distinguishes_initial_failure_from_real_scene_changes(self):
        from test_voice_r36_target import TargetTests
        fixture=TargetTests('test_unchanged_model_target_executes_normally');fixture.setUp();self.addCleanup(fixture.doCleanups)
        root=wp.scene_window();self.assertIsNotNone(root)
        for snapshots,stage,word in [([None],'initial_unavailable','无法确认'),
                ([root,(111,)+root[1:]],'capture_identity','切换'),
                ([root,root,root[:6]+((10,20,800,600,96,0,0),)],'planning_geometry','缩放')]:
            with patch.object(wp,'scene_window',side_effect=snapshots),patch.object(wp,'scene_failure',return_value='无法确认工作窗口。'):
                r=fixture.ag.run('选择蓝色区域',auto_confirm=True)
                self.assertEqual(r['error_code'],'E_POINTER_TARGET');self.assertIn(word,r['error'])
                self.assertNotIn('看屏后原窗口或显示区域已变化',r['error']);self.assertFalse(fixture.native.sent)
                audit=[json.loads(l) for l in Path(fixture.ag.paths['audit']).read_text('utf8').splitlines()]
                self.assertEqual([v['stage'] for v in audit if v['phase']=='scene_guard'][-1],stage)
        fixture.tearDown()


if __name__=='__main__':unittest.main()
