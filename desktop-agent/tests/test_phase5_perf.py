"""Phase 5 performance contracts: behaviour-preserving local optimizations.

These tests pin the *observable* invariants of the Phase 5 speed work so a
future change cannot silently trade recognition quality, routing semantics or
native safety for speed:

- canonical pure-wait phrases still route/execute identically (including the
  safety-gate refusal path);
- screen tile averages match the original per-pixel Python loop exactly;
- JPEG without the extra optimize pass decodes to bit-identical pixels at the
  same quality, and capture_screen uses that path without an RGB re-copy;
- the Silero VAD pool is exclusive, resets between recordings, caps idle
  models and discards token failures;
- SenseVoice defaults follow logical CPUs (clamped 1..8) and explicit values
  are respected;
- lazy module proxies forward attribute reads and unittest.mock patches;
- UIA cached snapshots preserve field-level output and fall back for fakes;
- ASR warmup is gated on voice.enabled + sensevoice route.
"""
from __future__ import annotations

import io
import os
from pathlib import Path
import re
import sys
import tempfile
import types
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[2]
for _p in (ROOT / "desktop-agent", ROOT / "src-python"):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import config
import endpoint_vad
import lazy_imports
import router
import sensevoice_asr
import token_optimizer


class WaitFastPathTests(unittest.TestCase):
    def test_canonical_wait_plans_and_clamps(self):
        cfg = config.default_config()
        cases = {
            "等待 200 毫秒": 200, "请等待 300 毫秒": 300, "等一下 1 秒": 1000,
            "wait 500ms": 500, "wait 1s": 1000, "等待两百毫秒": 200,
            "等待 0 毫秒": 100, "等待 9000 毫秒": 5000, "等待 200 毫秒。": 200,
            "WAIT 500MS": 500, "Waiting 500ms": None,
        }
        for text, ms in cases.items():
            with self.subTest(text=text):
                plan = router.route_fast(text, cfg)
                if ms is None:
                    self.assertNotIn({"action": "wait", "ms": ms}, (plan or {}).get("actions", []))
                    continue
                self.assertEqual(plan["actions"], [{"action": "wait", "ms": ms}])
                self.assertEqual(plan["say"], f"本地快捷指令：等待 {ms} ms（未调用模型/截图）")

    def test_prefixed_wait_keeps_legacy_tail_behaviour(self):
        cfg = config.default_config()
        for text in ("现在请你等待 300 毫秒", "麻烦等待 1 秒吧", "嗯 等待 200 毫秒"):
            with self.subTest(text=text):
                self.assertFalse(router.looks_like_wait(text))
                self.assertTrue(router.match_wait(text, cfg)[0])
                plan = router.route_fast(text, cfg)
                self.assertEqual(plan["route"], "fast")
                self.assertEqual(plan["actions"][0]["action"], "wait")

    def test_disabled_wait_is_still_a_local_refusal(self):
        plan = router.route_fast("等待 300 毫秒", {"safety": {"allowed_actions": ["ask"]}})
        self.assertEqual(plan["actions"], [])
        self.assertEqual(plan["error_code"], "E_FAST_DISALLOWED")

    def test_is_pure_wait_is_exact_not_just_a_prefix(self):
        cfg = config.default_config()
        for text in ("等待 200 毫秒", "请等待 300 毫秒", "等一下 1 秒", "wait 500ms", "等待 200 毫秒。"):
            self.assertTrue(router.is_pure_wait(text, cfg), text)
        for text in ("等待 200 毫秒，然后打开记事本", "等待多久？", "等待 1.5 秒", "等一下",
                     "现在请你等待 300 毫秒", "等200毫秒"):
            self.assertFalse(router.is_pure_wait(text, cfg), text)

    def test_agent_run_dry_run_wait_matches_route(self):
        import agent
        tmp = Path(tempfile.mkdtemp(prefix="ds-p5-test-"))
        cfg = config.default_config()
        cfg["data_dir"] = str(tmp / "data")
        cfg["config_path"] = str(tmp / "settings.json")
        Path(cfg["data_dir"]).mkdir(parents=True, exist_ok=True)
        ag = agent.DesktopAgent(cfg)
        result = ag.run("等待 200 毫秒", dry_run=True)
        self.assertTrue(result["ok"], result)
        self.assertEqual(result["route"], "fast")
        self.assertEqual(result["actions"], [{"action": "wait", "ms": 200}])
        self.assertEqual(result["descriptions"], ["等待 200 ms"])
        self.assertEqual(result["executed"], 0)


