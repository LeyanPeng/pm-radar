# -*- coding: utf-8 -*-
"""Register the Windows scheduled tasks.

Implements the user's requirements at the OS level, not just in Python:

  不在睡眠时工作      WakeToRun = false  — the task never wakes the machine.
                     DisallowStartIfOnBatteries stays FALSE (this is a laptop
                     that is often on battery; blocking that would mean no
                     digest most mornings), but powerguard still refuses to run
                     while asleep/locked/dark.
  不在息屏时工作      no Task Scheduler condition exists for "screen is on", so
                     daily.py checks it via powerguard and exits 3 (deferred).
                     RunOnlyIfIdle is deliberately FALSE — "idle" in Windows
                     terms means the user is away, which is the opposite of
                     what we want.
  被打断时下次登录续跑 two triggers: a daily one at 07:40 and a LOGON one.
                     StartWhenAvailable = true makes Windows run a missed daily
                     trigger as soon as it can. daily.py's per-stage
                     checkpoints mean the resumed run skips finished stages.

Two tasks are created:
  PMRadar-Daily   07:40 daily          — the main unattended pipeline
  PMRadar-Resume  at logon (+3 min)    — catches interrupted / missed runs

Both run as the current interactive user (no admin, no stored password) with
`schtasks /RU <user>` and highest privileges disabled, so nothing needs
elevation beyond the one-off registration prompt.

Usage:
    python scripts/install_schedule.py --install
    python scripts/install_schedule.py --status
    python scripts/install_schedule.py --uninstall
"""
from __future__ import annotations

import argparse
import getpass
import os
import subprocess
import sys
import xml.sax.saxutils as sx

import _bootstrap  # noqa: F401

import db

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DAILY_TASK = "PMRadar-Daily"
RESUME_TASK = "PMRadar-Resume"
SERVER_TASK = "PMRadar-Server"
WECHAT_TASK = "PMRadar-WeChatAPI"

# 公众号取数服务（tmwgsicp/wechat-download-api）装在仓库外面，因为它有一堆
# 第三方依赖（fastapi / curl_cffi / …），而 pm-radar 本体是零依赖的硬约束。
# 两者靠 127.0.0.1:5000 的 HTTP 接口通信，互不污染。
WECHAT_API_DIR = os.path.join(os.path.expanduser("~"), "tools",
                              "wechat-download-api")
WECHAT_API_PY = os.path.join(WECHAT_API_DIR, ".venv", "Scripts", "pythonw.exe")

# 常驻的带调试端口 Chrome。公众号长链（/s?__biz=）的正文只有真实浏览器
# 拿得到——urllib 无论什么 UA 都只回 17.7KB 空壳，wechat-download-api 的
# /api/article 会撞「触发微信安全验证」。挂到这个已过验证的会话上才读得到。
#
# 端口用 9333 不用 9222：本机 Tabbit Browser 占着 9222，且占的不是 DevTools
# （探 /json/version 回 404），撞上去只会被误判成"CDP 坏了"。
CHROME_TASK = "PMRadar-Chrome"
CHROME_PORT = 9333
CHROME_PROFILE = os.path.join(os.path.expanduser("~"), ".wechat-reader",
                              "profiles", "default")
CHROME_EXE = next(
    (p for p in (
        os.path.join(os.environ.get("ProgramFiles", r"C:\Program Files"),
                     "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("ProgramFiles(x86)",
                                    r"C:\Program Files (x86)"),
                     "Google", "Chrome", "Application", "chrome.exe"),
        os.path.join(os.environ.get("LOCALAPPDATA", ""),
                     "Google", "Chrome", "Application", "chrome.exe"),
    ) if os.path.exists(p)), "")

TASK_XML = """<?xml version="1.0" encoding="UTF-16"?>
<Task version="1.4" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">
  <RegistrationInfo>
    <Author>PM Radar</Author>
    <Description>{desc}</Description>
  </RegistrationInfo>
  <Triggers>
{triggers}
  </Triggers>
  <Principals>
    <Principal id="Author">
      <UserId>{user}</UserId>
      <LogonType>InteractiveToken</LogonType>
      <RunLevel>LeastPrivilege</RunLevel>
    </Principal>
  </Principals>
  <Settings>
    <MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>
    <DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>
    <StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>
    <AllowHardTerminate>true</AllowHardTerminate>
    <StartWhenAvailable>true</StartWhenAvailable>
    <RunOnlyIfNetworkAvailable>true</RunOnlyIfNetworkAvailable>
    <IdleSettings>
      <StopOnIdleEnd>false</StopOnIdleEnd>
      <RestartOnIdle>false</RestartOnIdle>
    </IdleSettings>
    <AllowStartOnDemand>true</AllowStartOnDemand>
    <Enabled>true</Enabled>
    <Hidden>false</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
    <RestartOnFailure>
      <Interval>PT15M</Interval>
      <Count>3</Count>
    </RestartOnFailure>
  </Settings>
  <Actions Context="Author">
    <Exec>
      <Command>{pythonw}</Command>
      <Arguments>{args}</Arguments>
      <WorkingDirectory>{cwd}</WorkingDirectory>
    </Exec>
  </Actions>
</Task>
"""

