"""Entry-specific native hit tests, synthetic Win32 and pixels; no real desktop."""
import os
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import webui
import wechat_entry as entry
import wechat_session as wx
import window_pointer as wp
import test_voice_r46_surface as surface
import test_voice_r32_dialog as dialog


class RenderChild(unittest.TestCase):
    def setUp(self):
        problem=surface.Client('test_actual_dimensions_blank_then_local_ocr_and_one_dispatch')
        problem.setUp()
        self.addCleanup(problem.doCleanups)
        self.f=problem
        self.w=w=problem.f.w
        self.target=problem.target
        w.names[w.leaf]='MMUIRenderSubWindowHW'
        w.origin[w.leaf]=w.origin[w.root]
        w.styles[w.leaf]=0x50000000
        w.extra[w.leaf]=0x20
        def bounds(node,rc):
            rc._obj.right,rc._obj.bottom=w.width,w.height
            return node in (w.root,w.leaf)
        w.GetClientRect=bounds
        self.disabled=False
        w.IsWindowEnabled=lambda h: not (h==w.leaf and self.disabled)
        self.reports=w.leaf
        self.effective=w.root
        self.inner=w.leaf
        def child(node,point,flags):
            if node==w.leaf:
                return self.inner
            return self.reports if flags==1 else self.effective
        w.ChildWindowFromPointEx=child

    def refused(self,reason=None):
        result=self.f.agent.run('进入微信')
        self.assertFalse(result['ok'],result)
        self.f.ops.mouse_down.assert_not_called()
        self.f.ops.mouse_up.assert_not_called()
        if reason is not None:
            diag=result['execution']['results'][0]['entry_diag']
            self.assertEqual(diag['hit'],reason)
            self.assertEqual(diag['candidates'],1)
            self.assertEqual(diag['part'],1)
            self.assertTrue(all(type(v) is int for v in diag.values()))
        return result

    def test_noninteractive_full_client_surface_is_not_a_second_application(self):
        # The ordinary session check is deliberately not relaxed.
        with self.assertRaises(wx._Fail):
            wx._physical_hit(self.target,295,358)
        diagnostic=entry.diagnose(self.f.cfg,lambda:False)
        self.assertTrue(diagnostic['ok'],diagnostic)
        self.assertEqual(diagnostic['entry_diag']['renderer'],1)
        self.assertFalse(self.f.ops.mock_calls)
        result=self.f.agent.run('进入微信')
        self.assertTrue(result['ok'] and not result['gate']['requires_confirmation'],result)
        self.f.ops.mouse_move_to.assert_called_once_with(295,358)
        self.f.ops.mouse_down.assert_called_once_with('left')
        self.f.ops.mouse_up.assert_called_once_with('left')
        self.f.f.probe.assert_called_once()

    def test_disabled_renderer_requires_a_live_root(self):
        w=self.w
        self.disabled=True
        w.extra[w.leaf]=0
        self.assertTrue(self.f.agent.run('检测微信按钮')['ok'])
        self.assertFalse(self.f.ops.mock_calls)
        self.effective=w.leaf
        self.refused(8)

    def test_reject_interactive_or_untrusted_same_process_children(self):
        w=self.w
        for name in ('Edit','Button','Unknown','Chrome_RenderWidgetHostHWND','static'):
            with self.subTest(name=name),patch.dict(w.names,{w.leaf:name}):
                self.refused(8)
        for ex in (0,8,0x80|0x20,0x400000|0x20):
            with patch.dict(w.extra,{w.leaf:ex}):
                self.refused(8)
        for style in (0,0x90000000,0xc0000000):
            with patch.dict(w.styles,{w.leaf:style}):
                self.refused(8)
        with patch.dict(w.origin,{w.leaf:(121,18)}):
            self.refused(8)
        self.inner=w.other
        self.refused(8)
        self.f.ops.mouse_move_to.assert_not_called()

    def test_no_guess_if_dpi_differs_or_child_process_cannot_be_proved(self):
        w=self.w
        with patch.object(w,'GetDpiForWindow',side_effect=lambda h:96 if h==w.leaf else 120):
            self.refused(8)
        old=w.GetWindowThreadProcessId
        def foreign(h,pid):
            tid=old(h,pid)
            if h==w.leaf:
                pid._obj.value+=1
            return tid
        with patch.object(w,'GetWindowThreadProcessId',side_effect=foreign):
            self.refused(8)
        self.f.ops.mouse_move_to.assert_not_called()

    def test_foreign_overlay_and_safety_failure_are_not_reinterpreted(self):
        w=self.w
        w.hit=lambda *_:None
        self.refused(1)
        w.hit=lambda *_:w.root
        old=wp._identity
        def blocked(u,k,h):
            if h==w.root and self.f.f.render.called:
                raise wp._Problem(wp._Reason.ASSISTANT)
            return old(u,k,h)
        # Exercise the exact hit step without changing the preflight identity.
        with patch.object(wp,'_identity',side_effect=blocked):
            diag={}
            with self.assertRaisesRegex(wx._Fail,'助手浮窗'):
                wx._physical_hit(self.target,295,358,entry_diag=diag)
            self.assertEqual(diag,{'hit':2})
        self.f.ops.mouse_move_to.assert_not_called()

    def test_renderer_replacement_on_hover_blocks_mouse_down(self):
        def moved(x,y):
            self.f.ops.cursor_pos.return_value=(x,y)
            self.w.child_id+=1
        self.f.ops.mouse_move_to.side_effect=moved
        self.refused()
        self.f.ops.mouse_move_to.assert_called_once()

    def test_wrong_label_never_causes_a_click_even_on_a_valid_renderer(self):
        self.f.lower=surface.synthetic('切换账号').crop((0,237,350,475))
        self.assertEqual(self.refused()['error_code'],'E_WECHAT_ENTRY_LABEL')
        self.f.ops.mouse_move_to.assert_not_called()

    def test_converted_coordinate_or_native_api_error_is_specific_and_local(self):
        with patch.object(self.w,'ScreenToClient',return_value=False):
            self.refused(6)
        with patch.object(self.w,'ScreenToClient',return_value=True):
            self.refused(7)
        with patch.object(self.w,'WindowFromPhysicalPoint',side_effect=OSError('private-provider-data')):
            result=self.refused(9)
            self.assertNotIn('private-provider-data',str(result))
        self.f.ops.mouse_move_to.assert_not_called()


