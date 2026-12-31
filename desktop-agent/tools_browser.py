"""Phase 2 browser DOM & cross-tab tools via dedicated isolated Edge + pure-Python CDP.

Security rules:
- Launches only its own headless Edge with a fresh temp --user-data-dir and port=0.
- Never touches the user's running Edge processes; close only terminates its own root PID
  subtree after verifying the process command line contains our created profile path.
- All model/user strings are passed to CDP via Runtime.callFunctionOn arguments, never
  concatenated into JavaScript source. Model can never supply arbitrary JS to execute.
"""
from __future__ import annotations

import copy
from collections import deque
import hashlib
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import threading
import time
from typing import Any
import urllib.parse
import urllib.request

import actions
from cdp_client import CdpBrowserConnection, CdpError
from tool_registry import ToolContext, ToolError, ToolSpec

EDGE_PATH = r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"
LAYER = "browser_dom"

# Phase 3 non-breaking locator capture. User strings are passed only through CDP
# `arguments` (`arguments: [{"value": a}]`), never concatenated into JavaScript source.
# Generated selectors are verified unique AND restricted to ASCII characters matching
# _SELECTOR_RE (no CSS backslash escapes), so browser_click/browser_fill accept them.
_JS_SELECTOR_LIB = r"""
var __dsSafeRe = /^[a-zA-Z0-9#.\-_ \[\]="':>,+~()]*$/;
function __dsIsSafeSel(s) { return !!s && s.length <= 190 && __dsSafeRe.test(s); }
function __dsIsUnique(el, sel) {
  if (!__dsIsSafeSel(sel)) return false;
  try {
    var l = document.querySelectorAll(sel);
    return l.length === 1 && l[0] === el;
  } catch (e) { return false; }
}
function __dsBuildSelector(el) {
  if (!el || el.nodeType !== 1) return {selector: '', path_selector: ''};
  var tag = (el.tagName || '').toLowerCase();
  var cands = [];
  var id = el.getAttribute('id') || '';
  if (id && /^[a-zA-Z0-9_-]{1,60}$/.test(id)) {
    if (/^[a-zA-Z][a-zA-Z0-9_-]*$/.test(id)) cands.push('#' + id);
    cands.push(tag + '[id="' + id + '"]');
  }
  var name = el.getAttribute('name') || '';
  if (name && /^[a-zA-Z0-9_.-]{1,60}$/.test(name)) {
    cands.push(tag + '[name="' + name + '"]');
    cands.push('[name="' + name + '"]');
  }
  var attrs = ['data-testid', 'data-test', 'data-id', 'data-qa'];
  for (var a = 0; a < attrs.length; a++) {
    var av = el.getAttribute(attrs[a]) || '';
    if (av && /^[a-zA-Z0-9_.-]{1,60}$/.test(av)) cands.push('[' + attrs[a] + '="' + av + '"]');
  }
  var cls = [];
  if (el.classList) {
    for (var c = 0; c < el.classList.length && cls.length < 3; c++) {
      var cn = el.classList[c];
      if (/^[a-zA-Z_-][a-zA-Z0-9_-]{0,40}$/.test(cn)) cls.push(cn);
    }
  }
  if (cls.length) {
    cands.push(tag + '.' + cls[0]);
    if (cls.length > 1) cands.push(tag + '.' + cls[0] + '.' + cls[1]);
    cands.push('.' + cls.join('.'));
  }
  var ph = el.getAttribute('placeholder') || '';
  if (ph && /^[a-zA-Z0-9_. -]{1,60}$/.test(ph)) cands.push(tag + '[placeholder="' + ph + '"]');
  var segs = [], cur = el, depth = 0, pathSelector = '';
  while (cur && cur.nodeType === 1 && cur.tagName.toLowerCase() !== 'html' && depth < 14) {
    var t = cur.tagName.toLowerCase();
    var parent = cur.parentElement, idx = 1;
    if (parent) {
      var same = [];
      for (var i = 0; i < parent.children.length; i++) {
        if (parent.children[i].tagName === cur.tagName) same.push(parent.children[i]);
      }
      for (var j = 0; j < same.length; j++) {
        if (same[j] === cur) { idx = j + 1; break; }
      }
    }
    segs.unshift(t + ':nth-of-type(' + idx + ')');
    if (t === 'body') break;
    cur = parent; depth++;
  }
  for (var start = segs.length - 1; start >= 0; start--) {
    var p = segs.slice(start).join(' > ');
    if (p.length > 190) continue;
    if (__dsIsUnique(el, p)) { pathSelector = p; }
  }
  for (var k = 0; k < cands.length; k++) {
    if (__dsIsUnique(el, cands[k])) return {selector: cands[k], path_selector: pathSelector};
  }
  if (pathSelector) return {selector: pathSelector, path_selector: pathSelector};
  return {selector: '', path_selector: ''};
}
function __dsFindByMode(mode, value) {
  if (mode === 'xpath') {
    return document.evaluate(String(value || ''), document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
  }
  if (mode === 'selector') {
    var l = document.querySelectorAll(String(value || ''));
    return l.length ? l[0] : null;
  }
  return null;
}
function __dsInfoOf(el) {
  var isPw = (el.type || '').toLowerCase() === 'password';
  var tag = (el.tagName || '').toLowerCase();
  var label = '';
  if (tag === 'input' || tag === 'textarea' || tag === 'select') {
    label = el.getAttribute('aria-label') || el.getAttribute('placeholder') || el.getAttribute('name') || '';
  } else {
    label = (el.innerText || '').trim().slice(0, 80);
  }
  var s = getComputedStyle(el);
  var vis = el.getClientRects().length > 0 && s.display !== 'none' && s.visibility !== 'hidden';
  var sels = __dsBuildSelector(el);
  return {
    selector: sels.selector, path_selector: sels.path_selector,
    tag: tag, type: (el.getAttribute('type') || '').toLowerCase(),
    role: el.getAttribute('role') || '',
    name: (el.getAttribute('name') || '').slice(0, 80),
    label: String(label || '').slice(0, 80),
    is_password: isPw, disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
    visible: vis, url: location.href, title: document.title || ''
  };
}
"""


def _js_tool_fn(params: tuple[str, ...], body: str) -> str:
    return "function(" + ", ".join(params) + ") {\n" + _JS_SELECTOR_LIB + "\n" + body + "\n}"


_DOM_LOCATOR_INFO_FN = _js_tool_fn(
    ("p0", "p1"),
    "var el = __dsFindByMode(p0, p1); if (!el || el.nodeType !== 1) return {found: false};"
    "var info = __dsInfoOf(el); info.found = true; return info;",
)

_DOM_LOCATOR_QUERY_FN = _js_tool_fn(
    ("p0",),
    "var sel = String(p0 || ''); var l = document.querySelectorAll(sel);"
    "if (l.length === 0) return {found: false, count: 0};"
    "var info = __dsInfoOf(l[0]); info.found = true; info.count = l.length; return info;",
)

_DOM_CANDIDATES_FN = _js_tool_fn(
    ("p0",),
    "var lim = (typeof p0 === 'number' && p0 > 0) ? p0 : 60;"
    "var nodes = document.querySelectorAll('input, textarea, select, button, a, [role=\"button\"], [role=\"textbox\"]');"
    "var out = [];"
    "for (var i = 0; i < nodes.length && out.length < lim; i++) {"
    "  var info = __dsInfoOf(nodes[i]);"
    "  out.push({selector: info.selector, tag: info.tag, type: info.is_password ? 'password' : info.type,"
    "            role: info.role, label: info.is_password ? '[密码输入框]' : info.label, name: info.name,"
    "            is_password: info.is_password, disabled: info.disabled, visible: info.visible});"
    "}"
    "return {url: location.href, title: document.title || '', candidates: out};",
)

_LOCATOR_LOCK = threading.Lock()
_LOCATOR_SEQ = [0]
_LOCATOR_HISTORY: "deque[dict[str, Any]]" = deque(maxlen=800)


def _record_dom_locator_safe(tool_name: str, tid: str, mode: str, val: str, env: dict[str, Any]) -> None:
    """Record the exact element's live CSS selector at the moment the tool ran. Never raises."""
    try:
        info = _MANAGER.call_fn(tid, _DOM_LOCATOR_INFO_FN, [mode, val], timeout=5.0)
        if not isinstance(info, dict) or not info.get("found"):
            info = {"selector": val if mode == "selector" else "", "label": "", "url": ""}
        with _LOCATOR_LOCK:
            _LOCATOR_SEQ[0] += 1
            _LOCATOR_HISTORY.append({
                "seq": _LOCATOR_SEQ[0], "tool": tool_name, "ts": time.time(), "target_id": tid,
                "mode": mode, "value": str(val or "")[:400],
                "selector": str(info.get("selector") or "")[:200],
                "path_selector": str(info.get("path_selector") or "")[:200],
                "fallback_text": str(info.get("label") or "")[:80],
                "tag": str(info.get("tag") or ""), "type": str(info.get("type") or ""),
                "name_attr": str(info.get("name") or ""),
                "is_password": bool(info.get("is_password")),
                "url": str(info.get("url") or "")[:500],
                "ok": bool(env.get("ok")), "verified": bool(env.get("verified")),
            })
    except Exception:
        pass