def _legacy_tiles(image, grid=16, max_thumb_edge=640):
    """Pre-Phase-5 pure-Python tile averaging, kept as the parity oracle."""
    if image.mode != "RGB":
        image = image.convert("RGB")
    w, h = image.size
    gray = image.convert("L")
    scale = min(1.0, max_thumb_edge / max(w, h))
    tw, th = max(grid, int(w * scale)), max(grid, int(h * scale))
    small = gray.resize((tw, th))
    getter = getattr(small, "get_flattened_data", None) or small.getdata
    px = list(getter())
    gw, gh = min(grid, tw), min(grid, th)
    tiles = []
    for gy in range(gh):
        for gx in range(gw):
            xs = slice(gx * tw // gw, max(gx * tw // gw + 1, (gx + 1) * tw // gw))
            total, cnt = 0, 0
            for y in range(gy * th // gh, max(gy * th // gh + 1, (gy + 1) * th // gh)):
                row_off = y * tw
                for x in range(xs.start, xs.stop):
                    total += px[row_off + x]
                    cnt += 1
            tiles.append(round(total / max(1, cnt), 2))
    return tiles


class ScreenTrackerParityTests(unittest.TestCase):
    def test_tiles_match_legacy_for_sizes_and_grids(self):
        from PIL import Image, ImageDraw
        rng = __import__("random").Random(20261228)
        for (w, h, grid) in ((640, 360, 16), (417, 233, 16), (320, 240, 32), (257, 181, 24)):
            img = Image.new("RGB", (w, h), (240, 242, 245))
            d = ImageDraw.Draw(img)
            for _ in range(25):
                x0, y0 = rng.randrange(0, w - 20), rng.randrange(0, h - 20)
                d.rectangle((x0, y0, x0 + rng.randrange(5, 90), y0 + rng.randrange(5, 70)),
                            fill=(rng.randrange(256), rng.randrange(256), rng.randrange(256)))
            with self.subTest(size=(w, h), grid=grid):
                got = token_optimizer.ScreenChangeTracker(grid=grid).capture(image=img).tiles
                self.assertEqual(got, _legacy_tiles(img, grid=grid))

    def test_non_rgb_input_is_converted_before_tiling(self):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (200, 150), (20, 30, 40))
        ImageDraw.Draw(img).rectangle((40, 30, 140, 110), fill=(250, 240, 60))
        rgba = img.convert("RGBA")
        tr = token_optimizer.ScreenChangeTracker(grid=16)
        self.assertEqual(tr.capture(image=rgba).tiles, _legacy_tiles(rgba, grid=16))

    def test_compare_roi_and_ratio_stay_identical(self):
        from PIL import Image, ImageDraw
        base = Image.new("RGB", (640, 400), (245, 247, 250))
        ImageDraw.Draw(base).rectangle((40, 40, 240, 180), fill=(200, 210, 220))
        after = base.copy()
        ImageDraw.Draw(after).rectangle((360, 200, 520, 300), fill=(220, 40, 40))
        old = token_optimizer.ScreenChangeTracker(grid=16)
        old.capture(image=base)
        legacy = old.compare(old.capture(image=after))
        new = token_optimizer.ScreenChangeTracker(grid=16)
        new.capture(image=base)
        self.assertEqual(new.compare(new.capture(image=after)), legacy)
        self.assertTrue(legacy["changed"])
        self.assertGreaterEqual(legacy["changed_ratio"], 0.0)


class JpegQualityTests(unittest.TestCase):
    def _image(self):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (1280, 720), (245, 247, 250))
        d = ImageDraw.Draw(img)
        for y in range(0, 720, 24):
            d.line((0, y, 1280, y), fill=(220, 225, 235), width=1)
        for i in range(30):
            d.rectangle((i * 42, 40 + (i % 7) * 80, i * 42 + 110, 100 + (i % 7) * 80),
                        fill=(i * 7 % 255, 80, 160))
        return img

    def test_image_jpeg_bytes_decodes_to_same_pixels_as_optimize_true(self):
        from PIL import Image
        img = self._image()
        for q in (60, 80, 82, 95):
            with self.subTest(quality=q):
                opt = io.BytesIO()
                img.save(opt, format="JPEG", quality=q, optimize=True)
                fast = token_optimizer.image_jpeg_bytes(img, quality=q)
                self.assertEqual(len(fast), len(io.BytesIO(fast).getvalue()))
                a = Image.open(io.BytesIO(opt.getvalue())).convert("RGB").tobytes()
                b = Image.open(io.BytesIO(fast)).convert("RGB").tobytes()
                self.assertEqual(a, b)

    def test_capture_screen_uses_fast_jpeg_and_decodes_identically(self):
        import agent
        from PIL import Image
        img = self._image()
        fake_agent = object.__new__(agent.DesktopAgent)
        fake_agent.cfg = {"model": {"route": "cloud", "cloud": {"base_url": "http://127.0.0.1:9", "model": "m", "api_key": "k"}},
                          "screenshot": {"max_edge": 1280, "jpeg_quality": 82, "retain": False}}
        fake_agent.hooks = types.SimpleNamespace(clear_caption=None, capture_mask_rect=None)
        fake_agent.paths = {}
        import PIL.ImageGrab as _grab
        with patch.object(agent.model_client, "_cloud_target", return_value=("http://127.0.0.1:9", "k", "m")), \
             patch.object(agent.safety_gate, "direct", return_value=False), \
             patch.object(agent.host_window, "bound", return_value=False), \
             patch.object(_grab, "grab", return_value=img):
            res = fake_agent.capture_screen("t")
        self.assertEqual(res["jpeg"], token_optimizer.image_jpeg_bytes(img, quality=82))
        opt = io.BytesIO()
        img.save(opt, format="JPEG", quality=82, optimize=True)
        dec_opt = Image.open(io.BytesIO(opt.getvalue())).convert("RGB").tobytes()
        dec_new = Image.open(io.BytesIO(res["jpeg"])).convert("RGB").tobytes()
        self.assertEqual(dec_opt, dec_new)
        self.assertEqual(res["sha256"], __import__("hashlib").sha256(res["jpeg"]).hexdigest())