class Parking(unittest.TestCase):
    def setUp(self):
        dialog.DialogTests.setUp(self)
        self.enterContext(patch.object(webui,'user32',Mock()))
        self.pid=os.getpid()
        def owner(hwnd,pid):
            pid._obj.value=self.pid
            return 1
        webui.user32.GetWindowThreadProcessId.side_effect=owner
        self.original=list(self.rect)
        self.api._executing_batch=True
        self.api._set_geometry=Mock(side_effect=lambda *p,**kw:self.rect.__setitem__(slice(None),p[:4]) or True)
        self.client=(690,220,350,475)

    def test_temporary_parking_does_not_activate_or_move_wechat_and_restores(self):
        self.assertTrue(self.api._avoid_entry(self.client))
        self.assertNotEqual(self.original,self.rect)
        self.assertEqual(self.api._set_geometry.call_args.kwargs,{'move_only':True})
        self.api._hook_after_execute()
        self.assertEqual(self.original,self.rect)

    def test_user_reposition_during_check_is_not_undone(self):
        self.assertTrue(self.api._avoid_entry(self.client))
        self.rect[0]+=33
        desired=list(self.rect)
        self.api._hook_after_execute()
        self.assertEqual(self.rect,desired)

    def test_no_overlap_or_unverified_own_window_never_moves(self):
        self.assertFalse(self.api._avoid_entry((-1600,220,350,475)))
        self.pid+=1
        with self.assertRaisesRegex(RuntimeError,'身份'):
            self.api._avoid_entry(self.client)
        self.api._set_geometry.assert_not_called()

    def test_insufficient_space_or_pending_drag_vetoes_input(self):
        with patch.object(webui,'_work_area_for_hwnd',return_value=(480,550,1270,814)):
            with self.assertRaisesRegex(RuntimeError,'避开'):
                self.api._avoid_entry(self.client)
        self.api._drag_state=(1,)*8
        with self.assertRaisesRegex(RuntimeError,'移动'):
            self.api._avoid_entry(self.client)
        self.api._set_geometry.assert_not_called()


if __name__=='__main__':
    unittest.main()
