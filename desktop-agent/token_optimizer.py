"""Token and observation-cost reduction utilities.

Covers: screen change detection + ROI crop, compact UIA summaries, TTL/LRU caches for
read-only verified observations, history compression, structured tool result summaries,
existing script matching and lightweight token estimation (always marked as estimates).
"""
from __future__ import annotations

import copy
from dataclasses import dataclass
import hashlib
import io
import json
import re
import threading
import time
from typing import Any


class CacheStore:
    """Thread-safe TTL + LRU cache. Only verified read results are stored by ToolRegistry."""

    def __init__(self, max_entries: int = 512, default_ttl: float = 2.0):
        self.max_entries = max(16, int(max_entries))
        self.default_ttl = float(default_ttl)
        self._lock = threading.RLock()
        self._items: dict[str, tuple[float, float, Any]] = {}  # key -> (expires_at, last_used, value)
        self.hits = 0
        self.misses = 0

    def get(self, key: str) -> Any | None:
        now = time.monotonic()
        with self._lock:
            item = self._items.get(key)
            if item is None:
                self.misses += 1
                return None
            exp, _used, val = item
            if now >= exp:
                self._items.pop(key, None)
                self.misses += 1
                return None
            self._items[key] = (exp, now, val)
            self.hits += 1
            return copy.deepcopy(val)

    def put(self, key: str, value: Any, *, ttl_sec: float | None = None) -> None:
        try:
            raw = json.dumps(value, ensure_ascii=False, default=str)
            if len(raw) > 4_000_000:  # never cache giant blobs
                return
        except Exception:
            return
        now = time.monotonic()
        ttl = max(0.05, float(ttl_sec if ttl_sec is not None else self.default_ttl))
        with self._lock:
            self._items[key] = (now + ttl, now, copy.deepcopy(value))
            if len(self._items) > self.max_entries:
                ordered = sorted(self._items.items(), key=lambda kv: kv[1][1])
                for k, _ in ordered[:len(self._items) - self.max_entries]:
                    self._items.pop(k, None)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()

    def stats(self) -> dict[str, int]:
        with self._lock:
            return {"entries": len(self._items), "hits": self.hits, "misses": self.misses}


@dataclass
class ScreenSnapshot:
    width: int
    height: int
    grid_w: int
    grid_h: int
    tiles: list[float]
    region: tuple[int, int, int, int]
    taken_at: float
    thumb_png_bytes: bytes | None = None