class VadPoolTests(unittest.TestCase):
    def setUp(self):
        self._saved = dict(endpoint_vad._VAD_POOL)
        endpoint_vad._VAD_POOL.clear()

    def tearDown(self):
        endpoint_vad._VAD_POOL.clear()
        endpoint_vad._VAD_POOL.update(self._saved)

    def test_pool_is_exclusive_reused_and_reset(self):
        class FakeVad:
            def __init__(self, tag):
                self.tag = tag
                self.resets = 0
            def window_size(self):
                return 512
            def reset(self):
                self.resets += 1
        created = []
        def make(path):
            v = FakeVad(len(created))
            created.append(v)
            return v
        with patch.object(endpoint_vad, "create_silero_vad", side_effect=make):
            a = endpoint_vad.acquire_silero_vad("m.onnx")
            b = endpoint_vad.acquire_silero_vad("m.onnx")
            self.assertIsNot(a, b)
            self.assertEqual(len(created), 2)
            endpoint_vad.release_silero_vad("m.onnx", a)
            self.assertEqual(a.resets, 1)
            again = endpoint_vad.acquire_silero_vad("m.onnx")
            self.assertIs(again, a)
            endpoint_vad.release_silero_vad("m.onnx", b)
            endpoint_vad.release_silero_vad("m.onnx", again)
            c = endpoint_vad.acquire_silero_vad("m.onnx")
            d = endpoint_vad.acquire_silero_vad("m.onnx")
            self.assertIsNot(c, d)
            # Both idle models are now borrowed: a third concurrent borrow
            # creates a new model, and releasing all three keeps at most two.
            e = endpoint_vad.acquire_silero_vad("m.onnx")
            self.assertEqual(len(created), 3)
            self.assertIsNot(e, c)
            self.assertIsNot(e, d)
            endpoint_vad.release_silero_vad("m.onnx", c)
            endpoint_vad.release_silero_vad("m.onnx", d)
            endpoint_vad.release_silero_vad("m.onnx", e)
            self.assertEqual(len(endpoint_vad._VAD_POOL["m.onnx"]), 2)

    def test_failed_reset_discards_model(self):
        class Bad:
            def reset(self):
                raise RuntimeError("broken")
        endpoint_vad.release_silero_vad("x.onnx", Bad())
        self.assertNotIn("x.onnx", endpoint_vad._VAD_POOL)

    def test_create_failure_propagates_for_fallback_detector(self):
        with patch.object(endpoint_vad, "create_silero_vad", side_effect=OSError("no model")):
            with self.assertRaises(OSError):
                endpoint_vad.acquire_silero_vad("missing.onnx")
        self.assertNotIn("missing.onnx", endpoint_vad._VAD_POOL)

    def test_auto_endpoint_reuse_is_reset_between_utterances(self):
        class FakeVad:
            def __init__(self):
                self.reset_calls = 0
                self.state = 0
            def window_size(self):
                return 512
            def reset(self):
                self.reset_calls += 1
                self.state = 0
            def is_speech(self, samples):
                self.state += 1
                return (self.state % 5) in (1, 2)
        vad = FakeVad()
        a = endpoint_vad.AutoEndpointVAD(vad, silence_ms=500, start_ms=120, min_speech_ms=250,
                                         pre_speech_pad_ms=320, start_timeout_ms=10000,
                                         max_seconds=20.0, adaptive=True)
        pcm = b"\x10\x00" * 512 * 30
        evs1 = []
        for i in range(0, len(pcm), 1024):
            evs1.extend(a.feed(pcm[i:i + 1024]))
        self.assertGreater(vad.reset_calls, 0)
        # A second AutoEndpointVAD on the same (released) model starts clean.
        b = endpoint_vad.AutoEndpointVAD(vad, silence_ms=500, start_ms=120, min_speech_ms=250,
                                         pre_speech_pad_ms=320, start_timeout_ms=10000,
                                         max_seconds=20.0, adaptive=True)
        evs2 = []
        for i in range(0, len(pcm), 1024):
            evs2.extend(b.feed(pcm[i:i + 1024]))
        self.assertEqual(len(evs1), len(evs2))


