"""Local WinRT OCR helpers built on local_text_scan (no network, no clicking)."""
from __future__ import annotations

import difflib
from typing import Any, Callable

from PIL import Image, ImageGrab

import local_text_scan


def _stop(should_stop: Callable[[], bool] | None) -> Callable[[], bool]:
    return should_stop if callable(should_stop) else (lambda: False)


def ocr_words(image: Image.Image, should_stop: Callable[[], bool] | None = None) -> list[dict[str, Any]]:
    """Recognize words in input-image pixel coordinates."""
    rows = local_text_scan.scan(image, _stop(should_stop))
    out: list[dict[str, Any]] = []
    for row in rows or []:
        text, left, top, right, bottom = row
        left, top, right, bottom = int(left), int(top), int(right), int(bottom)
        if not text or right <= left or bottom <= top:
            continue
        out.append({
            "text": str(text),
            "left": left,
            "top": top,
            "right": right,
            "bottom": bottom,
            "center": [(left + right) // 2, (top + bottom) // 2],
        })
    return out


def _v_overlap(a: dict[str, Any], top: int, bottom: int) -> int:
    return max(0, min(int(a["bottom"]), bottom) - max(int(a["top"]), top))


def ocr_lines(image: Image.Image, should_stop: Callable[[], bool] | None = None) -> list[dict[str, Any]]:
    """Merge words on the same visual line by vertical overlap, ordered left to right."""
    words = sorted(ocr_words(image, should_stop), key=lambda w: ((w["top"] + w["bottom"]) / 2, w["left"]))
    groups: list[dict[str, Any]] = []
    for word in words:
        wh = max(1, word["bottom"] - word["top"])
        best = None
        for g in groups:
            gh = max(1, g["bottom"] - g["top"])
            overlap = _v_overlap(g, word["top"], word["bottom"])
            cy = (word["top"] + word["bottom"]) / 2
            center_inside = (g["top"] - 0.25 * gh) <= cy <= (g["bottom"] + 0.25 * gh)
            if overlap >= 0.45 * min(wh, gh) or (center_inside and overlap > 0):
                best = g
                break
        if best is None:
            groups.append({"items": [word], "left": word["left"], "top": word["top"],
                           "right": word["right"], "bottom": word["bottom"]})
        else:
            best["items"].append(word)
            best["left"] = min(best["left"], word["left"])
            best["top"] = min(best["top"], word["top"])
            best["right"] = max(best["right"], word["right"])
            best["bottom"] = max(best["bottom"], word["bottom"])

    lines: list[dict[str, Any]] = []
    for g in sorted(groups, key=lambda g: (g["top"], g["left"])):
        parts = sorted(g["items"], key=lambda w: w["left"])
        text = " ".join(str(p["text"]).strip() for p in parts if str(p["text"]).strip()).strip()
        if text:
            lines.append({"text": text, "left": int(g["left"]), "top": int(g["top"]),
                          "right": int(g["right"]), "bottom": int(g["bottom"])})
    return lines


def _fuzzy_score(query: str, candidate: str) -> float:
    q, c = query.lower(), candidate.lower()
    if not q or not c:
        return 0.0
    best = difflib.SequenceMatcher(None, q, c).ratio()
    if len(c) > len(q) + 2 and len(c) <= 120:
        lo, hi = max(1, len(q) - 1), len(q) + 2
        for size in range(lo, hi + 1):
            for i in range(0, len(c) - size + 1, 1):
                best = max(best, difflib.SequenceMatcher(None, q, c[i:i + size]).ratio())
    return float(best)


def find_text_on_screen(query: str, region: list[int] | tuple[int, ...] | None = None,
                        should_stop: Callable[[], bool] | None = None) -> dict[str, Any]:
    """Locate query text on screen using local OCR only; never clicks or activates windows."""
    q = str(query or "").strip()
    if not q:
        raise ValueError("query 不能为空")
    bbox = tuple(int(v) for v in region) if region is not None else None
    image = ImageGrab.grab(bbox=bbox)
    if bbox is not None:
        screen_region = [int(region[0]), int(region[1]), int(region[2]), int(region[3])]
        ox, oy = screen_region[0], screen_region[1]
    else:
        screen_region = [0, 0, int(image.width), int(image.height)]
        ox, oy = 0, 0

    candidates: list[tuple[str, list[int]]] = []
    for item in ocr_words(image, should_stop):
        r = [item["left"] + ox, item["top"] + oy, item["right"] + ox, item["bottom"] + oy]
        candidates.append((item["text"], r))
    for item in ocr_lines(image, should_stop):
        r = [item["left"] + ox, item["top"] + oy, item["right"] + ox, item["bottom"] + oy]
        candidates.append((item["text"], r))

    ql = q.lower()
    exact: list[dict[str, Any]] = []
    fuzzy: list[dict[str, Any]] = []
    short_ok = len(q) <= 16
    for text, rect in candidates:
        if q in text:
            score = 1.0
        elif ql in text.lower():
            score = 0.98
        elif short_ok:
            score = _fuzzy_score(q, text)
            if score < 0.85:
                continue
        else:
            continue
        entry = {"text": text, "rect": rect, "center": [(rect[0] + rect[2]) // 2, (rect[1] + rect[3]) // 2],
                 "score": round(float(score), 4)}
        (exact if score >= 0.98 else fuzzy).append(entry)

    key_fn = lambda m: (-m["score"], m["rect"][1], m["rect"][0])
    exact.sort(key=key_fn)
    fuzzy.sort(key=key_fn)
    ordered: list[dict[str, Any]] = []
    seen_rects: set[tuple[int, ...]] = set()
    for item in exact + fuzzy:
        rkey = tuple(item["rect"])
        if rkey in seen_rects:
            continue
        seen_rects.add(rkey)
        ordered.append(item)
        if len(ordered) >= 50:
            break
    return {
        "found": bool(ordered),
        "matches": ordered,
        "region": [int(v) for v in screen_region],
        "engine": "winrt_local",
    }