class ScreenChangeTracker:
    """Tile-grid screen change detector. Pure local CPU work; zero model calls."""

    def __init__(self, grid: int = 16, max_thumb_edge: int = 640):
        self.grid = max(4, min(32, int(grid)))
        self.max_thumb_edge = int(max_thumb_edge)
        self._last: ScreenSnapshot | None = None
        self._lock = threading.Lock()

    def grab(self, region: tuple[int, int, int, int] | None = None):
        from PIL import ImageGrab
        return ImageGrab.grab(bbox=region)

    def capture(self, image=None, region: tuple[int, int, int, int] | None = None) -> ScreenSnapshot:
        from PIL import Image
        if image is None:
            image = self.grab(region)
        elif image.mode != "RGB":
            image = image.convert("RGB")
        x0, y0 = (region[0], region[1]) if region else (0, 0)
        w, h = image.size
        gray = image.convert("L")
        scale = min(1.0, self.max_thumb_edge / max(w, h))
        tw, th = max(self.grid, int(w * scale)), max(self.grid, int(h * scale))
        small = gray.resize((tw, th))
        gw = min(self.grid, tw)
        gh = min(self.grid, th)
        # Tile boundaries and the integer count behind each average are kept
        # identical to the original pure-Python loop. Sums are computed in C
        # (numpy reduceat / PIL histogram) instead of touching every pixel in
        # Python: ~37 ms -> ~1 ms on a 1920x1080 frame, same rounded tiles.
        tiles = self._tile_means(small, tw, th, gw, gh)
        return ScreenSnapshot(w, h, gw, gh, tiles, (x0, y0, x0 + w, y0 + h), time.time())

    @staticmethod
    def _tile_means(small, tw: int, th: int, gw: int, gh: int) -> list[float]:
        """Exact integer-average per tile (same order, boundaries and rounding)."""
        x_edges = [(gx * tw // gw, max(gx * tw // gw + 1, (gx + 1) * tw // gw)) for gx in range(gw)]
        y_edges = [(gy * th // gh, max(gy * th // gh + 1, (gy + 1) * th // gh)) for gy in range(gh)]
        try:
            import numpy as np
        except Exception:
            np = None
        if np is not None:
            arr = np.asarray(small, dtype=np.uint8)
            out: list[float] = []
            for gy in range(gh):
                y0, y1 = y_edges[gy]
                band = arr[y0:y1].astype(np.int64).sum(axis=0)
                for gx in range(gw):
                    x0, x1 = x_edges[gx]
                    total = int(band[x0:x1].sum())
                    out.append(round(total / max(1, (y1 - y0) * (x1 - x0)), 2))
            return out
        # Pure-PIL fallback (no numpy): histogram sum per tile, same arithmetic.
        from PIL import ImageStat
        out = []
        for y0, y1 in y_edges:
            for x0, x1 in x_edges:
                crop = small.crop((x0, y0, x1, y1))
                cnt = max(1, (y1 - y0) * (x1 - x0))
                total = int(ImageStat.Stat(crop).sum[0])
                out.append(round(total / cnt, 2))
        return out

    def compare(self, snap: ScreenSnapshot, threshold: float = 14.0) -> dict[str, Any]:
        with self._lock:
            prev = self._last
            self._last = snap
        if prev is None or prev.tiles == [] or len(prev.tiles) != len(snap.tiles):
            return {"first": True, "changed": True, "changed_ratio": 1.0, "changed_tiles": len(snap.tiles),
                    "total_tiles": len(snap.tiles), "roi": list(snap.region), "mean_tile_delta": 255.0 if prev is None else 0.0}
        diffs = [abs(a - b) for a, b in zip(prev.tiles, snap.tiles)]
        changed_idx = [i for i, d in enumerate(diffs) if d >= threshold]
        ratio = len(changed_idx) / max(1, len(diffs))
        roi = list(snap.region)
        if changed_idx:
            xs = [i % snap.grid_w for i in changed_idx]
            ys = [i // snap.grid_w for i in changed_idx]
            x0, y0, w, h = snap.region[0], snap.region[1], snap.width, snap.height
            left = x0 + min(xs) * w // snap.grid_w
            right = x0 + (max(xs) + 1) * w // snap.grid_w
            top = y0 + min(ys) * h // snap.grid_h
            bottom = y0 + (max(ys) + 1) * h // snap.grid_h
            roi = [left, top, right, bottom]
        mean_delta = round(sum(diffs) / max(1, len(diffs)), 2)
        return {"first": False, "changed": bool(changed_idx), "changed_ratio": round(ratio, 4),
                "changed_tiles": len(changed_idx), "total_tiles": len(snap.tiles), "roi": roi,
                "mean_tile_delta": mean_delta}


def crop_roi(image, roi: list[int] | tuple[int, int, int, int], *, base_x: int = 0, base_y: int = 0,
             pad: int = 24, max_edge: int = 800):
    """Crop a region of interest (screen coords relative to base_x/base_y) with margin."""
    x0, y0, x1, y1 = (int(v) for v in roi[:4])
    left = max(0, (x0 - base_x) - pad)
    top = max(0, (y0 - base_y) - pad)
    right = min(image.width, (x1 - base_x) + pad)
    bottom = min(image.height, (y1 - base_y) + pad)
    if right <= left or bottom <= top:
        return image.copy()
    cropped = image.crop((left, top, right, bottom))
    if max(cropped.size) > max_edge:
        cropped.thumbnail((max_edge, max_edge))
    return cropped


def image_jpeg_bytes(image, quality: int = 80) -> bytes:
    # Phase 5: optimize=True spends ~2x the encoder time for ~10-15% fewer
    # bytes. Decoded pixels are identical at the same quality, and the model
    # consumes the decoded image, so keep the quality and skip the extra pass.
    buf = io.BytesIO()
    image.save(buf, format="JPEG", quality=quality, optimize=False)
    return buf.getvalue()


def summarize_uia(elements: list[dict[str, Any]], *, max_nodes: int = 120, max_chars: int = 6500) -> str:
    """Compact, readable UI tree summary. Never includes password values."""
    lines: list[str] = []
    seen_names: dict[str, int] = {}
    for i, e in enumerate(elements or []):
        if len(lines) >= max_nodes or sum(len(x) for x in lines) > max_chars:
            break
        if not isinstance(e, dict):
            continue
        role = str(e.get("role") or e.get("controlType") or e.get("ct") or "").replace("Control", "")
        if role in ("Pane", "Group", "") and not (e.get("name") or e.get("text")):
            continue
        name = str(e.get("name") or e.get("text") or "").replace("\n", " ")[:60]
        ref = str(e.get("ref") or f"u{i+1}")
        flags = []
        if e.get("enabled") is False:
            flags.append("disabled")
        if e.get("is_password"):
            flags.append("password")
        extra = (" " + ",".join(flags)) if flags else ""
        label = f'"{name}"' if name else ""
        if name and not flags:
            seen_names[name] = seen_names.get(name, 0) + 1
            if seen_names[name] > 4:
                continue  # skip repetitive lists in prompt summary
        r = e.get("rect")
        pos = ""
        if isinstance(r, list) and len(r) == 4:
            pos = f"@{r[0]},{r[1]}"
        lines.append(f"#{ref} {role} {label}{pos}{extra}".strip())
    out = "\n".join(lines)
    return out[:max_chars]


def summarize_tool_data(data: Any, *, max_list: int = 12, max_chars: int = 3000) -> str:
    """Structured tool result summary for model prompts; never dumps 10,000 rows."""
    if data is None:
        return "{}"
    if isinstance(data, str):
        return data[:max_chars]
    if not isinstance(data, dict):
        s = json.dumps(data, ensure_ascii=False, default=str)
        return s[:max_chars]
    compact: dict[str, Any] = {}
    for k, v in data.items():
        if k in ("text", "value_preview") and isinstance(v, str):
            compact[k] = v[:600] + ("…" if len(v) > 600 else "")
        elif isinstance(v, list):
            compact[k] = f"[共 {len(v)} 项]"
            compact[f"{k}_sample"] = [summarize_scalar(x) for x in v[:max_list]]
            if len(v) > max_list:
                compact[f"{k}_last"] = summarize_scalar(v[-1])
        elif isinstance(v, dict):
            compact[k] = {kk: summarize_scalar(vv) for kk, vv in list(v.items())[:10]}
        else:
            compact[k] = summarize_scalar(v)
    s = json.dumps(compact, ensure_ascii=False, default=str)
    return s[:max_chars]


def summarize_scalar(v: Any, limit: int = 90):
    if isinstance(v, str):
        return v[:limit] + ("…" if len(v) > limit else "")
    if isinstance(v, dict):
        return {kk: summarize_scalar(vv, 40) for kk, vv in list(v.items())[:10]}
    if isinstance(v, list):
        return [summarize_scalar(x, 30) for x in v[:4]] + ([f"…+{len(v)-4}"] if len(v) > 4 else [])
    return v


def compress_step_history(steps: list[dict[str, Any]], *, keep_recent: int = 4, max_chars: int = 3500) -> str:
    """Compress older tool history into aggregates, keeping the last few steps concrete."""
    if not steps:
        return "（尚无执行历史）"
    older = steps[:-keep_recent] if len(steps) > keep_recent else []
    recent = steps[-keep_recent:]
    lines: list[str] = []
    if older:
        ok_n = sum(1 for s in older if s.get("verified"))
        tools: dict[str, int] = {}
        layers: dict[str, int] = {}
        for s in older:
            t = str(s.get("tool") or "?")
            tools[t] = tools.get(t, 0) + 1
            l = str(s.get("layer") or "")
            if l:
                layers[l] = layers.get(l, 0) + 1
        tstr = "、".join(f"{k}×{v}" for k, v in list(tools.items())[:10])
        lstr = "、".join(f"{k}×{v}" for k, v in list(layers.items()))
        lines.append(f"[早期 {len(older)} 步压缩摘要：其中 {ok_n} 步经环境验证通过；工具分布：{tstr}" + (f"；使用层：{lstr}" if lstr else "") + "]")
        errs = [f"{s.get('tool')}:{s.get('error_code')}" for s in older if not s.get("verified") and s.get("error_code")]
        if errs:
            lines.append("早期未通过项：" + "、".join(errs[-4:]))
    for idx, s in enumerate(recent, max(1, len(steps) - len(recent) + 1)):
        st = "已验证" if s.get("verified") else ("已派发未核实" if s.get("ok") else f"失败({s.get('error_code') or '未知'})")
        brief = summarize_args_for_prompt(s.get("args") or {}, max_chars=220)
        lines.append(f"最近步骤 {idx}: {s.get('tool')} -> {st}；参数 {brief}" + (f"；结果摘要 {s.get('result_brief')}" if s.get("result_brief") else ""))
    return "\n".join(lines)[:max_chars]


def summarize_args_for_prompt(args: dict[str, Any], max_chars: int = 260) -> str:
    clean = {}
    for k, v in (args or {}).items():
        lk = str(k).lower()
        if any(s in lk for s in ("password", "api_key", "secret")):
            clean[k] = "[已隐藏]"
        elif isinstance(v, str):
            clean[k] = v[:60] + ("…" if len(v) > 60 else "")
        elif isinstance(v, list):
            clean[k] = f"[{len(v)}项]"
        elif isinstance(v, dict):
            clean[k] = "{…}"
        else:
            clean[k] = v
    return json.dumps(clean, ensure_ascii=False)[:max_chars]


_TOKEN_RE = re.compile(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]")


def goal_tokens(text: str) -> set[str]:
    s = str(text or "").lower()
    ascii_words = set(re.findall(r"[a-z0-9_]{2,}", s))
    han = re.findall(r"[\u4e00-\u9fff]+", s)
    bigrams = {seg[i:i+2] for seg in han for i in range(max(0, len(seg) - 1))}
    chars = set(ch for seg in han for ch in seg if len(seg) <= 3)
    return ascii_words | bigrams | chars


def score_items_for_goal(goal: str, items: list[dict[str, Any]], text_keys: tuple[str, ...] = ("name", "description", "title"),
                         top_k: int = 5, min_score: float = 0.18) -> list[dict[str, Any]]:
    """Lightweight lexical relevance ranking over descriptions/metadata (no app patches)."""
    gt = goal_tokens(goal)
    if not gt:
        return []
    scored = []
    for it in items:
        hay = " ".join(str(it.get(k) or "") for k in text_keys) + " " + " ".join(it.get("keywords") or it.get("when_to_use") or [])
        it_tokens = goal_tokens(hay)
        overlap = len(gt & it_tokens)
        score = overlap / max(4.0, len(gt) ** 0.75 * 2.2)
        if score >= min_score:
            scored.append({**it, "match_score": round(score, 4)})
    scored.sort(key=lambda x: -x["match_score"])
    return scored[:top_k]


def relevant_tool_names(goal: str, registry, *, max_tools: int = 44) -> list[str]:
    """Select a focused tool subset for a turn so schemas don't flood the model context."""
    catalog = registry.catalog()
    meta = [{"name": t["name"], "description": t["description"], "when_to_use": t["when_to_use"],
             "keywords": list(t["name"].split("_"))} for t in catalog]
    ranked = score_items_for_goal(goal, meta, top_k=max_tools, min_score=0.08)
    chosen = {t["name"] for t in ranked}
    # Always include universal observation/context helpers and close/finish capabilities.
    always = ("window_list", "desktop_observe", "browser_snapshot", "browser_tabs", "files_list")
    for n in always:
        if registry.get(n):
            chosen.add(n)
    # If goal mentions specific tool namespaces include those families directly.
    g = goal.lower()
    for family, marker in (("files_", "file"), ("data_", "table"), ("browser_", "web"), ("office_", "excel")):
        if family[:-1] in g or marker in g or (family == "files_" and "文件" in goal) or (family == "office_" and any(w in goal for w in ("表格", "Excel", "Word", "文档"))):
            for t in catalog:
                if t["name"].startswith(family):
                    chosen.add(t["name"])
    names = sorted(chosen)
    return names[:max(max_tools, len(always))]


def estimate_prompt_tokens(chars: int) -> int:
    """Rough estimate only — label as estimate; never report as real API usage."""
    return max(0, int(chars) / 2.8)