class AsrThreadTests(unittest.TestCase):
    def test_default_config_matches_clamped_logical_cpus(self):
        expected = max(1, min(8, os.cpu_count() or 4))
        self.assertEqual(config.default_config()["voice"]["sensevoice_threads"], expected)

    def test_default_threads_clamps(self):
        for cpu, want in ((None, 4), (2, 2), (4, 4), (8, 8), (16, 8), (1, 1)):
            with self.subTest(cpu=cpu), patch.object(sensevoice_asr.os, "cpu_count", return_value=cpu):
                self.assertEqual(sensevoice_asr.default_threads(), want)

    def test_get_recognizer_honours_explicit_and_auto_threads(self):
        calls = []
        class FakeRec:
            pass
        fake = types.SimpleNamespace(OfflineRecognizer=types.SimpleNamespace(
            from_sense_voice=lambda **kw: calls.append(kw) or FakeRec()))
        saved = (sensevoice_asr._RECOGNIZER, sensevoice_asr._RECOGNIZER_KEY)
        try:
            sensevoice_asr._RECOGNIZER, sensevoice_asr._RECOGNIZER_KEY = None, None
            with patch.dict(sys.modules, {"sherpa_onnx": fake}), \
                 patch.object(sensevoice_asr, "resolve_model_dir", return_value=Path(tempfile.gettempdir())):
                cfg = config.default_config()
                sensevoice_asr._get_recognizer(cfg)
                cfg["voice"]["sensevoice_threads"] = 2
                sensevoice_asr._get_recognizer(cfg)
                cfg["voice"]["sensevoice_threads"] = 0
                sensevoice_asr._get_recognizer(cfg)
            self.assertEqual(calls[0]["num_threads"], max(1, min(8, os.cpu_count() or 4)))
            self.assertEqual(calls[1]["num_threads"], 2)
            self.assertEqual(calls[2]["num_threads"], max(1, min(8, os.cpu_count() or 4)))
        finally:
            sensevoice_asr._RECOGNIZER, sensevoice_asr._RECOGNIZER_KEY = saved


