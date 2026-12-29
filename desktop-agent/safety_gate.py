"""Safety gate for desktop-agent actions (pure, unit-testable, no Windows imports).

Design goals for the standalone assistant:
  * high-risk work is NEVER silently auto-executed, even with auto_confirm;
  * loops of identical side-effecting actions are stopped (in-batch and across batches);
  * does not store typed text (signatures are sha256 only; categories/reasons are short).
"""
from __future__ import annotations

import hashlib
import json
import re
import time
import unicodedata
from dataclasses import dataclass, field
from typing import Any

import voice_guard
from script_runtime import is_secret

# Categories exposed to UI/audit.
CATEGORY_LABELS = {
    "send": "发送/提交",
    "delete": "删除/清空",
    "payment": "支付/购买/转账",
    "save_write": "保存/写入/覆盖文件",
    "close": "关闭/退出",
    "credential": "凭据/密码",
    "command": "执行命令/脚本",
    "install": "安装/卸载",
    "input": "文字输入",
    "coordinate_click": "未识别落点的坐标点击",
}

# Keep the historical field name for UI compatibility. These categories are
# NEVER eligible for a standing grant, including values in an old profile.
GRANT_EXCLUDED_BY_DEFAULT = ("payment", "credential")
GRANTABLE_CATEGORIES = tuple(c for c in CATEGORY_LABELS if c not in ('input', *GRANT_EXCLUDED_BY_DEFAULT))

_INSTRUCTION_PATTERNS: dict[str, list[str]] = {
    "send": ["发送", "发出", "提交", "发布", "发邮件", "回帖", "回复邮件", "send", "submit", "publish", "post message"],
    "delete": ["删除", "删掉", "移除", "清空", "格式化", "抹掉", "delete", "remove", "erase", "format disk"],
    "payment": ["支付", "付款", "购买", "下单", "转账", "充值", "结账", "确认订单", "pay", "purchase", "buy now", "checkout", "transfer money"],
    "save_write": ["保存", "覆盖", "另存", "写入文件", "改文件", "修改文件", "save file", "overwrite", "save as"],
    "close": ["关闭窗口", "关掉窗口", "关闭程序", "退出程序", "退出应用", "退出窗口", "关闭应用", "close window", "quit app", "exit app"],
    "credential": ["密码", "凭据", "密钥", "口令", "验证码", "password", "passphrase", "api key", "secret key", "token"],
    "command": ["运行命令", "执行命令", "命令行", "终端里", "运行脚本", "powershell", "cmd.exe", "run command", "execute command"],
    "install": ["安装程序", "卸载", "安装软件", "uninstall", "install program"],
}

# Explicit target after a close verb (关闭微信窗口 / 关掉当前这个窗口 /
# 退出记事本).  Bare 关闭/关掉/退出 with no object is handled separately as
# ambiguous and is never eligible for silent auto-execution, even with grants.
_EXPLICIT_CLOSE_RE = re.compile(
    r"(?:关闭|关掉|关了|退出|结束|close|quit|exit)\s*(?:掉)?"
    r"(?:当前|现在|这个|那个|整个|所有|正在用的|我的|的)*?"
    r"(?:窗口|程序|应用|软件|微信|浏览器|记事本|画图|计算器|资源管理器|"
    r"终端|命令提示符|进程|界面|页面)"
)
_EXPLICIT_CLOSE_OBJ_FIRST_RE = re.compile(
    r"(?:窗口|程序|应用|软件|微信|浏览器|记事本|画图|计算器|资源管理器|"
    r"终端|命令提示符|进程|界面|页面)(?:给|都)?\s*(?:关闭|关掉|关了|退出|结束)"
)

