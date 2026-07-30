# -*- coding: utf-8 -*-
"""Put the project root on sys.path so `from config import ...` works
regardless of where the script is invoked from (schtasks runs it with an
arbitrary CWD).

Every script starts with `import _bootstrap  # noqa: F401`.
Python already puts the script's own directory on sys.path, so this module
itself is always importable.
"""
from __future__ import annotations

import os
import sys

SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(SCRIPTS_DIR)

for p in (ROOT, SCRIPTS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

# Windows console defaults to GBK; force UTF-8 so 中文 output never dies with
# UnicodeEncodeError halfway through a run.
for stream in (sys.stdout, sys.stderr):
    try:
        stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass
