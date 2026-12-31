"""Unified static tool catalog assembly and cross-layer capability helpers.

All tool modules are imported STATICALLY so Nuitka compiles and binds every module and
package_native.check_compilation can verify them as CompiledPythonModule in the engine.
"""
from __future__ import annotations

import time
from typing import Any

from PIL import ImageGrab

import local_ocr
from capability_router import CapabilityRouter, LayerCandidate
from token_optimizer import CacheStore
from tool_registry import ToolContext, ToolRegistry, ToolSpec

import tools_browser
import tools_data
import tools_desktop
import tools_files
import tools_office
import tools_pdf
import tools_system


# --------------------------------------------------------------------------- OCR tool wrappers (Layer 5)

def _ocr_read_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    t0 = time.monotonic()
    region = args.get("region")
    bbox = tuple(int(v) for v in region) if region else None
    img = ImageGrab.grab(bbox=bbox)
    lines = local_ocr.ocr_lines(img, should_stop=ctx.cancelled)
    items = []
    for ln in lines[:200]:
        l, t, r, b = ln["left"], ln["top"], ln["right"], ln["bottom"]
        if bbox:
            l, r, t, b = l + bbox[0], r + bbox[0], t + bbox[1], b + bbox[1]
        items.append({"text": ln["text"], "rect": [int(l), int(t), int(r), int(b)]})
    full_text = "\n".join(x["text"] for x in items)
    return {"ok": True, "verified": True, "side_effect_committed": False, "layer": "ocr",
            "data": {"text": full_text, "lines": items, "line_count": len(items),
                     "engine": "winrt_local", "elapsed_ms": int((time.monotonic() - t0) * 1000)}}


def _ocr_read_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    d = env.get("data") or {}
    lines = d.get("lines") or []
    if d.get("line_count") != len(lines):
        return {"verified": False, "detail": "OCR 行数计数不一致"}
    # Independent spot check: re-scan the first non-empty line's bounding strip and confirm overlap text.
    if lines:
        sample = lines[0]
        x0, y0, x1, y1 = sample["rect"]
        pad = 8
        try:
            crop = ImageGrab.grab(bbox=(max(0, x0 - pad), max(0, y0 - pad), x1 + pad, y1 + pad))
            words = local_ocr.ocr_words(crop, should_stop=vctx.cancelled)
            joined = "".join(w["text"] for w in words)
            head = "".join(ch for ch in sample["text"][:6] if not ch.isspace())
            ok = bool(head) and head[:3] in joined
            return {"verified": bool(ok), "detail": "首行区域复扫一致" if ok else "首行区域复扫未发现文字"}
        except Exception as exc:
            return {"verified": False, "detail": f"复扫异常 {type(exc).__name__}"}
    return {"verified": True, "detail": "画面未识别到文字（空结果已核对）", "checks": []}


def _ocr_find_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    res = local_ocr.find_text_on_screen(args["query"], region=args.get("region"), should_stop=ctx.cancelled)
    # A pure search is 'ok' when the scan ran; 'found' tells whether text exists.
    return {"ok": True, "verified": True, "side_effect_committed": False, "layer": "ocr",
            "data": {"query": args["query"], "found": bool(res.get("found")),
                     "matches": res.get("matches") or [], "match_count": len(res.get("matches") or []),
                     "region": res.get("region") or [], "engine": res.get("engine") or "winrt_local"}}


def _ocr_find_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    d = env.get("data") or {}
    matches = d.get("matches") or []
    if bool(d.get("found")) != bool(matches):
        return {"verified": False, "detail": "found 与 matches 不一致"}
    if matches:
        r = matches[0]["rect"]
        try:
            crop = ImageGrab.grab(bbox=tuple(int(v) for v in r))
            words = local_ocr.ocr_words(crop, should_stop=vctx.cancelled)
            q = "".join(ch for ch in str(args.get("query") or "") if not ch.isspace()).lower()
            joined = "".join(ch for w in words for ch in str(w.get("text") or "") if not ch.isspace()).lower()
            ok = bool(q) and q in joined
            return {"verified": ok, "detail": f"首个匹配位置复扫文本一致（{len(words)} 个词）" if ok else f"首个匹配位置复扫未匹配目标文字（识别到 {len(words)} 个词）"}
        except Exception as exc:
            return {"verified": False, "detail": f"位置复核异常 {type(exc).__name__}"}
    return {"verified": True, "detail": "确认未找到该文字", "checks": [{"name": "no_match", "ok": True}]}


def _ocr_specs() -> list[ToolSpec]:
    rect_schema = {"type": "array", "minItems": 4, "maxItems": 4, "items": {"type": "integer"}}
    match_schema = {"type": "object",
                    "properties": {"text": {"type": "string"}, "rect": rect_schema,
                                   "center": {"type": "array"}, "score": {"type": "number"}},
                    "required": ["text", "rect"]}
    return [
        ToolSpec(
            name="ocr_read_text",
            description="本机 Windows WinRT 离线 OCR 识别屏幕或指定矩形区域文字与屏幕坐标（不点击、不激活窗口、不消耗模型 Token）。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"region": rect_schema}},
            output_schema={"type": "object", "additionalProperties": False,
                           "properties": {"text": {"type": "string"},
                                          "lines": {"type": "array", "items": {
                                              "type": "object", "properties": {"text": {"type": "string"}, "rect": rect_schema},
                                              "required": ["text", "rect"]}},
                                          "line_count": {"type": "integer"},
                                          "engine": {"type": "string"}, "elapsed_ms": {"type": "integer"}},
                           "required": ["text", "lines", "line_count", "engine", "elapsed_ms"]},
            when_to_use=("当 UIA 读不到文字（自绘界面、图片文字）需要按位置识别屏幕文字时",),
            risk_level="read", risk_categories=(), timeout_sec=20.0, layers=("ocr",),
            verify=_ocr_read_verify, recordable=False, replayable=False, parameterizable=True,
            fn=_ocr_read_fn, cacheable=False,
        ),
        ToolSpec(
            name="ocr_find_text",
            description="用本机离线 OCR 在屏幕或指定区域查找目标文字并返回精确屏幕矩形与置信度（只定位，绝不自动点击）。",
            parameters={"type": "object", "additionalProperties": False,
                        "properties": {"query": {"type": "string", "minLength": 1, "maxLength": 80},
                                       "region": rect_schema},
                        "required": ["query"]},
            output_schema={"type": "object",
                           "properties": {"query": {"type": "string"}, "found": {"type": "boolean"},
                                          "matches": {"type": "array", "items": match_schema},
                                          "match_count": {"type": "integer"}, "region": rect_schema,
                                          "engine": {"type": "string"}},
                           "required": ["query", "found", "matches", "match_count"]},
            when_to_use=("当需要在屏幕上找到某个可见文字标签/按钮的屏幕坐标时（先用 UIA，UIA 找不到再用本层）",),
            risk_level="read", risk_categories=(), timeout_sec=20.0, layers=("ocr",),
            verify=_ocr_find_verify, recordable=False, replayable=False, parameterizable=True,
            fn=_ocr_find_fn, cacheable=False,
        ),
    ]


# --------------------------------------------------------------------------- Registry assembly

def build_tool_registry(cfg: dict[str, Any] | None = None, data_dir: str | None = None,
                        *, cache: CacheStore | None = None) -> ToolRegistry:
    reg = ToolRegistry(cache=cache if cache is not None else CacheStore(max_entries=512, default_ttl=2.0))
    specs: list[ToolSpec] = []
    for mod in (tools_files, tools_data, tools_pdf, tools_browser, tools_office, tools_system, tools_desktop):
        specs.extend(mod.get_tool_specs())
    specs.extend(_ocr_specs())
    reg.register_many(specs)
    return reg


# --------------------------------------------------------------------------- Cross-layer helpers (req 三)

def find_text_layered(query: str, region: list[int] | None = None, ctx: ToolContext | None = None,
                      registry: ToolRegistry | None = None) -> dict[str, Any]:
    """Layered read-only text search: UIA (4) -> OCR (5), switching ONLY on clean non-committed failures.

    Never clicks anything. Returns RouteResult dict with layer provenance and per-layer attempts.
    """
    reg = registry or build_tool_registry()
    ctx = ctx or ToolContext()

    def _try_uia(a: dict[str, Any], c: ToolContext) -> dict[str, Any]:
        env = reg.execute("desktop_observe", {"include_ocr": False, "max_nodes": 150}, c)
        if not env.get("ok"):
            return {"ok": False, "verified": False, "side_effect_committed": False,
                    "error_code": env.get("error_code") or "E_UIA_UNAVAILABLE",
                    "error": env.get("error") or "UIA 不可用", "layer": "uia"}
        els = (env.get("data") or {}).get("elements") or []
        matches = []
        for e in els:
            name = str(e.get("name") or "")
            if a["query"] in name and not e.get("is_password") and e.get("rect"):
                r = e["rect"]
                if r[2] > r[0] and r[3] > r[1]:
                    matches.append({"text": name, "rect": list(r), "source": "uia", "ref": e.get("ref")})
        return {"ok": True, "verified": True, "side_effect_committed": False,
                "data": {"found": bool(matches), "matches": matches, "via": "uia"}, "layer": "uia"}

    def _try_ocr(a: dict[str, Any], c: ToolContext) -> dict[str, Any]:
        env = reg.execute("ocr_find_text", {"query": a["query"], **({"region": a["region"]} if a.get("region") else {})}, c)
        if not env.get("ok"):
            return {"ok": False, "verified": False, "side_effect_committed": False,
                    "error_code": env.get("error_code") or "E_OCR_FAILED", "error": env.get("error") or "OCR 失败", "layer": "ocr"}
        d = env["data"]
        matches = [{"text": m["text"], "rect": m["rect"], "source": "ocr", "score": m.get("score")} for m in (d.get("matches") or [])]
        return {"ok": True, "verified": True, "side_effect_committed": False,
                "data": {"found": bool(matches), "matches": matches, "via": "ocr"}, "layer": "ocr"}

    router = CapabilityRouter()
    res = router.run([
        LayerCandidate("uia", _try_uia, note="UIA 控件树查找（零屏幕像素、最精确）"),
        LayerCandidate("ocr", _try_ocr, note="本机离线 OCR 像素文字定位"),
    ], {"query": query, "region": region}, ctx)
    # If UIA succeeded and simply reported found=False (text truly absent from control tree), still try OCR!
    if res.ok and res.verified and isinstance(res.data, dict) and res.data.get("found") is False:
        # UIA did not find it in control tree -> fall through to OCR explicitly by running router with UIA reporting unavailable for query.
        res2 = router.run([
            LayerCandidate("ocr", _try_ocr, note="UIA 未收录该可见文字，转本机 OCR"),
        ], {"query": query, "region": region}, ctx)
        if res2.ok:
            if isinstance(res2.data, dict):
                res2.data["uia_checked_first"] = True
            return res2.as_dict()
        merged = res.as_dict()
        merged["ocr_fallback_error"] = res2.error
        return merged
    return res.as_dict()


