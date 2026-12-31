# -*- coding: utf-8 -*-
"""Local zero-model guards for voice transcripts (r23).

This module is deliberately dependency-free so it can run before routing and
before any model/vision call:
* ignore pure fillers and obvious dangling fragments from nearby conversation;
* block an unintended Enter/send action when the user did not ask to send;
* strip leading interjections for deterministic local routes.
"""
from __future__ import annotations

import re
import unicodedata
from typing import Any

_FILLER_RE = re.compile(r"^(?:嗯+|嗯哼|呃+|额+|啊+|哦+|噢+|唔+|哎+|唉+|呀+|哈+|哈哈|嘿嘿|呵+|嗨+|喂+|诶+|唉|呢|吧|吗|的|ok|okay)$", re.I)

# Tokens that may make up a content-free fragment. Sorted longest first for a
# tiny dynamic-programming segmentation (so 嗯现在你 etc. can be recognised).
_FRAGMENT_TOKENS = sorted({
    "嗯嗯", "嗯哼", "嗯", "呃", "额", "啊", "哦哦", "哦", "噢", "喔", "唔", "哎", "唉", "呀",
    "哈", "哈哈", "嘿嘿", "呵", "嗨", "喂", "诶", "呢", "吧", "吗", "的",
    "那个", "这个", "就是", "然后", "所以", "但是", "可是", "还有", "我", "你", "他", "她",
    "它", "我们", "你们", "他们", "现在", "刚刚", "刚才", "也不知道", "不知道", "知道",
    "能不能", "可不可以", "可以", "行", "好的", "好", "好吧", "行吧", "算了", "没事",
    "没什么", "没什么事", "请你", "请", "麻烦", "麻烦你", "帮我", "帮我一下", "可不可以现在",
    "能不能现在", "你现在", "嗯现在你", "嗯你现在", "呃你现在呃", "然后呢", "对吧",
    "是不是", "那个啥", "啥", "一下", "就", "都", "也", "还", "在", "有", "没有", "是", "不",
    "发一句", "发一条", "发个", "发一下", "发消息", "发给他", "发给她",
    "发", "你发", "我说",
}, key=len, reverse=True)


def clean_text(text: str) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip()).strip("。.!！?？,，、;；:： ")


def strip_leading_fillers(text: str) -> str:
    """Remove only leading interjections (嗯/呃/啊…), never semantic words."""
    s = str(text or "").lstrip()
    pat = re.compile(r"^(?:嗯+|嗯哼|呃+|额+|啊+|哦+|噢+|唔+|哎+|唉+|诶+|喂+|那个|然后|就是)[\s，,。.!！?？、]*", re.I)
    changed = True
    while changed and s:
        changed = False
        m = pat.match(s)
        if m and m.end() > 0:
            s = s[m.end():].lstrip()
            changed = True
    return s


def _segmentable_fragment(s: str) -> bool:
    n = len(s)
    if n == 0:
        return True
    dp = [False] * (n + 1)
    dp[0] = True
    for i in range(n):
        if not dp[i]:
            continue
        for tok in _FRAGMENT_TOKENS:
            if s.startswith(tok, i):
                dp[i + len(tok)] = True
    return dp[n]


def is_ignorable_fragment(text: str) -> bool:
    """True for pure fillers / content-free fragments (safe conservative list)."""
    s = clean_text(text)
    s = re.sub(r"[\s，,。.!！?？、;；:：…~～]+", "", s).lower()
    if not s:
        return True
    # Explicit bare send commands are real commands, not noise (and must reach
    # route_fast's local "send" key-enter route with the send safety gate).
    if re.fullmatch(r"(?:发送|发出去|提交)(?:一下|吧|啊|呀)?", s):
        return False
    if _FILLER_RE.fullmatch(s):
        return True
    if len(s) <= 16 and _segmentable_fragment(s):
        return True
    # "我也不知道" etc. may contain a few extra neutral words but no action verb.
    if len(s) <= 10 and not re.search(
            r"打开|关闭|关掉|关|点|按|输|写|发|搜|查|滚|滑|切|移|拖|删|存|播放|暂停|截|画|擦|清|提醒|调|静音|返回|前进|刷新|启动|运行|最大|最小|音量|复制|粘贴|撤销|保存",
            s):
        # A bare "好的/行" is not a command either; do not execute anything.
        if _segmentable_fragment(s):
            return True
    return False


