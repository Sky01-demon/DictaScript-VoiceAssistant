"""No live window or input. Fake Qt rendering into a real offscreen memory DC."""
from __future__ import annotations

import ctypes as C
from ctypes import wintypes as W
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import Mock, patch

from PIL import Image, ImageDraw, ImageFont

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import actions
import agent
import config
import mini_edge as gdi
import physical_target
import test_voice_r42_entry as old
import webui
import wechat_entry as entry
import wechat_session as wx
import wechat_surface as surface


def synthetic(label='进入微信',color='#07c160'):
    image=Image.new('RGB',(350,475),'#f3f3f3')
    draw=ImageDraw.Draw(image)
    draw.rectangle((0,0,349,236),fill='#a53a2f')  # must be clipped away, never OCR'ed
    draw.rounded_rectangle((65,315,284,364),radius=12,fill=color)
    font=ImageFont.truetype(str(Path(os.environ['WINDIR'])/'Fonts/msyh.ttc'),21)
    draw.text((175,338),label,fill='white',font=font,anchor='mm')
    return image


class Client(unittest.TestCase):
    def setUp(self):
        # Reuse fake Win32 identity, geometry and hit testing, not real applications.
        f=self.f=old.Entry('test_local_chinese_ocr_then_one_click_and_main_view_receipt')
        f.setUp()
        self.addCleanup(f.doCleanups)
        self.addCleanup(f.tearDown)
        f.w.width,f.w.height=350,475
        f.target=entry.bind()[0]
        f.image=Image.new('RGB',(350,475),'black')
        self.target=f.target
        self.image=synthetic()
        self.lower=self.image.crop((0,237,350,475))
        f.render.side_effect=lambda target,check:self.lower.copy()
        self.confirm=Mock(return_value=True)
        cfg=self.cfg=config.default_config()
        cfg.update(data_dir=self.enterContext(tempfile.TemporaryDirectory()),auto_execute_fast=False)
        cfg['safety']['pointer_mode']='physical_direct'
        self.agent=agent.DesktopAgent(cfg,agent.RunHooks(confirm=self.confirm))
        self.agent.stop.check=Mock(return_value=False)
        for mod in (agent,actions):
            self.enterContext(patch.object(mod,'screen_size',return_value=(1920,1080)))
        self.ops=Mock()
        self.ops.mouse_move_to.side_effect=lambda x,y:setattr(self.ops.cursor_pos,'return_value',(x,y))
        self.ops.mouse_up.side_effect=lambda button:self.open_main()
        self.enterContext(patch.object(actions,'_backend',return_value=(self.ops,None,None)))
        self.enterContext(patch.object(physical_target,'_input_clear',return_value=True))
        self.guard=self.enterContext(patch.object(agent,'PointerGuard'))
        self.guard.return_value.__enter__.return_value.taken_over.return_value=False
        for module,name in ((self.agent,'capture_screen'),(agent,'ask_vision'),(agent,'correct_transcript'),
                            (agent.model_client,'answer_text'),(self.agent,'run_task')):
            deny=self.enterContext(patch.object(module,name,side_effect=AssertionError(name)))
            self.addCleanup(deny.assert_not_called)
        self.addCleanup(self.confirm.assert_not_called)

    def open_main(self):
        self.f.w.width,self.f.w.height=1200,860

    def test_actual_dimensions_blank_then_local_ocr_and_one_dispatch(self):
        result=self.agent.run('进入微信')
        self.assertTrue(result['ok'],result)
        self.assertTrue(result['gate']['direct'])
        self.assertFalse(result['gate']['requires_confirmation'])
        self.f.crop.assert_called_once_with(self.target,(0,237,350,475))
        self.assertEqual(self.f.render.call_count,4)
        self.ops.mouse_move_to.assert_called_once_with(295,358)
        self.ops.mouse_down.assert_called_once_with('left')
        self.ops.mouse_up.assert_called_once_with('left')
        self.ops.hotkey.assert_not_called()
        self.f.probe.assert_called_once()

    def test_probe_only_is_local_and_does_not_authorize_a_later_press(self):
        for mode in ('physical_direct','independent'):
            self.cfg['safety']['pointer_mode']=mode
            result=self.agent.run('请帮我检测微信按钮！')
            self.assertTrue(result['ok'] and result['local_diagnostic'],result)
            self.assertIn('未点击',result['say'])
            self.assertEqual(result['actions'],[])
            self.assertFalse(result['executed'] or result['actions_attempted'])
        self.assertEqual(self.f.render.call_count,4)
        self.assertFalse(self.ops.mock_calls)
        self.guard.assert_not_called()
        self.f.probe.assert_not_called()
        self.assertEqual(self.agent._batch_history,[])
        audit=Path(self.agent.paths['audit']).read_text('utf8')
        self.assertNotIn(self.f.path,audit)
        self.assertNotIn('pixels',audit)
        self.assertEqual(json.loads(audit.splitlines()[-1])['entry_diag']['render'],1)

    def test_task_mode_probe_never_starts_a_planner(self):
        api=webui.DesktopWebApi(self.cfg,'unused.json')
        api.agent=self.agent
        api._bubble=api._maybe_tts=api._schedule_continuous_relisten=api._win_show=Mock()
        api.state['mode']='task'
        api._run_worker('检测微信按钮')
        self.assertTrue(api.state['result']['ok'])
        self.assertFalse(self.ops.mock_calls)
        self.assertEqual(self.agent._recent_context,'')

    def test_dry_generated_disabled_and_question_cases_never_acquire(self):
        for args in ({'task_step':True},{'source':'model'},{'dry_run':True},{'position_only':True}):
            self.assertFalse(self.agent.run('检查进入微信按钮',**args)['actions'])
        for phrase in ('请不要检测微信按钮','检测微信按钮？','检测进入微信按钮再帮我点一下'):
            self.assertFalse(self.agent.run(phrase)['actions'])
        self.cfg['safety']['allowed_actions']=['click']
        self.assertFalse(self.agent.run('检测微信按钮')['ok'])
        self.f.crop.assert_not_called()
        self.f.render.assert_not_called()

    def test_ambiguous_nonblank_or_incorrect_ocr_never_switches_source(self):
        for image in (synthetic('切换账号'),synthetic(color='#1f45de')):
            self.f.image=image
            self.assertFalse(self.f.run_entry()['attempted'])
        self.f.render.assert_not_called()
        self.f.click.assert_not_called()

    def test_renderer_change_or_occlusion_veto_even_with_valid_text(self):
        for other in (synthetic('切换账号').crop((0,237,350,475)),self.image,Image.new('RGB',self.lower.size,'black')):
            self.f.render.side_effect=[self.lower,other]
            self.assertFalse(self.f.run_entry()['attempted'])
        self.f.render.side_effect=lambda target,check:self.lower.copy()
        self.f.w.hit=lambda *args:None
        self.assertFalse(self.f.run_entry()['attempted'])
        self.f.click.assert_not_called()

    def test_after_hover_blank_never_reverts_to_dc_or_uses_cache(self):
        self.f.render.side_effect=[self.lower]*3+[Image.new('RGB',self.lower.size,'white')]
        r=self.agent.run('进入微信')
        self.assertFalse(r['ok'])
        self.assertEqual(r['error_code'],'E_WECHAT_ENTRY_BLANK')
        self.f.crop.assert_called_once()
        self.ops.mouse_move_to.assert_called_once()
        self.ops.mouse_down.assert_not_called()
        self.ops.mouse_up.assert_not_called()

    def test_replaced_window_or_takeover_during_render_never_uses_pixels(self):
        def changed(*args):
            self.f.w.birth+=1
            return self.lower
        self.f.render.side_effect=changed
        self.assertEqual(self.f.run_entry()['error_code'],'E_WECHAT_CHANGED')
        self.f.click.assert_not_called()
        self.f.w.birth-=1
        def takeover(*args):
            self.guard.return_value.__enter__.return_value.taken_over.return_value=True
            return self.lower
        self.f.render.side_effect=takeover
        self.assertTrue(self.agent.run('进入微信')['cancelled'])
        self.assertFalse(self.ops.mock_calls)