def recent_dom_locators(since_ts: float = 0.0, *, limit: int = 200) -> list[dict[str, Any]]:
    with _LOCATOR_LOCK:
        items = [copy.deepcopy(x) for x in list(_LOCATOR_HISTORY) if float(x.get("ts") or 0) >= float(since_ts or 0)]
    return items[-max(1, min(int(limit or 200), 800)):]


def dom_locator_for_ref(target_id: str | None, ref: str) -> dict[str, Any] | None:
    try:
        with _MANAGER.lock:
            _require_running()
            tid, _ = _MANAGER.session_for(target_id or None)
            xp = _lookup_ref_xpath(tid, str(ref or ""))
            if not xp:
                return None
            info = _MANAGER.call_fn(tid, _DOM_LOCATOR_INFO_FN, ["xpath", xp], timeout=5.0)
            if not isinstance(info, dict) or not info.get("found"):
                return None
            return {
                "selector": str(info.get("selector") or ""),
                "path_selector": str(info.get("path_selector") or ""),
                "fallback_text": str(info.get("label") or ""),
                "tag": str(info.get("tag") or ""), "type": str(info.get("type") or ""),
                "target_id": tid, "is_password": bool(info.get("is_password")), "url": str(info.get("url") or ""),
            }
    except Exception:
        return None


def evaluate_dom_selector(selector: str, target_id: str | None = None) -> dict[str, Any]:
    """Live read-only CSS selector check: found/count/unique/visibility/label/tag."""
    try:
        if not isinstance(selector, str) or not selector or len(selector) > 200 or re.search(_SELECTOR_RE, selector) is None:
            return {"ok": False, "found": False, "count": 0, "error_code": "E_SELECTOR_INVALID"}
        info = _MANAGER.call_fn(_resolve_live_tid(target_id), _DOM_LOCATOR_QUERY_FN, [selector], timeout=8.0)
        if not isinstance(info, dict):
            return {"ok": False, "found": False, "count": 0, "error_code": "E_DOM_QUERY_FAILED"}
        return dict(info, ok=True)
    except Exception as exc:
        return {"ok": False, "found": False, "count": 0, "error_code": "E_NO_BROWSER", "error": type(exc).__name__}


def _resolve_live_tid(target_id: str | None) -> str:
    with _MANAGER.lock:
        _require_running()
        tid, _ = _MANAGER.session_for(target_id or None)
        return tid


def list_dom_candidates(max_items: int = 60, target_id: str | None = None) -> dict[str, Any]:
    """Read-only list of actionable DOM elements (local self-heal & user-approved AI candidates)."""
    try:
        tid = _resolve_live_tid(target_id)
        raw = _MANAGER.call_fn(tid, _DOM_CANDIDATES_FN, [max(1, min(int(max_items or 60), 150))], timeout=10.0)
        if not isinstance(raw, dict):
            return {"ok": False, "error_code": "E_NO_BROWSER", "candidates": []}
        return {"ok": True, "url": raw.get("url") or "", "title": raw.get("title") or "", "candidates": raw.get("candidates") or []}
    except Exception as exc:
        return {"ok": False, "error_code": "E_NO_BROWSER", "error": type(exc).__name__, "candidates": []}
_SELECTOR_RE = "^[a-zA-Z0-9#.\\-_ \\[\\]=\"':>,+~()]*$"

_STATE_FN = """
function() {
  var b = document.body;
  return {
    url: location.href,
    title: document.title || '',
    ready_state: document.readyState || '',
    is_error: location.href.indexOf('chrome-error://') === 0 || !!document.getElementById('main-frame-error'),
    html_len: b ? b.innerHTML.length : 0,
    sample: b ? b.innerText.slice(0, 1500) : ''
  };
}
"""


def _no_proxy_opener():
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch_json_version(port: int, timeout: float = 1.5) -> dict[str, Any]:
    with _no_proxy_opener().open(f"http://127.0.0.1:{port}/json/version", timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def _port_accepts_ws(port: int) -> bool:
    if not port:
        return False
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=0.4):
            return True
    except OSError:
        return False


def _pid_exists(pid: int) -> bool:
    if not pid:
        return False
    import ctypes
    SYNCHRONIZE = 0x00100000
    handle = ctypes.windll.kernel32.OpenProcess(SYNCHRONIZE, False, int(pid))
    if not handle:
        return False
    try:
        # Wait 0 means still running -> WAIT_TIMEOUT (258); exited -> WAIT_OBJECT_0 (0).
        rc = ctypes.windll.kernel32.WaitForSingleObject(handle, 0)
        return rc == 258
    finally:
        ctypes.windll.kernel32.CloseHandle(handle)


def _process_cmdline(pid: int) -> str:
    try:
        out = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command",
             f"(Get-CimInstance Win32_Process -Filter 'ProcessId={int(pid)}').CommandLine"],
            capture_output=True, text=True, timeout=10,
        )
        return out.stdout or ""
    except Exception:
        return ""


class _BrowserManager:
    def __init__(self) -> None:
        self.lock = threading.RLock()
        self.proc: subprocess.Popen | None = None
        self.profile_dir: str | None = None
        self.conn: CdpBrowserConnection | None = None
        self.port: int | None = None
        self.headless = True
        self.target_id: str | None = None
        self.sessions: dict[str, str] = {}
        self.refs: dict[str, dict[str, Any]] = {}
        self.generations: dict[str, int] = {}
        self.last_close: dict[str, Any] = {}

    def running(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.conn is not None and not self.conn.closed

    def start(self, *, headless: bool = True) -> bool:
        """Start dedicated Edge if not running. Returns True if newly started (reused=False)."""
        if self.running():
            return False
        self._hard_cleanup()
        profile_dir = tempfile.mkdtemp(prefix="ds-browser-")
        headless_flag = "--headless=new" if headless else ""
        cmd = [
            EDGE_PATH,
            f"--user-data-dir={profile_dir}",
            "--remote-debugging-port=0",
            "--remote-allow-origins=http://127.0.0.1",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-component-update",
            "--disable-sync",
            "--metrics-recording-only",
            "--mute-audio",
        ]
        if headless_flag:
            cmd.append(headless_flag)
        cmd.append("about:blank")
        proc = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                stderr=subprocess.DEVNULL)
        self.proc = proc
        self.profile_dir = profile_dir
        self.headless = headless
        port = None
        version_info = None
        deadline = time.monotonic() + 15.0
        port_file = os.path.join(profile_dir, "DevToolsActivePort")
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise ToolError("E_BROWSER_START_FAILED", "专用 Edge 进程启动后提前退出。",
                                layer=LAYER, safe_to_fallback=True)
            try:
                with open(port_file, "r", encoding="utf-8") as fh:
                    lines = [x.strip() for x in fh.read().splitlines() if x.strip()]
                if lines and int(lines[0]) > 0:
                    candidate = int(lines[0])
                    version_info = _fetch_json_version(candidate, timeout=1.0)
                    port = candidate
                    break
            except Exception:
                pass
            time.sleep(0.15)
        if port is None or version_info is None:
            self._hard_cleanup()
            raise ToolError("E_BROWSER_START_FAILED", "等待专用 Edge DevTools 端口超时。",
                            layer=LAYER, safe_to_fallback=True)
        ws_url = str(version_info.get("webSocketDebuggerUrl") or "")
        if ws_url.startswith("ws://localhost:"):
            ws_url = "ws://127.0.0.1:" + ws_url[len("ws://localhost:"):]
        parsed = urllib.parse.urlparse(ws_url)
        if parsed.scheme != "ws" or parsed.hostname != "127.0.0.1" or parsed.port != port:
            self._hard_cleanup()
            raise ToolError("E_BROWSER_START_FAILED", "拒绝连接非回环或不匹配的 DevTools 地址。",
                            layer=LAYER, safe_to_fallback=True)
        self.conn = CdpBrowserConnection(ws_url)
        self.port = port
        targets = self.page_targets()
        if not targets:
            tid = self.conn.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            targets = [{"targetId": tid, "url": "about:blank", "title": ""}]
        self.target_id = targets[0]["targetId"]
        self._session(self.target_id)
        return True

    def _hard_cleanup(self) -> None:
        if self.conn is not None:
            try:
                self.conn.close()
            except Exception:
                pass
        self.conn = None
        self.port = None
        self.sessions = {}
        self.refs = {}
        self.target_id = None

    def page_targets(self) -> list[dict[str, Any]]:
        res = self.conn.call("Target.getTargets")
        infos = [t for t in res.get("targetInfos", []) if t.get("type") == "page"]
        return infos

    def _session(self, target_id: str) -> str:
        if not self.conn:
            raise CdpError("E_NO_BROWSER", "浏览器未运行")
        sid = self.sessions.get(target_id)
        if sid:
            return sid
        sid = self.conn.call("Target.attachToTarget", {"targetId": target_id, "flatten": True})["sessionId"]
        self.sessions[target_id] = sid
        return sid

    def session_for(self, target_id: str | None = None) -> tuple[str, str]:
        tid = target_id or self.target_id
        if not tid:
            pages = self.page_targets()
            if not pages:
                tid = self.conn.call("Target.createTarget", {"url": "about:blank"})["targetId"]
            else:
                tid = pages[0]["targetId"]
            self.target_id = tid
        try:
            return tid, self._session(tid)
        except CdpError:
            self.sessions.pop(tid, None)
            return tid, self._session(tid)

    def call_session(self, tid: str, method: str, params: dict[str, Any] | None = None,
                     timeout: float = 15.0) -> dict[str, Any]:
        sid = self._session(tid)
        try:
            return self.conn.call(method, params, session_id=sid, timeout=timeout)
        except CdpError as exc:
            if "session" in exc.message.lower() or "target" in exc.message.lower():
                self.sessions.pop(tid, None)
                sid = self._session(tid)
                return self.conn.call(method, params, session_id=sid, timeout=timeout)
            raise

    def call_fn(self, tid: str, fn_decl: str, args: list[Any] | None = None,
                timeout: float = 15.0) -> Any:
        ev = self.call_session(tid, "Runtime.evaluate", {"expression": "window", "returnByValue": False})
        obj_id = (ev.get("result") or {}).get("objectId")
        params: dict[str, Any] = {
            "objectId": obj_id,
            "functionDeclaration": fn_decl,
            "arguments": [{"value": a} for a in (args or [])],
            "returnByValue": True,
        }
        res = self.call_session(tid, "Runtime.callFunctionOn", params, timeout=timeout)
        if res.get("exceptionDetails"):
            raise CdpError("E_JS_EXCEPTION", "页面内只读/受控函数执行异常")
        return (res.get("result") or {}).get("value")

    def page_state(self, tid: str) -> dict[str, Any]:
        return self.call_fn(tid, _STATE_FN, [])

    def next_generation(self, tid: str) -> int:
        gen = self.generations.get(tid, 0) + 1
        self.generations[tid] = gen
        return gen

    def invalidate_refs(self, tid: str) -> None:
        gen = self.next_generation(tid)
        self.refs[tid] = {"generation": gen, "refs": {}, "url": ""}

    def _hard_cleanup_all(self) -> None:
        self._hard_cleanup()
        if self.proc is not None and self.proc.poll() is None:
            try:
                self.proc.terminate()
            except Exception:
                pass
        self.proc = None
        self.profile_dir = None


