"""Private DictaScript settings, local data paths and network policy."""
from __future__ import annotations

import copy
import ipaddress
import json
import os
import socket
import sys
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import dictascript_dpapi

if sys.platform == "darwin":
    import macos_platform as _macos_platform
    APP_DIR = _macos_platform.get_app_dir()
    DEFAULT_DATA_DIR = _macos_platform.get_data_dir()
else:
    APP_DIR = Path(os.environ.get("APPDATA") or Path.home() / "AppData" / "Roaming") / "DictaScript"
    DEFAULT_DATA_DIR = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / "DictaScript" / "data"
DEFAULT_CONFIG_PATH = APP_DIR / "settings.json"

DEFAULTS: dict[str, Any] = {
    # v3: voice defaults to the local SenseVoice small ASR model (much more
    # accurate than the legacy Windows SAPI recognizer, which remains available
    # as an explicit fallback).  Old implicit cloud/sapi defaults migrate once;
    # cloud/local choices saved by the r13 UI (v2 cloud) are preserved.
    "voice_route_version": 3,
    # Derived from model.route (local route => true); kept for backwards compatibility.
    "local_only": False,
    # internet: normal behaviour (cloud endpoints allowed when route=cloud).
    # intranet: 只允许本机/内网地址；云端视觉/语音调用一律拒绝；模型/语音只能走 local 路线。
    "network": {"mode": "internet"},
    "model": {
        "route": "cloud",                      # cloud (explicit profile below) | local
        "provider": "ollama",                 # ollama | openai_compatible (LM Studio / llama.cpp / vLLM 等)
        "base_url": "http://127.0.0.1:11434", # loopback only; non-local is rejected before any request
        "model": "qwen3-vl:2b-instruct",
        "timeout_sec": 90,
        "api_key": "",                         # optional local server key
        "cloud": {
            "base_url": "",
            "model": "",
            "api_key": "",
        },
    },
    "voice": {
        "enabled": True,                       # 麦克风按钮可用；不用就不会录音/联网
        "route": "sensevoice",                 # sensevoice = 本机 AI 高精度（SenseVoice，默认）| sapi = Windows 离线兜底 | cloud | local
        "auto_stop": True,                     # 说完静止约 silence_ms 自动结束并识别
        "review_before_send": False,            # 可选：转写先给用户修改，不直接当指令执行
        "silence_ms": 500,                     # 说完后的结束静音阈值（毫秒）r21: 0.65→0.50s；>=450 防句中停顿被切成两条指令
        "endpoint_adaptive": True,              # Phase 4: 自然端点：短指令更快收尾、长句容忍自然停顿（不改变 silence_ms 基准）
        "queue_while_busy": False,              # 实验：任务执行中可用语音热键/麦克风录下一句排队（默认关）
        "min_speech_ms": 250,                  # 有效语音至少这么久，过滤咳嗽/敲击声
        "no_speech_timeout_s": 10.0,           # 一直没说话则自动取消
        "continuous_idle_timeout_s": 0,        # 0 = 不因空闲退出；>0 只进入待机，仍保留持续对话模式
        "sensevoice_threads": min(8, os.cpu_count() or 4),  # Phase 5: use available logical CPUs (clamped 1..8); explicit values still win
        "sensevoice_model_dir": "",             # 留空使用随包模型（开发可用 DICTASCRIPT_SENSEVOICE_DIR）
        "sensevoice_use_itn": True,             # r23: ITN normalises "f d e" -> "FDE"
        "input_device": "",                     # "" auto (WASAPI native-rate); or device index / name substring
        "cloud": {
            "model": "qwen-audio-3.0-asr-flash",
            "endpoint": "",                    # blank => DashScope 官方 baseUrl 推导原生 endpoint；其他 baseUrl 走 OpenAI 兼容 /audio/transcriptions
            "base_url": "",                    # 独立设置；空地址不调用云端 ASR
            "api_key": "",                     # 有明确、相同的 API 根地址才允许共用模型 Key
            "timeout_sec": 12,
            "language": "zh",
            "prompt": "",
        },
        "base_url": "http://127.0.0.1:8000",   # local OpenAI-compatible /v1/audio/transcriptions (e.g. whisper.cpp server)
        "model": "whisper-1",
        "timeout_sec": 120,
        "sapi_timeout_sec": 30,                # Windows SAPI inproc recognizer timeout
        "max_record_seconds": 20,              # 麦克风录音上限，超时由 UI 自动结束
        # r23: cloud text-model correction of the recognised transcript.
        # Default ON per supervision spec, but ONLY called after local fast/UIA
        # routing misses and before vision; only text is sent, never audio.
        "llm_correction": True,
        "llm_correction_timeout_s": 4.0,
        "smart_correction": False,             # deprecated alias kept for old configs
        "smart_correction_timeout_s": 4.0,
        "hotwords": [],                        # proper nouns / phrases to prefer during correction
        "asr_corrections": {},                 # explicit user substring map, e.g. {"示例甲":"示例乙"}; default empty
        "tts_enabled": False,                  # optional local SAPI speech feedback (off by default)
        "bubble_ttl_ms": 5200,                 # normal conversation bubbles fade after ~5s
        "bubble_position": "above",            # above | bottom
    },
    "confirm_vision": False,                  # sensitive actions still go through the safety gate
    "auto_execute_fast": True,                # deterministic whitelisted fast commands execute immediately
    "max_actions_per_batch": 8,
    "takeover_pixels": 12,                    # mouse movement > N px while waiting for the model cancels the turn
    "stop_hotkey": "ctrl+alt+q",              # global emergency stop polled via GetAsyncKeyState
    "double_esc": True,                       # double-tap Esc within 1.2s also stops (polled in loops/confirm)
    "hotkeys": {
        "voice_toggle": "ctrl+alt+d",          # global hotkey: start/stop microphone recording (RegisterHotKey)
    },
    "screenshot": {
        "max_edge": 1280,
        "jpeg_quality": 82,
        "retain": False,                      # default: never persist screenshots
        "retain_max": 20,
    },
    # 容错策略：参考影刀「通用指令」的稳健点击/等待/循环上限思路，全部有界、可随时停止。
    #   - 操作前等待目标附近画面稳定（最多 pre_ready_timeout_ms）
    #   - 物理点击只发一次，未见反馈停下；旧配置的重试次数不再导致重复按键。
    #   - 打开白名单程序后轮询窗口出现（最多 open_window_timeout_ms），不再固定 sleep
    "tolerance": {
        "verify_clicks": True,
        "pre_ready_timeout_ms": 700,
        "ready_stable_ms": 180,
        "click_max_attempts": 1,
        "click_verify_timeout_ms": 1500,
        "click_verify_interval_ms": 140,
        "verify_radius_px": 150,
        "min_screen_change_ratio": 0.00025,
        "open_window_timeout_ms": 6000,
        "open_window_poll_ms": 180,
    },
    # r24: long-task safety budgets.  Default increased from 10 to 30 minutes;
    # human confirmation wait time is paused by TaskRunner and not charged.
    "task": {
        "max_steps": 12,
        "max_retries": 2,
        "max_seconds": 1800.0,
    },
    # Phase 2 Agent Core: unified Tool Registry + seven-phase loop + cross-turn task context.
    # Explicit "智能体：" prefix, new file/PDF/Excel/CSV & multi-tab domains and contextual follow-ups
    # route here when enabled. task_mode_uses_agent_core stays opt-in to preserve legacy long-task contracts.
    "agent_core": {
        "enabled": True,
        "task_mode_uses_agent_core": False,
        "max_steps": 24,
        "max_model_calls": 12,
        "max_replans": 5,
        "task_timeout_sec": 600.0,
        "roles": {},
    },
    # Phase 3 Flow Automation: local self-healing is free and enabled by default;
    # AI locator suggestions are strictly opt-in (global AND per-flow switches) and
    # never invoke a model by default.
    "flow_healing": {
        "local_enabled": True,
        "ai_enabled": False,
    },
    # r25: voice floating window edge snapping / optional auto-hide.
    "ui": {
        "edge_snap": True,
        "edge_auto_hide": False,
        "answer_font_size": 14,
        "theme": "dark",                       # Phase 4: dark | light（由设置/顶栏切换并持久化，不使用浏览器存储）
    },
    "data_dir": str(DEFAULT_DATA_DIR),
    "safety": {
        "execution_style": "fluid",
        "block_pointer": False,  # When true, disable coordinate presses/drags entirely.
        "pointer_mode": "independent",  # physical = ask each batch; physical_direct = explicit profile opt-in.
        "allowed_actions": ["click", "move", "scroll", "type", "key", "hotkey", "open", "open_url", "wait", "ask", "done",
                            "press", "settext", "draw", "screenshot", "window_close",
                            "drag", "window_transform"],
        "allowed_open_apps": ["calc", "notepad", "charmap", "explorer", "mspaint"],
        "blocked_hotkeys": ["win+r", "win+l", "win+x", "ctrl+alt+delete", "alt+f4", "ctrl+shift+esc", "win+s", "win+q"],
        "repeat_threshold": 3,                 # same side-effecting action累计 N times in one batch → stop
        "max_repeat_batches": 2,               # identical batch repeated N times inside repeat_window_sec → stop
        "repeat_window_sec": 60,
        "permanent_grant_enabled": False,     # r21: explicit opt-in only (old configs default closed)
        "permanent_grant_categories": [],     # e.g. ["send","close"]; payment/credential are ticked separately
    },
}