class LazyImportTests(unittest.TestCase):
    def test_every_proxy_target_has_an_explicit_branch(self):
        text = lazy_imports.__file__
        src = Path(text).read_text(encoding="utf-8")
        have = set(re.findall(r"import ([A-Za-z_][A-Za-z0-9_]*) as mod", src))
        targets = set()
        for p in (ROOT / "desktop-agent").glob("*.py"):
            body = p.read_text(encoding="utf-8", errors="ignore")
            targets.update(re.findall(r'LazyModule\("([^"]+)"\)', body))
            targets.update(re.findall(r'LazyAttr\("([^"]+)"', body))
        self.assertTrue(targets)
        self.assertEqual(sorted(targets - have), [])

    def test_proxy_forwards_real_module_and_mock_patches(self):
        import quick_intents
        proxy = router.quick_intents
        self.assertIsInstance(proxy, lazy_imports.LazyModule)
        self.assertIs(proxy._resolve(), quick_intents)
        original = quick_intents.reply
        with patch.object(proxy, "reply", return_value="mocked") as m:
            self.assertEqual(proxy.reply("anything"), "mocked")
            m.assert_called_once_with("anything")
        self.assertIs(quick_intents.reply, original)

    def test_native_bridge_defers_webui_until_methods_requested(self):
        import subprocess
        code = (
            "import sys, os; sys.path[:0]=[r'%s', r'%s', r'%s']; os.environ['DICTASCRIPT_NO_HOTKEY']='1';"
            "import native_bridge; print('webui_loaded', 'webui' in sys.modules);"
            "print('methods', len(native_bridge._METHODS));"
        ) % (ROOT / "desktop-agent", ROOT / "src-python", ROOT / "vendor/tauri-plugin-py-runtime/python-sdk")
        r = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code],
                           capture_output=True, text=True, encoding="utf-8", timeout=60)
        self.assertEqual(r.returncode, 0, r.stderr[-400:])
        self.assertIn("webui_loaded False", r.stdout)
        self.assertIn("methods", r.stdout)


