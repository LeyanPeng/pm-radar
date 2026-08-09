# -*- coding: utf-8 -*-
"""Chrome DevTools Protocol 客户端 —— 只用标准库。

**为什么要自己写**：pm-radar 的硬约束是零第三方依赖，而 CDP 的命令通道走
WebSocket，`websocket-client` / `playwright` 一个都不能装。好在客户端侧要用到的
WebSocket 子集很小：一次 HTTP Upgrade 握手 + 掩码文本帧 + 解帧，一百来行就够。
（DevTools 的 HTTP 端点只能开关标签页，拿不到渲染后的 DOM，所以绕不开 WebSocket。）

**为什么需要浏览器**：有三个信源静态层根本不可达 ——
虎嗅 /article/ 对 urllib 返回阿里云 WAF 的 JS 挑战页、知乎要执行脚本才出正文。
这不是「绕过防护」：WAF 的 JS 挑战本来就是给真实浏览器过的，我们让真实浏览器
去执行它，正是它设计上期望的路径；我们不解密、不伪造、不猜它的指纹算法。

浏览器由 `PMRadar-Chrome` 计划任务常驻：登录 +3 分钟拉起、30 分钟自愈，
用独立的配置目录，不碰用户日常在用的浏览器。
端口是 **9333 而不是 9222** —— 本机 Tabbit Browser 占着 9222，而且占的不是
DevTools，探 /json/version 会回 404，非常像「CDP 坏了」，很容易就此误判放弃。

    python scripts/cdp.py --health
    python scripts/cdp.py --fetch https://www.huxiu.com/article/
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import socket
import struct
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request

import _bootstrap  # noqa: F401

ENDPOINT = os.environ.get("PMRADAR_CDP", "http://127.0.0.1:9333")
CHROME_TASK = "PMRadar-Chrome"

UA_HINT = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/151.0.0.0 Safari/537.36")


# ---------------------------------------------------------------------------
# 最小 WebSocket 客户端
# ---------------------------------------------------------------------------

class WS:
    """够用就好：只做客户端、只发文本帧、只读单一连接。"""

    def __init__(self, url: str, *, timeout: float = 30.0):
        u = urllib.parse.urlparse(url)
        self.sock = socket.create_connection(
            (u.hostname, u.port or 80), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        path = u.path + (("?" + u.query) if u.query else "")
        req = (f"GET {path} HTTP/1.1\r\n"
               f"Host: {u.hostname}:{u.port}\r\n"
               "Upgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n")
        self.sock.sendall(req.encode())
        self._buf = b""
        while b"\r\n\r\n" not in self._buf:
            chunk = self.sock.recv(4096)
            if not chunk:
                raise ConnectionError("握手时连接被关闭")
            self._buf += chunk
        head, _, rest = self._buf.partition(b"\r\n\r\n")
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise ConnectionError(f"握手失败: {head.splitlines()[0]!r}")
        self._buf = rest

    def _recv_exact(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise ConnectionError("读取时连接被关闭")
            self._buf += chunk
        out, self._buf = self._buf[:n], self._buf[n:]
        return out

    def send(self, text: str) -> None:
        payload = text.encode()
        n = len(payload)
        # 客户端发的帧必须掩码，这是协议硬性要求，不掩码 Chrome 直接断开
        header = bytearray([0x81])
        if n < 126:
            header.append(0x80 | n)
        elif n < (1 << 16):
            header.append(0x80 | 126)
            header += struct.pack(">H", n)
        else:
            header.append(0x80 | 127)
            header += struct.pack(">Q", n)
        mask = os.urandom(4)
        header += mask
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(bytes(header) + masked)

    def recv(self) -> str:
        """收一条完整消息（会自动拼接分片帧）。"""
        chunks: list[bytes] = []
        while True:
            b0, b1 = self._recv_exact(2)
            fin, opcode = b0 & 0x80, b0 & 0x0F
            ln = b1 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._recv_exact(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._recv_exact(8))[0]
            data = self._recv_exact(ln) if ln else b""
            if opcode == 0x8:                       # close
                raise ConnectionError("对端关闭了连接")
            if opcode == 0x9:                       # ping → pong
                continue
            if opcode in (0x0, 0x1, 0x2):
                chunks.append(data)
                if fin:
                    return b"".join(chunks).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.sock.close()
        except OSError:
            pass


# ---------------------------------------------------------------------------
# CDP 会话
# ---------------------------------------------------------------------------

def _http(path: str, *, method: str = "GET", timeout: int = 10):
    req = urllib.request.Request(ENDPOINT + path, method=method)
    # 必须绕开系统代理：本机 127.0.0.1 走代理会被拒，报错长得像「CDP 没开」
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    with opener.open(req, timeout=timeout) as f:
        raw = f.read().decode("utf-8", "ignore")
    try:
        return json.loads(raw)
    except ValueError:
        return raw


def health() -> tuple[bool, str]:
    try:
        v = _http("/json/version", timeout=6)
    except (urllib.error.URLError, OSError, TimeoutError) as e:
        return False, f"连不上 {ENDPOINT}（{e.__class__.__name__}）"
    if not isinstance(v, dict) or "Browser" not in v:
        # 9222 上的 Tabbit 就是这个表现：端口通、但不是 DevTools
        return False, f"{ENDPOINT} 有东西在听，但不是 DevTools（回的是 {str(v)[:60]}）"
    return True, v["Browser"]


def wake(*, wait_sec: int = 25) -> bool:
    """浏览器掉了就地拉起。用 schtasks，**不能用 Start-Process**——
    后者起来的是当前会话的子进程，会话一结束就跟着死（这个坑踩过两次）。"""
    try:
        subprocess.run(["schtasks", "/Run", "/TN", CHROME_TASK],
                       capture_output=True, timeout=20,
                       **_bootstrap.no_window())
    except (OSError, subprocess.TimeoutExpired):
        return False
    for _ in range(wait_sec):
        time.sleep(1)
        if health()[0]:
            return True
    return False


class _Browser:
    """浏览器级连接，只用来开/关后台标签页。"""

    def __init__(self, *, timeout: float = 20.0):
        v = _http("/json/version", timeout=8)
        url = (v or {}).get("webSocketDebuggerUrl")
        if not url:
            raise ConnectionError("拿不到浏览器级 WebSocket 端点")
        self.ws = WS(url, timeout=timeout)
        self._seq = 0

    def call(self, method: str, params: dict | None = None):
        self._seq += 1
        mid = self._seq
        self.ws.send(json.dumps({"id": mid, "method": method,
                                 "params": params or {}}))
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result") or {}

    def close(self) -> None:
        self.ws.close()


class Tab:
    """一个临时标签页。用完即关，免得攒一堆看不见的窗口。

    **开在后台，不抢焦点。** 原先用 HTTP 的 `PUT /json/new`，那个端点开出来的
    标签页会把整个 Chrome 窗口顶到最前面 —— 每天 07:40 抓一轮，用户正在干活时
    屏幕上会毫无征兆地弹出一个浏览器窗口，非常打扰。
    改走 CDP 的 `Target.createTarget` 并传 `background=true`：同样是新标签页，
    但不激活、不置前，用户完全无感。
    """

    def __init__(self, *, timeout: float = 30.0):
        self._browser = _Browser(timeout=timeout)
        try:
            r = self._browser.call("Target.createTarget",
                                   {"url": "about:blank", "background": True})
            self.id = r.get("targetId")
            if not self.id:
                raise ConnectionError(f"开标签页失败: {str(r)[:120]}")
        except Exception:
            self._browser.close()
            raise
        host = ENDPOINT.split("//", 1)[-1]
        self.ws = WS(f"ws://{host}/devtools/page/{self.id}", timeout=timeout)
        self._seq = 0

    def call(self, method: str, params: dict | None = None,
             *, wait: bool = True):
        self._seq += 1
        mid = self._seq
        self.ws.send(json.dumps({"id": mid, "method": method,
                                 "params": params or {}}))
        if not wait:
            return None
        # 事件和响应共用一条通道，得按 id 认领自己的那条
        while True:
            msg = json.loads(self.ws.recv())
            if msg.get("id") == mid:
                if "error" in msg:
                    raise RuntimeError(f"{method}: {msg['error']}")
                return msg.get("result")

    def evaluate(self, expr: str):
        r = self.call("Runtime.evaluate",
                      {"expression": expr, "returnByValue": True,
                       "awaitPromise": True})
        return ((r or {}).get("result") or {}).get("value")

    def close(self) -> None:
        self.ws.close()
        try:
            self._browser.call("Target.closeTarget", {"targetId": self.id})
        except (ConnectionError, RuntimeError, OSError, ValueError):
            try:                       # 兜底：浏览器级连接断了就走 HTTP 关
                _http(f"/json/close/{self.id}")
            except (urllib.error.URLError, OSError):
                pass
        finally:
            self._browser.close()


def sleep_off() -> bool:
    """流水线用完就把这个 Chrome 关掉。

    它是干活用的浏览器，不是用户的浏览器。以前挂登录触发器常驻，用户开机就
    看到一个自己不认识的 Chrome 一直开着（2026-08-09 提出）。现在改成
    `wake()` 按需拉起、跑完 `sleep_off()` 送走，机器上不留常驻进程。

    登录态在磁盘 profile（`~/.wechat-reader/profiles/default`）里，关掉不丢 ——
    实测重新 wake() 之后知乎的 z_c0 还在。

    **绝不能用 `taskkill /IM chrome.exe`** —— 那会连用户自己开着的 Chrome
    一起杀掉。只能顺着调试端口发 `Browser.close`：那个 WebSocket 端点是这个
    实例独有的，命令只作用在它身上，用户那些窗口碰都碰不到。
    """
    if not health()[0]:
        return True                     # 本来就没在跑
    try:
        b = _Browser(timeout=8)
        try:
            b.call("Browser.close")
        finally:
            b.close()
    except Exception:                                        # noqa: BLE001
        return False
    for _ in range(10):
        time.sleep(0.5)
        if not health()[0]:
            return True
    return False


def fetch(url: str, *, timeout: int = 35, settle: float = 2.5,
          autostart: bool = True) -> tuple[str, str]:
    """(渲染后的 HTML, 状态)。状态原样透出，便于区分「取到了」和「浏览器没开」。

    等的是 readyState==complete 再加一段静置：WAF 的 JS 挑战会在 load 之后
    再跳一次，太早取 DOM 拿到的是挑战页本身而不是文章 —— 那个页面 200、有内容，
    看起来跟抓成功一模一样，是最容易误判的一种失败。
    """
    ok, msg = health()
    if not ok and autostart:
        ok = wake()
        msg = health()[1]
    if not ok:
        return "", f"browser_not_ready: {msg}"
    tab = None
    try:
        tab = Tab(timeout=timeout)
        tab.call("Page.enable")
        tab.call("Page.navigate", {"url": url})
        deadline = time.time() + timeout
        while time.time() < deadline:
            if tab.evaluate("document.readyState") == "complete":
                break
            time.sleep(0.4)
        else:
            return "", "timeout"
        time.sleep(settle)
        html = tab.evaluate("document.documentElement.outerHTML") or ""
        return html, "ok" if html else "empty"
    except (ConnectionError, RuntimeError, OSError, TimeoutError) as e:
        return "", f"cdp_error: {e.__class__.__name__}: {e}"
    finally:
        if tab is not None:
            tab.close()


def show(url: str, *, off: bool = False) -> int:
    """把常驻浏览器窗口挪回屏幕内并打开 `url`，供人工登录用。

    这个 Chrome 平时被有意挪到屏幕外（`--window-position=-32000,-32000`），
    免得每天自动干活时弹到用户面前。但它用的是**独立的配置目录**，cookie 跟
    日常浏览器完全隔离 —— 需要登录某个站点时，必须在**这个**实例里登录，
    在别的浏览器里登录它看不到。所以得有个把它请回台前的开关。

    登录完记得 `--hide` 送回屏幕外，否则它会一直杵在那儿。
    """
    ok, msg = health()
    if not ok and not wake():
        print(f"❌ 浏览器没起来：{msg}")
        return 1
    b = _Browser()
    try:
        # 先要有一个页面 target —— Browser.getWindowForTarget 必须指到具体页面，
        # 不给 targetId 时它去问「当前 target」，而浏览器级连接自己不是页面，
        # 于是报 No web contents in the target。
        pages = [t for t in (b.call("Target.getTargets").get("targetInfos") or [])
                 if t.get("type") == "page"]
        tid = (pages[0]["targetId"] if pages else
               b.call("Target.createTarget",
                      {"url": url, "background": False}).get("targetId"))
        wid = b.call("Browser.getWindowForTarget", {"targetId": tid}).get("windowId")
        bounds = ({"left": -32000, "top": -32000, "width": 1280, "height": 900}
                  if off else
                  {"left": 80, "top": 60, "width": 1280, "height": 900,
                   "windowState": "normal"})
        b.call("Browser.setWindowBounds", {"windowId": wid, "bounds": bounds})
        if off:
            print("✅ 已送回屏幕外，不会再挡你")
            return 0
        if pages:      # 复用已有页面时才需要单独开标签页（这里故意抢焦点）
            b.call("Target.createTarget", {"url": url, "background": False})
        b.call("Target.activateTarget", {"targetId": tid})
        print(f"✅ 窗口已移到屏幕内，并打开：{url}")
        print("   在这个窗口里完成登录，然后回来跑：")
        print("   python scripts/cdp.py --hide")
        return 0
    finally:
        b.close()


def cookies_for(url: str, *, timeout: int = 40) -> list[str]:
    """这个站在常驻浏览器里都有哪些 cookie 名 —— 用来判断到底登没登上。

    **必须走 CDP 的 Storage.getCookies，不能用 document.cookie。**
    登录态那几个关键 cookie（知乎 `z_c0`、微信读书 `wr_vid`/`wr_skey`）都是
    HttpOnly，JS 根本读不到 —— 拿 document.cookie 去判断会得出「没登录」的
    错误结论，而用户明明已经登录了。这个坑我踩过一次，差点让用户白登两遍。
    """
    ok, _ = health()
    if not ok and not wake():
        return []
    host = urllib.parse.urlparse(url).hostname or ""
    root = ".".join(host.split(".")[-2:]) if host.count(".") >= 1 else host
    tab = None
    try:
        tab = Tab(timeout=timeout)          # 先访问一次，确保该域的 cookie 已加载
        tab.call("Page.enable")
        tab.call("Page.navigate", {"url": url})
        deadline = time.time() + timeout
        while time.time() < deadline:
            if tab.evaluate("document.readyState") == "complete":
                break
            time.sleep(0.4)
        time.sleep(1.5)
        got = tab.call("Storage.getCookies") or {}
        return sorted({c["name"] for c in (got.get("cookies") or [])
                       if root and root in (c.get("domain") or "")})
    except (ConnectionError, RuntimeError, OSError):
        return []
    finally:
        if tab is not None:
            tab.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="CDP 取页（零依赖）")
    ap.add_argument("--health", action="store_true")
    ap.add_argument("--fetch")
    ap.add_argument("--show", metavar="URL",
                    help="把常驻浏览器移到屏幕内并打开 URL（人工登录用）")
    ap.add_argument("--hide", action="store_true",
                    help="登录完把窗口送回屏幕外")
    ap.add_argument("--cookies", metavar="URL",
                    help="看这个站在常驻浏览器里有哪些 cookie（判断登录态）")
    ap.add_argument("--timeout", type=int, default=35)
    a = ap.parse_args()
    if a.hide:
        return show("about:blank", off=True)
    if a.show:
        return show(a.show)
    if a.cookies:
        names = cookies_for(a.cookies)
        print(f"{a.cookies} 的 cookie：{', '.join(names) if names else '(空)'}")
        return 0 if names else 1
    if a.fetch:
        html, st = fetch(a.fetch, timeout=a.timeout)
        print(f"状态 {st} · {len(html)} 字符")
        if html:
            import re
            t = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
            print("标题:", (t.group(1).strip()[:80] if t else "—"))
        return 0 if st == "ok" else 1
    ok, msg = health()
    print(("✅ " if ok else "❌ ") + f"{ENDPOINT} · {msg}")
    if not ok:
        print(f"拉起：schtasks /Run /TN {CHROME_TASK}")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