class LocalOnlyViolation(RuntimeError):
    """Raised when anything tries to use a non-loopback model / voice endpoint."""


class ConfigError(RuntimeError):
    pass


VOICE_ROUTE_ALIASES = {
    "sapi": "sapi", "local_sapi": "sapi", "offline": "sapi", "windows_sapi": "sapi",
    "cloud": "cloud", "dashscope": "cloud",
    "local": "local",
    "sensevoice": "sensevoice", "sense_voice": "sensevoice", "whisper": "sensevoice",
    "sherpa": "sensevoice", "local_ai": "sensevoice", "local_model": "sensevoice",
}


def normalize_voice_route(route: Any, default: str = "sensevoice") -> str:
    """Canonical voice route: sensevoice (local AI, default) / sapi / cloud / local."""
    raw = str(route or "").strip().lower()
    if raw in VOICE_ROUTE_ALIASES:
        return VOICE_ROUTE_ALIASES[raw]
    fallback = str(default or "sensevoice").strip().lower()
    return VOICE_ROUTE_ALIASES.get(fallback, "sensevoice")


def model_route(cfg: dict[str, Any]) -> str:
    """Do not turn a malformed or misspelled local route into consent to upload."""
    model = cfg.get('model')
    route = str(model.get('route', '')).strip().lower() if isinstance(model, dict) else ''
    if route not in ('local', 'cloud'):
        raise ConfigError('未知的模型路线，请选择本地或云端服务。')
    return route


