"""Synthetic Win32 and generated button pixels only. No live app or model."""
from pathlib import Path
import os
import sys
import tempfile
import unittest
from unittest.mock import Mock,patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import agent
import app_launch
import config
import router
import webui
import wechat_entry as entry
import wechat_session as wx
import window_pointer as wp
from test_voice_r40_visibility import OverlayWindows
from test_voice_r46_surface import synthetic


class Windows(OverlayWindows):
    def __init__(self):
        super().__init__()
        self.image='weixin.exe'
        self.dpi=120
        self.origin[self.root]=(120,18)
        self.names[self.root]='Qt51514QWindowIcon'
        self.names[self.bar]='WindowsForms10.Window.8.app.0.fixture'
        self.styles[self.root]=0x90000000
        self.first=self.bar
        self.width,self.height=350,475
        self.extra[self.bar]=0x88
        self.extra[self.helper]=0x080000A0
        self.behind(self.helper,self.tray,self.root)
        self.focus=0
        self.hit=lambda x,y:self.root

    def GetClientRect(self,h,rc):
        rc._obj.right,rc._obj.bottom=self.width,self.height
        return True

    def ChildWindowFromPointEx(self,h,pt,flags):
        return h

    def GetAncestor(self,h,what):
        if h==self.leaf and self.pids.get(self.leaf)==os.getpid():
            return self.bar
        return super().GetAncestor(h,what)