DAILY_TRIGGER = """    <CalendarTrigger>
      <StartBoundary>2026-01-01T07:40:00</StartBoundary>
      <Enabled>true</Enabled>
      <ScheduleByDay><DaysInterval>1</DaysInterval></ScheduleByDay>
    </CalendarTrigger>"""

LOGON_TRIGGER = """    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
      <Delay>PT3M</Delay>
    </LogonTrigger>"""

# 网页服务器：登录 1 分钟后拉起并常驻。没有这条任务时它只是个前台进程，
# 关掉终端或重启电脑页面就打不开了——这正是 2026-08-03 用户看到
# 「127.0.0.1 拒绝了我们的连接请求」的原因。
SERVER_TRIGGER = """    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
      <Delay>PT1M</Delay>
      <Repetition>
        <Interval>PT30M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </LogonTrigger>"""


CHROME_TRIGGER = """    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
      <Delay>PT3M</Delay>
      <Repetition>
        <Interval>PT30M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </LogonTrigger>"""

WECHAT_TRIGGER = """    <LogonTrigger>
      <Enabled>true</Enabled>
      <UserId>{user}</UserId>
      <Delay>PT2M</Delay>
      <Repetition>
        <Interval>PT30M</Interval>
        <StopAtDurationEnd>false</StopAtDurationEnd>
      </Repetition>
    </LogonTrigger>"""


def _python() -> str:
    """Prefer pythonw.exe so the scheduled run shows no console window."""
    exe = sys.executable
    pw = os.path.join(os.path.dirname(exe), "pythonw.exe")
    return pw if os.path.exists(pw) else exe


def _user() -> str:
    dom = os.environ.get("USERDOMAIN") or os.environ.get("COMPUTERNAME") or ""
    name = os.environ.get("USERNAME") or getpass.getuser()
    return f"{dom}\\{name}" if dom else name


def _run(cmd: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=90,
                          creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))


def _register(name: str, desc: str, triggers: str, args: str,
              limit: str = "PT2H", python: str | None = None,
              cwd: str | None = None) -> tuple[bool, str]:
    """`limit` is ExecutionTimeLimit. The web server needs PT0S (no limit) —
    at PT2H Windows kills it every two hours and the page goes dead."""
    user = _user()
    xml = TASK_XML.format(
        desc=sx.escape(desc), triggers=triggers.format(user=sx.escape(user)),
        user=sx.escape(user), pythonw=sx.escape(python or _python()),
        args=sx.escape(args), cwd=sx.escape(cwd or ROOT), limit=limit)
    path = os.path.join(ROOT, "data", f"_task_{name}.xml")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    # schtasks /XML requires UTF-16 with BOM.
    with open(path, "w", encoding="utf-16") as f:
        f.write(xml)
    res = _run(["schtasks", "/Create", "/TN", name, "/XML", path, "/F"])
    try:
        os.remove(path)
    except OSError:
        pass
    ok = res.returncode == 0
    return ok, (res.stdout or res.stderr or "").strip()