_MANAGER = _BrowserManager()


def _reset_for_tests(profile_dir: str | None = None) -> None:
    """Internal test helper: close our dedicated instance and remove our temp profile dir."""
    with _MANAGER.lock:
        pdir = _MANAGER.profile_dir
        _MANAGER._hard_cleanup_all()
        for cand in (pdir, str(profile_dir) if profile_dir else None):
            if cand and os.path.isdir(cand) and os.path.basename(os.path.normpath(cand)).startswith("ds-browser-"):
                shutil.rmtree(cand, ignore_errors=True)


def _require_running() -> None:
    if not _MANAGER.running():
        raise ToolError("E_BROWSER_NOT_RUNNING", "专用浏览器未运行，请先调用 browser_open。",
                        layer=LAYER, safe_to_fallback=True)


def _navigate_wait(tid: str, url: str, timeout_ms: int) -> dict[str, Any]:
    _MANAGER.call_session(tid, "Page.enable")
    nav_timeout_s = max(3.0, float(timeout_ms or 12000) / 1000.0)
    try:
        nav = _MANAGER.conn.call("Page.navigate", {"url": url}, session_id=_MANAGER._session(tid),
                                 timeout=nav_timeout_s)
    except CdpError as exc:
        msg = str(getattr(exc, "message", "") or str(exc))[:180]
        # Chromium may report net::ERR_* either in Page.navigate's errorText field OR as a CDP error object.
        # Both are explicit navigation failures (E_NAV_FAILED), never opaque E_TOOL_EXCEPTION.
        detail = f"导航超时（>{timeout_ms}ms）" if str(getattr(exc, "code", "")) == "E_CDP_TIMEOUT" else f"导航请求失败：{msg}"
        return {"ok": False, "error_code": "E_NAV_FAILED", "error": detail,
                "side_effect_committed": True, "safe_to_fallback": False, "layer": LAYER}
    err_text = nav.get("errorText") or ""
    if err_text:
        return {"ok": False, "error_code": "E_NAV_FAILED", "error": f"导航请求失败：{err_text}",
                "side_effect_committed": True, "safe_to_fallback": False, "layer": LAYER}
    deadline = time.monotonic() + timeout_ms / 1000.0
    state = _MANAGER.page_state(tid)
    while time.monotonic() < deadline:
        state = _MANAGER.page_state(tid)
        if state.get("is_error"):
            break
        href = state.get("url") or ""
        if state.get("ready_state") == "complete" and (url == "about:blank" or href != "about:blank"):
            break
        time.sleep(0.15)
    return {"ok": True, "state": state}


def _check_http_url(url: str) -> str | None:
    try:
        actions.validate_action({"action": "open_url", "url": url})
    except Exception as exc:
        return f"非法目标网址：{str(exc)[:120]}"
    try:
        pu = urllib.parse.urlparse(url)
    except Exception:
        return "目标网址格式不合法"
    if pu.scheme.lower() not in ("http", "https") or not pu.hostname or pu.username or pu.password:
        return "目标网址只允许 http/https 且不能携带账号密码"
    if any(ch.isspace() for ch in url):
        return "目标网址不能包含空白字符"
    return None


# --------------------------------------------------------------------------- browser_open / close