def _network_mode(value: Any) -> str:
    mode = str(value).strip().lower()
    if mode in ('intranet', 'lan', 'offline', 'local', '内网'):
        return 'intranet'
    if mode in ('internet', 'online', '互联网'):
        return 'internet'
    raise ConfigError('未知的网络模式，请选择内网或互联网。')


def _deep_merge(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def default_config() -> dict[str, Any]:
    cfg = copy.deepcopy(DEFAULTS)
    if os.environ.get("DICTASCRIPT_DATA"):
        cfg["data_dir"] = os.environ["DICTASCRIPT_DATA"]
    return cfg


def config_path_for(path: str | os.PathLike | None = None) -> Path:
    if path:
        return Path(path).expanduser()
    env = os.environ.get("DICTASCRIPT_CONFIG")
    return Path(env).expanduser() if env else DEFAULT_CONFIG_PATH


def validate_url(url: str) -> str:
    """Accept only explicit, credential-free API URLs; never echo rejected input."""
    raw = str(url or "").strip()
    try:
        u = urlsplit(raw)
        if (len(raw) <= 2048 and raw.isascii() and u.scheme in ("http", "https") and u.hostname
                and u.port != 0 and not u.netloc.endswith(":") and u.username is None
                and "%" not in u.netloc and not any(c in raw for c in "?#\\")
                and all(32 < ord(c) < 127 for c in raw)):
            return raw.rstrip("/")
    except ValueError:
        pass
    raise ConfigError("请填写有效的 HTTP(S) 服务地址，不能包含凭据、查询参数或片段。")


def secure_cloud_url(value: str) -> str:
    """Never send a cloud credential, recording or screenshot over public cleartext."""
    url = validate_url(value)
    parts = urlsplit(url)
    if parts.scheme != 'https' and not (parts.hostname == 'localhost' or _addr_is_loopback(parts.hostname or '')):
        raise ConfigError('云端服务请使用 HTTPS。本机可用 HTTP，私有网络服务请切到内网模式。')
    return url


def validate_key(value: str) -> str:
    if not isinstance(value, str) or len(value) > 4096 or any(not 32 < ord(c) < 127 for c in value):
        raise ConfigError("API Key 格式不正确，不能包含空白字符或换行。")
    if value == "***" or value.startswith(("dpapi:", "keychain:")):
        raise ConfigError("请填写真实的 API Key，或留空保留已保存的密钥。")
    return value


def _transform_keys(cfg: dict, *, decrypt: bool) -> None:
    """Transform only a private copy. Never move ciphertext between services."""
    model, voice = cfg["model"], cfg["voice"]
    if not isinstance(model, dict) or not isinstance(voice, dict):
        raise ConfigError("模型或语音配置格式错误。")
    for name, section in (("local", model), ("cloud", model.get("cloud", {})),
                          ("asr", voice.get("cloud", {}))):
        if not isinstance(section, dict):
            raise ConfigError("模型或语音配置格式错误。")
        for field in ("base_url", "endpoint"):
            if section.get(field):
                section[field] = validate_url(section[field])
        key = section.get("api_key")
        if not key:
            continue
        scope = json.dumps([name, section.get("base_url", ""), section.get("endpoint", ""),
                            section.get("provider", "ollama" if name == "local" else "")])
        try:
            if decrypt:
                section["api_key"] = validate_key(dictascript_dpapi.unprotect(key, scope))
            else:
                section["api_key"] = dictascript_dpapi.protect(validate_key(key), scope)
        except ConfigError:
            raise
        except Exception:
            _store = "macOS 钥匙串 (Keychain)" if sys.platform == "darwin" else "当前 Windows 用户的 DPAPI"
            raise ConfigError(f"无法使用{_store}处理密钥，请检查账户及服务地址，或重新设置密钥。") from None


def load_config(path: str | os.PathLike | None = None) -> dict[str, Any]:
    cfg = default_config()
    p = config_path_for(path)
    raw: dict[str, Any] = {}
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError
            cfg = _deep_merge(cfg, raw)
        except Exception:
            raise ConfigError("DictaScript 配置文件读取失败，请检查权限和 JSON 格式。") from None
        _transform_keys(cfg, decrypt=True)
    route = model_route(cfg)
    cfg["model"]["route"] = route
    cfg["local_only"] = (route == "local")
    # Voice route policy v3: local SenseVoice is the default.  Older builds
    # implicitly persisted cloud (v1) or SAPI (r13 default); migrate those once
    # unless a custom native endpoint was set.  A deliberately chosen v2 cloud
    # / local route is preserved; any choice saved by v3 stays as chosen.
    raw_voice = raw.get("voice") if isinstance(raw.get("voice"), dict) else {}
    try:
        raw_version = int(raw.get("voice_route_version") or 0)
    except Exception:
        raw_version = 0
    voice_cfg = cfg.setdefault("voice", {})
    old_route = str(raw_voice.get("route") or "").strip().lower()
    old_cloud = raw_voice.get("cloud") if isinstance(raw_voice.get("cloud"), dict) else {}
    old_endpoint = str((old_cloud or {}).get("endpoint") or "").strip()
    if not old_endpoint and (
        (raw_version < 2 and old_route in ("", "cloud"))
        or (raw_version < 3 and old_route == "sapi")
    ):
        voice_cfg["route"] = "sensevoice"
    else:
        voice_cfg["route"] = normalize_voice_route(voice_cfg.get("route"), "sensevoice")
    cfg["voice_route_version"] = 3
    cfg["network"] = {"mode": network_mode(cfg)}
    # A local server override never carries an existing key to a different target.
    local = cfg["model"]
    for env, field in (("DICTASCRIPT_MODEL_URL", "base_url"), ("DICTASCRIPT_PROVIDER", "provider")):
        if os.environ.get(env):
            value = validate_url(os.environ[env]) if field == "base_url" else os.environ[env]
            if value != local.get(field):
                local[field], local["api_key"] = value, ""
    if os.environ.get("DICTASCRIPT_MODEL"):
        local["model"] = os.environ["DICTASCRIPT_MODEL"]
    if os.environ.get("DICTASCRIPT_MODEL_ROUTE"):
        r = model_route({'model': {'route': os.environ['DICTASCRIPT_MODEL_ROUTE']}})
        cfg["model"]["route"] = r
        cfg["local_only"] = (r == "local")
    if os.environ.get("DICTASCRIPT_DATA"):
        cfg["data_dir"] = os.environ["DICTASCRIPT_DATA"]
    if os.environ.get("DICTASCRIPT_NETWORK_MODE"):
        cfg["network"]["mode"] = _network_mode(os.environ['DICTASCRIPT_NETWORK_MODE'])
    # Only expand exact historical default sets. Never turn a custom subset
    # such as ['wait'] or [] back into broad permissions.
    safety = cfg.get("safety")
    if isinstance(safety, dict) and isinstance(safety.get("allowed_actions"), list):
        old = {"click", "move", "scroll", "type", "key", "hotkey", "open", "wait", "ask", "done"}
        acts = safety["allowed_actions"]
        if set(acts) in (old, old | {'open_url'}, old | {'press','settext'}):
            # r23/r25: union ONLY these new safe low-risk capabilities. Never add
            # dangerous/command actions and never touch permanent grants.
            for _new_action in ("press", "settext", "open_url", "draw", "screenshot", "window_close",
                                "drag", "window_transform"):
                if _new_action not in acts:
                    acts.append(_new_action)
            safety["allowed_actions"] = acts
    cfg["data_dir"] = str(Path(cfg.get("data_dir") or DEFAULT_DATA_DIR).expanduser())
    cfg["config_path"] = str(p)
    return cfg


def save_config(cfg: dict[str, Any], path: str | os.PathLike | None = None) -> Path:
    """Protect keys before writing anything, then atomically replace the settings."""
    p = config_path_for(path)
    out = default_config()
    for k in ("model", "voice", "confirm_vision", "auto_execute_fast", "max_actions_per_batch",
              "takeover_pixels", "stop_hotkey", "screenshot", "tolerance", "task", "ui",
               "data_dir", "safety", "network", "hotkeys", "double_esc", "agent_core", "flow_healing"):
        if k in cfg:
            out[k] = copy.deepcopy(cfg[k])
    out["local_only"] = model_route(out) == 'local'
    out["network"] = {"mode": network_mode(out)}
    _transform_keys(out, decrypt=False)
    tmp = None
    try:
        p.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=p.parent, delete=False) as fp:
            tmp = Path(fp.name)
            json.dump(out, fp, ensure_ascii=False, indent=2)
            fp.write("\n")
            fp.flush()
            os.fsync(fp.fileno())
        os.replace(tmp, p)
    except Exception:
        if tmp is not None:
            tmp.unlink(missing_ok=True)
        raise ConfigError("保存 DictaScript 配置失败，请检查目录权限和可用空间。") from None
    return p


