# -*- coding: utf-8 -*-
"""Thread-safe transparent overlay for r23 voice feedback and screen drawing.

A dedicated daemon thread owns every Tk widget (Tk is not thread-safe). Other
threads only put commands into ``queue.Queue``; the Tk thread drains it with
``root.after(25, ...)``. Two separate topmost windows live in this thread:
  * a display-only conversation bubble window above the voice bar;
  * a full-screen transparent pen layer for local flower/heart/star/... drawings.
Both are WS_EX_LAYERED|WS_EX_TRANSPARENT|WS_EX_NOACTIVATE|WS_EX_TOOLWINDOW:
they never take focus, never block clicks, and do not enter Alt-Tab/taskbar.
"""
from __future__ import annotations

import ctypes
import sys
import math
import queue
import threading
import time
from ctypes import wintypes
from typing import Any

TRANSPARENT = "#010101"
GWL_EXSTYLE = -20
WS_EX_LAYERED = 0x00080000
WS_EX_TRANSPARENT = 0x00000020
WS_EX_NOACTIVATE = 0x08000000
WS_EX_TOOLWINDOW = 0x00000080
HWND_TOPMOST = -1
SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_SHOWWINDOW = 0x0040
SWP_FRAMECHANGED = 0x0020

if sys.platform == "win32":
    _USER32 = ctypes.windll.user32
    _USER32.GetAncestor.argtypes = [wintypes.HWND, ctypes.c_uint]
    _USER32.GetAncestor.restype = wintypes.HWND
    _USER32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    _USER32.GetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
    _USER32.SetWindowLongW.restype = ctypes.c_long
    _USER32.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, ctypes.c_int, ctypes.c_uint]
    _USER32.SetWindowPos.restype = wintypes.BOOL
    _USER32.GetSystemMetrics.argtypes = [ctypes.c_int]
    _USER32.GetSystemMetrics.restype = ctypes.c_int


else:
    _USER32 = None
class _RECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _screen_size() -> tuple[int, int]:
    if _USER32 is None:
        return 1440, 900
    return int(_USER32.GetSystemMetrics(0) or 1920), int(_USER32.GetSystemMetrics(1) or 1080)


def _top_hwnd(win) -> int:
    try:
        h = int(win.winfo_id())
        r = int(_USER32.GetAncestor(h, 2) or 0)
        return r or h
    except Exception:
        return 0


