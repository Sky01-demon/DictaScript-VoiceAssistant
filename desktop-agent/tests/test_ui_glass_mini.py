"""Offline contracts for deep-blue glass dark theme and true circular mini orb.

Synthetic Win32 mocks only — never creates, moves or clips a real desktop window.
"""
from __future__ import annotations

import hashlib
from pathlib import Path
import re
import sys
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
for p in (ROOT, ROOT.parent / 'src-python'):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))

import mini_edge
import webui

HTML_PATH = ROOT / 'web' / 'index.html'
PRE_P4_BLOCK0_SHA256 = '26524491beed73abb15f425f656f75c0130439f68a9e5b31d20df5f5030e3ae7'


def _style_blocks() -> list[str]:
    text = HTML_PATH.read_text(encoding='utf-8')
    return re.findall(r'<style[^>]*>(.*?)</style>', text, flags=re.S)


def _wcag_lum(hex_color: str) -> float:
    h = hex_color.lstrip('#')
    vals = [int(h[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    lin = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4 for v in vals]
    return 0.2126 * lin[0] + 0.7152 * lin[1] + 0.0722 * lin[2]


def _contrast(a: str, b: str) -> float:
    la, lb = _wcag_lum(a), _wcag_lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


class MiniRegionOrderTests(unittest.TestCase):
    def _run_region(self, size, inset=True, region_rc=1):
        events = []

        def shadow(hwnd, mini):
            events.append(('shadow', hwnd, mini))
            return None

        def frame(hwnd):
            events.append(('frame', hwnd))
            return None

        class FakeDwm:
            def DwmSetWindowAttribute(self, hwnd, attr, val, sz):
                events.append(('dwm_attr', int(attr)))
                return 0

            def DwmFlush(self):
                events.append(('dwm_flush',))
                return 0

        fake_gdi = mock.Mock()
        fake_gdi.CreateEllipticRgn.side_effect = lambda *a: events.append(('create_rgn', a)) or 777
        fake_gdi.DeleteObject.side_effect = lambda h: events.append(('delete_obj', h)) or 1
        fake_user = mock.Mock()
        fake_user.SetWindowRgn.side_effect = lambda h, r, b: events.append(('set_rgn', h, r, b)) or region_rc

        with mock.patch.object(webui, 'dwmapi', FakeDwm()), \
                mock.patch.object(webui, '_set_mini_window_shadow', side_effect=shadow), \
                mock.patch.object(webui, '_apply_window_frame', side_effect=frame), \
                mock.patch.object(webui, 'gdi32', fake_gdi), \
                mock.patch.object(webui, 'user32', fake_user), \
                mock.patch.object(webui.time, 'sleep'), \
                mock.patch.object(webui, '_mini_region_overwritten', return_value=False):
            ok = webui._window_region(4242, size, inset=inset)
        return ok, events, fake_gdi, fake_user

    def test_enter_mini_applies_all_dwm_before_setwindowrgn(self):
        ok, events, _, _ = self._run_region((70, 70), inset=True)
        self.assertTrue(ok)
        kinds = [e[0] for e in events]
        self.assertIn('set_rgn', kinds)
        set_idx = kinds.index('set_rgn')
        # Every DWM call, shadow change and DwmFlush MUST precede SetWindowRgn.
        for i, e in enumerate(events):
            if e[0] in ('shadow', 'dwm_attr', 'dwm_flush'):
                self.assertLess(i, set_idx, f'{e} happened after SetWindowRgn: {events}')
        self.assertIn(('dwm_flush',), events)
        self.assertIn(('create_rgn', (1, 1, 70, 70)), events)
        self.assertIn(('set_rgn', 4242, 777, True), events)
        # No DeleteObject on the transferred region (ownership moved to system).
        self.assertNotIn(('delete_obj', 777), events)

    def test_restore_clears_region_last_after_restoring_frame(self):
        ok, events, _, _ = self._run_region(None, inset=False)
        self.assertTrue(ok)
        set_idx = [i for i, e in enumerate(events) if e[0] == 'set_rgn']
        self.assertEqual(len(set_idx), 1)
        self.assertEqual(events[set_idx[0]], ('set_rgn', 4242, None, True))
        for i, e in enumerate(events):
            if e[0] in ('shadow', 'frame'):
                self.assertLess(i, set_idx[0], f'{e} happened after SetWindowRgn clear')

    def test_setwindowrgn_failure_keeps_return_false_and_frees_handle(self):
        ok, events, fake_gdi, _ = self._run_region((70, 70), inset=True, region_rc=0)
        self.assertFalse(ok)
        fake_gdi.DeleteObject.assert_called_once_with(777)

    def test_bounded_guard_reclips_with_setwindowrgn_only_when_overwritten(self):
        attr_calls = []
        rgn_calls = []
        overwrites = iter([True, True, False])

        class FakeDwm:
            def DwmSetWindowAttribute(self, hwnd, attr, val, sz):
                attr_calls.append(attr)
                return 0

            def DwmFlush(self):
                return 0

        fake_gdi = mock.Mock()
        fake_gdi.CreateEllipticRgn.side_effect = [801, 802, 803]
        fake_user = mock.Mock()
        fake_user.SetWindowRgn.side_effect = lambda h, r, b: rgn_calls.append(r) or 1

        with mock.patch.object(webui, 'dwmapi', FakeDwm()), \
                mock.patch.object(webui, '_set_mini_window_shadow'), \
                mock.patch.object(webui, 'gdi32', fake_gdi), \
                mock.patch.object(webui, 'user32', fake_user), \
                mock.patch.object(webui.time, 'sleep'), \
                mock.patch.object(webui, '_mini_region_overwritten', side_effect=lambda *_: next(overwrites)):
            self.assertTrue(webui._window_region(99, (56, 56), inset=True))

        # Initial region + two guard re-clips = 3 elliptic regions, 3 SetWindowRgn calls,
        # and NO extra DWM attribute writes during guard checkpoints.
        self.assertEqual(len(attr_calls), 2)  # only corner 33 + border 34 during initial setup
        self.assertEqual(rgn_calls, [801, 802, 803])

    def test_guard_does_nothing_when_region_stays_elliptic(self):
        ok, events, fake_gdi, _ = self._run_region((70, 70), inset=True)
        self.assertTrue(ok)
        self.assertEqual(fake_gdi.CreateEllipticRgn.call_count, 1)


class MiniEdgeWindowContractTests(unittest.TestCase):
    def _make_edge(self):
        # Bare instance avoids NativeLayers.__init__ binding to a live host HWND.
        form = object.__new__(mini_edge.NativeLayers)
        form.watch = mock.Mock()
        form.unwatch = mock.Mock()
        m = mock.Mock()

        def fake_rect(hwnd, rc):
            rc.left, rc.top, rc.right, rc.bottom = 500, 600, 570, 670
            return True

        patches = mock.patch.multiple(
            mini_edge,
            _owner=mock.DEFAULT,
            _rect=mock.DEFAULT,
            _visible=mock.DEFAULT,
            _iconic=mock.DEFAULT,
            _create=mock.DEFAULT,
            _upload=mock.DEFAULT,
            _position=mock.DEFAULT,
            _destroy=mock.DEFAULT,
            _set_prop=mock.DEFAULT,
            _rem_prop=mock.DEFAULT,
            _get_window=mock.DEFAULT,
            _on_ui=mock.DEFAULT,
            edge_bgra=mock.DEFAULT,
        )
        handles = patches.start()
        self.addCleanup(patches.stop)
        handles['edge_bgra'].return_value = b'\x00' * (70 * 70 * 4)
        handles['_owner'].return_value = 700
        handles['_rect'].side_effect = fake_rect
        handles['_visible'].return_value = True
        handles['_iconic'].return_value = False
        handles['_create'].return_value = 801
        handles['_get_window'].return_value = 950  # window immediately above owner in Z
        handles['_on_ui'].side_effect = lambda _form, fn: fn()
        inst = mini_edge.MiniEdge(form, m)
        self.addCleanup(lambda: None)
        return inst, handles

    def test_created_edge_is_named_mini_edge_with_window_property_and_top_z(self):
        inst, h = self._make_edge()
        inst.attach(700, 70)
        # Title must be discoverable by name 'mini_edge', class STATIC, layered popup style.
        args = h['_create'].call_args.args
        self.assertEqual(args[1], 'STATIC')
        self.assertEqual(args[2], 'mini_edge')
        self.assertTrue(h['_set_prop'].called)
        self.assertEqual(h['_set_prop'].call_args.args[:2], (801, 'DictaScript.MiniEdge'))
        self.assertEqual(h['_set_prop'].call_args.args[2], 700)
        # Rim must be inserted AFTER the window above owner (GW_HWNDPREV=3), never after owner itself.
        self.assertEqual(h['_get_window'].call_args.args, (700, 3))
        pos_args = h['_position'].call_args.args
        self.assertEqual(pos_args[0], 801)
        self.assertEqual(pos_args[1], 950)
        flags = pos_args[6]
        self.assertTrue(flags & 0x0040, 'show must set SWP_SHOWWINDOW')
        self.assertFalse(flags & 0x0010, 'show must NOT set SWP_NOZORDER')
        self.assertTrue(flags & 0x0004, 'must set SWP_NOACTIVATE')

        # Re-asserting Z after an external HWND_TOPMOST on owner also keeps rim above it.
        h['_position'].reset_mock()
        h['_get_window'].return_value = 950
        inst._position()
        self.assertEqual(h['_position'].call_args.args[1], 950)

        # Detach removes property and destroys owned child.
        h['_destroy'].reset_mock()
        inst.close()
        self.assertEqual(h['_rem_prop'].call_args.args, (801, 'DictaScript.MiniEdge'))
        h['_destroy'].assert_called_once_with(801)
        self.assertEqual(inst.hwnd, 0)

    def test_z_anchor_fallbacks_and_hide_flags(self):
        inst, h = self._make_edge()
        inst.owner, inst.hwnd, inst.side = 700, 801, 70
        # When owner is already at very top, GW_HWNDPREV returns 0 -> use HWND_TOP (0).
        h['_get_window'].return_value = 0
        inst._position()
        self.assertEqual(h['_position'].call_args.args[1], 0)
        # If rim itself were above owner, never insert after self.
        h['_get_window'].return_value = 801
        inst._position()
        self.assertEqual(h['_position'].call_args.args[1], 0)
        # Hiding uses SWP_HIDEWINDOW | SWP_NOZORDER without moving Z.
        h['_visible'].return_value = False
        inst._position()
        args = h['_position'].call_args.args
        self.assertIsNone(args[1])
        self.assertTrue(args[6] & 0x0080)
        self.assertTrue(args[6] & 0x0010)


class GlassDarkThemeCssTests(unittest.TestCase):
    def test_block0_is_untouched_pre_phase4_glass_stylesheet(self):
        blocks = _style_blocks()
        self.assertEqual(len(blocks), 2)
        self.assertEqual(hashlib.sha256(blocks[0].encode('utf-8')).hexdigest(), PRE_P4_BLOCK0_SHA256)

    def test_dark_root_restores_legacy_glass_tokens_and_readable_contrast(self):
        s2 = _style_blocks()[1]
        root_m = re.search(r'(?:^|\n)\s*:root\{(.*?)\n  \}', s2, flags=re.S)
        self.assertIsNotNone(root_m)
        root_body = root_m.group(1)
        for expected in (
            '--bg:#070912',
            '--violet:#b7aeff',
            '--mist:#9db4ff',
            '--veil:linear-gradient(120deg,#adc9ff,var(--violet))',
            '--p-surface:#11192e',
            '--p-accent:#9db4ff',
            'color-scheme: dark',
        ):
            self.assertIn(expected, root_body)

        tokens = dict(re.findall(r'(--p-[a-z0-9-]+)\s*:\s*(#[0-9a-fA-F]{6})', root_body))
        surface = tokens['--p-surface']
        self.assertEqual(surface, '#11192e')
        for fg_key in ('--p-text', '--p-text-2', '--p-muted'):
            ratio = _contrast(tokens[fg_key], surface)
            self.assertGreaterEqual(ratio, 4.5, f'{fg_key} vs surface contrast {ratio:.2f} < 4.5')
        self.assertGreaterEqual(_contrast(tokens['--p-accent-ink'], tokens['--p-accent']), 4.5)

    def test_flat_overrides_scoped_to_light_and_compact_feedback_kept_global(self):
        s2 = _style_blocks()[1]
        # The Phase 4 flat panel override must NOT exist unscoped (it would erase dark glass gradients).
        self.assertNotIn('\n  .panel:not(.mini){background:var(--p-surface);', s2)
        self.assertIn(':where(html[data-theme="light"]) .panel:not(.mini){background:var(--p-surface);', s2)
        self.assertIn(':root[data-theme="light"], :where(html[data-theme="light"]) body{background:var(--p-bg);', s2)
        # Light tokens remain exact Phase 4 values.
        for expected in ('--p-bg:#eef1f6;', '--p-surface:#ffffff;', '--p-accent:#2563eb;',
                         '--p-accent-ink:#ffffff;', '--p-text:#121926;'):
            self.assertIn(expected, s2)
        # Phase 4 compact status progress bar & recording cue stay active in both themes.
        self.assertIn('\n  #compactView::after{', s2)
        self.assertIn('\n  #compactView[data-state="working"]::after{', s2)
        self.assertIn('\n  #compactMicBtn.icon-btn.recording{', s2)
        # Phase 4 new components stay global.
        self.assertIn('\n  .history-popover{', s2)
        self.assertIn('\n  .file-preview{', s2)


class PostTrialRegressionContractTests(unittest.TestCase):
    """Invariants proven necessary by real physical-mouse desktop testing."""

    def test_panel_frame_disables_dwm_colored_border(self):
        # A 0x00261C12 DWM border painted a 1px RGB(18,28,38) black-blue rim on
        # bright backgrounds (user reported black around the floating panel).
        calls = []

        class FakeDwm:
            def DwmSetWindowAttribute(self, hwnd, attr, val, sz):
                if int(attr) == 34:
                    raw = getattr(val, '_obj', None) or getattr(val, 'contents', None) or val
                    calls.append(int(raw.value))
                return 0

        with mock.patch.object(webui, 'dwmapi', FakeDwm()):
            webui._apply_window_frame(4242)
        self.assertEqual(calls, [0xFFFFFFFE])  # DWMWA_COLOR_NONE

    def test_panel_css_corners_match_native_rounding_in_block1_only(self):
        s2 = _style_blocks()[1]
        self.assertIn(':where(html[data-theme="light"]) .panel:not(.mini){background:var(--p-surface);border:1px solid var(--p-border);border-radius:8px;', s2)
        self.assertIn('\n  .panel:not(.mini){border-radius:8px;}', s2)

    def test_mini_view_click_accepts_real_mouse_and_uses_client_coords(self):
        html = HTML_PATH.read_text(encoding='utf-8')
        self.assertIn('let miniDragSuppressClickUntil = 0;', html)
        click_block = html.split("$('miniView').addEventListener('click', e => {", 1)[1].split('});', 1)[0]
        self.assertIn('e.detail !== 0', click_block)
        self.assertIn('miniDragSuppressClickUntil', click_block)
        self.assertIn('if (!miniMode || changingMini) return;', click_block)
        self.assertNotIn('if (e.detail === 0 && miniMode)', click_block)
        drag_block = html.split('function wireMiniDrag(el) {', 1)[1].split("wireMiniDrag($('miniView'));", 1)[0]
        self.assertIn('e.clientX', drag_block)
        self.assertNotIn('screenX', drag_block)
        self.assertIn('if (dragMoved) finish(null, true);', drag_block)
        self.assertIn('a.drag_end(g, false)', drag_block)

    def test_window_icon_is_applied_in_tauri_mode_and_native_rust_sets_icons(self):
        import app_icon
        sent = []

        loaded_sizes = []
        fake_u = mock.Mock()
        fake_u.GetSystemMetrics.side_effect = lambda idx: {11: 32, 12: 32, 49: 16, 50: 16}.get(idx, 0)

        def fake_load(inst, path, kind, w, h, flags):
            loaded_sizes.append((w, h))
            return 1000 + w + h

        fake_u.LoadImageW.side_effect = fake_load

        def fake_send(hwnd, msg, wparam, lparam):
            hv = int(getattr(hwnd, 'value', hwnd))
            wv = int(getattr(wparam, 'value', wparam))
            lv = int(getattr(lparam, 'value', lparam))
            sent.append((hv, int(msg), wv, lv))
            return 0

        fake_u.SendMessageW.side_effect = fake_send
        real_windll = app_icon.ctypes.WinDLL
        app_icon._HICONS.clear()

        def fake_windll(name, *a, **kw):
            return fake_u if str(name).lower().startswith('user32') else real_windll(name, *a, **kw)

        with mock.patch.object(app_icon.ctypes, 'WinDLL', side_effect=fake_windll):
            self.assertTrue(app_icon.apply_window_icon(4242))
        kinds = sorted(m[2] for m in sent)
        self.assertEqual(kinds, [0, 1])  # ICON_SMALL and ICON_BIG both set
        self.assertTrue(all(m[1] == 0x0080 and m[3] != 0 for m in sent))
        self.assertIn((16, 16), loaded_sizes)  # crisp small metric size

        py_src = (ROOT / 'webui.py').read_text(encoding='utf-8')
        self.assertNotIn('if not host_window.bound():  # The Rust process owns its icon handles.', py_src)
        rs_src = (ROOT.parent / 'src-tauri' / 'src' / 'main.rs').read_text(encoding='utf-8')
        self.assertIn('apply_native_window_icon(&window);', rs_src)
        self.assertIn('WM_SETICON', rs_src)


if __name__ == '__main__':
    unittest.main()