# ---------------------------------------------------------------------------
# Loopback-only validation
# ---------------------------------------------------------------------------
def _addr_is_loopback(host: str) -> bool:
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback
    except ValueError:
        return False


def is_loopback_url(url: str) -> bool:
    """True only for http(s) URLs whose host resolves exclusively to loopback IPs."""
    try:
        u = urlsplit(validate_url(url))
    except ConfigError:
        return False
    host = (u.hostname or "").strip().lower()
    if not host:
        return False
    if host == "localhost":
        try:
            infos = socket.getaddrinfo(host, u.port or 80, proto=socket.IPPROTO_TCP)
        except Exception:
            return False
        if not infos:
            return False
        return all(_addr_is_loopback(str(info[4][0])) for info in infos)
    return _addr_is_loopback(host)


_INTRANET_NETS = [
    ipaddress.ip_network("127.0.0.0/8"), ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"), ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"), ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("::1/128"), ipaddress.ip_network("fc00::/7"), ipaddress.ip_network("fe80::/10"),
]


def _addr_is_intranet(host: str) -> bool:
    """True for loopback / RFC1918 / CGNAT / link-local / ULA addresses; never for public IPs."""
    try:
        ip = ipaddress.ip_address(str(host).split("%")[0])
    except ValueError:
        return False
    if getattr(ip, "ipv4_mapped", None) is not None:
        ip = ip.ipv4_mapped
    if ip.is_unspecified or ip.is_multicast:
        return False
    return any(ip in net for net in _INTRANET_NETS)