class UiaCacheTests(unittest.TestCase):
    def _fake_tree(self):
        from rpa_backend import uia
        class Fake:
            def __init__(self, ct="Pane", name="", aid="", cls="Win", hwnd=0, children=None, rid=1):
                self.ControlTypeName = ct + "Control"
                self.Name = name
                self.AutomationId = aid
                self.ClassName = cls
                self.NativeWindowHandle = hwnd
                self._children = children or []
                self._rid = rid
            def GetChildren(self):
                return self._children
            def GetRuntimeId(self):
                return (self._rid,)
        leaf = Fake("Button", "确定", "okBtn", "ButtonClass", hwnd=55, rid=4)
        pane = Fake("Pane", "面板", "pane1", "PaneClass", children=[leaf], rid=3)
        root = Fake("Window", "标题", "", "WindowClass", hwnd=10, children=[pane], rid=2)
        return uia, root, pane, leaf

    def test_cached_snapshot_falls_back_for_non_com_fakes(self):
        from rpa_backend import uia
        _, root, _, _ = self._fake_tree()
        self.assertIsNone(uia._cached_snapshot(root, with_patterns=True))

    def test_tree_and_find_fall_back_and_keep_output_shape(self):
        from rpa_backend import uia
        _, root, _, leaf = self._fake_tree()
        with patch.object(uia, "_window_control", return_value=root), \
             patch.object(uia, "_window_desc", return_value={"hwnd": 10, "title": "标题"}):
            tree = uia.tree(10, max_depth=2, max_children=10, max_nodes=50, with_patterns=False)
            found = uia.find(10, {"controlType": "Button", "name": "确定"}, max_depth=3, limit=5)
        self.assertEqual(tree["root"]["depth"], 0)
        self.assertEqual(tree["root"]["children"][0]["children"][0]["name"], "确定")
        self.assertEqual(tree["root"]["children"][0]["children"][0]["path"][-1]["index"], 0)
        self.assertEqual(tree["root"]["children"][0]["children"][0]["controlType"], "Button")
        self.assertTrue(found["found"])
        self.assertEqual(found["matches"][0]["info"]["name"], "确定")
        self.assertEqual(found["matches"][0]["descriptor"]["window"]["hwnd"], 10)

    def test_cached_node_info_and_path_level_match_live_conventions(self):
        from rpa_backend import uia
        n = uia._CachedNode()
        n.ct = "Button"
        n.name = "确定"
        n.aid = "12345"
        n.cls = "WindowsForms10.BUTTON.app.0.abc_r8_ad1"
        n.bounds = {"x": 1, "y": 2, "width": 3, "height": 4}
        n.enabled = True
        n.offscreen = False
        n.hwnd = 12345
        n.process_id = 77
        n.is_password = False
        n.patterns = ["Invoke", "LegacyIAccessible"]
        self.assertEqual(n.info(True), {
            "controlType": "Button", "name": "确定", "automationId": "12345",
            "className": "WindowsForms10.BUTTON.app.0.abc_r8_ad1", "bounds": {"x": 1, "y": 2, "width": 3, "height": 4},
            "enabled": True, "offscreen": False, "hwnd": 12345, "processId": 77,
            "isPassword": False, "patterns": ["Invoke", "LegacyIAccessible"]})
        self.assertEqual(n.path_level(2), {
            "controlType": "Button", "name": "确定", "automationId": "",
            "className": "WindowsForms10.BUTTON", "index": 2})
        n.aid = "name-anchor"
        self.assertEqual(n.path_level(0)["automationId"], "name-anchor")

    def test_locator_matches_cached_equals_legacy(self):
        from rpa_backend import uia
        n = uia._CachedNode()
        n.ct, n.name, n.aid, n.cls = "Edit", "订单搜索框", "searchBox", "Edit"
        n.patterns = []
        class Fake:
            ControlTypeName = "EditControl"
            Name = "订单搜索框"
            AutomationId = "searchBox"
            ClassName = "Edit"
        locators = [
            {"controlType": "Edit"}, {"controlType": "edit"}, {"controlType": "Button"},
            {"name": "订单搜索框"}, {"nameContains": "搜索"}, {"nameContains": "button"},
            {"automationId": "searchBox"}, {"automationId": "SearchBox"},
            {"className": "Edit"}, {"className": "Other"},
            {"controlType": "Edit", "nameContains": "搜索", "automationId": "searchBox"},
            {"controlType": "Edit", "name": "不同"},
        ]
        for loc in locators:
            with self.subTest(loc=loc):
                self.assertEqual(uia._locator_matches_cached(n, loc), uia._locator_matches(Fake(), loc))


