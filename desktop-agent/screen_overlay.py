# -*- coding: utf-8 -*-
"""Compatibility re-export: the implementation lives in rpa_backend.screen_overlay.

Both the voice assistant and the main runtime/replay scripts import the same
module so draw actions compile and replay with one Tk-owning thread per process.
"""
from __future__ import annotations

import sys
from pathlib import Path

if '__compiled__' not in globals() and not getattr(sys, 'frozen', False):
    _SRC = str(Path(__file__).resolve().parent.parent / 'src-python')
    if _SRC not in sys.path:
        sys.path.insert(0, _SRC)

from rpa_backend.screen_overlay import *  # noqa: F401,F403,E402
