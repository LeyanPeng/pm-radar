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

# WECHAT_TASK 只剩一个用途：把历史上装过的那个任务删掉。
# 公众号取数服务（~/tools/wechat-download-api）2026-08-09 起不再注册、不再启动
# —— 它起来就崩、端口都没占上，却被「失败每 15 分钟重试」拉着反复弹窗，
# 用户没打开本产品也一直被打断。微信渠道整体停用，见 adapters/http.py。

# CDP Chrome。现在服务的是知乎镜像（HttpOnly 的 z_c0 只能走 CDP 读）和
# m.huxiu.com 板块（静态抓取被拦），跟公众号已经没有关系了。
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
    <Hidden>true</Hidden>
    <RunOnlyIfIdle>false</RunOnlyIfIdle>
    <WakeToRun>false</WakeToRun>
    <ExecutionTimeLimit>{limit}</ExecutionTimeLimit>
    <Priority>7</Priority>
    <!-- 不设 RestartOnFailure。原来是「失败每 15 分钟重试、最多 3 次」，
         听起来稳妥，实际是台骚扰机器：微信取数服务起来就崩，于是每 15 分钟
         被拉起一次、闪一个窗口，用户没打开本产品却整天被打断。
         这套流水线本来就有更好的补偿机制 —— StartWhenAvailable 会补跑错过的，
         登录续跑任务会接上断点，都不需要靠盲目重试。 -->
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


# CDP Chrome 没有触发器 —— 它由 `cdp.wake()`（schtasks /Run）按需拉起。
# 以前挂登录触发器 + 每 30 分钟自愈，结果每次开机都冒出一个用户不认识的
# 浏览器窗口、还一直挂着。实测按需拉起 1.3 秒起来，磁盘 profile 里的登录态不丢。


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
                          **_bootstrap.no_window())


def _register(name: str, desc: str, triggers: str | None, args: str,
              limit: str = "PT2H", python: str | None = None,
              cwd: str | None = None) -> tuple[bool, str]:
    """`limit` is ExecutionTimeLimit. The web server needs PT0S (no limit) —
    at PT2H Windows kills it every two hours and the page goes dead.

    `triggers=None` 注册一个**没有触发器**的任务：它不会自己启动，只能由
    `schtasks /Run` 拉起（`cdp.wake()` 就是这么用的）。CDP Chrome 走这条路，
    免得每次开机冒出一个用户不认识的浏览器窗口。
    """
    user = _user()
    xml = TASK_XML.format(
        desc=sx.escape(desc),
        triggers="" if triggers is None else triggers.format(user=sx.escape(user)),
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

    # 公众号取数服务**不再注册**。微信渠道 2026-08-09 已停用，而这个任务留在
    # 系统里造成了实际骚扰：服务起来就崩、端口 5000 都没占上，任务计划程序按
    # RestartCount=3 / 每 15 分钟拉一次，每次弹一个窗口 —— 用户根本没打开本产品，
    # 却整天被它打断。装过的旧任务由 `--uninstall` 或本函数开头的清理删掉。
    _run(["schtasks", "/Delete", "/TN", WECHAT_TASK, "/F"])

    if CHROME_EXE:
        ok5, m5 = _register(
            CHROME_TASK,
            f"PM Radar 用的 CDP Chrome（端口 {CHROME_PORT}，独立配置目录，按需启动）",
            # **不给触发器**：这个 Chrome 只在流水线真的要用浏览器时才起
            # （cdp.wake() 走 `schtasks /Run`，无触发器的任务照样能被拉起，
            # 实测 1.3 秒起来、登录态在磁盘 profile 里不会丢）。
            # 以前挂的是登录触发器，于是每次开机都冒出一个用户不认识的 Chrome。
            None,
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
        print("  • 单次最长 2 小时；失败不自动重试（错过的靠补跑与断点续跑接上）")
        print("  • 任务全部 Hidden，CDP Chrome 无触发器、只在流水线要用时按需拉起")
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
    # 不列 WECHAT_TASK —— 它已经不该存在了，列出来只会让人以为还缺一个。
    for name in (DAILY_TASK, RESUME_TASK, SERVER_TASK, CHROME_TASK):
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