class Renderer(unittest.TestCase):
    def setUp(self):
        self.target=wx.Target(923,7,9,12,'fixture','qt51514qwindowicon',(20,40,350,475),120)
        self.verify=self.enterContext(patch.object(surface,'_verify'))
        self.check=Mock()
        self.enterContext(patch.object(surface,'_BUSY',threading.Lock()))

    def _render_fixture(self,reset_origin=False):
        # No HWND call: emulate PrintWindow with GDI color bands on a private DC.
        image=synthetic()
        def draw(hwnd,dc,flags):
            self.assertEqual((hwnd,flags),(923,3))
            if reset_origin:
                reset=gdi._bind(gdi._g,'SetViewportOrgEx',W.BOOL,W.HDC,C.c_int,C.c_int,C.POINTER(W.POINT))
                self.assertTrue(reset(dc,0,0,None))
            header=gdi._BitmapHeader(C.sizeof(gdi._BitmapHeader),350,-475,1,32)
            pixels=C.create_string_buffer(image.tobytes('raw','BGRX'))
            copy=gdi._bind(gdi._g,'StretchDIBits',C.c_int,W.HDC,*([C.c_int]*8),C.c_void_p,C.c_void_p,W.UINT,W.DWORD)
            self.assertGreater(copy(dc,0,0,350,475,0,0,350,475,pixels,C.byref(header),0,0x00CC0020),0)
            return True
        user=Mock()
        user.PrintWindow.side_effect=draw
        real=C.WinDLL
        with patch.object(C,'WinDLL',side_effect=lambda lib,**kw:user if lib=='user32' else real(lib,**kw)):
            result=surface._render(self.target,self.check)
        self.assertEqual(result.size,(350,238))
        self.assertEqual(result.tobytes(),image.crop((0,237,350,475)).tobytes())
        user.PrintWindow.assert_called_once()
        self.assertEqual(self.verify.call_count,3)
        return result

    def test_real_gdi_offscreen_dib_keeps_only_requested_client_rows(self):
        self._render_fixture()

    def test_provider_resetting_viewport_still_returns_the_correct_button(self):
        result=self._render_fixture(reset_origin=True)
        self.assertEqual(entry._button(result,1.25),(65,78,285,128))

    def test_timeout_discards_the_worker_and_does_not_queue_a_second_one(self):
        start,release,finished=threading.Event(),threading.Event(),threading.Event()
        def slow(target,active):
            start.set()
            release.wait(2)
            try:
                active()
            finally:
                finished.set()
            return synthetic()
        with patch.object(surface,'_render',side_effect=slow) as render,patch.object(surface,'_TIMEOUT',.08):
            try:
                with self.assertRaises(wx._Fail) as error:
                    surface.read(self.target,self.check)
                self.assertTrue(start.is_set())
                self.assertEqual(error.exception.code,'E_WECHAT_ENTRY_TIMEOUT')
                with self.assertRaises(wx._Fail) as error:
                    surface.read(self.target,self.check)
                self.assertEqual(error.exception.code,'E_WECHAT_ENTRY_BUSY')
                render.assert_called_once()
            finally:
                release.set()
                self.assertTrue(finished.wait(2))

    def test_stopped_or_changed_call_discards_late_result(self):
        self.check.side_effect=[None,InterruptedError()]
        with patch.object(surface,'_render',return_value=synthetic()):
            with self.assertRaises(InterruptedError):
                surface.read(self.target,self.check)
        self.assertFalse(surface._BUSY.locked())

    def test_protected_window_does_not_enter_rendering(self):
        for flag in (1,17):
            user=Mock()
            def affinity(hwnd,ptr):
                ptr._obj.value=flag
                return True
            user.GetWindowDisplayAffinity.side_effect=affinity
            with patch.object(wx,'_trusted',return_value=self.target),patch.object(surface.wp,'_native',return_value=(None,None,None)),\
                    patch.object(surface.wp,'_check_root'), patch.object(C,'WinDLL',return_value=user):
                with self.assertRaises(wx._Fail) as error:
                    REAL_VERIFY(self.target)
            self.assertEqual(error.exception.code,'E_WECHAT_ENTRY_PROTECTED')
            user.PrintWindow.assert_not_called()


REAL_VERIFY=surface._verify

if __name__=='__main__':
    unittest.main()
