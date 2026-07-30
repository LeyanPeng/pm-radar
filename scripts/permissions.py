# -*- coding: utf-8 -*-
"""Permission self-check — never fail silently.

The user's rule: 提醒我需要开启的权限，而不是因为权限问题默默放弃.

So every capability that can be blocked has an entry here with three fields the
user actually needs: what is missing, how to turn it on, and what it costs to
leave it off. Unresolved entries are pinned to the top of the digest page and
the top of the exported Markdown, every single day, until fixed.

Run:
    python scripts/permissions.py --check
    python scripts/permissions.py --list
    python scripts/permissions.py --enable-wechat-cdp     # after reading the risk
"""
from __future__ import annotations

import argparse
import os
import socket
import subprocess
import sys

import _bootstrap  # noqa: F401

import db
import powerguard
from config import settings, update_setting

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

WEB_ACCESS_RISK = (
    "温馨提示：部分站点对浏览器自动化操作检测严格，存在账号封禁风险。"
    "已内置防护措施但无法完全避免，继续操作即视为接受。"
)


def _run(cmd, timeout=40):
    try:
        return subprocess.run(cmd, capture_output=True, text=True, timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception:
        return None


# ---------------------------------------------------------------------------
# individual checks
# ---------------------------------------------------------------------------

def check_chrome_cdp(conn) -> bool:
    """Is a Chrome remote-debugging endpoint reachable?"""
    ok = False
    for port in (9222, 3456):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=1.5):
                ok = True
                break
        except OSError:
            continue
    if ok:
        db.clear_permission_issue(conn, "chrome_cdp")
    else:
        db.record_permission_issue(
            conn, "chrome_cdp",
            "浏览器 CDP 未连接",
            "缺少：知乎 Khazix、虎嗅首页金刚位、DataCamp 播客"
            "（这三个源静态抓取分别被 403 / 阿里云 WAF / 反爬拦截）",
            "运行 web-access skill 的 check-deps.mjs，在 Chrome 弹窗点『允许』；"
            "若无弹窗，打开 chrome://inspect/#remote-debugging 勾选"
            "『Allow remote debugging for this browser instance』后重试。",
        )
    return ok


def check_wechat_cdp(conn) -> bool:
    on = settings()["wechat"]["cdp_enabled"]
    if on:
        db.clear_permission_issue(conn, "wechat_cdp")
    else:
        db.record_permission_issue(
            conn, "wechat_cdp",
            "微信公众号原文抓取未开启（默认关闭）",
            "缺少：数字生命卡兹克 / 36氪 / 虎嗅 / 鸟哥笔记 的公众号推文原文。"
            "目前这四个号只有官网版本 + aihot 已收录的部分，"
            "只发公众号不发官网的文章会漏掉。",
            "确认风险后运行：python scripts/permissions.py --enable-wechat-cdp"
            f"（风险提示：{WEB_ACCESS_RISK}）",
        )
    return on


def check_schtasks(conn) -> bool:
    res = _run(["schtasks", "/Query", "/TN", "PMRadar-Daily"])
    ok = bool(res and res.returncode == 0)
    if ok:
        db.clear_permission_issue(conn, "schtasks")
    else:
        db.record_permission_issue(
            conn, "schtasks",
            "Windows 计划任务未注册",
            "07:40 的静默抓取不会自动跑，也不会在重新登录后续跑；"
            "只能手动执行 python scripts/daily.py",
            f"运行：python {os.path.join(ROOT, 'scripts', 'install_schedule.py')}"
            " --install（若提示权限不足，用管理员身份的 PowerShell 再跑一次）",
        )
    return ok


def check_notion(conn) -> bool:
    cfg = settings()["notion"]
    ok = bool(cfg.get("enabled") and cfg.get("database_id"))
    if ok:
        db.clear_permission_issue(conn, "notion")
    else:
        db.record_permission_issue(
            conn, "notion",
            "Notion 同步未配置数据库",
            "每日简报不会同步到 Notion（网页版与 Markdown 存档不受影响）",
            "连接器本身已授权可用。让 Claude 执行 pm-radar skill 的"
            "『首次配置 Notion』步骤，它会建好数据库并把 id 写回 settings.json。",
        )
    return ok


def check_port(conn) -> bool:
    cfg = settings()["server"]
    for p in [cfg["port"], *cfg["fallback_ports"]]:
        try:
            s = socket.socket()
            s.bind((cfg["host"], p))
            s.close()
            db.clear_permission_issue(conn, "port")
            return True
        except OSError:
            continue
    db.record_permission_issue(
        conn, "port", "本地端口全部被占用",
        f"网页版无法启动（已尝试 {cfg['port']} 与 {cfg['fallback_ports']}）",
        "关闭占用这些端口的程序，或在 config/settings.json 的 server.port 换一个端口。")
    return False


def check_power(conn) -> bool:
    act = powerguard.check()
    # Not a permission — informational only, so it never lands in the checklist.
    return act.active


CHECKS = [
    ("浏览器 CDP", check_chrome_cdp),
    ("微信公众号抓取", check_wechat_cdp),
    ("Windows 计划任务", check_schtasks),
    ("Notion 同步", check_notion),
    ("本地端口", check_port),
]


def run_all(conn, *, verbose: bool = True) -> dict:
    results = {}
    for label, fn in CHECKS:
        ok = fn(conn)
        results[label] = ok
        if verbose:
            print(f"  {'✅' if ok else '⚠️ '} {label}")
    act = powerguard.check()
    if verbose:
        print(f"  {'✅' if act.active else '⏸ '} 机器状态：{act.reason}")
    return results


def show_list(conn) -> None:
    rows = conn.execute(
        "SELECT key,title,impact,howto,ts FROM permission_issues WHERE resolved=0"
        " ORDER BY ts").fetchall()
    if not rows:
        print("\n✅ 没有待处理的权限问题")
        return
    print(f"\n需要你开启的 {len(rows)} 项（会常驻在简报页顶部，直到解决）：\n")
    for i, r in enumerate(rows, 1):
        print(f"{i}. {r['title']}")
        print(f"   缺什么：{r['impact']}")
        print(f"   怎么开：{r['howto']}\n")


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 权限自检")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--list", action="store_true")
    ap.add_argument("--enable-wechat-cdp", action="store_true")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)

    if a.enable_wechat_cdp:
        print(WEB_ACCESS_RISK)
        update_setting("wechat.cdp_enabled", True)
        db.clear_permission_issue(conn, "wechat_cdp")
        print("\n✅ 已开启。下次抓取会尝试用 web-access CDP 取公众号原文；"
              "失败会自动降级到官网 + aihot，不会阻塞简报。")
        print("   关闭：把 config/settings.json 的 wechat.cdp_enabled 改回 false")
        return 0

    if a.check or not (a.list):
        print("权限自检：")
        run_all(conn)
    show_list(conn)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