# A risky control is sufficient, even when the instruction itself is neutral.
_CONTROL_PATTERNS: dict[str, list[str]] = {
    "send": _INSTRUCTION_PATTERNS["send"],
    "delete": [*_INSTRUCTION_PATTERNS["delete"], "clear all"],
    "payment": [*_INSTRUCTION_PATTERNS["payment"], "transfer"],
    "save_write": ["保存", "另存", "覆盖", "save", "overwrite"],
    "close": ["关闭", "退出", "结束", "close", "exit", "quit"],
    "install": ["安装", "卸载", "install", "uninstall"],
    "credential": [*_INSTRUCTION_PATTERNS["credential"], "passwd", "passcode", "api_key", "apikey"],
    "command": _INSTRUCTION_PATTERNS["command"],
}

_SIDE_EFFECT = {"click", "press", "settext", "type", "hotkey", "key", "open", "open_url", "scroll", 'wechat_entry','browser_tab_close','product_batch',
                "window_close", "drag", "window_transform", "app_launch", "page_export", "wechat_session", "wechat_window", "browser_review"}


def needs_pointer(actions: list[dict[str, Any]]) -> bool:
    """Only these actions can move the shared cursor. A plain wheel does not."""
    return any(a.get('action') in ('click','drag','move') or
               (a.get('action') == 'scroll' and a.get('x') is not None) for a in actions)


def pointer_mode(cfg) -> str:
    """Explicit profile choice only. Neither model output nor grants opt in."""
    mode = ((cfg or {}).get('safety') or {}).get('pointer_mode')
    return mode if mode in ('physical','physical_direct') else 'independent'


def direct(cfg) -> bool:
    return pointer_mode(cfg) == 'physical_direct'


def independent(cfg) -> bool:
    return pointer_mode(cfg) == 'independent'


def display_only(actions) -> bool:
    return any(a.get('action') == 'move' for a in actions) and all(
        a.get('action') in ('move', 'wait', 'done') for a in actions)


@dataclass
class GateDecision:
    requires_confirmation: bool = False
    categories: list[str] = field(default_factory=list)
    reasons: list[str] = field(default_factory=list)
    blocked: bool = False
    block_reason: str = ""
    block_code: str = ""
    pointer: bool = False
    direct: bool = False
    independent: bool = False
    once: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "requires_confirmation": self.requires_confirmation,
            "categories": list(self.categories),
            "reasons": list(self.reasons),
            "blocked": self.blocked,
            "block_reason": self.block_reason,
            "block_code": self.block_code,
            "pointer": self.pointer,
            "direct": self.direct,
            "independent": self.independent,
            "once": self.once,
        }


def _clean_text(text: Any) -> str:
    """NFKC + drop Unicode format chars (zero-width etc.) so 删\\u200b除 == 删除."""
    s = unicodedata.normalize("NFKC", str(text or ""))
    return "".join(ch for ch in s if unicodedata.category(ch) not in ("Cf", "Cc"))


def _matches(text: str, words: list[str]) -> bool:
    low = _clean_text(text).lower()
    return any(w.lower() in low for w in words)


def _named_control(label: str) -> bool:
    # The trusted UIA format is Type「Name」. Type alone (notably Pane「」),
    # whitespace/format characters and a failed type lookup are not an identity.
    kind, sep, tail = _clean_text(label).strip().partition("「")
    if not sep or not tail.endswith("」"):
        return False
    kind, name = kind.strip().lower(), tail[:-1].strip().lower()
    unknown = ("", "unknown", "未知", "控件", "元素", "未命名")
    return kind not in (*unknown, 'window', 'document') and name not in unknown and name != kind


def permission_control(text) -> bool:
    text = _clean_text(text).lower()
    return bool(re.search(r'允许|同意授权|授权访问|授予权限|授权登录',re.sub(r'\s+', '', text))
                or re.search(r'(?<![a-z])allow(?![a-z])',text))


def _control_risks(text: str) -> list[str]:
    low = _clean_text(text).lower()
    return [cat for cat, words in _CONTROL_PATTERNS.items() if any(word in low for word in words)]


