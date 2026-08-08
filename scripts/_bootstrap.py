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


def no_window() -> dict:
    """subprocess 的「别弹窗」参数。非 Windows 上返回空 dict。

    这些脚本每天 07:40 自动跑，用户很可能正在打字。任何一个子进程弹出控制台
    黑窗都是打扰，而且是那种一闪而过、抓不到、只能反复被烦的打扰。

    两层都要给，缺一层在某些场景仍会闪：
      * `CREATE_NO_WINDOW` —— 不给子进程分配控制台
      * `STARTF_USESHOWWINDOW + SW_HIDE` —— 子进程若自己建窗口，也隐藏掉

    只对直接子进程生效；孙进程自己 CreateProcess 时不继承这个标志，
    所以调用链长的（比如 uv → python → …）仍可能有漏网，那种要在对方那边解决。
    """
    if os.name != "nt":
        return {}
    import subprocess
    si = subprocess.STARTUPINFO()
    si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    si.wShowWindow = 0                      # SW_HIDE
    return {"creationflags": subprocess.CREATE_NO_WINDOW, "startupinfo": si}
