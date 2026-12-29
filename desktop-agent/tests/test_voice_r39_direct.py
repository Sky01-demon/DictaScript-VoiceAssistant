"""Full direct-mode dispatch on a fake desktop. No real mouse, windows or network."""
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import physical_target as physical
import safety_gate as gate
import window_pointer as wp
import wechat_session as wx
import test_voice_r39_wechat_click as fixture
from test_voice_r35_window_pointer import FakeWindows


class DirectPolicy(unittest.TestCase):
    def setUp(self):
        self.cfg=config.default_config()
        self.s=self.cfg['safety']
        self.s.update(pointer_mode='physical_direct',permanent_grant_enabled=True,
                      permanent_grant_categories=list(gate.GRANTABLE_CATEGORIES))

    def test_mode_is_explicit_not_a_permanent_grant(self):
        for setting in (None,'invalid','system','physical',True,{},'independent'):
            self.s['pointer_mode']=setting
            self.assertFalse(gate.direct(self.cfg))
            self.assertEqual(gate.independent(self.cfg),setting!='physical')
        self.s['pointer_mode']='physical'
        old=gate.assess('点击前进',[{'action':'click','target_label':'Button「前进」'}],self.cfg)
        self.assertTrue(old.pointer and old.once and not old.direct)

    def test_non_sensitive_use_does_not_authorize_anything_else(self):
        for a in [{'action':'move'},{'action':'click','target_label':'Button「前进」'},
                  {'action':'wechat_session','name':'项目讨论组'},{'action':'scroll','x':50}]:
            d=gate.assess('普通操作',[a],self.cfg)
            self.assertTrue(d.direct and d.pointer);self.assertFalse(d.once or d.requires_confirmation or d.blocked)
        for lab in ('发送','支付','删除','安装','密码','关闭'):
            d=gate.assess('点击按钮',[{'action':'click','target_label':f'Button「{lab}」'}],self.cfg)
            self.assertTrue(d.direct and d.once and d.requires_confirmation,lab)
        for extra in ({'action':'type','text':'test'},{'action':'key','keys':'enter'},{'action':'click'}):
            d=gate.assess('点击',[{'action':'click','target_label':'Button「查看」'},extra],self.cfg)
            self.assertTrue(d.once and d.requires_confirmation)
        self.s['block_pointer']=True
        self.assertTrue(gate.assess('点开项目讨论组',[{'action':'wechat_session','name':'项目讨论组'}],self.cfg).blocked)