def annotate_uia_target(action: dict[str, Any], info: dict[str, Any] | None, *, endpoint: bool = False) -> None:
    """Replace (never supplement) a coordinate's metadata with our own UIA evidence."""
    label_key = "to_label" if endpoint else "target_label"
    password_key = "to_target_is_password" if endpoint else "target_is_password"
    risks_key = label_key + "_risks"
    action[label_key] = ""
    action.pop(password_key, None)
    action.pop(risks_key, None)
    if not isinstance(info, dict) or not info:
        return
    if info.get("isPassword"):
        action[password_key] = True
    kind = info.get("controlType")
    name = info.get("name")
    kind = kind if isinstance(kind, str) else "Unknown"
    name = name if isinstance(name, str) else ""
    action[label_key] = f"{kind}「{name[:60]}」"
    # Don't persist long names, automation IDs or values. A risk after the
    # display cutoff or in an ID must still require its own category grant.
    aid = str(info.get("automationId") or "")
    risks = _control_risks(f"{name} {aid}") if len(name) > 60 or aid else []
    if permission_control(name) or permission_control(aid):
        risks.append('manual_permission')
    if risks:
        action[risks_key] = risks


def _hotkey_category(keys: str):
    aliases = {'control':'ctrl', 'windows':'win', 'super':'win', 'cmd':'win', 'option':'alt',
               'del':'delete', 'escape':'esc', 'return':'enter'}
    parts = [aliases.get(p, p) for p in re.sub(r'\s+', '', str(keys or '').lower()).split('+') if p]
    if not parts:
        return ''
    key, mods = parts[-1], set(parts[:-1])
    if key == 'enter':
        return "send"
    if (key == 'delete' and {'ctrl','alt'} <= mods or key in ('r','x') and 'win' in mods or
            key == 'esc' and {'ctrl','shift'} <= mods or key == ';' and 'ctrl' in mods):
        return 'command'
    if key in ('delete', 'backspace'):
        return "delete"
    if (key == 'f4' and mods & {'alt', 'ctrl'} or key in ('w','q') and 'ctrl' in mods):
        return "close"
    if key == 's' and 'ctrl' in mods:
        return "save_write"
    return ""


def _normalise_text(text: str) -> str:
    # 指令里的引号内容属于数据，不是意图。去掉成对引号片段后再做关键词判断，
    # 否则 "输入文字 请勿发送" 会被误判为“发送”。
    t = _clean_text(text)
    t = re.sub(r"「[^」]*」|\"[^\"]*\"|'[^']*'|“[^”]*”|‘[^’]*’", " ", t)
    return t