class WarmupGateTests(unittest.TestCase):
    def test_voice_warmup_gate(self):
        import webui
        api = object.__new__(webui.DesktopWebApi)
        cases = [
            ({"enabled": True, "route": "sensevoice"}, True),
            ({"enabled": False, "route": "sensevoice"}, False),
            ({"enabled": True, "route": "sapi"}, False),
            ({"enabled": True, "route": "cloud"}, False),
            ({}, True),
        ]
        for voice, want in cases:
            with self.subTest(voice=voice):
                api.cfg = {"voice": voice}
                self.assertIs(api._voice_warmup_enabled(), want)


class AgentCoreGateTests(unittest.TestCase):
    def _api(self, cfg=None, mode="single", rt=None):
        import webui
        api = object.__new__(webui.DesktopWebApi)
        api.cfg = cfg or config.default_config()
        api.state = {"mode": mode}
        api.agent = types.SimpleNamespace(_agent_runtime=rt)
        return api

    def test_plain_commands_do_not_import_agent_runtime(self):
        import subprocess
        code = (
            "import sys, os, types; sys.path[:0]=[r'%s', r'%s', r'%s']; os.environ['DICTASCRIPT_NO_HOTKEY']='1';"
            "import config, webui;"
            "assert 'agent_runtime' not in sys.modules;"
            "api=object.__new__(webui.DesktopWebApi); api.cfg=config.default_config(); api.state={'mode':'single'};"
            "api.agent=types.SimpleNamespace(_agent_runtime=None);"
            "res=[api._use_agent_core(t,'single') for t in ('等待 200 毫秒','打开记事本','你好')];"
            "print('res', res, 'agent_runtime', 'agent_runtime' in sys.modules);"
            "print('explicit', api._use_agent_core('智能体：整理这个文件夹','single'), 'agent_runtime', 'agent_runtime' in sys.modules)"
        ) % (ROOT / "desktop-agent", ROOT / "src-python", ROOT / "vendor/tauri-plugin-py-runtime/python-sdk")
        r = subprocess.run([sys.executable, "-B", "-X", "utf8", "-c", code],
                           capture_output=True, text=True, encoding="utf-8", timeout=90)
        self.assertEqual(r.returncode, 0, r.stderr[-500:])
        self.assertIn("res [False, False, False] agent_runtime False", r.stdout)
        self.assertIn("explicit True agent_runtime True", r.stdout)

    def test_gate_matches_original_decision_on_triggers(self):
        import agent_runtime
        def reference(api, text, mode):
            try:
                acfg = (api.cfg.get("agent_core") or {})
                if acfg.get("enabled") is False:
                    return False
                body, explicit = agent_runtime.strip_agent_prefix(text)
                if mode == "task" and not explicit and not acfg.get("task_mode_uses_agent_core"):
                    return False
                if explicit and not body:
                    return False
                rt = getattr(api.agent, "_agent_runtime", None)
                return bool(agent_runtime.should_use_agent_core(text, api.state, api.cfg, rt))
            except Exception:
                return False
        cfg_task = config.default_config()
        cfg_task["agent_core"]["task_mode_uses_agent_core"] = True
        cfg_off = config.default_config()
        cfg_off["agent_core"]["enabled"] = False
        texts = ["等待 200 毫秒", "打开记事本", "你好", "智能体：整理这个文件夹", "智能体：",
                 "帮我整理 D:\\data\\a.csv 成表格", "读取 D:\\x\\a.pdf 的内容并汇总",
                 "同时打开 http://127.0.0.1:8000/a 和 http://127.0.0.1:8000/b 提取表格",
                 "把刚才完成的过程保存下来", "把等待 200 毫秒保存为脚本"]
        for cfg in (config.default_config(), cfg_task, cfg_off):
            for mode in ("single", "task", "continuous"):
                api = self._api(cfg, mode)
                for text in texts:
                    with self.subTest(mode=mode, text=text):
                        self.assertEqual(api._use_agent_core(text, mode), reference(api, text, mode))


if __name__ == "__main__":
    unittest.main(verbosity=2)