def _make_click_through(hwnd: int) -> bool:
    if not hwnd:
        return False
    try:
        ex = int(_USER32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        required = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        _USER32.SetWindowLongW(hwnd, GWL_EXSTYLE, ex | required)
        framed = _USER32.SetWindowPos(hwnd, 0, 0, 0, 0, 0,
                                      SWP_NOMOVE | SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE | SWP_FRAMECHANGED)
        after = int(_USER32.GetWindowLongW(hwnd, GWL_EXSTYLE))
        return bool(framed) and (after & required) == required
    except Exception:
        return False


def _rounded_rect_points(x0: float, y0: float, x1: float, y1: float, r: float) -> list[float]:
    """Polygon points for a smooth rounded rectangle."""
    r = max(0.0, min(float(r), (x1 - x0) / 2.0, (y1 - y0) / 2.0))
    pts = [x0 + r, y0, x1 - r, y0, x1, y0, x1, y0 + r, x1, y1 - r, x1, y1,
           x1 - r, y1, x0 + r, y1, x0, y1, x0, y1 - r, x0, y0 + r, x0, y0]
    return pts


class _OverlayManager:
    def __init__(self, *, position: str = "above", ttl_ms: int = 5000):
        self.position = str(position or "above")
        self.ttl_ms = max(1200, min(60000, int(ttl_ms or 5000)))
        self.q: "queue.Queue[Any]" = queue.Queue()
        self.thread: threading.Thread | None = None
        self.ready = threading.Event()
        self.ok = False
        self.error = ""
        self._lock = threading.Lock()
        self._bubbles: list[dict[str, Any]] = []
        self._draw_items: list[int] = []
        self._draw_serial = 0
        self._draw_expire = 0.0
        self._anchor: list[int] | None = None
        self._bubble_hwnd = 0
        self._draw_hwnd = 0
        self._bubble_style = 0
        self._draw_style = 0
        self._canvas_size = (0, 0)

    # --------------------------------------------------------- public queue API
    def enqueue(self, cmd: tuple) -> None:
        self.q.put(cmd)

    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "available": bool(self.ok), "error": self.error,
                "thread_alive": bool(self.thread and self.thread.is_alive()),
                "bubble_count": len(self._bubbles), "bubble_persistent": any(b.get("persistent") for b in self._bubbles),
                "draw_items": len(self._draw_items), "bubble_hwnd": self._bubble_hwnd,
                "draw_hwnd": self._draw_hwnd, "bubble_style": self._bubble_style,
                "draw_style": self._draw_style, "canvas_size": list(self._canvas_size),
            }

    # ------------------------------------------------------------- Tk thread
    def _thread_main(self) -> None:
        try:
            import tkinter as tk
            import tkinter.font as tkfont
            self.tk = tk
            self.root = tk.Tk()
            self.root.withdraw()
            self.root.title("DictaScript Overlay Host")
            try:
                self.root.tk.call("tk", "scaling", 1.0)
            except Exception:
                pass
            self._font = tkfont.Font(family="Microsoft YaHei UI", size=12)
            self._small_font = tkfont.Font(family="Microsoft YaHei UI", size=9)

            self.bubble_win = tk.Toplevel(self.root)
            self.bubble_win.withdraw()
            self.bubble_win.overrideredirect(True)
            self.bubble_win.attributes("-topmost", True)
            self.bubble_win.configure(bg=TRANSPARENT)
            try:
                self.bubble_win.attributes("-transparentcolor", TRANSPARENT)
            except Exception:
                pass
            self.bubble_canvas = tk.Canvas(self.bubble_win, bg=TRANSPARENT, highlightthickness=0, bd=0)
            self.bubble_canvas.pack(fill="both", expand=True)
            self.bubble_win.update_idletasks()
            self._bubble_hwnd = _top_hwnd(self.bubble_win)
            if not _make_click_through(self._bubble_hwnd):
                raise RuntimeError("overlay bubble click-through unavailable")
            self._bubble_style = int(_USER32.GetWindowLongW(self._bubble_hwnd, GWL_EXSTYLE))
            self.bubble_win.deiconify()
            self.bubble_win.withdraw()

            self.draw_win = tk.Toplevel(self.root)
            self.draw_win.overrideredirect(True)
            self.draw_win.attributes("-topmost", True)
            self.draw_win.configure(bg=TRANSPARENT)
            try:
                self.draw_win.attributes("-transparentcolor", TRANSPARENT)
            except Exception:
                pass
            sw, sh = _screen_size()
            self.draw_win.geometry(f"{sw}x{sh}+0+0")
            self.draw_canvas = tk.Canvas(self.draw_win, bg=TRANSPARENT, highlightthickness=0, bd=0)
            self.draw_canvas.pack(fill="both", expand=True)
            self.draw_win.update_idletasks()
            self._draw_hwnd = _top_hwnd(self.draw_win)
            if not _make_click_through(self._draw_hwnd):
                raise RuntimeError("overlay draw click-through unavailable")
            self._draw_style = int(_USER32.GetWindowLongW(self._draw_hwnd, GWL_EXSTYLE))
            self.draw_win.update_idletasks()
            try:
                cr = _RECT()
                _USER32.GetClientRect(self._draw_hwnd, ctypes.byref(cr))
                self._canvas_size = (max(1, int(cr.right - cr.left)), max(1, int(cr.bottom - cr.top)))
            except Exception:
                self._canvas_size = (sw, sh)
            self.ok = True
            self.ready.set()
            self.root.after(25, self._poll)
            self.root.mainloop()
        except Exception as exc:  # noqa: BLE001
            self.error = f"{type(exc).__name__}: {str(exc)[:220]}"
            self.ok = False
            self.ready.set()

    def _poll(self) -> None:
        try:
            for _ in range(120):
                try:
                    cmd = self.q.get_nowait()
                except queue.Empty:
                    break
                self._handle(cmd)
            self._expire_bubbles()
            if self._draw_items and self._draw_expire and time.time() >= self._draw_expire:
                self._clear_draw_items()
            self.root.after(25, self._poll)
        except Exception as exc:  # noqa: BLE001
            self.error = f"overlay poll: {type(exc).__name__}: {str(exc)[:180]}"
            try:
                self.root.after(100, self._poll)
            except Exception:
                pass

    def _handle(self, cmd: tuple) -> None:
        op = cmd[0]
        if op == "bubble":
            _, kind, text, persistent, ttl_ms = cmd
            self._add_bubble(kind, text, persistent, ttl_ms)
        elif op == "anchor":
            self._anchor = list(cmd[1]) if cmd[1] else None
            self._render_bubbles()
        elif op == "clear_bubbles":
            self._bubbles.clear()
            self.bubble_canvas.delete("all")
            self.bubble_win.withdraw()
        elif op == "dismiss_persistent":
            self._bubbles = [b for b in self._bubbles if not b.get("persistent")]
            self._render_bubbles()
        elif op == "draw":
            ok = self._draw(cmd[1])
            if len(cmd) >= 3 and isinstance(cmd[2], dict):
                cmd[2]["ok"] = ok
                cmd[2]["done"].set()
        elif op == "clear_draw":
            ok = self._clear_draw_items()
            if len(cmd) >= 2 and isinstance(cmd[1], dict):
                cmd[1]["ok"] = ok
                cmd[1]["done"].set()
        elif op == "stop":
            try:
                self.root.quit()
            except Exception:
                pass

    # -------------------------------------------------------------- bubbles
    def _add_bubble(self, kind: str, text: str, persistent: bool, ttl_ms: int) -> None:
        text = str(text or "").strip()
        if not text:
            return
        kind = "user" if str(kind) == "user" else "assistant"
        if kind == "user":
            self._bubbles = [b for b in self._bubbles if not b.get("persistent")]
        now = time.time()
        self._bubbles.append({"kind": kind, "text": text[:500], "persistent": bool(persistent),
                              "expire_at": now + max(1200, int(ttl_ms or self.ttl_ms)) / 1000.0})
        # keep at most 3 bubbles; drop an oldest non-persistent first
        while len(self._bubbles) > 3:
            for i, b in enumerate(self._bubbles):
                if not b.get("persistent"):
                    self._bubbles.pop(i)
                    break
            else:
                self._bubbles.pop(0)
        self._render_bubbles()

    def _expire_bubbles(self) -> None:
        now = time.time()
        before = len(self._bubbles)
        self._bubbles = [b for b in self._bubbles if b.get("persistent") or b.get("expire_at", 0) > now]
        if len(self._bubbles) != before:
            self._render_bubbles()

    def _render_bubbles(self) -> None:
        if not getattr(self, "bubble_canvas", None):
            return
        c = self.bubble_canvas
        c.delete("all")
        if not self._bubbles:
            try:
                self.bubble_win.withdraw()
            except Exception:
                pass
            return
        sw, sh = _screen_size()
        w = max(300, min(640, sw - 40))
        pad = 14
        y = 10
        for b in self._bubbles:
            is_user = b.get("kind") == "user"
            label = "你" if is_user else "DictaScript"
            color = "#dff7ff" if is_user else "#fff4d6"
            bg = "#143246" if is_user else "#22243b"
            outline = "#22d3ee" if is_user else "#f6b85a"
            txt = f"{label}  {b.get('text','')}"
            tid = c.create_text(pad + 10, y + 12, anchor="nw", text=txt,
                                width=w - 2 * pad - 24, fill=color, font=self._font)
            bbox = c.bbox(tid) or (pad, y, w - pad, y + 40)
            bh = max(44, (bbox[3] - bbox[1]) + 24)
            poly = c.create_polygon(_rounded_rect_points(8, y, w - 8, y + bh, 16),
                                    smooth=True, fill=bg, outline=outline, width=2)
            c.tag_lower(poly, tid)
            y += bh + 8
        total_h = y + 6
        ax, ay, aw, ah = (self._anchor if self._anchor and len(self._anchor) >= 4 else (0, sh - 320, sw, 100))
        if self.position == "bottom":
            x = max(12, (sw - w) // 2)
            py = max(12, sh - total_h - 96)
        else:
            x = max(12, min(sw - w - 12, int(ax + aw / 2 - w / 2)))
            py = int(ay - total_h - 12)
            if py < 12:
                py = min(sh - total_h - 12, int(ay + ah + 12))
        try:
            self.bubble_win.geometry(f"{w}x{total_h}+{x}+{py}")
            self.bubble_win.deiconify()
            self.bubble_win.attributes("-topmost", True)
        except Exception:
            pass
        with self._lock:
            self._bubbles = list(self._bubbles)

    # -------------------------------------------------------------- drawing
    def _canvas_wh(self) -> tuple[int, int]:
        try:
            cr = _RECT()
            _USER32.GetClientRect(self._draw_hwnd, ctypes.byref(cr))
            w, h = int(cr.right - cr.left), int(cr.bottom - cr.top)
            if w > 10 and h > 10:
                return w, h
        except Exception:
            pass
        return _screen_size()

    def _clear_draw_items(self) -> bool:
        ok = True
        try:
            for i in self._draw_items:
                self.draw_canvas.delete(i)
        except Exception:
            ok = False
        self._draw_items = []
        self._draw_expire = 0.0
        with self._lock:
            self._draw_items = []
            self._draw_expire = 0.0
        return ok

    def _draw(self, spec: dict[str, Any]) -> bool:
        kind = str(spec.get("kind") or "flower").lower()
        if kind == "clear":
            return self._clear_draw_items()
        self._clear_draw_items()
        w, h = self._canvas_wh()
        self._canvas_size = (w, h)
        ok = True
        try:
            x = float(spec.get("x", 500))
            y = float(spec.get("y", 430))
        except Exception:
            x, y = 500.0, 430.0
        cx, cy = x / 1000.0 * w, y / 1000.0 * h
        try:
            size = max(24.0, min(900.0, float(spec.get("size") or 240.0)))
        except Exception:
            size = 240.0
        color = _safe_color(spec.get("color"), "#ff6b8b")
        width = max(2, min(18, int(spec.get("width") or 4)))
        c = self.draw_canvas
        items: list[int] = []
        try:
            if kind == "flower":
                items += self._draw_flower(c, cx, cy, size)
            elif kind == "duck":
                items += self._draw_duck(c, cx, cy, size)
            elif kind == "heart":
                items += self._draw_heart(c, cx, cy, size, color)
            elif kind == "star":
                items += self._draw_star(c, cx, cy, size, color)
            elif kind == "smile":
                items += self._draw_smile(c, cx, cy, size, color)
            elif kind == "circle":
                items.append(c.create_oval(cx - size / 2, cy - size / 2, cx + size / 2, cy + size / 2,
                                           outline=color, width=max(3, width)))
            elif kind == "rect":
                items.append(c.create_rectangle(cx - size * 0.55, cy - size * 0.36,
                                                cx + size * 0.55, cy + size * 0.36,
                                                outline=color, width=max(3, width)))
            elif kind == "arrow":
                items += self._draw_arrow(c, cx, cy, size, color, width)
            elif kind == "text":
                items += self._draw_text(c, cx, cy, size, color, str(spec.get("text") or "DictaScript"))
            elif kind == "stroke":
                pts = spec.get("points") or []
                flat: list[float] = []
                for p in list(pts)[:500]:
                    try:
                        flat += [float(p[0]) / 1000.0 * w, float(p[1]) / 1000.0 * h]
                    except Exception:
                        continue
                if len(flat) >= 4:
                    items.append(c.create_line(*flat, fill=color, width=max(2, width), capstyle="round",
                                               joinstyle="round", smooth=bool(spec.get("smooth", True))))
            else:
                # Unknown kind: draw a small labelled marker rather than fail loudly.
                items += self._draw_text(c, cx, cy, size, color, f"draw:{kind}")
        except Exception as exc:  # noqa: BLE001
            ok = False
            self.error = f"draw {kind}: {type(exc).__name__}: {str(exc)[:160]}"
        try:
            dur = int(spec.get("duration_ms") or 6000)
        except Exception:
            dur = 6000
        dur = max(800, min(60000, dur))
        self._draw_items = items
        self._draw_expire = time.time() + dur / 1000.0
        with self._lock:
            self._draw_items = list(items)
            self._draw_expire = self._draw_expire
        if getattr(self, "draw_win", None) is not None:
            try:
                self.draw_win.deiconify()
                self.draw_win.attributes("-topmost", True)
                self.draw_win.update_idletasks()
            except Exception as exc:
                ok = False
                self.error = f"draw show: {type(exc).__name__}"
        return bool(ok and items)

    def _draw_flower(self, c, cx: float, cy: float, R: float) -> list[int]:
        out: list[int] = []
        # stem: gentle curved line downward from flower bottom
        stem_pts = [cx, cy + R * 0.45, cx - R * 0.08, cy + R * 0.95, cx + R * 0.06, cy + R * 1.5,
                    cx - R * 0.03, cy + R * 1.95]
        out.append(c.create_line(*stem_pts, fill="#2e8b57", width=max(5, int(R * 0.035)),
                                 smooth=True, capstyle="round", joinstyle="round"))
        # two leaves
        for sign, yy in ((1, cy + R * 1.25), (-1, cy + R * 1.55)):
            pts = [cx, yy, cx + sign * R * 0.25, yy - R * 0.18, cx + sign * R * 0.65, yy - R * 0.1,
                   cx + sign * R * 0.82, yy + R * 0.05, cx + sign * R * 0.4, yy + R * 0.12]
            out.append(c.create_polygon(pts, smooth=True, fill="#38a169", outline="#1f6f43", width=2))
        # outer 8 petals
        for i in range(8):
            th = 2 * math.pi * i / 8
            pts = []
            for j in range(24):
                t = 2 * math.pi * j / 24
                u = 0.63 * R + 0.37 * R * math.cos(t)
                v = 0.25 * R * math.sin(t)
                pts += [cx + u * math.cos(th) - v * math.sin(th), cy + u * math.sin(th) + v * math.cos(th)]
            out.append(c.create_polygon(pts, smooth=True, fill="#ff6b8b", outline="#c9184a", width=3))
        # inner 6 petals, rotated
        for i in range(6):
            th = 2 * math.pi * i / 6 + math.pi / 6
            pts = []
            for j in range(20):
                t = 2 * math.pi * j / 20
                u = 0.34 * R + 0.25 * R * math.cos(t)
                v = 0.16 * R * math.sin(t)
                pts += [cx + u * math.cos(th) - v * math.sin(th), cy + u * math.sin(th) + v * math.cos(th)]
            out.append(c.create_polygon(pts, smooth=True, fill="#ff9ebb", outline="#b23a48", width=2))
        # golden center + anther dots
        out.append(c.create_oval(cx - R * 0.19, cy - R * 0.19, cx + R * 0.19, cy + R * 0.19,
                                 fill="#ffd166", outline="#d98b17", width=3))
        for i in range(10):
            th = 2 * math.pi * i / 10
            px, py = cx + R * 0.24 * math.cos(th), cy + R * 0.24 * math.sin(th)
            out.append(c.create_oval(px - R * 0.025, py - R * 0.025, px + R * 0.025, py + R * 0.025,
                                     fill="#fff0a8", outline="#d98b17"))
        return out

    def _draw_duck(self, c, cx: float, cy: float, R: float) -> list[int]:
        """A floating duckling on a 320-unit square. Tk's raw splines use cubic Béziers."""
        out: list[int] = []
        scale = R / 320.0
        ink, cream = "#633821", "#fffdf1"

        def coords(path):
            return [(cx if i % 2 == 0 else cy) + (v - 160) * scale for i, v in enumerate(path)]

        def shape(path, fill, outline="", width=5):
            out.append(c.create_polygon(coords(path), smooth="raw", splinesteps=24, joinstyle="round",
                                        fill=fill, outline=outline, width=max(1, round(width * scale))))

        def stroke(path, color, width):
            out.append(c.create_line(*coords(path), smooth="raw", splinesteps=24, capstyle="round",
                                     fill=color, width=max(1, round(width * scale))))

        def oval(x, y, rx, ry, color):
            out.append(c.create_oval(*coords((x - rx, y - ry, x + rx, y + ry)), fill=color, outline=""))

        # A shallow pool and a cream rim keep the silhouette legible on dark backgrounds.
        oval(166, 256, 143, 27, "#78def0")
        oval(162, 256, 117, 19, "#2db6d5")
        bill = (58, 107, 48, 105, 43, 117, 29, 118, 18, 119, 10, 116, 10, 126,
                10, 141, 32, 151, 52, 147, 68, 144, 80, 132, 73, 122, 69, 116, 65, 108, 58, 107)
        belly = (293, 141, 306, 172, 287, 220, 261, 240, 236, 260, 197, 269, 153, 269,
                 89, 269, 43, 245, 43, 204)
        body = (73, 155, 51, 144, 39, 124, 40, 100, 42, 62, 74, 39, 112, 41,
                111, 35, 104, 31, 96, 28, 110, 22, 123, 28, 131, 33,
                135, 24, 148, 19, 158, 22, 151, 27, 146, 34, 145, 43,
                177, 51, 199, 76, 197, 108, 196, 125, 189, 136, 179, 148,
                203, 149, 225, 168, 254, 157, 277, 148, 288, 129, *belly, 43, 183, 54, 165, 73, 155)
        shape(bill, "", cream, 13)
        shape(body, "", cream, 13)
        shape(body, "#ffe34c")
        shape((*belly, 60, 266, 269, 294, 293, 141), "#ffbf32")
        shape((73, 155, 113, 170, 190, 150, 194, 95, 199, 118, 191, 135, 179, 148,
               162, 172, 106, 180, 73, 155), "#ffbf32")
        shape(body, "", ink, 6)

        # Folded wing with two scalloped feather tips.
        wing = (122, 207, 125, 179, 157, 165, 190, 175, 211, 182, 231, 188, 254, 173,
                255, 188, 245, 201, 231, 206, 237, 208, 245, 207, 250, 205,
                245, 219, 230, 228, 211, 226, 214, 230, 220, 232, 226, 232,
                195, 258, 117, 245, 122, 207)
        shape(wing, "#fff080", "#ad5d20", 4)
        if R >= 96:
            stroke((142, 200, 151, 187, 166, 185, 178, 188), cream, 7)
            stroke((159, 217, 170, 225, 185, 224, 192, 218), "#f5b430", 5)
            stroke((65, 81, 70, 72, 79, 65, 89, 62), "#fff9b5", 9)
            oval(102, 59, 4, 4, "#fff9b5")

        # Glossy eye, blush and a broad smiling bill.
        oval(92, 101, 13, 16, "#412a24")
        oval(88, 95, 4.5, 4.5, "#ffffff")
        oval(128, 126, 17, 9, "#ff9972")
        shape(bill, "#ff9634", ink)
        if R >= 72:
            oval(97, 107, 2, 2, "#ffffff")
            oval(53, 118, 3.5, 2.5, "#a24a24")
            stroke((13, 129, 28, 137, 53, 135, 64, 128), "#863d21", 3)
            stroke((79, 278, 91, 281, 119, 284, 135, 283), "#33b8d5", 5)
            stroke((172, 291, 197, 292, 223, 288, 236, 285), "#52cbe3", 5)
            stroke((251, 265, 262, 264, 275, 260, 282, 257), cream, 4)
        return out

    def _draw_heart(self, c, cx: float, cy: float, R: float, color: str) -> list[int]:
        s = R / 34.0
        pts = []
        for j in range(80):
            t = 2 * math.pi * j / 80
            x = 16 * math.sin(t) ** 3
            y = 13 * math.cos(t) - 5 * math.cos(2 * t) - 2 * math.cos(3 * t) - math.cos(4 * t)
            pts += [cx + x * s, cy - y * s]
        return [c.create_polygon(pts, smooth=True, fill=color if color != "#ff6b8b" else "#ff4d6d",
                                 outline="#a4133c", width=4)]

    def _draw_star(self, c, cx: float, cy: float, R: float, color: str) -> list[int]:
        pts = []
        for i in range(10):
            r = R * 0.52 if i % 2 == 0 else R * 0.23
            th = -math.pi / 2 + i * math.pi / 5
            pts += [cx + r * math.cos(th), cy + r * math.sin(th)]
        return [c.create_polygon(pts, fill=color if color != "#ff6b8b" else "#ffd166",
                                 outline="#9a5b00", width=3)]

    def _draw_smile(self, c, cx: float, cy: float, R: float, color: str) -> list[int]:
        out = [c.create_oval(cx - R / 2, cy - R / 2, cx + R / 2, cy + R / 2,
                             fill="#ffe066", outline="#c79600", width=4)]
        for sign in (-1, 1):
            ex = cx + sign * R * 0.16
            out.append(c.create_oval(ex - R * 0.04, cy - R * 0.12, ex + R * 0.04, cy - R * 0.04,
                                     fill="#3b2a00", outline=""))
        out.append(c.create_arc(cx - R * 0.3, cy - R * 0.05, cx + R * 0.3, cy + R * 0.34,
                                start=200, extent=140, style="arc", outline="#3b2a00", width=4))
        return out

    def _draw_arrow(self, c, cx: float, cy: float, R: float, color: str, width: int) -> list[int]:
        x1, y1 = cx - R * 0.6, cy + R * 0.3
        x2, y2 = cx + R * 0.55, cy - R * 0.25
        ang = math.atan2(y2 - y1, x2 - x1)
        L = R * 0.24
        pts = [x2, y2,
               x2 - L * math.cos(ang - 0.5), y2 - L * math.sin(ang - 0.5),
               x2 - L * math.cos(ang + 0.5), y2 - L * math.sin(ang + 0.5)]
        return [c.create_line(x1, y1, x2, y2, fill=color, width=max(3, width), capstyle="round"),
                c.create_polygon(pts, fill=color, outline=color)]

    def _draw_text(self, c, cx: float, cy: float, R: float, color: str, text: str) -> list[int]:
        txt = str(text or "")[:200]
        fs = max(16, min(44, int(R * 0.22)))
        font = ("Microsoft YaHei UI", fs, "bold")
        tid = c.create_text(cx, cy, text=txt, fill=color, font=font, anchor="center")
        bbox = c.bbox(tid) or (cx - 100, cy - 20, cx + 100, cy + 20)
        pad = 12
        bg = c.create_polygon(_rounded_rect_points(bbox[0] - pad, bbox[1] - pad, bbox[2] + pad, bbox[3] + pad, 14),
                              smooth=True, fill="#101725", outline="#f6b85a", width=2)
        c.tag_lower(bg, tid)
        return [bg, tid]


# ------------------------------------------------------------------ module API
_MANAGER: _OverlayManager | None = None
_MANAGER_LOCK = threading.Lock()


def _safe_color(value: Any, default: str) -> str:
    s = str(value or "").strip()
    if s.startswith("#") and len(s) in (4, 7) and all(ch in "0123456789abcdefABCDEF" for ch in s[1:]):
        return s
    return default


def _mgr(position: str | None = None, ttl_ms: int | None = None) -> _OverlayManager:
    global _MANAGER
    with _MANAGER_LOCK:
        if _MANAGER is None:
            _MANAGER = _OverlayManager(position=position or "above", ttl_ms=ttl_ms or 5000)
        return _MANAGER


def start(*, position: str = "above", ttl_ms: int = 5000) -> bool:
    """Start the dedicated Tk thread once; never raises into the voice worker."""
    try:
        mgr = _mgr(position, ttl_ms)
        with _MANAGER_LOCK:
            if mgr.thread is None:
                mgr.thread = threading.Thread(target=mgr._thread_main, name="dictascript-overlay-tk", daemon=True)
                mgr.thread.start()
        mgr.ready.wait(6.0)
        return bool(mgr.ok)
    except Exception:
        return False


def show_bubble(kind: str, text: str, *, persistent: bool = False, ttl_ms: int | None = None) -> bool:
    try:
        if not start():
            return False
        _mgr().enqueue(("bubble", kind, str(text), bool(persistent), int(ttl_ms or 0)))
        return True
    except Exception:
        return False


def set_anchor(rect: tuple[int, int, int, int] | list[int] | None) -> None:
    try:
        if _MANAGER is not None:
            _MANAGER.enqueue(("anchor", list(rect) if rect else None))
    except Exception:
        pass


def clear_bubbles() -> None:
    try:
        if _MANAGER is not None:
            _MANAGER.enqueue(("clear_bubbles",))
    except Exception:
        pass


def dismiss_persistent() -> None:
    try:
        if _MANAGER is not None:
            _MANAGER.enqueue(("dismiss_persistent",))
    except Exception:
        pass


def draw(spec: dict[str, Any]) -> bool:
    try:
        if not start():
            return False
        box = {"done": threading.Event()}
        _mgr().enqueue(("draw", dict(spec or {}), box))
        if not box["done"].wait(6.0):
            return False
        return box.get("ok") is True
    except Exception:
        return False


def clear_draw(*, wait: bool = False) -> bool:
    try:
        if _MANAGER is None:
            return True
        if not (_MANAGER.thread and _MANAGER.thread.is_alive()):
            return False
        if not wait:
            _MANAGER.enqueue(("clear_draw",))
            return True
        box = {"done": threading.Event()}
        _MANAGER.enqueue(("clear_draw", box))
        if not box["done"].wait(5.0):
            return False
        return box.get("ok") is True
    except Exception:
        return False


def status() -> dict[str, Any]:
    return _MANAGER.status() if _MANAGER is not None else {"available": False, "thread_alive": False}


def shutdown() -> None:
    global _MANAGER
    try:
        if _MANAGER is not None:
            _MANAGER.enqueue(("stop",))
            if _MANAGER.thread is not None:
                _MANAGER.thread.join(timeout=1.5)
    except Exception:
        pass
    _MANAGER = None
