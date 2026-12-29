"""DictaScript model profiles. Only catalogue and connection actions do I/O."""
from __future__ import annotations

import copy
import json

import config
import model_client as client


def _section(cfg: dict, route: str) -> dict:
    model = cfg.get("model") or {}
    if route == "cloud":
        return model.get("cloud") or {}
    if route == "local":
        return model
    raise config.ConfigError("请选择云端或本地模型路线。")


def _timeout(value) -> float:
    try:
        seconds = float(value)
        if 3 <= seconds <= 180:
            return seconds
    except (TypeError, ValueError, OverflowError):
        pass
    raise config.ConfigError("模型超时时间需在 3–180 秒之间。")


def profile(cfg: dict, route: str) -> dict:
    """Public allowlist. In particular, never return a key or a masked key value."""
    section = _section(cfg, route)
    provider = "openai_compatible" if route == "cloud" else client._provider(section.get("provider") or "ollama")
    base = section.get("base_url") or ""
    return {"route": route, "provider": provider, "base_url": config.validate_url(base) if base else "",
            "model": str(section.get("model") or ""), "key_set": bool(section.get("api_key")),
            "timeout_sec": _timeout(section.get("timeout_sec") or cfg["model"].get("timeout_sec") or 90)}


def prepare(cfg: dict, data: dict) -> dict:
    """Validate a draft without saving, changing the caller's state or probing a service."""
    if not isinstance(data, dict):
        raise config.ConfigError("模型设置格式无效。")
    route = data.get("route")
    if route == "cloud" and config.network_mode(cfg) == "intranet":
        raise config.LocalOnlyViolation("内网模式下不能使用云端模型。")
    previous = profile(cfg, route)
    provider = client._provider(data.get("provider") or previous["provider"])
    if route == "cloud" and provider != "openai_compatible":
        raise config.ConfigError("云端请选择 OpenAI 兼容服务。")
    base = config.validate_url(data.get("base_url", previous["base_url"]))
    if route == "local":
        config.ensure_model_endpoint(cfg, base)
    name = data.get("model", previous["model"])
    if not isinstance(name, str) or not name.strip() or len(name) > 240 or not name.isprintable():
        raise config.ConfigError("请填写有效的模型 ID（不超过 240 个字符）。")
    timeout = _timeout(data.get("timeout_sec", previous["timeout_sec"]))
    key = data.get("api_key") or ""
    if not isinstance(key, str) or not isinstance(data.get("clear_key", False), bool):
        raise config.ConfigError("密钥设置格式无效。")
    key = config.validate_key(key.strip())
    result = copy.deepcopy(cfg)
    model = result["model"]
    section = model.setdefault("cloud", {}) if route == "cloud" else model
    if data.get("clear_key"):
        key = ""
    elif not key and (provider, base) == (previous["provider"], previous["base_url"]):
        key = section.get("api_key") or ""
    if key and route == 'cloud':
        config.secure_cloud_url(base)
    section.update(base_url=base, model=name.strip(), api_key=key, timeout_sec=timeout)
    if route == "local":
        section["provider"] = provider
    model["route"] = route
    result["local_only"] = route == "local"
    return result


def _catalogue(cfg: dict, url: str, key: str, timeout: float, *, local: bool, ollama: bool = False) -> list[str]:
    headers = {"Accept": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + config.validate_key(key)
    _, body, _ = client._request(url, None, headers, timeout, label="模型列表", local=local,
                                  allow_intranet=config.network_mode(cfg) == "intranet")
    try:
        payload = json.loads(body)
        rows = payload["models" if ollama else "data"]
        if not isinstance(rows, list) or payload.get("error"):
            raise ValueError
    except (TypeError, KeyError, ValueError):
        raise client.ModelResponseError("未收到有效的模型列表，请检查服务地址和接口类型。") from None
    names = {}
    for row in rows:
        if isinstance(row, dict):
            row = (row.get("name") or row.get("model")) if ollama else row.get("id")
        if isinstance(row, str) and row.strip() and len(row) <= 240 and row.isprintable() and not (key and key in row):
            names[row.strip()] = None
    if rows and not names:
        raise client.ModelResponseError("模型列表中没有有效的模型 ID。")
    return list(names)


def list_models(cfg: dict, route: str) -> list[str]:
    """Fetch explicitly requested IDs without requiring a previously selected model."""
    section = _section(cfg, route)
    if route == "cloud":
        url, _, key, timeout, _ = client._cloud_target(cfg, require_model=False)
        provider = "openai_compatible"
    else:
        url, provider, _ = client._vision_url(cfg)
        key = section.get("api_key") or ""
        timeout = _timeout(section.get("timeout_sec") or 90)
    ollama = provider == "ollama"
    endpoint = url.removesuffix("/chat") + "/tags" if ollama else url.removesuffix("/chat/completions") + "/models"
    return _catalogue(cfg, endpoint, key, timeout, local=route == "local", ollama=ollama)


def list_voice_models(cfg: dict) -> list[str]:
    """Do not fall back to a chat credential for an unconfigured ASR service."""
    _, _, key, timeout, _, _ = client._voice_cloud_target(cfg)
    cloud = cfg["voice"]["cloud"]
    if cloud.get("endpoint") or not cloud.get("base_url"):
        raise client.VoiceUnavailable("自定义语音识别端点不支持自动获取模型列表，请直接填写模型名称。")
    url = client._openai_root(cloud["base_url"]) + "/models"
    return _catalogue(cfg, url, key, timeout, local=False)


def test_connection(cfg: dict, route: str) -> str:
    """Send only a fixed text prompt on explicit request; never return the service's text."""
    section = _section(cfg, route)
    if route == "cloud":
        url, name, key, timeout, _ = client._cloud_target(cfg)
        provider = "openai_compatible"
    else:
        url, provider, name = client._vision_url(cfg)
        key = config.validate_key(section.get("api_key") or "")
        timeout = _timeout(section.get("timeout_sec") or 90)
    if not name.strip():
        raise config.ConfigError("请先选择模型。")
    payload = {"model": name, "stream": False, "messages": [{"role": "user", "content": "Reply OK."}]}
    if provider == "ollama":
        payload["options"] = {"num_predict": 16}
    else:
        payload["max_tokens"] = 16
    headers = {"Accept": "application/json", "Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    data = json.dumps(payload).encode("utf-8")
    if route == "cloud":
        status, body, _ = client._post_cloud(url, data, headers, timeout, label="云端模型测试")
    else:
        status, body, _ = client._local_post(url, data, headers, timeout, label="本地模型测试",
                                             allow_intranet=config.network_mode(cfg) == "intranet")
    try:
        reply = json.loads(body)
        if not 200 <= status < 300 or not isinstance(reply, dict) or reply.get("error"):
            raise ValueError
        message = reply["message"] if provider == "ollama" else reply["choices"][0]["message"]
        content = message["content"]
        if not isinstance(content, str) or not content.strip():
            raise ValueError
    except (TypeError, KeyError, ValueError, IndexError):
        raise client.ModelResponseError("未收到有效的模型文字回复，请检查模型名称及接口类型。") from None
    return "连接成功，已收到模型的文字回复。"
