# -*- coding: utf-8 -*-
"""Activity gate: don't work while the machine is asleep, locked, or dark.

Requirement: the pipeline must not run when the computer is sleeping or the
screen is off, and an interrupted run must pick up again at the next logon.

Windows Task Scheduler covers part of this declaratively (WakeToRun=false,
StartWhenAvailable=true, an ONLOGON trigger, battery conditions — see
install_schedule.py). But Task Scheduler has no "screen is on" condition, and a
task that was already running when the lid closed just gets frozen mid-flight.
So the Python side checks too, and defers cleanly rather than half-finishing.

Checks, all via ctypes against Win32 — no third-party deps:
  locked / lock screen  -> LogonUI.exe present in the session
  screen off            -> user-idle time exceeded the OS display-off timeout
  no interactive session -> no console session attached
  on battery            -> GetSystemPowerStatus (configurable; off by default)

Exit codes (so schtasks / callers can distinguish):
  0  active — go ahead
  3  deferred — machine not in a workable state, try again later
"""
from __future__ import annotations

import argparse
import ctypes
import os
import subprocess
import sys
from dataclasses import dataclass

import _bootstrap  # noqa: F401

IS_WINDOWS = os.name == "nt"

# `ctypes.wintypes` 在非 Windows 上 import 就抛 ValueError —— 放在模块顶层的话，
# 这个文件在 macOS/Linux 上连 import 都过不去，而 daily.py 每一个入口都 import 它，
# 等于整个项目在非 Windows 上直接起不来。各个探测函数本来就有 IS_WINDOWS 分支，
# 缺的只是让类型定义也跟着分支走。
if IS_WINDOWS:
    from ctypes import wintypes
else:                                    # 占位，只为让下面的 Structure 定义能成立
    class _Fake:
        UINT = DWORD = ctypes.c_uint
        BYTE = ctypes.c_ubyte
    wintypes = _Fake()                   # type: ignore[assignment]

EXIT_ACTIVE = 0
EXIT_DEFER = 3


# ---------------------------------------------------------------------------
# Win32 plumbing
# ---------------------------------------------------------------------------

class _LASTINPUTINFO(ctypes.Structure):
    _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]


class _SYSTEM_POWER_STATUS(ctypes.Structure):
    _fields_ = [
        ("ACLineStatus", wintypes.BYTE),
        ("BatteryFlag", wintypes.BYTE),
        ("BatteryLifePercent", wintypes.BYTE),
        ("SystemStatusFlag", wintypes.BYTE),
        ("BatteryLifeTime", wintypes.DWORD),
        ("BatteryFullLifeTime", wintypes.DWORD),
    ]


def idle_seconds() -> float | None:
    """Seconds since the last keyboard/mouse input, or None if unavailable."""
    if not IS_WINDOWS:
        return None
    try:
        info = _LASTINPUTINFO()
        info.cbSize = ctypes.sizeof(info)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return None
        tick = ctypes.windll.kernel32.GetTickCount64()
        return max(0.0, (tick - info.dwTime) / 1000.0)
    except Exception:
        return None


def on_ac_power() -> bool | None:
    """True on mains, False on battery, None if undetectable (desktops report 1)."""
    if not IS_WINDOWS:
        return None
    try:
        st = _SYSTEM_POWER_STATUS()
        if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
            return None
        # 0 offline, 1 online, 255 unknown
        status = st.ACLineStatus & 0xFF
        if status == 255:
            return None
        return status == 1
    except Exception:
        return None


def session_is_locked() -> bool | None:
    """The Windows lock screen is LogonUI.exe; its presence means locked."""
    if not IS_WINDOWS:
        return None
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "IMAGENAME eq LogonUI.exe", "/NH", "/FO", "CSV"],
            capture_output=True, text=True, timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return "logonui.exe" in (out.stdout or "").lower()
    except Exception:
        return None


def has_interactive_session() -> bool | None:
    """False when nobody is logged on interactively (e.g. task ran as SYSTEM
    after a logoff)."""
    if not IS_WINDOWS:
        return None
    try:
        sid = ctypes.windll.kernel32.WTSGetActiveConsoleSessionId()
        # 0xFFFFFFFF means no session attached to the console
        return sid != 0xFFFFFFFF
    except Exception:
        return None


_DISPLAY_TIMEOUT_CACHE: dict[str, int | None] = {}