def ignore_say(text: str) -> str:
    s = clean_text(text)
    if s in ("好", "好的", "好吧", "行", "行吧"):
        return "好的，但没有听到具体要做什么（未执行任何动作）"
    return "已忽略语气词/环境闲聊片段（未执行任何动作）"


_SEND_INTENT_RE = re.compile(
    r"发送|发出去|发出来|发过去|发给|发给他|发给她|发到|发一句|发消息|发个消息|发条消息|"
    r"发信息|发条信息|发微信|发短信|提交|在群里说|在群里发|"
    r"回车|按enter|"
    r"问一下|问一问|问下|帮我问|帮忙问|替我问候|"
    r"告诉(?:他|她|他们|她们|对方|群|老板|同事|朋友)|"
    r"回复(?:他|她|他们|她们|对方)|回(?:他|她)一?下?|"
    r"通知(?:他|她|他们|她们|对方)|跟.{1,12}(?:说|讲)"
)
_NEGATED_SEND_RE = re.compile(
    r"(?:不要|别|不用|不许|不准|不能|不可|禁止|勿|取消|不)(?:再|先|给我|帮我|直接|马上|立刻|自动|去|按|点击|点|下|一下|这个|那个|\s|,){0,8}"
    r"(?:发|提交|回车|enter|return|问一下|告诉[他她]|回复[他她])", re.I
)
_VAGUE_SEND_RE = re.compile(r"^(?:发一句|发一条|发个|发一下|发消息|发给他|发给她|发)(?:吧|啊|呀|呢|一下)?$")
_QUOTED = re.compile(r'''「[^」]*」|『[^』]*』|“[^”]*”|‘[^’]*’|"[^"]*"|'[^']*'|`[^`]*`''')
_EXPLICIT_ENTER = re.compile(r'(?:按(?:一下|下)?|press)?(?:(?:ctrl|alt|shift|control)\+)*(?:enter|return)(?:键)?', re.I)
_SEND_FAILURE_DISCUSSION_RE = re.compile(
    r"发不出去|发不出|发不了|没发出去|没发送|发送失败|发错了|"
    r"为什么.{0,12}(?:发送|发出去)|怎么.{0,12}(?:发送|发出去)|"
    r"不会.{0,12}(?:发送|发出去).{0,6}吧"
)

# A bare close verb with no object is an instruction to close *something*,
# not permission to pick whichever window happens to be in the screenshot.
# Accept ordinary politeness prefixes/suffixes around that bare verb only;
# explicit targets such as 微信窗口/当前窗口/记事本 are deliberately excluded.
_AMBIGUOUS_CLOSE_PREFIXES = tuple(sorted({
    "麻烦你", "可不可以", "能不能", "现在请你", "帮我一下", "请你", "现在", "帮我", "帮忙",
    "麻烦", "给我", "直接", "立刻", "立即", "马上", "赶紧", "然后", "接着", "那就", "那么",
    "可以", "请", "你", "我", "先", "再", "就", "那", "嗯", "哦", "好的", "好",
    "我想", "我要",
}, key=len, reverse=True))
_AMBIGUOUS_CLOSE_TAILS = tuple(sorted({
    "谢谢", "好吗", "可以吗", "行吗", "就行", "就好", "就可以", "一下", "吧", "啊", "呀",
    "呢", "嘛", "了",
}, key=len, reverse=True))
_AMBIGUOUS_CLOSE_VERBS = {"关闭", "关掉", "关了", "关一下", "关", "退出", "结束"}


