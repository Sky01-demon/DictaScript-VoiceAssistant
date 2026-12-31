"""跨平台工具：集中管理平台判断、用户数据目录与 macOS 原生桥接辅助函数。

设计原则：
- Windows (sys.platform == "win32") 保持原有行为 100% 不变；
- macOS (sys.platform == "darwin") 优先使用系统自带命令行工具与标准库，不引入额外依赖；
- Windows 专属组件（如 Win32 UIA、Word COM）在非 Windows 上返回清晰的结构化错误，不在 import 时崩溃。
"""
from __future__ import annotations

import os
import subprocess
import sys
from typing import Any

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"
IS_LINUX = sys.platform.startswith("linux")


def get_app_data_root() -> str:
    """返回用户应用配置根目录（Windows 保持 %APPDATA% 不变）。"""
    env_appdata = os.environ.get("APPDATA")
    if env_appdata:
        return env_appdata
    home = os.path.expanduser("~")
    if IS_WINDOWS:
        return os.path.join(home, "AppData", "Roaming")
    if IS_MACOS:
        return os.path.join(home, "Library", "Application Support")
    return os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")


def get_app_data_dir(app_name: str = "free-rpa") -> str:
    """返回 DictaScript 的用户数据目录。"""
    return os.path.join(get_app_data_root(), app_name)


def get_local_data_root() -> str:
    """返回本机缓存/本地数据根目录（Windows 保持 %LOCALAPPDATA% 不变）。"""
    env_local = os.environ.get("LOCALAPPDATA")
    if env_local:
        return env_local
    home = os.path.expanduser("~")
    if IS_WINDOWS:
        return os.path.join(home, "AppData", "Local")
    if IS_MACOS:
        return os.path.join(home, "Library", "Caches")
    return os.environ.get("XDG_CACHE_HOME") or os.path.join(home, ".cache")


def subprocess_win_kwargs() -> dict[str, Any]:
    """Windows 下隐藏控制台窗口参数，非 Windows 返回空字典。"""
    if IS_WINDOWS:
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def unsupported_platform_message(feature: str) -> str:
    """统一的跨平台不支持提示（供 UIA / Win32 COM 等 Windows 专属组件使用）。"""
    label = "macOS" if IS_MACOS else sys.platform
    return f"{label} 暂不支持该 Windows 专属组件：{feature}"


def escape_applescript_string(text: str) -> str:
    """将字符串安全转义为 AppleScript 双引号字面量内容。"""
    s = str(text or "")
    s = s.replace("\\", "\\\\").replace('"', '\\"')
    s = s.replace("\r\n", "\n").replace("\r", "\n").replace("\n", "\\n")
    return s


def run_osascript(script: str, timeout: float = 10.0) -> tuple[int, str, str]:
    """在 macOS 上执行一段 AppleScript，返回 (returncode, stdout, stderr)。"""
    if not IS_MACOS:
        return 1, "", "osascript 仅在 macOS 上可用"
    try:
        proc = subprocess.run(
            ["/usr/bin/osascript", "-e", script],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return int(proc.returncode), (proc.stdout or "").strip(), (proc.stderr or "").strip()
    except subprocess.TimeoutExpired:
        return 124, "", f"osascript 执行超时（{timeout}s）"
    except Exception as exc:  # noqa: BLE001
        return 1, "", str(exc)


def open_path_in_os(target: str) -> None:
    """用系统默认方式打开目录或文件。"""
    if IS_WINDOWS:
        os.startfile(target)  # type: ignore[attr-defined]
    elif IS_MACOS:
        subprocess.Popen(["/usr/bin/open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    else:
        subprocess.Popen(["xdg-open", target], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
