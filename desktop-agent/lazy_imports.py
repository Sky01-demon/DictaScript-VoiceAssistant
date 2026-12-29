"""Lazy module proxies that keep Nuitka static module inclusion.

Phase 5: several features (flow automation, product export, WeChat helpers,
browser commands, voice guards, ...) are optional at startup. Each proxy object
resolves to its real module on first attribute access and forwards reads and
writes, so existing call sites and unittest.mock.patch.object(...) keep working
against the real module. The explicit import statements in load_module() let
Nuitka statically discover and compile every module into the hardened engine.
"""
from __future__ import annotations

_MODULES: dict[str, object] = {}


def load_module(name: str):
    cached = _MODULES.get(name)
    if cached is not None:
        return cached
    if name == "actions":
        import actions as mod
    elif name == "flow_protocol":
        import flow_protocol as mod
    elif name == "flow_store":
        import flow_store as mod
    elif name == "flow_locators":
        import flow_locators as mod
    elif name == "flow_engine":
        import flow_engine as mod
    elif name == "flow_capture":
        import flow_capture as mod
    elif name == "flow_runtime":
        import flow_runtime as mod
    elif name == "safety_gate":
        import safety_gate as mod
    elif name == "script_recorder":
        import script_recorder as mod
    elif name == "voice_guard":
        import voice_guard as mod
    elif name == "page_export":
        import page_export as mod
    elif name == "product_batch":
        import product_batch as mod
    elif name == "browser_tab":
        import browser_tab as mod
    elif name == "browser_scroll":
        import browser_scroll as mod
    elif name == "browser_reviews":
        import browser_reviews as mod
    elif name == "quick_intents":
        import quick_intents as mod
    elif name == "voice_reader":
        import voice_reader as mod
    elif name == "wechat_command":
        import wechat_command as mod
    elif name == "wechat_entry":
        import wechat_entry as mod
    elif name == "wechat_session":
        import wechat_session as mod
    elif name == "wechat_window":
        import wechat_window as mod
    elif name == "physical_target":
        import physical_target as mod
    elif name == "window_pointer":
        import window_pointer as mod
    elif name == "canvas_target":
        import canvas_target as mod
    elif name == "host_window":
        import host_window as mod
    elif name == "pointer_commands":
        import pointer_commands as mod
    elif name == "model_settings":
        import model_settings as mod
    elif name == "app_launch":
        import app_launch as mod
    elif name == "assistant_motion":
        import assistant_motion as mod
    elif name == "model_client":
        import model_client as mod
    elif name == "router":
        import router as mod
    else:
        raise ModuleNotFoundError(f"unknown lazy module: {name}")
    _MODULES[name] = mod
    return mod


class LazyModule:
    """Module proxy: reads and writes are forwarded to the real module."""

    __slots__ = ("_name", "_module")

    def __init__(self, name: str):
        object.__setattr__(self, "_name", name)
        object.__setattr__(self, "_module", None)

    def _resolve(self):
        mod = object.__getattribute__(self, "_module")
        if mod is None:
            mod = load_module(object.__getattribute__(self, "_name"))
            object.__setattr__(self, "_module", mod)
        return mod

    def __getattr__(self, attr):
        return getattr(self._resolve(), attr)

    def __setattr__(self, attr, value):
        setattr(self._resolve(), attr, value)

    def __delattr__(self, attr):
        delattr(self._resolve(), attr)

    def __dir__(self):
        return dir(self._resolve())

    def __repr__(self):
        return f"<LazyModule {object.__getattribute__(self, '_name')}>"


class LazyAttr:
    """Proxy for a single imported callable/class used only through calls."""

    __slots__ = ("_module", "_attr", "_value")

    def __init__(self, module: str, attr: str):
        object.__setattr__(self, "_module", module)
        object.__setattr__(self, "_attr", attr)
        object.__setattr__(self, "_value", None)

    def _resolve(self):
        value = object.__getattribute__(self, "_value")
        if value is None:
            value = getattr(load_module(object.__getattribute__(self, "_module")),
                            object.__getattribute__(self, "_attr"))
            object.__setattr__(self, "_value", value)
        return value

    def __call__(self, *args, **kwargs):
        return self._resolve()(*args, **kwargs)

    def __getattr__(self, attr):
        return getattr(self._resolve(), attr)

    def __repr__(self):
        return f"<LazyAttr {object.__getattribute__(self, '_module')}.{object.__getattribute__(self, '_attr')}>"