def is_ambiguous_close_instruction(text: str) -> bool:
    """True for a bare “关闭/关掉/退出” with no stated target/context.

    Used both by the local router (ask a clarifying question without a
    screenshot/model/action) and by the safety gate as defence in depth.
    """
    s = unicodedata.normalize("NFKC", str(text or "")).lower()
    s = re.sub(r"[\s，,。.!！?？、;；:：…~～\"'“”‘’]+", "", s)
    changed = True
    while changed and s:
        changed = False
        for tok in _AMBIGUOUS_CLOSE_PREFIXES:
            if s.startswith(tok) and len(s) > len(tok):
                s = s[len(tok):]
                changed = True
                break
    changed = True
    while changed and s:
        changed = False
        for tok in _AMBIGUOUS_CLOSE_TAILS:
            if s.endswith(tok) and len(s) > len(tok):
                s = s[:-len(tok)]
                changed = True
                break
    if s in _AMBIGUOUS_CLOSE_VERBS:
        return True
    # Pronoun-only targets (“把它关掉/把这个关了”) are ambiguous too.
    return bool(re.fullmatch(r"(?:把|将)(?:它|这个|那个)(?:关闭|关掉|关了|关一下|关)", s))


def has_explicit_send_intent(text: str) -> bool:
    # Quoted dictation and labels are data, not permission. Preserve the
    # surrounding request (e.g. 输入“你好”然后发送); do not join split words.
    raw = unicodedata.normalize('NFKC', str(text or '')).strip()
    s = clean_text(_QUOTED.sub(' ', raw)).casefold()
    if not s or re.search(r'^(?:请问)?(?:如何|是否|要不要|什么是)|(?:发送|提交|回车)(?:吗|了没|了吗|是什么意思)$', s):
        return False
    if re.search(r'(?:输入|键入|打字|写下|粘贴|搜索|翻译|复制)(?:文字|内容)?\s*:?\s*(?:发送|提交|回车|enter|return)', s):
        return False
    if _SEND_FAILURE_DISCUSSION_RE.search(s):
        return False
    if _NEGATED_SEND_RE.search(s):
        return False
    if _VAGUE_SEND_RE.fullmatch(s):
        return False
    return bool(_SEND_INTENT_RE.search(s) or _EXPLICIT_ENTER.fullmatch(s.replace(' ', '')))


def _is_send_action(a: dict[str, Any]) -> bool:
    name = str((a or {}).get("action") or "")
    if name in ('key', 'hotkey'):
        keys = str(a.get('keys') or '').lower().split('+')
        if keys[-1].strip() in ('enter', 'return'):
            return True
    label = str((a or {}).get("target_label") or "")
    if not label:
        label = str((a or {}).get("name") or "")
    # settext is ALWAYS text entry: chat input boxes are often named 发送消息.
    # Only click/press/hotkey actions that land on a send-like button are send
    # triggers (the user's typed text must never be dropped by the guard).
    if name in ('click', 'press', 'hotkey'):
        normalized = unicodedata.normalize('NFKC', label)
        compact = ''.join(ch for ch in normalized if not ch.isspace() and unicodedata.category(ch) not in ('Cf', 'Cc'))
        if 'send' in (a.get('target_label_risks') or ()) or re.search(r'发送|提交|发布|send|submit|publish', compact, re.I):
            return True
    return False


def truncate_unintended_send(instruction: str, actions: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], str]:
    """Drop a trailing send trigger when the user did not clearly ask to send.

    Returns (new_actions, note). The text-entry actions before it remain intact;
    no action is executed by this function itself.
    """
    actions = list(actions or [])
    if not actions or has_explicit_send_intent(instruction):
        return actions, ""
    # Only guard when a send-trigger action exists (Enter or a button labelled
    # 发送/提交). Never alter unrelated action plans.
    if not any(_is_send_action(a) for a in actions):
        return actions, ""
    # Sending is not merely a trailing action: wait/done/ask can follow Enter,
    # and a send button can sit before further harmless actions. With no
    # explicit send intent, remove every send trigger, not just the last item.
    kept = [a for a in actions if not _is_send_action(a)]
    note = "已移除未明确要求的发送动作，未自动发送（说“发送”我再发）"
    return kept, note


_HOTWORD_SEPARATORS = "-_—–－‐‑‒―−·•・.。"