def display_off_timeout_seconds() -> int | None:
    """The OS 'turn off display after' setting for the current power scheme.

    Used as the threshold for inferring the screen is dark: if the user has been
    idle longer than this, Windows has already blanked the display.
    """
    if not IS_WINDOWS:
        return None
    if "v" in _DISPLAY_TIMEOUT_CACHE:
        return _DISPLAY_TIMEOUT_CACHE["v"]

    value = None
    try:
        out = subprocess.run(
            ["powercfg", "/q", "SCHEME_CURRENT", "SUB_VIDEO", "VIDEOIDLE"],
            capture_output=True, text=True, timeout=25,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        text = out.stdout or ""
        on_ac = on_ac_power()
        # powercfg prints AC then DC index lines as hex.
        acs, dcs = [], []
        for line in text.splitlines():
            low = line.lower()
            m = None
            if "current ac power setting index" in low or "交流电源设置索引" in low:
                m = ("ac", line)
            elif "current dc power setting index" in low or "直流电源设置索引" in low:
                m = ("dc", line)
            if m:
                tok = line.rsplit(":", 1)[-1].strip()
                try:
                    secs = int(tok, 16) if tok.lower().startswith("0x") else int(tok)
                except ValueError:
                    continue
                (acs if m[0] == "ac" else dcs).append(secs)
        pick = (acs if (on_ac is not False) else dcs) or acs or dcs
        if pick:
            value = pick[0] or None      # 0 == never turn off
    except Exception:
        value = None

    _DISPLAY_TIMEOUT_CACHE["v"] = value
    return value


# ---------------------------------------------------------------------------
# decision
# ---------------------------------------------------------------------------

@dataclass
class Activity:
    active: bool
    reason: str
    detail: dict

    def as_line(self) -> str:
        bits = ", ".join(f"{k}={v}" for k, v in self.detail.items() if v is not None)
        return f"{'ACTIVE' if self.active else 'DEFER'} — {self.reason}  [{bits}]"


def check(*, require_ac: bool = False, screen_grace: int = 120,
          min_display_timeout: int = 60) -> Activity:
    """Decide whether it is OK to do work right now."""
    if not IS_WINDOWS:
        return Activity(True, "non-Windows host: activity gating not applicable", {})

    detail: dict = {}

    sess = has_interactive_session()
    detail["session"] = sess
    if sess is False:
        return Activity(False, "没有交互式登录会话（已注销或仅 SYSTEM 上下文）", detail)

    locked = session_is_locked()
    detail["locked"] = locked
    if locked:
        return Activity(False, "屏幕已锁定（LogonUI 在运行）", detail)

    ac = on_ac_power()
    detail["ac_power"] = ac
    if require_ac and ac is False:
        return Activity(False, "正在使用电池供电", detail)

    idle = idle_seconds()
    detail["idle_s"] = None if idle is None else round(idle)
    timeout = display_off_timeout_seconds()
    detail["display_off_after_s"] = timeout

    if idle is not None and timeout and timeout >= min_display_timeout:
        # Grace period: right at the boundary the display may still be on.
        if idle > timeout + screen_grace:
            return Activity(
                False,
                f"屏幕应已息屏（空闲 {round(idle)}s > 息屏设置 {timeout}s）",
                detail,
            )

    return Activity(True, "机器处于可工作状态", detail)


def guard_or_exit(**kw) -> Activity:
    """Convenience for scripts: print the verdict and exit(3) when deferring."""
    act = check(**kw)
    print(act.as_line())
    if not act.active:
        print("已跳过本次执行。下次登录或下一个计划触发点会自动续跑"
              "（计划任务已启用 StartWhenAvailable + ONLOGON 触发器）。")
        sys.exit(EXIT_DEFER)
    return act


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar 活动状态门禁")
    ap.add_argument("--require-ac", action="store_true",
                    help="电池供电时也视为不可工作")
    ap.add_argument("--screen-grace", type=int, default=120)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args()

    act = check(require_ac=a.require_ac, screen_grace=a.screen_grace)
    if a.json:
        import json
        print(json.dumps({"active": act.active, "reason": act.reason,
                          "detail": act.detail}, ensure_ascii=False))
    else:
        print(act.as_line())
    return EXIT_ACTIVE if act.active else EXIT_DEFER


if __name__ == "__main__":
    sys.exit(main())