def classify(instruction: str, actions: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Return (categories, reasons) for an already validated action batch."""
    cats: list[str] = []
    reasons: list[str] = []

    def add(cat: str, why: str):
        if cat and cat not in cats:
            cats.append(cat)
        if why and why not in reasons:
            reasons.append(why)

    intent_text = _normalise_text(instruction)
    for cat, words in _INSTRUCTION_PATTERNS.items():
        if _matches(intent_text, words):
            add(cat, f"指令含高风险意图：{CATEGORY_LABELS.get(cat, cat)}")
    if _EXPLICIT_CLOSE_RE.search(intent_text):
        add("close", "指令含明确关闭窗口/程序意图")
    if _EXPLICIT_CLOSE_OBJ_FIRST_RE.search(intent_text):
        add("close", "指令含明确关闭窗口/程序意图")

    for a in actions or []:
        name = str(a.get("action") or "")
        if name in ("press", "click", "drag"):
            # Evaluate both ends independently: a missing start must not hide
            # a sensitive destination (or vice versa) behind a coordinate grant.
            targets = (("target_label", "拖拽起点"), ("to_label", "拖拽终点")) if name == "drag" else (
                ("target_label", "点击目标"),)
            for key, point in targets:
                lab = str(a.get(key) or "")
                # Only the local shape planner can attach a Win32-verified
                # canvas HWND. Model JSON validation strips all such metadata.
                verified_canvas = name == "drag" and bool(a.get("_canvas_hwnd"))
                if name != "press" and not verified_canvas and not _named_control(lab):
                    add("coordinate_click", f"{point}没有可核对的 UIA 控件名")
                extra = a.get(key + "_risks") or ()
                for cat in (*_control_risks(lab), *extra):
                    if cat in _CONTROL_PATTERNS:
                        add(cat, f"{point}控件属于{CATEGORY_LABELS[cat]}")
            if a.get("sensitive") or a.get("target_is_password") or a.get("to_target_is_password"):
                add("credential", "点击或拖拽涉及密码框")
        elif name == "settext":
            if (a.get('sensitive') or a.get('target_is_password') or
                    'credential' in (a.get('target_label_risks') or ()) or
                    'credential' in _control_risks(a.get('target_label') or '')):
                add("credential", "目标是密码框（不读取其值，但写入必须确认）")
        elif name == "type":
            if a.get("sensitive"):
                add("credential", "输入发生在密码框")
        if name in ("type", "settext"):
            t = str(a.get("text") or "")
            # 换行/回车/控制字符可能触发发送、提交或执行命令（Freefall LINE_BREAKS 原则）。
            if re.search(r"[\r\n\x0b\x0c\x1c-\x1e\x85\u2028\u2029]", t) or any(ord(ch) < 32 and ch != "\t" for ch in t):
                add("send", f"{name} 文本含换行/控制字符，可能触发发送、提交或执行")
        elif name in ("hotkey", "key"):
            keys = str(a.get("keys") or "")
            kk = re.sub(r"\s+", "", keys.lower()).replace("control", "ctrl").replace("return", "enter")
            if kk == "enter" or kk.endswith("+enter"):
                # Enter 永远可能提交/发送（焦点可能在发送/删除确认按钮、终端里）；
                # 无论是否刚输入过文本，一律强制确认。
                add("send", f"按键 {keys} 可能触发发送/提交")
            else:
                cat = _hotkey_category(keys)
                if cat and cat != "send":
                    add(cat, f"快捷键 {keys} 属于{CATEGORY_LABELS.get(cat, cat)}")
        elif name == "open":
            app = str(a.get("app") or "")
            if app not in ("calc", "notepad", "charmap", "explorer", "mspaint"):
                add("command", f"打开非普通应用：{app}")
        elif name == 'product_batch':
            add('save_write', '联网读取已预览的公开商品详情，新建桌面表格，包含来源地址和采集结果')
        elif name == 'page_export':
            if a.get('format') == 'notepad_headings':
                add('save_write', '仅导出本页标题到桌面新文件，并用系统记事本打开')
            elif a.get('format') == 'products':
                add('save_write', '仅将当前页可核实的商品字段整理到桌面新表格，不访问其他页面')
            else:
                add('save_write', '仅将本页可读正文写入桌面新文件，不覆盖已有文件')
        elif name == 'app_launch' and not a.get('activate_only') and a.get('app') != 'mspaint':
            add('command', '从系统安装目录启动指定应用')
        elif name == 'browser_tab_close':
            add('close','只关闭已核对的当前浏览器标签页，不关闭最后一页')
        elif name == "window_close":
            # Draw/screenshot are pure display/local reads and stay low risk;
            # closing a target window still needs the close confirmation/grant.
            add("close", "将向非 DictaScript 窗口发送关闭请求")

    # typed text that looks like a secret is a credential action even without keyword.
    for a in actions or []:
        if a.get("action") in ("type", "settext"):
            t = str(a.get("text") or "")
            if is_secret(t):
                add("credential", "输入内容形态像凭据/密钥")
    return cats, reasons


def action_signature(a: dict[str, Any]) -> str:
    """Stable signature that never embeds typed text in clear."""
    name = str(a.get("action") or "")
    core: dict[str, Any] = {"a": name}
    for k in ("direction", "amount", "keys", "app", "url", "x", "y", "button", "clicks", "ms", "target"):
        if k in a:
            core[k] = a[k]
    if name == "drag":
        # The backend follows the ordered points when present. A single point
        # is the same drag as an explicit endpoint. Timing is not a new target.
        points = a.get("points") or [[a.get("x2", a.get("to_x")), a.get("y2", a.get("to_y"))]]
        core["x2"], core["y2"] = points[-1]
        core["points_sha256"] = hashlib.sha256(json.dumps(points, separators=(',', ':')).encode()).hexdigest()
    elif name == 'app_launch':
        core['activate_only'] = bool(a.get('activate_only'))
    elif name == 'page_export':
        core['format'] = a.get('format')
    elif name == 'browser_review':
        core['filter'] = a.get('filter')
    elif name == 'product_batch':
        core['limit'] = a.get('limit')
    elif name == 'wechat_session':
        core['session_name'] = a.get('name')
    elif name == 'wechat_window':
        core['operation'] = a.get('operation')
    elif name == "window_transform":
        core["title"] = str(a.get("title") or "").strip().lower()
        for k in ("dx", "dy", "dw", "dh"):
            core[k] = a.get(k, 0)
        for k in ("width", "height"):
            core[k] = a.get(k)
    if "text" in a:
        core["text_sha256"] = hashlib.sha256(str(a.get("text") or "").encode("utf-8")).hexdigest()
        core["text_len"] = len(str(a.get("text") or ""))
    # Snapshot references need a semantic label. A coordinate click/drag is
    # still the same physical operation if the UIA name changes between probes.
    if name in ("press", "settext") and a.get("target_label"):
        core["label"] = a["target_label"]
    return hashlib.sha256(json.dumps(core, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:24]


def batch_signature(actions: list[dict[str, Any]]) -> str:
    return hashlib.sha256("|".join(action_signature(a) for a in actions or []).encode()).hexdigest()[:24]


def assess(instruction: str, actions: list[dict[str, Any]], cfg: dict[str, Any] | None = None) -> GateDecision:
    """Assess risk + in-batch repetition. Does not look at cross-batch history."""
    safety = ((cfg or {}).get("safety") or {}) if isinstance(cfg, dict) else {}
    d = GateDecision()
    # A previous click grant is not the user's choice on a permission dialog.
    if any(a.get('action') in ('press','click','drag','settext') and any(
            permission_control(a.get(key)) or 'manual_permission' in (a.get(key+'_risks') or ())
            for key in ('target_label','to_label')) for a in actions):
        d.blocked, d.block_code = True, 'E_MANUAL_PERMISSION'
        d.block_reason = '这可能是权限请求。请你核对并手动选择，没有点击。'
        return d
    if any(a.get('action') in ('press', 'click', 'drag') and
           any(re.search(r'进入微信|登[录陆]微信|微信登[录陆]', re.sub(r'\s+', '', _clean_text(a.get(key))))
               for key in ('target_label', 'to_label')) for a in actions):
        d.blocked, d.block_code = True, 'E_WECHAT_ENTRY_REQUIRED'
        d.block_reason = '不能用通用点击操作微信登录按钮。请单独说“点击进入微信”。'
        return d
    d.independent = independent(cfg) and any(a.get('action') in ('click','move','drag','scroll') for a in actions)
    entry = any(a.get('action') == 'wechat_entry' for a in actions)
    if entry:
        # Only the literal local button command qualifies for direct mode.
        # This is not a grant for credential fields or generic coordinate clicks.
        import wechat_entry
        if (actions != [{'action':'wechat_entry'}] or not wechat_entry.requested(instruction)
                or not wechat_entry.enabled(cfg or {})):
            d.blocked, d.block_code = True, 'E_WECHAT_ENTRY_DISABLED'
            d.block_reason = '只有在系统鼠标直接使用模式下，才能单独下达“进入微信”指令。'
            return d
    d.pointer = entry or (not independent(cfg) and needs_pointer(actions)) or (
        direct(cfg) and any(a.get('action') == 'wechat_session' for a in actions))
    d.direct = d.pointer and direct(cfg)
    d.once = (d.pointer and not d.direct) or any(a.get('action') in ('page_export','product_batch') for a in actions)
    if any(a.get('action') == 'product_batch' for a in actions):
        import product_batch
        if (len(actions)!=1 or product_batch.parse_command(instruction)!=actions[0]
                or not product_batch.enabled(cfg) or not product_batch._valid(actions[0])):
            d.blocked,d.block_code=True,'E_BATCH_SCOPE'
            d.block_reason='批量采集需要明确指定当前页商品、数量范围和桌面表格，不支持混合其他操作。'
            return d
    if d.independent and display_only(actions):
        # Positioning the assistant marker has no target side effect, even
        # for phrases such as “移动到删除按钮” (do not press that button).
        return d
    if d.independent and any(a.get('action') in ('hotkey','key','type','open','open_url','window_close',
                                                  'window_transform','app_launch','page_export','wechat_window','wechat_session') or
                             a.get('method') == 'focus' for a in actions):
        d.blocked, d.block_code = True, 'E_POINTER_MIXED_INPUT'
        d.block_reason = '为避免操作到你正在用的窗口，不能把独立指针与前台按键、打字或切换窗口混用。请分开下达指令。'
        return d
    if (d.pointer or any(a.get('action') in ('click','drag') for a in actions)) and (safety.get('block_pointer') or re.search(
            r'(?:别|不要|不准|不许|不能|不用|禁止)(?:再|去|给我|使用|用|抢|动|移动|控制|接管|碰|操作|挪动|我的|系统|\s)*鼠标|(?:只用|仅用)(?:按键|键盘)',
            _normalise_text(instruction))):
        d.blocked = True
        d.block_code = 'E_POINTER_BLOCKED'
        d.block_reason = '坐标点击和拖动已被禁止。可以使用独立指针定位，或直接说要操作的控件名称。'
        return d
    # An object-less "关闭/关掉/退出" is ambiguous.  Permanent grants for
    # close/coordinate clicks must never turn it into "guess and close the
    # currently visible window" (real report: it closed WeChat after a failed
    # send).  Force a clarification turn before any model action can execute.
    if voice_guard.is_ambiguous_close_instruction(instruction):
        d.categories = ["close"]
        d.reasons = ["关闭对象不明确，不能自动猜测要关闭哪个窗口"]
        d.requires_confirmation = True
        d.blocked = True
        d.block_code = "E_CLARIFY_CLOSE"
        d.block_reason = (
            "关闭对象不明确：要关闭哪个窗口或对象？请说明名称（例如“关闭微信窗口”）；"
            "已停止，没有关闭任何窗口。"
        )
        return d
    cats, reasons = classify(instruction, actions)
    # Only the local, whole-utterance parser can grant this fast path. No
    # paths, arbitrary programs, extra steps, or model-provided arguments.
    if (safety.get('execution_style') == 'fluid' and len(actions) == 1
            and actions[0].get('action') == 'app_launch' and cats == ['command']
            and not classify(instruction, [])[0]):
        import app_launch
        if app_launch.parse_command(instruction) == actions[0]:
            cats, reasons = [], []
    d.categories = cats
    d.reasons = reasons
    if any(c in GRANT_EXCLUDED_BY_DEFAULT for c in cats):
        d.once = True
        d.reasons.append('支付和凭据操作必须每次核对，不能使用永久授权。')
    if d.direct:
        # Direct use is not a wildcard grant for a sensitive control or a
        # sequence of mouse + keyboard actions. Coordinate grants from the
        # settings panel apply only to ordinary unidentified click targets.
        primary = [a for a in actions if a.get('action') not in ('wait','done','move')]
        mixed = len(primary)>1 or any(a.get('action') not in
                  ('click','scroll','drag','wechat_session','wechat_entry') for a in primary)
        sensitive = any(c not in ('coordinate_click','input') for c in cats)
        if mixed or sensitive:
            d.once = True
            if mixed:
                d.reasons.append('请核对这组操作及先后顺序。')
    if d.independent and any(c != 'input' for c in cats):
        # A previous grant to use coordinates does not authorize a different
        # program, an unknown target, or a sensitive action in the background.
        d.once = True
    # "input" is not high risk by itself (normal text entry stays fast);
    # every other detected category requires an explicit confirmation.
    d.requires_confirmation = d.once or any(c != "input" for c in cats)
    if d.pointer and not d.direct:
        d.reasons.append('本批需要移动系统鼠标，只能单次授权；移动、按键或滚轮会中止。')

    try:
        threshold = max(2, int(safety.get("repeat_threshold") or 3))
    except Exception:
        threshold = 3
    counts: dict[str, int] = {}
    for a in actions or []:
        if a.get("action") not in _SIDE_EFFECT:
            continue
        sig = action_signature(a)
        counts[sig] = counts.get(sig, 0) + 1
        if counts[sig] >= threshold:
            d.blocked = True
            d.block_code = "E_REPEAT_LOOP"
            d.block_reason = f"同一动作在本批内累计出现 {counts[sig]} 次（阈值 {threshold}），疑似循环/连点，已停止"
            break
    return d


def permanent_grant_state(cfg: dict[str, Any] | None) -> dict[str, Any]:
    """Return the explicit per-user grant config (never enabled by default)."""
    safety = (cfg or {}).get("safety") if isinstance(cfg, dict) else {}
    safety = safety if isinstance(safety, dict) else {}
    cats: list[str] = []
    raw = safety.get("permanent_grant_categories")
    if isinstance(raw, list):
        for c in raw:
            c = str(c or "")
            if c in GRANTABLE_CATEGORIES and c not in cats:
                cats.append(c)
    return {"enabled": safety.get("permanent_grant_enabled") is True,
            "categories": sorted(cats),
            "excluded_by_default": list(GRANT_EXCLUDED_BY_DEFAULT),
            "grantable": list(GRANTABLE_CATEGORIES)}


def permanent_grant_allows(cfg: dict[str, Any] | None, categories: list[str] | None) -> bool:
    """True only if master switch on + every high-risk category in this plan is granted."""
    st = permanent_grant_state(cfg)
    if not st["enabled"]:
        return False
    needed = {str(c) for c in (categories or []) if c and c != "input"}
    if not needed or needed.intersection(GRANT_EXCLUDED_BY_DEFAULT):
        return False
    return needed <= set(st["categories"])


def session_repeat_blocked(history: list[tuple[float, str]], batch_sig: str, cfg: dict[str, Any] | None = None,
                           now: float | None = None) -> tuple[bool, str]:
    """Cross-batch loop guard. history = [(timestamp, batch_signature), ...]. Pure."""
    safety = ((cfg or {}).get("safety") or {}) if isinstance(cfg, dict) else {}
    try:
        max_same = max(1, int(safety.get("max_repeat_batches") or 2))
        window = max(1.0, float(safety.get("repeat_window_sec") or 60))
    except Exception:
        max_same, window = 2, 60.0
    t = time.time() if now is None else now
    recent = [sig for ts, sig in history if t - ts <= window and sig == batch_sig]
    if len(recent) >= max_same:
        return True, f"同一批动作在 {int(window)} 秒内已执行 {len(recent)} 次（上限 {max_same}），疑似重复提交/循环，已停止；请稍后人工确认再操作"
    return False, ""


def prune_history(history: list[tuple[float, str]], window_sec: float = 300.0, now: float | None = None) -> list[tuple[float, str]]:
    t = time.time() if now is None else now
    return [(ts, sig) for ts, sig in history if t - ts <= max(window_sec, 1.0)]