def is_intranet_url(url: str) -> bool:
    """True only when an http(s) host resolves exclusively to loopback/private-network addresses."""
    try:
        u = urlsplit(validate_url(url))
    except ConfigError:
        return False
    host = (u.hostname or "").strip().lower()
    if not host:
        return False
    try:
        ipaddress.ip_address(host.split("%")[0])
        literal = True
    except ValueError:
        literal = False
    if not literal:
        try:
            infos = socket.getaddrinfo(host, u.port or 80, proto=socket.IPPROTO_TCP)
        except Exception:
            return False
        if not infos:
            return False
        return all(_addr_is_intranet(str(info[4][0])) for info in infos)
    return _addr_is_intranet(host)


def network_mode(cfg: dict[str, Any] | None) -> str:
    net = (cfg or {}).get("network", {})
    if not isinstance(net, dict):
        raise ConfigError('网络配置格式无效。')
    return _network_mode(net.get('mode', 'internet'))


def ensure_intranet_endpoint(url: str, *, label: str = "模型") -> str:
    """Intranet mode: allow loopback + private LAN addresses only (never public internet)."""
    raw = str(url or "").strip()
    if not raw:
        raise LocalOnlyViolation(f"未配置{label}地址；内网模式只允许本机/内网私有地址。")
    if not is_intranet_url(raw):
        raise LocalOnlyViolation(
            f"内网模式已拒绝该{label}地址；只允许 127.0.0.1 / localhost / ::1 或 10.x / 172.16-31.x / 192.168.x 等内网地址。"
        )
    return raw.rstrip("/")


