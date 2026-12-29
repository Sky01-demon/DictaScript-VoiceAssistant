"""No desktop or user data: fake Win32, generated button pixels and local OCR."""
from dataclasses import replace
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app_launch
import actions
import agent
import config
import physical_target
import wechat_entry as entry
import wechat_probe
import wechat_session as wx
import window_pointer as wp
from test_voice_r35_window_pointer import FakeWindows


class Dialog(FakeWindows):
    def __init__(self):
        super().__init__()
        self.names[self.root] = 'Qt51514QWindowIcon'
        self.image = 'weixin.exe'
        self.dpi = 120
        self.width, self.height = 400, 550
        self.origin[self.root] = (120, 18)
        self.hit = lambda x,y: self.root
        self.focus = self.root

    def GetClientRect(self, hwnd, rect):
        rect._obj.right, rect._obj.bottom = self.width, self.height
        return hwnd == self.root

    def ChildWindowFromPointEx(self, hwnd, pt, flags):
        return self.root


class Entry(unittest.TestCase):
    def setUp(self):
        w = self.w = Dialog()
        self.enterContext(patch.object(wp, '_native', return_value=(w,w,w)))
        self.api = api = self.enterContext(patch.object(app_launch, '_Windows')).return_value
        api.foreground.side_effect = lambda: w.active
        self.path = r'c:\program files\tencent\weixin\weixin.exe'
        api.window.side_effect = lambda h: app_launch._Window(h,w.pid,self.path,False) if h==w.root else None
        self.paths = self.enterContext(patch.object(app_launch,'_installations',return_value={self.path:'wechat'}))
        self.target, msg = entry.bind()
        self.assertTrue(self.target,msg)
        self.stop = Mock(return_value=False)
        self.enterContext(patch.object(entry,'time',sleep=w.sleep))
        self.probe = self.enterContext(patch.object(wechat_probe,'probe',return_value={'code':'WX_UIA','ok':True}))
        self.image = self.draw()
        self.crop = self.enterContext(patch.object(wx,'_crop',side_effect=lambda _,box:self.image.crop(box)))
        self.render = self.enterContext(patch.object(entry.wechat_surface,'read',
                          side_effect=lambda target,check:self.image.crop((0,self.w.height//2,self.w.width,self.w.height))))
        self.click = Mock(side_effect=self.send)
        self.events = []

    def tearDown(self):
        self.api.activate.assert_not_called()
        self.assertFalse(self.w.sent)
        self.assertEqual(self.w.open, self.w.closed)
        self.assertLessEqual(self.click.call_count,1)

    def draw(self, text='进入微信', color='#07c160', multiple=False):
        im = Image.new('RGB',(self.w.width,self.w.height),'#f4f4f4')
        d = ImageDraw.Draw(im)
        font = ImageFont.truetype(str(Path(os.environ['WINDIR'])/'Fonts/msyh.ttc'), 21)
        for y in ([350,430] if multiple else [350]):
            d.rounded_rectangle((80,y,319,y+47),radius=6, fill=color)
            d.text((200,y+22), text, font=font, fill='white',anchor='mm')
        return im

    def send(self,x,y,check):
        if not check() or not check():
            return False
        self.events.append((x,y))
        self.w.width,self.w.height=1200,860
        return True

    def run_entry(self):
        result=entry.run(self.target,self.stop,self.click)
        self.assertNotIn(self.path,repr(result))
        self.assertNotIn('隐私',repr(result))
        return result

    def test_entry_specific_binding_never_authorizes_chat_list_or_vice_versa(self):
        self.assertIsNone(wx.bind_target()[0])
        self.w.width,self.w.height=1200,860
        self.assertIsNone(entry.bind()[0])
        self.assertIsNotNone(wx.bind_target()[0])
        self.w.width,self.w.height=400,550
        self.paths.return_value={}
        self.assertIsNone(entry.bind()[0])
        self.crop.assert_not_called()

    def test_local_chinese_ocr_then_one_click_and_main_view_receipt(self):
        result=self.run_entry()
        self.assertTrue(result['ok'] and result['verified'],result)
        self.assertEqual(self.events,[(320,392)])
        self.probe.assert_called_once()
        self.assertEqual(self.crop.call_args_list[0].args[1],(0,275,400,550))
        self.assertEqual({c.args[1] for c in self.crop.call_args_list[1:]},{(0,275,400,550)})

    def test_explicit_direct_command_to_synthetic_dialog_never_requests_confirmation(self):
        cfg = config.default_config()
        cfg.update(data_dir=self.enterContext(tempfile.TemporaryDirectory()), auto_execute_fast=False)
        cfg['safety']['pointer_mode'] = 'physical_direct'
        confirm = Mock(return_value=False)
        ag = agent.DesktopAgent(cfg, agent.RunHooks(confirm=confirm))
        ag.stop.check = Mock(return_value=False)
        ag.capture_screen = Mock(side_effect=AssertionError('no screen capture'))
        ops = Mock()
        ops.mouse_move_to.side_effect = lambda x,y: setattr(ops.cursor_pos,'return_value',(x,y))
        def released(button):
            self.w.width,self.w.height=1200,860
        ops.mouse_up.side_effect = released
        for module in (agent,actions):
            self.enterContext(patch.object(module,'screen_size',return_value=(1920,1080)))
        self.enterContext(patch.object(actions,'_backend',return_value=(ops,None,None)))
        self.enterContext(patch.object(physical_target,'_input_clear',return_value=True))
        guard = self.enterContext(patch.object(agent,'PointerGuard'))
        guard.return_value.__enter__.return_value.taken_over.return_value=False
        with patch.object(agent,'ask_vision',side_effect=AssertionError('no model')) as vision, \
                patch.object(agent,'correct_transcript',side_effect=AssertionError('no correction')) as correct:
            result=ag.run('帮我点击进入微信')
        self.assertTrue(result['ok'],result)
        self.assertTrue(result['execution']['results'][0]['verified'])
        self.assertEqual(result['confirm_wait_ms'],0)
        confirm.assert_not_called(); ag.capture_screen.assert_not_called()
        vision.assert_not_called(); correct.assert_not_called()
        ops.mouse_move_to.assert_called_once_with(320,392)
        ops.mouse_down.assert_called_once_with('left'); ops.mouse_up.assert_called_once_with('left')
        ops.click.assert_not_called(); ops.hotkey.assert_not_called()
        self.probe.assert_called_once()

    def test_reject_wrong_text_non_green_duplicate_or_incomplete_button(self):
        for im in (self.draw('切换账号'),self.draw(color='#32719c'),self.draw(multiple=True),
                   Image.new('RGB',(400,550),'black')):
            self.image=im
            r=self.run_entry()
            self.assertFalse(r['ok'] or r['attempted'],r)
        self.click.assert_not_called()
        self.probe.assert_not_called()

    def test_changed_process_geometry_path_or_stop_before_acquisition(self):
        for key,change in [('birth',24),('width',401),('height',570),('dpi',96)]:
            with patch.object(self.w,key,change):
                self.assertFalse(self.run_entry()['ok'])
        with patch.object(self,'path',r'c:\test\weixin.exe'):
            self.assertFalse(self.run_entry()['ok'])
        self.stop.return_value=True
        self.assertTrue(self.run_entry()['cancelled'])
        self.crop.assert_not_called()
        self.click.assert_not_called()

    def test_occluded_point_cannot_press(self):
        self.w.hit=lambda *a:None
        self.assertFalse(self.run_entry()['ok'])
        self.click.assert_not_called()

    def test_replaced_button_after_hover_is_not_clicked(self):
        def hover(x,y,check):
            self.assertTrue(check())
            self.image=self.draw('切换账号')
            return self.send(x,y,check)
        self.click.side_effect=hover
        self.assertFalse(self.run_entry()['ok'])
        self.assertFalse(self.events)
        self.probe.assert_not_called()

    def test_still_waiting_for_user_or_ambiguous_structure_is_not_success(self):
        self.click.side_effect=lambda x,y,check: check()
        result=self.run_entry()
        self.assertEqual(result['error_code'],'E_WECHAT_ENTRY_PENDING')
        self.assertFalse(result['verified'] or result['ok'])
        self.assertTrue(result['attempted'])
        self.click.assert_called_once()
        self.probe.assert_not_called()

    def test_second_button_appearing_after_hover_is_terminal(self):
        def changed(x,y,check):
            self.assertTrue(check())
            self.image=self.draw(multiple=True)
            return self.send(x,y,check)
        self.click.side_effect=changed
        self.assertFalse(self.run_entry()['ok'])
        self.assertFalse(self.events)
        self.probe.assert_not_called()

    def test_different_app_instance_after_click_is_not_proof(self):
        other=replace(self.target,created=self.target.created+1)
        with patch.object(wx,'bind_target',return_value=(other,'')):
            self.assertFalse(self.run_entry()['ok'])
        self.probe.assert_not_called()

    def test_exact_utterance_only(self):
        for phrase in ('进入微信','点击进入微信','帮我点击进入微信','请点击绿色的“进入微信”按钮。'):
            self.assertTrue(entry.requested(phrase),phrase)
        for phrase in ('登录微信','微信','打开微信','不要进入微信','我已经进入微信','点开微信左侧的项目组',
                       '点击进入微信之后发消息','点“进入微信”吗','输入进入微信','进入微信？','点击确认登录'):
            self.assertFalse(entry.requested(phrase),phrase)


if __name__ == '__main__':
    unittest.main()