def invoke_control_layered(target_name: str, *, role: str | None = None, hwnd: int | None = None,
                           expect_text: str | None = None, registry: ToolRegistry | None = None,
                           ctx: ToolContext | None = None, allow_physical_click: bool = False) -> dict[str, Any]:
    """Layered control activation: UIA semantic invoke -> (only on clean not-found, never on unverified invoke!) OCR locate.

    - If UIA returns ok=True, verified=False (an Invoke happened but outcome unproven): router STOPS with
      needs_reobserve=True and NEVER clicks via OCR/physical mouse.
    - If UIA returns clean E_NOT_FOUND with side_effect_committed=False: optional OCR layer may locate;
      only if allow_physical_click=True AND expect_text is provided do we use physical click + expect_text verify.
    """
    reg = registry or build_tool_registry()
    ctx = ctx or ToolContext()

    def _uia(a: dict[str, Any], c: ToolContext) -> dict[str, Any]:
        args: dict[str, Any] = {"target_name": a["target_name"]}
        if a.get("role"):
            args["role"] = a["role"]
        if a.get("hwnd"):
            args["hwnd"] = a["hwnd"]
        if a.get("expect_text"):
            args["expect_text"] = a["expect_text"]
        env = reg.execute("uia_invoke", args, c)
        # Preserve ok/verified/side_effect_committed semantics faithfully for CapabilityRouter
        return {
            "ok": env.get("ok") is True,
            "verified": env.get("verified") is True,
            "side_effect_committed": bool(env.get("side_effect_committed", not env.get("ok"))),
            "safe_to_fallback": env.get("error_code") in ("E_NOT_FOUND", "E_NO_TARGET", "E_WINDOW_NOT_FOUND"),
            "error_code": env.get("error_code") or "",
            "error": env.get("error") or "",
            "data": env.get("data"),
            "layer": "uia",
        }

    candidates = [LayerCandidate("uia", _uia, note="UIA 语义调用（InvokePattern 等）")]
    if allow_physical_click:
        def _ocr_click(a: dict[str, Any], c: ToolContext) -> dict[str, Any]:
            if not a.get("expect_text"):
                # Without expected post-condition text we refuse blind physical clicking.
                return {"ok": False, "verified": False, "side_effect_committed": False,
                        "error_code": "E_NEED_EXPECT_FOR_PHYSICAL", "error": "缺少期望后验文本，拒绝物理盲点。"}
            found = reg.execute("ocr_find_text", {"query": a["target_name"]}, c)
            matches = ((found.get("data") or {}).get("matches") or []) if found.get("ok") else []
            if len(matches) != 1:
                return {"ok": False, "verified": False, "side_effect_committed": False,
                        "error_code": "E_OCR_NOT_UNIQUE", "error": f"OCR 匹配数为 {len(matches)}，非唯一目标不盲点。"}
            cx, cy = matches[0]["center"] if "center" in matches[0] else (
                (matches[0]["rect"][0] + matches[0]["rect"][2]) // 2,
                (matches[0]["rect"][1] + matches[0]["rect"][3]) // 2)
            import actions
            res = actions.execute_actions([{"action": "click", "x": int(cx), "y": int(cy)}])
            items = (res or {}).get("results") or [] if isinstance(res, dict) else []
            ok_exec = bool(items and items[0].get("ok") is True)
            time.sleep(0.3)
            post = reg.execute("ocr_find_text", {"query": a["expect_text"]}, c)
            ver = bool(ok_exec and post.get("ok") and ((post.get("data") or {}).get("found")))
            return {"ok": bool(ok_exec), "verified": ver, "side_effect_committed": bool(ok_exec),
                    "error_code": "" if ver else "E_PHYS_UNVERIFIED",
                    "error": "" if ver else "物理点击后未找到期望文本", "layer": "ocr"}
        candidates.append(LayerCandidate("ocr", _ocr_click, note="UIA 明确不存在目标后，OCR 定位+物理点击（须给期望文本）"))

    router = CapabilityRouter()
    res = router.run(candidates, {"target_name": target_name, "role": role, "hwnd": hwnd, "expect_text": expect_text}, ctx)
    out = res.as_dict()
    out["allow_physical_click"] = bool(allow_physical_click)
    return out