def install() -> int:
    script = os.path.join(ROOT, "scripts", "daily.py")
    ok1, m1 = _register(
        DAILY_TASK, "PM Radar 每日抓取与打分（不唤醒电脑；睡眠/锁屏/息屏时自动跳过）",
        DAILY_TRIGGER, f'"{script}"')
    print(f"{'✅' if ok1 else '❌'} {DAILY_TASK} (每日 07:40) — {m1}")

    ok2, m2 = _register(
        RESUME_TASK, "PM Radar 登录续跑（补上因睡眠/关机错过的抓取，已完成阶段不重跑）",
        LOGON_TRIGGER, f'"{script}" --verbose')
    print(f"{'✅' if ok2 else '❌'} {RESUME_TASK} (每次登录 +3 分钟) — {m2}")

    server = os.path.join(ROOT, "scripts", "server.py")
    ok3, m3 = _register(
        SERVER_TASK, "PM Radar 本地网页（127.0.0.1:8765），开机登录后常驻",
        SERVER_TRIGGER, f'"{server}"', limit="PT0S")
    print(f"{'✅' if ok3 else '❌'} {SERVER_TASK} (登录 +1 分钟，常驻) — {m3}")

    if os.path.exists(WECHAT_API_PY):
        ok4, m4 = _register(
            WECHAT_TASK,
            "公众号取数服务 wechat-download-api（127.0.0.1:5000），开机登录后常驻",
            WECHAT_TRIGGER, '"app.py"', limit="PT0S",
            python=WECHAT_API_PY, cwd=WECHAT_API_DIR)
        print(f"{'✅' if ok4 else '❌'} {WECHAT_TASK} (登录 +2 分钟，常驻) — {m4}")
    else:
        print(f"·  {WECHAT_TASK} 跳过：{WECHAT_API_DIR} 下没装好虚拟环境")

    if CHROME_EXE:
        ok5, m5 = _register(
            CHROME_TASK,
            f"PM Radar 取公众号正文用的常驻 Chrome（CDP {CHROME_PORT}，独立配置目录）",
            CHROME_TRIGGER,
            # 窗口开在屏幕外：这个 Chrome 是干活用的，不该在用户正打字时
            # 跳到最前面。-32000 是 Windows 上惯用的「挪出可视区」坐标。
            # 标签页那边也已经改成后台创建（见 scripts/cdp.py 的 Target.createTarget
            # background=true），两处都堵住才真的不打扰。
            # 不用 --headless：那道微信验证是在这个已登录会话里人工过的，
            # headless 会另起一套上下文，等于把好不容易过掉的验证丢掉。
            f'--remote-debugging-port={CHROME_PORT} '
            f'--user-data-dir="{CHROME_PROFILE}" --no-first-run '
            f'--no-default-browser-check '
            f'--window-position=-32000,-32000 --window-size=1280,900 '
            f'about:blank',
            limit="PT0S", python=CHROME_EXE,
            cwd=os.path.dirname(CHROME_EXE))
        print(f"{'✅' if ok5 else '❌'} {CHROME_TASK} (登录 +3 分钟，常驻) — {m5}")
    else:
        print(f"·  {CHROME_TASK} 跳过：没找到 chrome.exe")

    if ok1 and ok2:
        print("\n已生效的行为：")
        print("  • 睡眠中不唤醒电脑（WakeToRun=false）")
        print("  • 锁屏 / 息屏 / 未登录时自动跳过（powerguard 门禁，退出码 3）")
        print("  • 错过的运行在开机可用时自动补跑（StartWhenAvailable=true）")
        print("  • 每次登录 3 分钟后检查一次，已完成阶段不会重跑（断点续跑）")
        print("  • 电池供电不阻止运行（否则你多数早上都拿不到简报）")
        print("  • 单次最长 2 小时，失败每 15 分钟重试、最多 3 次")
    else:
        conn = db.connect()
        db.init(conn)
        db.record_permission_issue(
            conn, "schtasks",
            "Windows 计划任务未能注册",
            "07:40 的静默抓取不会自动运行，只能手动跑 python scripts/daily.py",
            "以管理员身份打开 PowerShell，再执行一次："
            f"python {os.path.join(ROOT, 'scripts', 'install_schedule.py')} --install",
        )
        conn.close()
        print("\n⚠️ 注册失败通常是权限不足。已记入权限清单，会显示在简报页顶部。")
        print("   请用管理员身份的 PowerShell 重跑本命令。")
    return 0 if (ok1 and ok2) else 1


def uninstall() -> int:
    for name in (DAILY_TASK, RESUME_TASK, SERVER_TASK, WECHAT_TASK,
                 CHROME_TASK):
        res = _run(["schtasks", "/Delete", "/TN", name, "/F"])
        print(f"{'✅' if res.returncode == 0 else '·'} 删除 {name}")
    return 0


def status() -> int:
    for name in (DAILY_TASK, RESUME_TASK, SERVER_TASK, WECHAT_TASK,
                 CHROME_TASK):
        res = _run(["schtasks", "/Query", "/TN", name, "/V", "/FO", "LIST"])
        if res.returncode != 0:
            print(f"❌ {name}: 未注册")
            continue
        keep = ("任务名", "TaskName", "状态", "Status", "下次运行时间",
                "Next Run Time", "上次运行时间", "Last Run Time",
                "上次结果", "Last Result")
        print(f"\n=== {name} ===")
        for line in (res.stdout or "").splitlines():
            if any(k in line for k in keep):
                print("  " + line.strip())
    print("\n提示：『上次结果 3』表示当时机器处于睡眠/锁屏/息屏，任务主动跳过了，"
          "不是失败。")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — Windows 计划任务安装")
    ap.add_argument("--install", action="store_true")
    ap.add_argument("--uninstall", action="store_true")
    ap.add_argument("--status", action="store_true")
    a = ap.parse_args()
    if os.name != "nt":
        print("仅支持 Windows")
        return 1
    if a.uninstall:
        return uninstall()
    if a.status:
        return status()
    if a.install:
        return install()
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