def ensure_model_endpoint(cfg: dict[str, Any], url: str, *, label: str = "模型") -> str:
    """Route-aware guard: intranet mode allows private LAN; internet mode stays loopback-only for local route."""
    if network_mode(cfg) == "intranet":
        return ensure_intranet_endpoint(url, label=label)
    return ensure_local_endpoint(url, label=label)


def ensure_local_endpoint(url: str, *, label: str = "模型") -> str:
    """Validate and return a normalized base URL. Raises LocalOnlyViolation for anything non-loopback."""
    raw = str(url or "").strip()
    if not raw:
        raise LocalOnlyViolation(f"未配置{label}地址；本助手只允许本机 loopback 地址（如 http://127.0.0.1:11434），已拒绝云端/空地址。")
    if not is_loopback_url(raw):
        raise LocalOnlyViolation(
            f"已拒绝非本机或无效的{label}地址；本地路线只允许 127.0.0.1 / localhost / ::1 的端点。"
        )
    return raw.rstrip("/")


def data_paths(cfg: dict[str, Any]) -> dict[str, Path]:
    root = Path(cfg.get("data_dir") or DEFAULT_DATA_DIR)
    return {
        "root": root,
        "audit": root / "audit.jsonl",
        "screenshots": root / "screenshots",
        "runs": root / "runs",
        "scripts": root / "scripts",
        "tasks": root / "tasks",
    }


def ensure_data_dirs(cfg: dict[str, Any]) -> dict[str, Path]:
    p = data_paths(cfg)
    p["root"].mkdir(parents=True, exist_ok=True)
    return p


def public_config(cfg: dict[str, Any]) -> dict[str, Any]:
    """Config copy with credential-shaped fields redacted at every depth."""
    secret_names = ("api_key", "apikey", "token", "access_token", "auth_token", "refresh_token",
                    "client_secret", "secret_key", "private_key", "password", "passwd",
                    "authorization", "credential")
    def redact(value: Any) -> Any:
        if isinstance(value, dict):
            out = {}
            for key, item in value.items():
                norm = str(key).strip().lower().replace("-", "_")
                if item and any(norm.endswith(n) for n in secret_names):
                    out[key] = "***"
                elif norm in ("base_url", "endpoint") and item:
                    try:
                        out[key] = validate_url(item)
                    except ConfigError:
                        out[key] = "***"
                else:
                    out[key] = redact(item)
            return out
        if isinstance(value, list):
            return [redact(x) for x in value]
        return value
    out = json.loads(json.dumps(cfg))
    return redact(out)