def _ascii_hotword_re(term: str) -> re.Pattern[str] | None:
    chars = [c for c in str(term or "") if not c.isspace()]
    if len(chars) < 2 or not all(c.isascii() and c.isalnum() for c in chars):
        return None
    body = r"\s*".join(re.escape(c) for c in chars)
    return re.compile(r"(?<![A-Za-z0-9])" + body + r"(?![A-Za-z0-9])", re.I)


def _hotword_re(term: str) -> re.Pattern[str] | None:
    """ASCII terms keep exact boundaries; CJK/punctuated names tolerate separators.

    A hotword like 示例-工作群 should repair ASR variants 示例工作群 / 示例 工作群 /
    示例—工作群 without touching unrelated names (the configured term is the
    only target and the replacement is the exact canonical spelling).
    """
    raw = str(term or "").strip()
    ascii_pat = _ascii_hotword_re(raw)
    if ascii_pat is not None:
        return ascii_pat
    chars = [c for c in raw if not c.isspace()]
    if len(chars) < 2:
        return None
    if any(c in _HOTWORD_SEPARATORS or c.isspace() for c in raw):
        seq = [c for c in raw if not c.isspace() and c not in _HOTWORD_SEPARATORS]
        if len(seq) < 2:
            return None
        gap = r"[\s" + re.escape(_HOTWORD_SEPARATORS) + r"]*"
        return re.compile(gap.join(re.escape(c) for c in seq), re.I)
    if not all(c.isascii() and c.isalnum() for c in chars):
        body = r"\s*".join(re.escape(c) for c in chars)
        return re.compile(body, re.I)
    return None


def _correction_pairs(raw: Any) -> list[tuple[str, str]]:
    """Accept {"old":"new"}, [{"from":"old","to":"new"}], or "old=new" lines."""
    out: list[tuple[str, str]] = []
    if isinstance(raw, dict):
        for k, v in raw.items():
            if str(k or "").strip() and str(v or "").strip():
                out.append((str(k), str(v)))
    elif isinstance(raw, (list, tuple)):
        for it in raw:
            if isinstance(it, dict):
                k = it.get("from", it.get("old", it.get("a", "")))
                v = it.get("to", it.get("new", it.get("b", "")))
                if str(k or "").strip() and str(v or "").strip():
                    out.append((str(k), str(v)))
            elif isinstance(it, str) and "=" in it:
                k, v = it.split("=", 1)
                if k.strip() and v.strip():
                    out.append((k.strip(), v.strip()))
    return [(k[:80], v[:80]) for k, v in out if k != v]


def apply_asr_postprocess(text: str, voice_cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Apply user hotword normalisation + explicit user correction table.

    Defaults are empty: this never rewrites a word unless the user put it in
    hotwords/asr_corrections. English hotwords like FDE also normalise spaced
    forms "f d e" (zero model cost). Chinese hotwords tolerate dash/space
    variants (示例工作群 -> 示例-工作群). Exact Chinese substitutions are
    applied longest-first.
    """
    voice_cfg = voice_cfg or {}
    original = str(text or "").strip()
    s = original
    hot_hits = 0
    for term in sorted([str(x or "").strip() for x in (voice_cfg.get("hotwords") or []) if str(x or "").strip()],
                       key=len, reverse=True):
        pat = _hotword_re(term)
        if pat is None:
            continue
        s, n = pat.subn(lambda m: term, s)
        hot_hits += n
    # Replace only in the original transcript, never recursively in a prior
    # replacement. Cascading user corrections could otherwise change the
    # instruction or grow it exponentially in a few entries.
    corr_hits = 0
    table = dict(_correction_pairs(voice_cfg.get('asr_corrections'))[:200])
    if table:
        pattern = '|'.join(re.escape(word) for word in sorted(table, key=len, reverse=True))
        s, corr_hits = re.subn(pattern, lambda m: table[m[0]], s)
    s = re.sub(r"[ \t]+", " ", s).strip()
    return {"text": s, "hotword_hits": hot_hits, "correction_hits": corr_hits,
            "changed": s != original}