class EntryTests(unittest.TestCase):
    def setUp(self):
        w=self.w=Windows()
        self.enterContext(patch.object(wp,'_native',return_value=(w,w,w)))
        self.enterContext(patch.object(wp,'_ENTRY_BAR',None))
        self.assertTrue(wp.remember_entry_bar(w.bar))
        self.path=r'c:\program files\tencent\weixin\weixin.exe'
        self.files=self.enterContext(patch.object(app_launch,'_installations',return_value={self.path:'wechat'}))
        self.api=self.enterContext(patch.object(app_launch,'_Windows')).return_value
        self.api.foreground.side_effect=lambda:w.active
        self.api.handles.side_effect=lambda:[w.bar,w.other,w.root]
        self.api.window.side_effect=lambda h:self.records.get(h)
        self.api.activate.side_effect=self.focus
        self.records={w.root:app_launch._Window(w.root,w.pid,self.path,False),
                      w.other:app_launch._Window(w.other,w.pid+2,r'c:\synthetic\else.exe',False)}
        self.enterContext(patch.object(entry,'time',sleep=w.sleep))
        canvas=synthetic()
        self.crop=self.enterContext(patch.object(wx,'_crop',side_effect=lambda obj,box:canvas.crop(box)))
        self.render=self.enterContext(patch.object(entry.wechat_surface,'read',side_effect=AssertionError('no native rendering')))
        self.stop=Mock(return_value=False)
        self.cfg=config.default_config()
        self.cfg.update(data_dir=self.enterContext(tempfile.TemporaryDirectory()))
        self.cfg['safety']['pointer_mode']='physical_direct'
        self.confirm=Mock(side_effect=AssertionError('no confirmation'))
        self.ag=agent.DesktopAgent(self.cfg,agent.RunHooks(confirm=self.confirm))
        self.ag.stop.check=Mock(return_value=False)
        for module in (agent,actions):
            self.enterContext(patch.object(module,'screen_size',return_value=(1920,1080)))
        self.ops=Mock()
        self.enterContext(patch.object(actions,'_backend',return_value=(self.ops,None,None)))
        self.guard=self.enterContext(patch.object(agent,'PointerGuard'))
        self.guard.return_value.__enter__.return_value.taken_over.return_value=False
        for mod,key in ((self.ag,'capture_screen'),(self.ag,'run_task'),(agent,'correct_transcript'),
                        (agent,'ask_vision'),(agent.model_client,'answer_text'),(app_launch,'run')):
            forbidden=self.enterContext(patch.object(mod,key,side_effect=AssertionError(key)))
            self.addCleanup(forbidden.assert_not_called)

    def tearDown(self):
        self.confirm.assert_not_called()
        self.render.assert_not_called()
        self.api.restore.assert_not_called()
        self.api.tray_wechat.assert_not_called()
        self.assertFalse(self.w.sent or self.ops.mock_calls)
        self.assertEqual(self.w.open,self.w.closed)

    def focus(self,h):
        self.w.active=self.w.focus=h

    def test_registered_topmost_tool_bar_without_child_focus_preserves_original_scope(self):
        self.assertFalse(wp._assistant_foreground())
        self.assertEqual(wp.work_hwnd(),0)
        self.assertEqual(wp.wechat_work_hwnd(),0)
        self.assertEqual(wp.entry_work_hwnd(),self.w.root)
        result=self.ag.run('检测微信按钮')
        self.assertTrue(result['ok'],result)
        self.assertEqual(result['executed'],0)
        self.assertIn('未点击',result['say'])
        self.assertEqual(self.crop.call_count,2)
        self.assertIsNone(wx.bind_target()[0])
        self.api.activate.assert_not_called()
        self.api.handles.assert_not_called()
        self.guard.assert_not_called()

    def test_verified_webview_child_focus_accepted_other_root_rejected(self):
        w=self.w
        w.pids[w.leaf]=os.getpid()
        w.focus=w.leaf
        self.assertIsNotNone(entry.bind()[0])
        w.focus=w.other
        target,note=entry.bind()
        self.assertIsNone(target)
        self.assertIn('焦点',note)
        self.crop.assert_not_called()

    def test_menu_capture_foreign_owner_or_unknown_intermediate_window_never_skipped(self):
        w=self.w
        for attr,value in (('capture',w.bar),('focus',w.other),('owners',{w.bar:w.helper}),
                           ('disabled',{w.bar}),('mini',{w.root}),('hidden',{w.root}),('cloak',{w.root})):
            with self.subTest(attr=attr),patch.object(w,attr,value):
                self.assertIsNone(entry.bind()[0])
        w.behind(w.helper,w.other,w.root)
        self.assertIsNone(entry.bind()[0])
        self.assertNotIn(w.other,w.walks)
        self.api.handles.assert_not_called()
        self.api.activate.assert_not_called()
        self.crop.assert_not_called()

    def test_bar_identity_or_neighbor_change_blocks_before_reading(self):
        w=self.w
        for changes in ({w.bar:'OtherProgram'}, {w.bar:'WindowsForms10.Window.replaced'}):
            with patch.dict(w.names,changes):
                self.assertIsNone(entry.bind()[0])
        with patch.dict(w.pids,{w.bar:w.pid}):
            self.assertIsNone(entry.bind()[0])
        def swap(h):
            w.behind(w.other,w.root)
            return 120
        with patch.object(w,'GetDpiForWindow',side_effect=swap):
            self.assertIsNone(entry.bind()[0])
        self.crop.assert_not_called()

    def test_direct_literal_still_dispatches_only_once_for_verified_adjacent_window(self):
        clicks=[]
        def do_click(x,y,guard):
            if not guard() or not guard():
                return False
            clicks.append((x,y))
            return True
        with patch.object(agent.physical_target,'wechat_click',return_value=do_click),patch.object(entry,'_main_ready',return_value=True):
            r=self.ag.run('进入微信')
        self.assertTrue(r['ok'],r)
        self.assertEqual(clicks,[(295,358)])
        self.assertFalse(r['gate']['requires_confirmation'])
        self.api.handles.assert_not_called()
        self.api.activate.assert_not_called()

    def test_explicit_switch_requires_one_verified_dialog_no_click_no_stale_replay(self):
        self.w.behind(self.w.other,self.w.root)
        r=self.ag.run('进入微信')
        self.assertIn('助手下方',r['say'])
        self.assertEqual(r['actions'],[])
        self.api.handles.assert_not_called()
        self.crop.assert_not_called()
        result=self.ag.run('切回微信并检测按钮')
        self.assertTrue(result['ok'] and result['local_diagnostic'],result)
        self.assertIn('未点击',result['say'])
        self.assertEqual(result['actions'],[])
        self.api.activate.assert_called_once_with(self.w.root)
        self.assertEqual(self.crop.call_count,2)
        self.guard.assert_not_called()
        self.assertNotIn(self.path,Path(self.ag.paths['audit']).read_text('utf8'))

    def test_no_switch_when_already_front_and_no_extra_confirmation(self):
        self.focus(self.w.root)
        self.assertTrue(self.ag.run('请切回微信并检测按钮。')['ok'])
        self.api.activate.assert_not_called()
        self.guard.assert_not_called()

    def test_two_dialogs_absent_minimized_or_spoofed_no_activation_or_capture(self):
        w=self.w
        row=self.records[w.root]
        for record in (None,row._replace(minimized=True),row._replace(image=r'c:\other\weixin.exe')):
            self.records[w.root]=record
            r=self.ag.run(entry.RECOVER)
            self.assertFalse(r['ok'])
            self.assertIn('没有找到',r['say'])
        self.records[w.root]=row
        self.records[w.other]=row._replace(hwnd=w.other)
        w.names[w.other]=w.names[w.root]
        w.pids[w.other]=w.pid
        w.origin[w.other]=(880,18)
        r=self.ag.run(entry.RECOVER)
        self.assertIn('多个',r['say'])
        self.api.activate.assert_not_called()
        self.crop.assert_not_called()

    def test_os_refusal_or_user_switch_never_retries_or_captures_background(self):
        for action in (lambda h:False,lambda h:self.focus(self.w.other)):
            self.focus(self.w.bar)
            self.api.activate.reset_mock()
            self.api.activate.side_effect=action
            r=self.ag.run(entry.RECOVER)
            self.assertFalse(r['ok'])
            self.api.activate.assert_called_once()
        self.crop.assert_not_called()

    def test_changing_geometry_while_switching_never_reads_replacement(self):
        def switch(hwnd):
            self.focus(hwnd)
            self.w.width+=1
        self.api.activate.side_effect=switch
        self.assertFalse(self.ag.run(entry.RECOVER)['ok'])
        self.api.activate.assert_called_once()
        self.crop.assert_not_called()

    def test_capture_and_stop_before_switch_prevent_dispatch(self):
        self.w.capture=self.w.bar
        self.assertFalse(self.ag.run(entry.RECOVER)['ok'])
        self.w.capture=0
        self.stop.side_effect=[False,False,False,True]
        self.assertFalse(entry.diagnose(self.cfg,self.stop,bring=True)['ok'])
        self.api.activate.assert_not_called()
        self.crop.assert_not_called()

    def test_only_original_recovery_request_and_no_probe_for_preview_or_disabled_settings(self):
        for kw in ({'dry_run':True},{'source':'model'},{'position_only':True},{'task_step':True}):
            self.assertFalse(self.ag.run(entry.RECOVER,**kw)['actions'])
        for text in ('不要切回微信并检测按钮','切回微信并检测按钮？','切回微信并检测按钮再点一下','切回微信并检测按钮然后登录'):
            self.assertFalse(self.ag.run(text)['actions'])
        self.assertEqual(router.route_fast('输入'+entry.RECOVER,self.cfg)['actions'],[dict(action='type',text=entry.RECOVER)])
        for setting in ({'allow_app_launch':False},{'allowed_actions':['screenshot']},{'allowed_actions':['open']},
                        {'allow_wechat_entry':False},{'allowed_open_apps':['calc']}):
            with patch.dict(self.cfg['safety'],setting):
                self.assertEqual(self.ag.run(entry.RECOVER)['error_code'],'E_WECHAT_ENTRY_DISABLED')
        self.api.handles.assert_not_called()
        self.api.activate.assert_not_called()
        self.crop.assert_not_called()

    def test_localized_reasons_do_not_include_private_paths_or_provider_messages(self):
        for exc,word in ((wx._Fail('APP','secret'),'安装位置'),(wx._Fail('DPI','secret'),'缩放'),
                         (wx._Fail('CHANGED','secret'),'变化'),(RuntimeError('secret'),'核实')):
            with patch.object(wx,'_trusted',side_effect=exc):
                target,note=entry.bind()
                self.assertIsNone(target)
                self.assertIn(word,note)
                self.assertNotIn('secret',note)

    def test_compact_task_mode_runs_only_diagnostic_and_displays_actual_reply(self):
        api=webui.DesktopWebApi(self.cfg,'unused.json')
        api.agent=self.ag
        api._maybe_tts=api._bubble=api._schedule_continuous_relisten=api._win_show=Mock()
        api.state.update(mode='task',compact=True)
        api._run_worker(entry.RECOVER)
        self.assertTrue(api.state['result']['ok'],api.state['result'])
        self.assertIn('未点击',api.state['status'])
        self.assertEqual(self.ag._recent_context,'')
        self.api.activate.assert_called_once_with(self.w.root)
        self.guard.assert_not_called()


if __name__=='__main__':
    unittest.main()