class Dispatch(unittest.TestCase):
    def setUp(self):
        self.temp=self.enterContext(tempfile.TemporaryDirectory())
        self.cfg=config.default_config();self.cfg.update(data_dir=self.temp,confirm_vision=True,auto_execute_fast=False,uia_snapshot=False)
        self.cfg['safety'].update(pointer_mode='physical_direct',permanent_grant_enabled=True,
                                 permanent_grant_categories=list(gate.GRANTABLE_CATEGORIES))
        self.confirm=Mock(return_value=False)
        self.ag=agent.DesktopAgent(self.cfg,agent.RunHooks(confirm=self.confirm))
        self.ag.stop.check=Mock(return_value=False)
        self.guard=self.enterContext(patch.object(agent,'PointerGuard'))
        self.monitor=self.guard.return_value.__enter__.return_value
        self.monitor.taken_over.return_value=False
        self.ops=Mock();self.ops.mouse_move_to.side_effect=lambda x,y:setattr(self.ops.cursor_pos,'return_value',(x,y))
        self.enterContext(patch.object(actions,'_backend',return_value=(self.ops,None,None)))
        self.ready=self.enterContext(patch.object(physical,'_input_clear',return_value=True))
        self.enterContext(patch.object(physical,'_visible_patch',side_effect=AssertionError('no actual pixels')))
        self.enterContext(patch.object(agent,'_probe_coordinate_targets'))
        self.corr=self.enterContext(patch.object(agent,'correct_transcript',return_value={}))
        self.vision=self.enterContext(patch.object(agent,'ask_vision',side_effect=AssertionError('no actual network')))
        for mod in agent,actions:
            self.enterContext(patch.object(mod,'screen_size',return_value=(1001,801)))
        self.ag.capture_screen=Mock(side_effect=AssertionError('no real capture'))
        self.enterContext(patch.object(actions,'cursor_pos',return_value=(70,70)))
        self.w=FakeWindows()
        self.enterContext(patch.object(wp,'_native',return_value=(self.w,self.w,self.w)))
        self.enterContext(patch.object(wx.app_launch,'_Windows',side_effect=AssertionError('no live application')))

    def wechat(self,ocr=False):
        f=fixture.ClickTests('test_uia_absolute_screen_point_no_pattern_and_no_pixels');f.setUp()
        self.addCleanup(f.doCleanups);self.addCleanup(f.tearDown)
        if ocr:f.visual_list()
        self.ops.mouse_up.side_effect=lambda _:setattr(f.title,'title',fixture.NAME)
        return f

    def test_wechat_uia_and_capture_only_do_not_replay(self):
        f=self.wechat()
        r=self.ag.run('这么想，那你帮我点开左边的那个'+fixture.NAME+'，看到没有')
        self.assertTrue(r['ok'],r)
        events=[json.loads(line) for line in Path(self.ag.paths['audit']).read_text('utf8').splitlines()]
        decision=next(row for row in events if row['phase']=='decision')
        self.assertEqual(decision['decision'],'direct_pointer')
        guard=next(row for row in events if row['phase']=='gate')
        self.assertTrue(guard['direct']);self.assertFalse(guard['once'])
        self.assertTrue(r['execution']['results'][0]['verified'])
        self.assertEqual(r['execution']['results'][0]['method'],'wechat_uia_physical')
        self.confirm.assert_not_called();self.corr.assert_not_called();self.vision.assert_not_called()
        self.ops.mouse_move_to.assert_called_once_with(-710,183)
        self.ops.mouse_down.assert_called_once_with('left');self.ops.mouse_up.assert_called_once_with('left')
        self.ops.click.assert_not_called();self.ops.hotkey.assert_not_called()
        self.guard.return_value.__exit__.assert_called_once();self.assertFalse(f.w.sent)
        self.assertNotIn(fixture.NAME,Path(self.ag.paths['audit']).read_text('utf8'))
        r=self.ag.run('你好，帮我点击'+fixture.NAME)
        self.assertTrue(r['ok']);self.ops.mouse_down.assert_called_once()

    def test_wechat_ocr_only_uses_screen_coordinates_after_exact_match(self):
        self.wechat(ocr=True)
        r=self.ag.run('你好，帮我点击'+fixture.NAME)
        self.assertTrue(r['ok'],r);self.assertTrue(r['execution']['results'][0]['verified'])
        self.assertEqual(r['execution']['results'][0]['method'],'wechat_local_ocr_physical')
        self.ops.mouse_down.assert_called_once_with('left');self.ops.mouse_up.assert_called_once_with('left')
        self.confirm.assert_not_called();self.vision.assert_not_called()

    def test_takeover_or_target_replacement_or_revocation_after_move(self):
        f=self.wechat()
        for reason in ('takeover','renamed','mode','block'):
            self.ag._batch_history.clear();self.ops.reset_mock();self.monitor.taken_over.return_value=False
            self.cfg['safety'].update(pointer_mode='physical_direct',block_pointer=False)
            f.row.AutomationId='session_item_'+fixture.NAME
            def interrupt(x,y):
                self.ops.cursor_pos.return_value=(x,y)
                if reason=='takeover':self.monitor.taken_over.return_value=True
                elif reason=='renamed':f.row.AutomationId='session_item_替换'
                elif reason=='mode':self.cfg['safety']['pointer_mode']='physical'
                else:self.cfg['safety']['block_pointer']=True
            self.ops.mouse_move_to.side_effect=interrupt
            r=self.ag.run('帮我点开'+fixture.NAME)
            self.assertFalse(r['ok'],r);self.ops.mouse_move_to.assert_called_once()
            self.ops.mouse_down.assert_not_called();self.ops.mouse_up.assert_not_called()
        self.confirm.assert_not_called()

    def test_stopping_during_press_still_releases(self):
        self.wechat();self.ops.mouse_down.side_effect=lambda _:setattr(self.monitor.taken_over,'return_value',True)
        r=self.ag.run('帮我点开'+fixture.NAME)
        self.assertTrue(r['cancelled']);self.ops.mouse_up.assert_called_once();self.ops.mouse_down.assert_called_once()

    def test_pressed_modifier_blocks_and_cannot_use_old_grant(self):
        self.wechat();self.ready.return_value=False
        result=self.ag.run('点开'+fixture.NAME)
        self.assertFalse(result['ok']);self.ops.mouse_move_to.assert_not_called();self.ops.mouse_down.assert_not_called()

    def test_interrupted_release_never_repeats_down(self):
        self.wechat();self.ops.mouse_up.side_effect=OSError('refused');self.ops._release_drag_button.return_value=(False,False,'error')
        result=self.ag.run('点开'+fixture.NAME);self.assertFalse(result['ok']);self.ops.mouse_down.assert_called_once()
        self.ops._release_drag_button.assert_called_once();self.assertEqual(result['stop_reason'],'mouse_release_failed')

    def test_original_window_and_visual_patch_are_rechecked(self):
        frame=Image.new('RGB',(1001,801),'white')
        p=physical.bind((180,190),physical.scene(),frame,None)
        with patch.object(physical,'_visible_patch',return_value=Image.new('L',p.image.size,237)):
            self.assertTrue(p.check());self.w.birth+=1;self.assertFalse(p.check());self.w.birth-=1
        edit=p.image.copy();ImageDraw.Draw(edit).rectangle((8,4,36,24),fill=10)
        with patch.object(physical,'_visible_patch',return_value=edit):self.assertFalse(p.check())
        with self.assertRaises(RuntimeError):physical.bind((180,190),physical.scene(),frame,(150,180,300,40))

    def test_regular_vision_click_direct_but_sensitive_plan_still_asks(self):
        frame=Image.new('RGB',(1001,801),'white')
        self.ag.capture_screen.side_effect=None
        self.ag.capture_screen.return_value=dict(jpeg=b'',jpeg_bytes=0,sha256='x',model_width=1001,model_height=801,
              screen_width=1001,screen_height=801,retained_path='',_direct_frame=frame)
        self.vision.side_effect=None
        self.vision.return_value=NS(raw_text=json.dumps({'say':'planned','actions':[{'action':'click','x':180,'y':240,'verify':False}]}),
                provider='fake',endpoint='mock',model='mock',route='local',elapsed_ms=3,prompt_chars=4)
        with patch.object(physical,'_visible_patch',side_effect=lambda b:frame.crop(b).convert('L')):
            r=self.ag.run('操作蓝色区域');self.assertTrue(r['ok'],r)
            self.confirm.assert_not_called();self.ops.mouse_down.assert_called_once_with('left');self.ops.mouse_up.assert_called_once_with('left')
            self.ag.capture_screen.return_value['_direct_frame']=frame
            r=self.ag.run('删除文件',auto_confirm=True,allow_high_risk=True)
            self.assertTrue(r['cancelled']);self.confirm.assert_called_once();self.assertTrue(r['gate']['once']);self.ops.mouse_down.assert_called_once()
        self.assertNotIn('_direct_frame',str(r))

    def test_missing_guard_or_blocked_no_native_backend(self):
        self.wechat();self.guard.return_value.__enter__.side_effect=RuntimeError('no guard')
        r=self.ag.run('点开'+fixture.NAME);self.assertFalse(r['ok']);self.assertFalse(self.ops.mock_calls)
        self.cfg['safety']['block_pointer']=True
        r=self.ag.run('点开'+fixture.NAME);self.assertEqual(r['error_code'],'E_POINTER_BLOCKED');self.assertFalse(self.ops.mock_calls)


if __name__=='__main__':unittest.main()
