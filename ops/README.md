# ops/ — 机器相关的那一层

`pm-radar/` 的 Python 代码是跨平台的（零依赖、无绝对路径）。**只有这一层绑 Windows。**
换到 macOS / Linux 时，需要替换的就是这个目录里的东西，代码本身不用动。

---

## 目录

| 文件 | 是什么 |
|---|---|
| `tasks/*.xml` | 五个 Windows 计划任务定义，已脱敏（SID/用户名/家目录换成占位符） |
| `claude-code-settings.json` | Claude Code 的命令白名单，仅供参考 —— 别的工具有自己的机制 |

---

## 五个计划任务

| 任务 | 触发 | 干什么 |
|---|---|---|
| `PMRadar-Daily` | 每日 07:40 | `daily.py`：抓取 → 打分 → 定版（纯 Python，不需要 agent） |
| `PMRadar-Resume` | 每次登录 +3 分钟 | 补跑被睡眠/关机打断的阶段 |
| `PMRadar-Server` | 登录后常驻 | `server.py`，网页版 127.0.0.1:8765 |
| `PMRadar-WeChatAPI` | 登录 +2 分钟，30 分钟自愈 | 公众号取数服务（在 `~/tools/`，非本仓库） |
| `PMRadar-Chrome` | 登录 +3 分钟，30 分钟自愈 | 常驻 Chrome，调试端口 **9333**，供 `scripts/cdp.py` 用 |

### 安装

```bash
python scripts/install_schedule.py --install
python scripts/install_schedule.py --status
```

`install_schedule.py` 会用当前机器的实际路径生成 XML 再注册，所以 `tasks/*.xml`
里的占位符不用手工替换 —— 那几份是**留档和给别的平台做参照**用的。

### 几个踩过的坑，换平台时同样适用

- **常驻进程必须由调度器拉起，不能由会话拉起。** 用 `Start-Process` / `nohup` 起的
  进程是当前会话的子进程，会话一结束就跟着死。Windows 上用 `schtasks /Run`，
  macOS 用 `launchd`，Linux 用 `systemd --user`
- **调试端口用 9333 不用 9222。** 本机 Tabbit Browser 占着 9222，而且占的不是
  DevTools —— 探 `/json/version` 会回 404，看起来非常像「CDP 坏了」，很容易误判
- **那个 Chrome 绝不能抢焦点。** 它每天 07:40 自动干活，用户很可能正在打字。
  要堵两处，少一处都会弹窗：
  1. 窗口本身：启动参数带 `--window-position=-32000,-32000`（挪出可视区）。
     不用 `--headless` —— 微信那道验证是在这个已登录会话里人工过的，
     headless 会另起上下文，等于把好不容易过掉的验证丢掉
  2. 新标签页：`scripts/cdp.py` 用 CDP 的 `Target.createTarget` 传 `background=true`，
     **不要用 HTTP 的 `PUT /json/new`** —— 那个端点开出来的标签页会把整个窗口顶到最前
  改完实测：取页 240KB 成功，前台窗口仍是原来那个应用
- **守护型任务的 `ExecutionTimeLimit` 要设 `PT0S`（无限）**，否则调度器会在默认
  72 小时后把它杀掉，退出码长得像崩溃
- `WakeToRun=false` + `powerguard` 双保险：不在睡眠/锁屏/息屏时干活

---

## 换到 macOS / Linux 要改什么

代码层面只有这几处摸了 Windows API，都已经隔离好：

| 文件 | Windows 相关的部分 | 换平台怎么办 |
|---|---|---|
| `scripts/powerguard.py` | `ctypes.windll` 查空闲时间/电源/锁屏 | 已有 `IS_WINDOWS` 分支；非 Windows 直接返回 active |
| `scripts/install_schedule.py` | 整个文件都是 `schtasks` | 重写成 launchd/systemd，或干脆用 cron |
| `scripts/cdp.py` | `wake()` 调 `schtasks /Run` | 换成对应的服务拉起命令 |
| `scripts/wechat_api.py` | `wake_service()` 同上 | 同上 |

其余 30 多个 Python 文件不含任何平台相关代码。

---

## 外部服务（不在本仓库里）

这两个是第三方项目，因为有重依赖所以刻意装在仓库外，通过 localhost HTTP 通信。
**它们的凭证和登录态没有、也不该被打包。**

| 服务 | 位置 | 作用 |
|---|---|---|
| [wechat-download-api](https://github.com/tmwgsicp/wechat-download-api) | `~/tools/wechat-download-api` | 公众号列表与正文，AGPL-3.0 |
| [wechat-reader](https://github.com/xiguawang/wechat-reader) | `~/tools/wechat-reader` | 公众号长链正文兜底（挂 CDP 读） |

接手方要自己准备的：

1. **公众号取数服务的登录态** —— 需要一个公众号管理员微信扫码，凭证约 4 天过期。
   `~/tools/wechat-download-api/.env` 里有 token/cookie，**属于机密，没有打包**
2. **Chrome 用户目录** `~/.wechat-reader/profiles/default` —— 里面是浏览器会话，
   **属于机密，没有打包**。首次要在那个 Chrome 里手动过一次微信验证
3. 不需要这两个也能跑：缺了只影响公众号那一路，其余 40 多个信源照常

`.env` 里三个设置是按「最少请求」调过的，换机器时记得照抄（原因写在文件注释里）：
`RSS_POLL_INTERVAL=14400`、`ARTICLES_PER_POLL=5`、`RSS_FETCH_FULL_CONTENT=false`。
`PROXY_URLS` **刻意留空** —— 走它的请求都带着公众平台登录 Cookie。