def _open_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    with _MANAGER.lock:
        url = args.get("url") or "about:blank"
        if url != "about:blank":
            why = _check_http_url(url)
            if why:
                return {"ok": False, "error_code": "E_INVALID_URL", "error": why,
                        "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        reused = not _MANAGER.start(headless=True)
        tid, _ = _MANAGER.session_for(_MANAGER.target_id)
        _MANAGER.target_id = tid
        if url != "about:blank":
            r = _navigate_wait(tid, url, 12000)
            if not r.get("ok"):
                return r
            st = r["state"]
            if st.get("is_error"):
                return {"ok": False, "error_code": "E_PAGE_LOAD_ERROR", "error": "起始页面加载失败（网络错误页）。",
                        "side_effect_committed": True, "safe_to_fallback": False, "layer": LAYER}
            _MANAGER.invalidate_refs(tid)
        else:
            deadline = time.monotonic() + 3.0
            st = _MANAGER.page_state(tid)
            while st.get("ready_state") != "complete" and time.monotonic() < deadline:
                time.sleep(0.1)
                st = _MANAGER.page_state(tid)
        ctx.task_ctx and ctx.task_ctx.remember_entity("url", st["url"], ref=st["url"])
        return {
            "ok": True, "verified": True, "side_effect_committed": True, "layer": LAYER,
            "data": {"running": True, "reused": bool(reused), "pid": int(_MANAGER.proc.pid),
                     "target_id": tid, "url": st["url"], "title": st["title"], "headless": True},
        }


def _open_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    data = env.get("data") or {}
    try:
        with _MANAGER.lock:
            tid = data.get("target_id")
            st = _MANAGER.page_state(tid)
        ok = st.get("url") == data.get("url") and st.get("ready_state") in ("complete", "interactive")
        return {"verified": bool(ok), "checks": [{"href_match": st.get("url") == data.get("url"), "ready": st.get("ready_state")}],
                "detail": f"实时 location.href={st.get('url')}, readyState={st.get('ready_state')}"}
    except Exception as exc:
        return {"verified": False, "detail": f"浏览器状态复核失败：{type(exc).__name__}", "checks": []}


def _kill_own_tree_if_verified(pid: int, profile_dir: str) -> None:
    if not pid or not _pid_exists(pid):
        return
    cmdline = _process_cmdline(pid)
    norm_cmd = cmdline.replace("/", "\\").lower()
    norm_prof = str(profile_dir).replace("/", "\\").lower()
    if "msedge" in cmdline.lower() and norm_prof and norm_prof in norm_cmd:
        try:
            subprocess.run(["taskkill", "/PID", str(int(pid)), "/T", "/F"],
                           capture_output=True, timeout=15)
        except Exception:
            pass


def _close_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    with _MANAGER.lock:
        proc = _MANAGER.proc
        conn = _MANAGER.conn
        port = _MANAGER.port
        pdir = _MANAGER.profile_dir
        root_pid = int(proc.pid) if proc is not None else 0
        _MANAGER.last_close = {"pid": root_pid, "port": port, "profile_dir": pdir}
        if conn is not None and not conn.closed:
            try:
                conn.call("Browser.close", timeout=2.0)
            except Exception:
                pass
        deadline = time.monotonic() + 5.0
        while proc is not None and proc.poll() is None and time.monotonic() < deadline:
            time.sleep(0.1)
        if proc is not None and proc.poll() is None and pdir:
            _kill_own_tree_if_verified(root_pid, pdir)
            try:
                proc.wait(timeout=5.0)
            except Exception:
                pass
        own_exited = (proc is None) or (proc.poll() is not None and not _pid_exists(root_pid))
        _MANAGER._hard_cleanup()
        if own_exited:
            _MANAGER.proc = None
            _MANAGER.profile_dir = None
        else:
            _MANAGER.port = port
        cleaned = False
        if pdir and os.path.isdir(pdir):
            for i in range(8):
                shutil.rmtree(pdir, ignore_errors=True)
                if not os.path.exists(pdir):
                    break
                time.sleep(0.5)
        cleaned = bool(not pdir or not os.path.exists(pdir))
        closed = bool(own_exited and not _port_accepts_ws(port))
        return {
            "ok": True, "verified": closed, "side_effect_committed": True, "layer": LAYER,
            "data": {"closed": closed, "own_process_exited": bool(own_exited), "profile_cleaned": cleaned},
        }


def _close_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    info = _MANAGER.last_close or {}
    pid = info.get("pid") or 0
    port = info.get("port")
    port_open = _port_accepts_ws(port)
    pid_alive = _pid_exists(pid)
    ok = (not port_open) and (not pid_alive) and env.get("data", {}).get("closed") is True
    return {"verified": bool(ok), "detail": f"调试端口连通={port_open}，根PID存活={pid_alive}",
            "checks": [{"port_closed": not port_open, "pid_exited": not pid_alive}]}


# --------------------------------------------------------------------------- tabs / navigate

def _tab_dicts(current_tid: str | None) -> list[dict[str, Any]]:
    infos = _MANAGER.page_targets()
    out = []
    for t in infos:
        tid = t.get("targetId", "")
        out.append({"target_id": tid, "url": t.get("url") or "",
                    "title": t.get("title") or "", "active": tid == current_tid})
    return out


def _tabs_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    action = args["action"]
    tid_arg = args.get("target_id") or ""
    if action in ("switch", "close") and not tid_arg:
        return {"ok": False, "error_code": "E_INVALID_ARGS", "error": "switch/close 操作必须提供 target_id。",
                "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
    with _MANAGER.lock:
        try:
            _require_running()
            existing = {t["targetId"] for t in _MANAGER.page_targets()}
            if action == "new":
                url = args.get("url") or "about:blank"
                tid = _MANAGER.conn.call("Target.createTarget", {"url": url})["targetId"]
                _MANAGER._session(tid)
                _MANAGER.conn.call("Target.activateTarget", {"targetId": tid})
                _MANAGER.target_id = tid
            elif action == "switch":
                if tid_arg not in existing:
                    return {"ok": False, "error_code": "E_TAB_NOT_FOUND", "error": "目标标签页不存在。",
                            "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
                _MANAGER.conn.call("Target.activateTarget", {"targetId": tid_arg})
                _MANAGER.target_id = tid_arg
            elif action == "close":
                if tid_arg not in existing:
                    return {"ok": False, "error_code": "E_TAB_NOT_FOUND", "error": "目标标签页不存在或已关闭。",
                            "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
                _MANAGER.conn.call("Target.closeTarget", {"targetId": tid_arg})
                _MANAGER.sessions.pop(tid_arg, None)
                _MANAGER.refs.pop(tid_arg, None)
                remaining = [t["targetId"] for t in _MANAGER.page_targets()]
                if _MANAGER.target_id == tid_arg or _MANAGER.target_id not in remaining:
                    _MANAGER.target_id = remaining[0] if remaining else None
                    if _MANAGER.target_id:
                        try:
                            _MANAGER.conn.call("Target.activateTarget", {"targetId": _MANAGER.target_id})
                        except CdpError:
                            pass
            else:
                # list: ensure tracked current target still exists
                if _MANAGER.target_id not in existing and existing:
                    _MANAGER.target_id = next(iter(existing))
            time.sleep(0.15)
            cur = _MANAGER.target_id
            tabs = _tab_dicts(cur)
        except CdpError as exc:
            return {"ok": False, "error_code": "E_CDP_FAILED", "error": f"标签页操作失败（{exc.message[:80]}）",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        if ctx.task_ctx is not None:
            sib = "browser:tabs"
            items = []
            for i, t in enumerate(tabs):
                e = ctx.task_ctx.remember_entity("tab", t["title"] or t["url"],
                                                 ref={"target_id": t["target_id"], "url": t["url"]},
                                                 siblings_key=sib, sibling_index=i)
                items.append({"entity": e, "rect": None})
            ctx.task_ctx.set_siblings(sib, items)
        return {"ok": True, "verified": True, "side_effect_committed": action != "list",
                "layer": LAYER,
                "data": {"tabs": tabs, "count": len(tabs), "current_target_id": cur or ""}}


def _tabs_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    data = env.get("data") or {}
    try:
        with _MANAGER.lock:
            infos = _MANAGER.page_targets()
            ids = {t["targetId"] for t in infos}
        action = args["action"]
        ok = len(infos) == data.get("count") and len(infos) == len(data.get("tabs") or [])
        cur = data.get("current_target_id")
        if action == "close":
            ok = ok and args.get("target_id") not in ids
        elif action in ("switch", "new"):
            ok = ok and cur in ids
        else:
            ok = ok and (not cur or cur in ids)
        return {"verified": bool(ok), "detail": f"实时 page 标签数={len(infos)}",
                "checks": [{"live_count": len(infos), "reported": data.get("count")}]}
    except Exception as exc:
        return {"verified": False, "detail": f"标签列表复核失败：{type(exc).__name__}", "checks": []}


def _navigate_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    url = args["url"]
    why = _check_http_url(url)
    if why:
        return {"ok": False, "error_code": "E_INVALID_URL", "error": why,
                "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
    timeout_ms = int(args.get("timeout_ms") or 12000)
    with _MANAGER.lock:
        _require_running()
        tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
        r = _navigate_wait(tid, url, timeout_ms)
        if not r.get("ok"):
            return r
        st = r["state"]
        _MANAGER.invalidate_refs(tid)
        _MANAGER.refs[tid]["url"] = st.get("url") or ""
        _MANAGER.target_id = tid
        if st.get("is_error"):
            return {"ok": False, "error_code": "E_PAGE_LOAD_ERROR",
                    "error": "页面加载失败（Chromium 网络错误页），未谎报成功。",
                    "side_effect_committed": True, "safe_to_fallback": False, "layer": LAYER}
        if ctx.task_ctx is not None:
            ctx.task_ctx.remember_entity("url", st.get("url") or url, ref=st.get("url") or url)
        return {
            "ok": True, "verified": st.get("ready_state") == "complete", "side_effect_committed": True,
            "layer": LAYER,
            "data": {"target_id": tid, "url": st.get("url") or "", "title": st.get("title") or "",
                     "ready_state": st.get("ready_state") or ""},
        }


def _navigate_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    data = env.get("data") or {}
    try:
        with _MANAGER.lock:
            st = _MANAGER.page_state(data.get("target_id"))
        ok = (st.get("url") == data.get("url")
              and st.get("ready_state") in ("complete", "interactive")
              and not st.get("is_error"))
        return {"verified": bool(ok), "detail": f"href={st.get('url')} readyState={st.get('ready_state')} 错误页={st.get('is_error')}",
                "checks": [{"url_match": st.get("url") == data.get("url"), "not_error": not st.get("is_error")}]}
    except Exception as exc:
        return {"verified": False, "detail": f"导航复核失败：{type(exc).__name__}", "checks": []}


# --------------------------------------------------------------------------- snapshot

_SNAPSHOT_FN = r"""
function(maxEl, textLimit) {
  var skip = {script:1, style:1, noscript:1, head:1, meta:1, link:1};
  function vis(el) {
    var t = el.tagName.toLowerCase();
    if (skip[t]) return false;
    if (el.getClientRects().length === 0) return false;
    var s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  }
  function xpath(el) {
    var parts = [];
    while (el && el.nodeType === 1) {
      var name = el.tagName.toLowerCase();
      var idx = 1;
      var sib = el.previousElementSibling;
      while (sib) { if (sib.tagName === el.tagName) idx++; sib = sib.previousElementSibling; }
      parts.unshift(name + '[' + idx + ']');
      el = el.parentElement;
    }
    return '/' + parts.join('/');
  }
  function roleOf(el) {
    var r = el.getAttribute('role');
    if (r) return r;
    var t = el.tagName.toLowerCase();
    if (t === 'button') return 'button';
    if (t === 'a') return 'link';
    if (t === 'input') { var ty = (el.type||'').toLowerCase(); return ty==='checkbox'?'checkbox':(ty==='radio'?'radio':'textbox'); }
    if (t === 'textarea') return 'textbox';
    if (t === 'select') return 'combobox';
    if (/^h[1-6]$/.test(t)) return 'heading';
    return '';
  }
  var all = Array.prototype.slice.call(document.querySelectorAll('button, a, input, textarea, select, [role], summary, h1, h2, h3, th'));
  var elements = [];
  var xpathMap = [];
  for (var i = 0; i < all.length && elements.length < maxEl; i++) {
    var el = all[i];
    if (!vis(el)) continue;
    var tag = el.tagName.toLowerCase();
    var aria = el.getAttribute('aria-label') || '';
    var txt = (tag === 'input' ? ((el.type === 'submit' || el.type === 'button') ? (el.value || '') : '') : (el.innerText || el.textContent || '')).trim();
    var ph = el.placeholder || '';
    var name = (aria || txt || ph || '').replace(/\s+/g, ' ').slice(0, 120);
    var isPwd = tag === 'input' && String(el.type).toLowerCase() === 'password';
    var valPrev = (tag === 'input' || tag === 'textarea') && !isPwd ? String(el.value || '').slice(0, 60) : '';
    var checked = null;
    if (tag === 'input' && (el.type === 'checkbox' || el.type === 'radio')) checked = !!el.checked;
    elements.push({
      tag: tag, role: roleOf(el), name: name,
      type: tag === 'input' ? (el.type || 'text') : tag,
      disabled: !!el.disabled || el.getAttribute('aria-disabled') === 'true',
      checked: checked, value_preview: valPrev, is_password: isPwd
    });
    xpathMap.push(xpath(el));
  }
  var links = [];
  var anchors = document.querySelectorAll('a[href]');
  for (var j = 0; j < anchors.length && links.length < 50; j++) {
    var a = anchors[j];
    if (!vis(a)) continue;
    var href = a.href || '';
    if (href.indexOf('http://') === 0 || href.indexOf('https://') === 0) {
      links.push({text: (a.innerText || '').trim().slice(0, 120), href: href});
    }
  }
  var headings = [];
  var hs = document.querySelectorAll('h1, h2, h3');
  for (var k = 0; k < hs.length; k++) { if (vis(hs[k])) headings.push((hs[k].innerText || '').trim().slice(0, 200)); }
  return {
    raw_elements: elements,
    xpaths: xpathMap,
    links: links,
    headings: headings,
    text_summary: (document.body ? document.body.innerText : '').slice(0, textLimit),
    url: location.href,
    title: document.title || '',
    ready_state: document.readyState || ''
  };
}
"""


def _snapshot_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    max_el = int(args.get("max_elements") or 100)
    text_limit = int(args.get("text_limit") or 4000)
    with _MANAGER.lock:
        _require_running()
        tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
        raw = _MANAGER.call_fn(tid, _SNAPSHOT_FN, [max_el, text_limit], timeout=20.0)
        gen = _MANAGER.next_generation(tid)
        elements = []
        ref_table: dict[str, Any] = {}
        for i, item in enumerate(raw.get("raw_elements") or []):
            ref = f"r{i + 1}"
            e = dict(item)
            e["ref"] = ref
            # Keep schema field order tidy
            elements.append({
                "ref": ref, "tag": e.get("tag", ""), "role": e.get("role", ""),
                "name": e.get("name", ""), "type": e.get("type", ""),
                "disabled": bool(e.get("disabled")), "checked": e.get("checked"),
                "value_preview": e.get("value_preview", ""), "is_password": bool(e.get("is_password")),
            })
            ref_table[ref] = {"xpath": (raw.get("xpaths") or [])[i], "generation": gen}
        _MANAGER.refs[tid] = {"generation": gen, "refs": ref_table, "url": raw.get("url") or ""}
        _MANAGER.target_id = tid
        page_hash = hashlib.sha256(json.dumps(
            {"elements": elements, "text": raw.get("text_summary", "")}, ensure_ascii=False, sort_keys=True
        ).encode("utf-8")).hexdigest()[:16]
        data = {
            "elements": elements, "links": raw.get("links") or [], "headings": raw.get("headings") or [],
            "text_summary": raw.get("text_summary") or "", "url": raw.get("url") or "",
            "title": raw.get("title") or "", "ready_state": raw.get("ready_state") or "",
            "target_id": tid, "page_hash": page_hash, "generation": gen,
        }
        if ctx.task_ctx is not None:
            sib = f"browser:{tid}:{gen}"
            items = []
            for i, e in enumerate(elements):
                ent = ctx.task_ctx.remember_entity("element", e["name"] or e["tag"],
                                                   ref={"browser_ref": e["ref"], "target_id": tid},
                                                   siblings_key=sib, sibling_index=i)
                items.append({"entity": ent, "rect": None})
            ctx.task_ctx.set_siblings(sib, items)
        return {"ok": True, "verified": True, "side_effect_committed": False, "layer": LAYER, "data": data}


def _snapshot_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    data = env.get("data") or {}
    try:
        with _MANAGER.lock:
            tid = data.get("target_id")
            st = _MANAGER.page_state(tid)
            rec = _MANAGER.refs.get(tid) or {}
            n_refs = len(rec.get("refs") or {})
        ok = st.get("url") == data.get("url") and n_refs == len(data.get("elements") or [])
        return {"verified": bool(ok), "detail": f"href匹配={st.get('url') == data.get('url')} ref数={n_refs}",
                "checks": [{"url_unchanged": st.get("url") == data.get("url"), "ref_count": n_refs}]}
    except Exception as exc:
        return {"verified": False, "detail": f"快照复核失败：{type(exc).__name__}", "checks": []}


# --------------------------------------------------------------------------- click / fill helpers

def _lookup_ref_xpath(tid: str, ref: str) -> str | None:
    rec = _MANAGER.refs.get(tid) or {}
    entry = (rec.get("refs") or {}).get(ref)
    return entry.get("xpath") if entry else None


_CLICK_RESOLVE_FN = r"""
function(mode, value) {
  function vis(el) {
    var s = getComputedStyle(el);
    return el.getClientRects().length > 0 && s.display !== 'none' && s.visibility !== 'hidden';
  }
  var el = null, matches = [];
  if (mode === 'xpath') {
    el = document.evaluate(value, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
    if (!el) return {status: 'not_found'};
  } else if (mode === 'selector') {
    var list = document.querySelectorAll(value);
    if (list.length === 0) return {status: 'not_found'};
    if (list.length > 1) return {status: 'ambiguous', count: list.length};
    el = list[0];
  } else if (mode === 'text') {
    var cands = Array.prototype.slice.call(document.querySelectorAll('button, a, [role="button"], input[type="submit"]')).filter(vis);
    function label(e) { return (e.tagName === 'INPUT' ? (e.value || '') : (e.innerText || '')).trim(); }
    matches = cands.filter(function(e) { return label(e) === value; });
    if (matches.length === 0) matches = cands.filter(function(e) { return label(e).indexOf(value) !== -1; });
    if (matches.length === 0) return {status: 'not_found'};
    if (matches.length > 1) return {status: 'ambiguous', count: matches.length};
    el = matches[0];
  } else {
    return {status: 'not_found'};
  }
  var b = document.body;
  var before = {url: location.href, title: document.title || '', len: b ? b.innerHTML.length : 0,
                sample: b ? b.innerText.slice(0, 1500) : ''};
  el.scrollIntoView({block: 'center'});
  el.click();
  return {status: 'clicked', before: before};
}
"""

_CLICK_STATE_FN = r"""
function(expectText, checkExpect) {
  var b = document.body;
  return {
    url: location.href,
    title: document.title || '',
    len: b ? b.innerHTML.length : 0,
    sample: b ? b.innerText.slice(0, 1500) : '',
    has_expect: checkExpect ? (b && b.innerText.indexOf(expectText) !== -1) : false
  };
}
"""


def _state_hash(s: dict[str, Any]) -> str:
    raw = f"{s.get('url')}|{s.get('title')}|{s.get('len')}|{s.get('sample')}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _click_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    with _MANAGER.lock:
        _require_running()
        tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
        if args.get("ref"):
            xp = _lookup_ref_xpath(tid, args["ref"])
            if not xp:
                return {"ok": False, "error_code": "E_STALE_REF",
                        "error": "元素引用已失效（页面已导航或快照已更新），请重新调用 browser_snapshot。",
                        "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
            mode, val = "xpath", xp
        elif args.get("text") is not None:
            mode, val = "text", args["text"]
        else:
            mode, val = "selector", args.get("selector") or ""
        res = _MANAGER.call_fn(tid, _CLICK_RESOLVE_FN, [mode, val], timeout=10.0)
        st_status = (res or {}).get("status")
        if st_status == "ambiguous":
            return {"ok": False, "error_code": "E_AMBIGUOUS", "error": "匹配到多个候选元素，拒绝盲目点击。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        if st_status != "clicked":
            return {"ok": False, "error_code": "E_NOT_FOUND", "error": "未找到可点击的目标元素。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        before = res["before"]
        before_hash = _state_hash(before)
        expect_text = args.get("expect_text")
        expect_url_change = args.get("expect_url_change") is True
        check_expect = isinstance(expect_text, str) and len(expect_text) > 0
        deadline = time.monotonic() + 3.5
        last = None
        while True:
            ctx.check()
            last = _MANAGER.call_fn(tid, _CLICK_STATE_FN, [expect_text or "", bool(check_expect)])
            text_obs = bool(check_expect and last.get("has_expect"))
            page_changed = (_state_hash(last) != before_hash) or last.get("url") != before["url"]
            url_changed = last.get("url") != before["url"]
            if check_expect and text_obs:
                break
            if expect_url_change and url_changed:
                break
            if not check_expect and not expect_url_change and page_changed:
                break
            if time.monotonic() >= deadline:
                break
            time.sleep(0.15)
        text_obs = bool(check_expect and last.get("has_expect"))
        page_changed = (_state_hash(last) != before_hash) or last.get("url") != before["url"]
        if check_expect:
            verified = text_obs
        elif expect_url_change:
            verified = last.get("url") != before["url"]
        else:
            verified = page_changed
        env = {
            "ok": True, "verified": verified, "side_effect_committed": True, "layer": LAYER,
            "data": {"clicked": True, "target_id": tid, "url_after": last.get("url") or "",
                     "text_observed": text_obs, "page_changed": page_changed},
        }
        if not verified and not check_expect and not expect_url_change:
            env["note"] = "DOM 点击已派发但未观察到页面变化，未重复点击"
        _record_dom_locator_safe("browser_click", tid, mode, val, env)
        return env


def _click_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    data = env.get("data") or {}
    try:
        with _MANAGER.lock:
            st = _MANAGER.page_state(data.get("target_id"))
        ok = st.get("url") == data.get("url_after") and data.get("clicked") is True
        return {"verified": bool(ok), "detail": f"点击后实时 URL={st.get('url')}", "checks": [{"url": st.get("url")}]}
    except Exception as exc:
        return {"verified": False, "detail": f"点击复核失败：{type(exc).__name__}", "checks": []}


_FILL_SET_FN = r"""
function(mode, target, text) {
  var el = null;
  if (mode === 'xpath') {
    el = document.evaluate(target, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
  } else {
    var list = document.querySelectorAll(target);
    if (list.length !== 1) return {status: list.length === 0 ? 'not_found' : 'ambiguous'};
    el = list[0];
  }
  if (!el) return {status: 'not_found'};
  var tag = el.tagName.toLowerCase();
  var isInput = tag === 'input' || tag === 'textarea';
  if (isInput && tag === 'input' && String(el.type).toLowerCase() === 'password') return {status: 'password'};
  if (!isInput && !el.isContentEditable) return {status: 'not_editable'};
  if (isInput) {
    var proto = tag === 'input' ? HTMLInputElement.prototype : HTMLTextAreaElement.prototype;
    var desc = Object.getOwnPropertyDescriptor(proto, 'value');
    if (desc && desc.set) desc.set.call(el, text); else el.value = text;
  } else {
    el.textContent = text;
  }
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
  return {status: 'filled'};
}
"""

_FILL_READ_FN = r"""
function(mode, target) {
  var el = null;
  if (mode === 'xpath') el = document.evaluate(target, document, null, XPathResult.FIRST_ORDERED_NODE_TYPE, null).singleNodeValue;
  else {
    var list = document.querySelectorAll(target);
    if (list.length !== 1) return {value: null};
    el = list[0];
  }
  if (!el) return {value: null};
  var tag = el.tagName.toLowerCase();
  if (tag === 'input' && String(el.type).toLowerCase() === 'password') return {value: null};
  return {value: (tag === 'input' || tag === 'textarea') ? String(el.value) : String(el.textContent || '')};
}
"""


def _resolve_fill_target(tid: str, args: dict[str, Any]) -> tuple[str, str] | dict[str, Any]:
    if args.get("ref"):
        xp = _lookup_ref_xpath(tid, args["ref"])
        if not xp:
            return {"ok": False, "error_code": "E_STALE_REF",
                    "error": "元素引用已失效或不存在，请重新调用 browser_snapshot。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        return "xpath", xp
    return "selector", args.get("selector") or ""


def _fill_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    with _MANAGER.lock:
        _require_running()
        tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
        target = _resolve_fill_target(tid, args)
        if isinstance(target, dict):
            return target
        mode, val = target
        res = _MANAGER.call_fn(tid, _FILL_SET_FN, [mode, val, args["text"]], timeout=10.0)
        st = (res or {}).get("status")
        if st == "password":
            return {"ok": False, "error_code": "E_PASSWORD_FIELD", "error": "拒绝向密码输入框自动写入文本。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        if st == "not_editable":
            return {"ok": False, "error_code": "E_NOT_EDITABLE", "error": "目标元素不是可输入控件。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        if st != "filled":
            return {"ok": False, "error_code": "E_AMBIGUOUS" if st == "ambiguous" else "E_NOT_FOUND",
                    "error": "未找到唯一的可填写输入控件。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        # Independent read-back via a separate CDP round-trip
        rb = _MANAGER.call_fn(tid, _FILL_READ_FN, [mode, val], timeout=10.0)
        matched = rb.get("value") == args["text"]
        out_env = {
            "ok": True, "verified": matched, "side_effect_committed": True, "layer": LAYER,
            "data": {"filled": True, "value_matched": matched, "text_len": len(args["text"])},
        }
        _record_dom_locator_safe("browser_fill", tid, mode, val, out_env)
        return out_env


def _fill_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    try:
        with _MANAGER.lock:
            tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
            target = _resolve_fill_target(tid, args)
            if isinstance(target, dict):
                return {"verified": False, "detail": "原引用已失效", "checks": []}
            rb = _MANAGER.call_fn(tid, _FILL_READ_FN, [target[0], target[1]], timeout=8.0)
        ok = rb.get("value") == args.get("text") and env.get("data", {}).get("value_matched") is True
        return {"verified": bool(ok), "detail": f"独立回读长度={len(rb.get('value') or '')}", "checks": [{"match": ok}]}
    except Exception as exc:
        return {"verified": False, "detail": f"回读校验失败：{type(exc).__name__}", "checks": []}


# --------------------------------------------------------------------------- extract

_EXTRACT_FN = r"""
function(kind, selector, maxRows) {
  function vis(el) {
    if (el.getClientRects().length === 0) return false;
    var s = getComputedStyle(el);
    return s.display !== 'none' && s.visibility !== 'hidden';
  }
  var root = document;
  if (selector) {
    root = document.querySelector(selector);
    if (!root) return {error: 'not_found'};
  }
  var url = location.href, title = document.title || '';
  if (kind === 'text') {
    var txt = (root.innerText !== undefined ? root.innerText : (document.body ? document.body.innerText : '')) || '';
    return {text: txt, url: url, title: title};
  }
  if (kind === 'links') {
    var anchors = [];
    if (root.tagName && root.tagName.toLowerCase() === 'a' && root.getAttribute('href')) anchors.push(root);
    var list = root.querySelectorAll('a[href]');
    for (var i = 0; i < list.length; i++) anchors.push(list[i]);
    var seen = {}, links = [];
    for (var j = 0; j < anchors.length; j++) {
      var a = anchors[j], href = a.href || '';
      if (href.indexOf('http://') !== 0 && href.indexOf('https://') !== 0) continue;
      if (seen[href]) continue;
      seen[href] = 1;
      links.push({text: (a.innerText || a.textContent || '').trim().slice(0, 200), href: href});
    }
    return {links: links, url: url, title: title};
  }
  if (kind === 'tables') {
    var tlist = [];
    if (root.tagName && root.tagName.toLowerCase() === 'table') tlist.push(root);
    var ts = root.querySelectorAll('table');
    for (var t = 0; t < ts.length; t++) tlist.push(ts[t]);
    var tables = [];
    for (var k = 0; k < tlist.length; k++) {
      var tbl = tlist[k];
      if (!vis(tbl)) continue;
      var trs = tbl.querySelectorAll('tr');
      if (trs.length === 0) continue;
      var hIdx = 0;
      for (var r = 0; r < trs.length; r++) { if (trs[r].querySelectorAll('th').length > 0) { hIdx = r; break; } }
      var hcells = trs[hIdx].querySelectorAll('th, td');
      var cols = [];
      for (var c = 0; c < hcells.length; c++) {
        var htext = (hcells[c].innerText || hcells[c].textContent || '').trim();
        cols.push(htext || ('列' + (c + 1)));
      }
      var bodyRows = [];
      for (var r2 = hIdx + 1; r2 < trs.length; r2++) {
        var cells = trs[r2].querySelectorAll('th, td');
        var row = [];
        for (var c2 = 0; c2 < cells.length; c2++) row.push((cells[c2].innerText || cells[c2].textContent || '').trim().slice(0, 500));
        if (row.some(function(x) { return x !== ''; })) bodyRows.push(row);
      }
      tables.push({index: tables.length, columns: cols, all_rows: bodyRows, total_rows: bodyRows.length});
    }
    return {tables: tables, url: url, title: title};
  }
  return {error: 'bad_kind'};
}
"""


def _extract_fn(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
    ctx.check()
    kind = args["kind"]
    selector = args.get("selector") or ""
    max_rows = int(args.get("max_rows") or 200)
    with _MANAGER.lock:
        _require_running()
        tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
        raw = _MANAGER.call_fn(tid, _EXTRACT_FN, [kind, selector, max_rows], timeout=15.0)
        if raw.get("error"):
            return {"ok": False, "error_code": "E_SELECTOR_NOT_FOUND", "error": "指定的 CSS 选择器未匹配到容器。",
                    "side_effect_committed": False, "safe_to_fallback": True, "layer": LAYER}
        url, title = raw.get("url") or "", raw.get("title") or ""
        if kind == "text":
            text = raw.get("text") or ""
            data = {"kind": "text", "text": text, "char_count": len(text), "url": url, "title": title,
                    "columns": [], "rows": []}
            if ctx.task_ctx is not None:
                ctx.task_ctx.set_slot("last_text", text[:200000])
                ctx.task_ctx.remember_entity("text", f"{len(text)}字文本", ref=text[:200000])
            verified = True
        elif kind == "links":
            links = raw.get("links") or []
            columns = ["链接文字", "链接地址"]
            rows = [[l["text"], l["href"]] for l in links]
            data = {"kind": "links", "links": links, "count": len(links), "columns": columns,
                    "rows": rows, "url": url, "title": title}
            if ctx.task_ctx is not None:
                ctx.task_ctx.set_slot("last_table", {"columns": columns, "rows": rows, "source": url})
                ctx.task_ctx.remember_entity("table", f"{len(rows)}行数据", ref={"columns": columns, "rows": rows})
            verified = True
        else:
            tables_raw = raw.get("tables") or []
            if tables_raw:
                main = max(tables_raw, key=lambda t: t.get("total_rows", 0))
            else:
                main = {"columns": [], "all_rows": [], "total_rows": 0}
            columns = main.get("columns") or []
            full_rows = main.get("all_rows") or []
            rows = full_rows[:max_rows]
            tables_meta = [{"index": t["index"], "columns": t["columns"],
                            "rows": (t["all_rows"] or [])[:50], "row_count": t["total_rows"]}
                           for t in tables_raw]
            data = {"kind": "tables", "columns": columns, "rows": rows, "row_count": len(rows),
                    "truncated": len(full_rows) > max_rows, "tables": tables_meta,
                    "url": url, "title": title}
            if ctx.task_ctx is not None:
                ctx.task_ctx.set_slot("last_table", {"columns": columns, "rows": rows, "source": url})
                ctx.task_ctx.remember_entity("table", f"{len(rows)}行数据", ref={"columns": columns, "rows": rows})
            verified = True
        out_env = {"ok": True, "verified": verified, "side_effect_committed": False, "layer": LAYER, "data": data}
        if selector:
            _record_dom_locator_safe("browser_extract", tid, "selector", selector, out_env)
        return out_env


def _extract_verify(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    data = env.get("data") or {}
    try:
        kind = args.get("kind")
        selector = args.get("selector") or ""
        max_rows = int(args.get("max_rows") or 200)
        with _MANAGER.lock:
            tid, _ = _MANAGER.session_for(args.get("target_id") or _MANAGER.target_id)
            raw = _MANAGER.call_fn(tid, _EXTRACT_FN, [kind, selector, max_rows], timeout=10.0)
        if kind == "text":
            ok = data.get("kind") == "text" and data.get("char_count") == len(raw.get("text") or "")
        elif kind == "links":
            links = raw.get("links") or []
            fresh_first = [links[0]["text"], links[0]["href"]] if links else None
            rows = data.get("rows") or []
            ok = data.get("kind") == "links" and (not rows or (bool(data.get("columns")) and rows[0] == fresh_first))
        else:
            tables_raw = raw.get("tables") or []
            main = max(tables_raw, key=lambda t: t.get("total_rows", 0)) if tables_raw else {"columns": [], "all_rows": []}
            fresh_rows = (main.get("all_rows") or [])[:max_rows]
            rows = data.get("rows") or []
            ok = (data.get("kind") == "tables" and len(rows) == len(fresh_rows)
                  and (not rows or (bool(data.get("columns")) and rows[0] == fresh_rows[0])))
        return {"verified": bool(ok), "detail": "重新读取 DOM 并抽查行列一致性", "checks": [{"consistent": bool(ok)}]}
    except Exception as exc:
        return {"verified": False, "detail": f"提取复核失败：{type(exc).__name__}", "checks": []}


# --------------------------------------------------------------------------- schemas & specs

def _obj_schema(props: dict[str, Any], required: list[str] | None = None, extra: bool = False) -> dict[str, Any]:
    return {"type": "object", "properties": props, "required": required or [], "additionalProperties": extra}


def _verify_stub(args: dict[str, Any], env: dict[str, Any], vctx: ToolContext) -> dict[str, Any]:
    return {"verified": True, "detail": "", "checks": []}


def get_tool_specs() -> list[ToolSpec]:
    tid_prop = {"type": "string", "maxLength": 128}
    element_schema = {
        "type": "object",
        "properties": {
            "ref": {"type": "string"}, "tag": {"type": "string"}, "role": {"type": "string"},
            "name": {"type": "string"}, "type": {"type": "string"}, "disabled": {"type": "boolean"},
            "checked": {"type": ["boolean", "null"]}, "value_preview": {"type": "string"},
            "is_password": {"type": "boolean"},
        },
        "required": ["ref", "tag", "name"],
    }

    return [
        ToolSpec(
            name="browser_open",
            description="启动或复用 DictaScript 专用隔离 Edge（headless 独立临时配置目录，绝不影响个人浏览器），附加首个标签页并可导航到起始网址，返回真实 PID、target_id、URL 与标题。",
            parameters=_obj_schema({"url": {"type": "string", "maxLength": 2048, "default": "about:blank"}}),
            output_schema=_obj_schema({
                "running": {"type": "boolean"}, "reused": {"type": "boolean"}, "pid": {"type": "integer"},
                "target_id": {"type": "string"}, "url": {"type": "string"}, "title": {"type": "string"},
                "headless": {"type": "boolean"},
            }, ["running", "reused", "pid", "target_id", "url", "title", "headless"]),
            when_to_use=["需要读取或操作网页 DOM 前先启动/接管专用隔离浏览器"],
            risk_level="low", risk_categories=(), timeout_sec=35.0,
            verify=_open_verify, recordable=True, replayable=True, parameterizable=True,
            fn=_open_fn, layers=(LAYER,), param_hints={"url": "起始网址"},
        ),
        ToolSpec(
            name="browser_close",
            description="只关闭由本工具模块启动的专用隔离 Edge：先发 CDP Browser.close，必要时仅终止已核实命令行包含我们临时 profile 路径的本实例根 PID 子树，并清理临时配置目录；绝不触碰用户个人 Edge。",
            parameters=_obj_schema({"force_timeout_s": {"type": "number", "minimum": 1, "maximum": 60, "default": 8}}),
            output_schema=_obj_schema({
                "closed": {"type": "boolean"}, "own_process_exited": {"type": "boolean"},
                "profile_cleaned": {"type": "boolean"},
            }, ["closed", "own_process_exited", "profile_cleaned"]),
            when_to_use=["完成浏览器自动化后释放专用浏览器与临时 profile"],
            risk_level="low", risk_categories=(), timeout_sec=30.0,
            verify=_close_verify, recordable=False, replayable=False, parameterizable=False,
            fn=_close_fn, layers=(LAYER,),
        ),
        ToolSpec(
            name="browser_tabs",
            description="管理专用浏览器的标签页：list 列出全部 page 标签、new 新建并切换、switch 按 target_id 激活、close 按 target_id 关闭；返回实时标签列表与当前 target_id。",
            parameters=_obj_schema({
                "action": {"type": "string", "enum": ["list", "new", "switch", "close"]},
                "url": {"type": "string", "maxLength": 2048, "default": "about:blank"},
                "target_id": tid_prop,
            }, ["action"]),
            output_schema=_obj_schema({
                "tabs": {"type": "array", "items": {"type": "object", "properties": {
                    "target_id": {"type": "string"}, "url": {"type": "string"},
                    "title": {"type": "string"}, "active": {"type": "boolean"}}}},
                "count": {"type": "integer"}, "current_target_id": {"type": "string"},
            }, ["tabs", "count", "current_target_id"]),
            when_to_use=["需要跨标签页读取/汇总数据、打开新标签或关闭已用完的子标签"],
            risk_level="low", risk_categories=(), timeout_sec=20.0,
            verify=_tabs_verify, recordable=True, replayable=False, parameterizable=False,
            fn=_tabs_fn, layers=(LAYER,),
        ),
        ToolSpec(
            name="browser_navigate",
            description="在当前或指定标签页导航到 http/https 网址并等待加载完成；检测 Chromium 网络错误页（chrome-error:// 或 main-frame-error），加载失败如实报错不谎报成功。",
            parameters=_obj_schema({
                "url": {"type": "string", "maxLength": 2048},
                "target_id": tid_prop,
                "timeout_ms": {"type": "integer", "minimum": 500, "maximum": 30000, "default": 12000},
            }, ["url"]),
            output_schema=_obj_schema({
                "target_id": {"type": "string"}, "url": {"type": "string"},
                "title": {"type": "string"}, "ready_state": {"type": "string"},
            }, ["target_id", "url", "title", "ready_state"]),
            when_to_use=["需要在专用浏览器中打开新网页并确认真实加载结果"],
            risk_level="low", risk_categories=(), timeout_sec=35.0,
            verify=_navigate_verify, recordable=True, replayable=True, parameterizable=True,
            fn=_navigate_fn, layers=(LAYER,), param_hints={"url": "目标网址"},
        ),
        ToolSpec(
            name="browser_snapshot",
            description="只读扫描页面可见交互元素与结构，生成带有效期 generation 的元素引用 ref、XPath 映射（存内部不落数据）、链接、标题、正文摘要与 page_hash；旧快照 ref 在导航后失效。",
            parameters=_obj_schema({
                "target_id": tid_prop,
                "max_elements": {"type": "integer", "minimum": 1, "maximum": 300, "default": 100},
                "text_limit": {"type": "integer", "minimum": 200, "maximum": 20000, "default": 4000},
            }),
            output_schema=_obj_schema({
                "elements": {"type": "array", "items": element_schema},
                "links": {"type": "array", "items": {"type": "object", "properties": {
                    "text": {"type": "string"}, "href": {"type": "string"}}}},
                "headings": {"type": "array", "items": {"type": "string"}},
                "text_summary": {"type": "string"}, "url": {"type": "string"}, "title": {"type": "string"},
                "ready_state": {"type": "string"}, "target_id": {"type": "string"},
                "page_hash": {"type": "string"}, "generation": {"type": "integer"},
            }, ["elements", "links", "headings", "text_summary", "url", "title", "ready_state", "target_id", "page_hash"]),
            when_to_use=["点击或填写页面元素前先获取带 ref 的真实 DOM 快照"],
            risk_level="read", risk_categories=(), timeout_sec=20.0,
            verify=_snapshot_verify, recordable=False, replayable=False, parameterizable=False,
            fn=_snapshot_fn, layers=(LAYER,),
        ),
        ToolSpec(
            name="browser_click",
            description="通过 ref（当前有效快照）、唯一可见文字或安全 CSS selector 定位唯一元素，执行 DOM scrollIntoView 与 click，并对比点击前后环境或用 expect_text/expect_url_change 验证效果；不盲目重复点击。",
            parameters=_obj_schema({
                "ref": {"type": "string", "maxLength": 64},
                "text": {"type": "string", "maxLength": 200},
                "selector": {"type": "string", "maxLength": 200, "pattern": _SELECTOR_RE},
                "target_id": tid_prop,
                "expect_text": {"type": "string", "maxLength": 200},
                "expect_url_change": {"type": "boolean"},
            }),
            output_schema=_obj_schema({
                "clicked": {"type": "boolean"}, "target_id": {"type": "string"},
                "url_after": {"type": "string"}, "text_observed": {"type": "boolean"},
                "page_changed": {"type": "boolean"},
            }, ["clicked", "target_id", "url_after", "text_observed", "page_changed"]),
            precondition=lambda a, c: None if (a.get("ref") or a.get("text") is not None or a.get("selector")) else "ref/text/selector 至少提供一个",
            when_to_use=["需要点击网页按钮/链接并核实点击后的文字或 URL 变化"],
            risk_level="medium", risk_categories=("input",), timeout_sec=20.0,
            verify=_click_verify, recordable=True, replayable=True, parameterizable=True,
            fn=_click_fn, layers=(LAYER,), param_hints={"text": "要点击的文字"},
        ),
        ToolSpec(
            name="browser_fill",
            description="向唯一 input/textarea 或 contenteditable 元素写入文本并派发 input/change 事件，随后独立 CDP 回读严格核对 value；绝不读取或写入密码框（密码框返回 E_PASSWORD_FIELD）。",
            parameters=_obj_schema({
                "ref": {"type": "string", "maxLength": 64},
                "selector": {"type": "string", "maxLength": 200, "pattern": _SELECTOR_RE},
                "text": {"type": "string", "maxLength": 20000},
                "target_id": tid_prop,
            }, ["text"]),
            output_schema=_obj_schema({
                "filled": {"type": "boolean"}, "value_matched": {"type": "boolean"},
                "text_len": {"type": "integer"},
            }, ["filled", "value_matched", "text_len"]),
            precondition=lambda a, c: None if (a.get("ref") or a.get("selector")) else "ref 或 selector 至少提供一个",
            when_to_use=["需要在网页搜索框/输入框填写文本并验证写入值一致"],
            risk_level="low", risk_categories=("input",), timeout_sec=20.0,
            verify=_fill_verify, recordable=True, replayable=True, parameterizable=True,
            fn=_fill_fn, layers=(LAYER,), param_hints={"text": "要填写的文字"},
        ),
        ToolSpec(
            name="browser_extract",
            description="只读提取网页正文 text、去重 http/https 链接 links 或可见表格 tables（多表取行数最多主表到顶层 columns/rows，并写入 TaskContext 的 last_table 供后续表格工具直接消费）。",
            parameters=_obj_schema({
                "kind": {"type": "string", "enum": ["text", "links", "tables"]},
                "selector": {"type": "string", "maxLength": 200},
                "target_id": tid_prop,
                "max_rows": {"type": "integer", "minimum": 1, "maximum": 2000, "default": 200},
            }, ["kind"]),
            output_schema={"type": "object", "properties": {
                "kind": {"type": "string", "enum": ["text", "links", "tables"]},
                "text": {"type": "string"}, "char_count": {"type": "integer"},
                "links": {"type": "array"}, "count": {"type": "integer"},
                "columns": {"type": "array", "items": {"type": "string"}},
                "rows": {"type": "array", "items": {"type": "array"}},
                "row_count": {"type": "integer"}, "truncated": {"type": "boolean"},
                "tables": {"type": "array"}, "url": {"type": "string"}, "title": {"type": "string"},
            }, "required": ["kind"]},
            when_to_use=["需要读取网页表格、链接列表或正文用于汇总/写入表格"],
            risk_level="read", risk_categories=(), timeout_sec=20.0,
            verify=_extract_verify, recordable=False, replayable=False, parameterizable=False,
            fn=_extract_fn, layers=(LAYER,),
        ),
    ]
