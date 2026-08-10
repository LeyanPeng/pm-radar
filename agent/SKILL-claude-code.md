---
name: pm-radar
description: PM Radar 每日资讯简报。当用户说「今天的简报」「PM Radar」「今日资讯」「早报」「有什么值得看的」「跑一下简报」「生成今天的洞见」「pm radar」「我的日报」，或到了每日 08:00 定时任务触发时使用。本 skill 负责流水线的 Claude 侧：读取已打分的候选清单 → 抓原文 → 按三段式规范写行业洞见与新闻 → 渲染网页与 Markdown → 同步 Notion。抓取、打分、去重、配额分配由 Windows 计划任务在 07:40 用纯 Python 完成，不需要 Claude 在线。也用于「配置 Notion」「开启公众号抓取」「看权重面板」「回滚权重」等运维请求。
---

# PM Radar

面向 AI 产品经理的每日筛选与摘要产品。项目根目录：`C:\Users\22300\pm-radar`

## 分工

| 谁 | 什么时候 | 做什么 |
|---|---|---|
| Windows 计划任务 `PMRadar-Daily` | 每日 07:40 | `daily.py`：抓取 → 质量分析 → 广告判定 → 付费墙 → 去重 → 打分 → 配额分配 → 写入 `digests`（摘要留空） |
| Windows 计划任务 `PMRadar-Resume` | 每次登录 +3 分钟 | 补跑被睡眠/关机打断的阶段（已完成阶段不重跑） |
| **你（Claude）** | 每日 08:00 | 读微信订阅号（只有你有浏览器）→ 读 `data/shortlist.json` → 抓原文 → 写摘要 → 渲染 → 推 Notion |

纯 Python 的部分不需要你在线，所以电脑开着就一定有数据；你只负责写字那一段。

## 每日流程

### 0. 先检查机器状态与前置数据

```bash
cd C:\Users\22300\pm-radar
python scripts/powerguard.py --json
```

`active=false` 就停下，告诉用户当时机器处于睡眠/锁屏/息屏，不要强行跑。

```bash
python scripts/daily.py --resume
```

若 07:40 的任务已经跑完，这一步会全部 `⏭ 今日已完成` 秒过；若电脑当时关着，它会现在补跑。**不要跳过这一步**——它是"数据是否就绪"的唯一判据。

### 1. 读候选清单

```bash
python -c "import json;d=json.load(open('data/shortlist.json',encoding='utf-8'));print(json.dumps(d,ensure_ascii=False)[:200])"
```

`data/shortlist.json` 结构：
- `insights[]` — 20 篇，每条有 `id / tier(1-3) / title / url / source / lane(ai|biz) / weight_lane / tags / paywalled / paywall_resolution / is_explore / score / features`
- `news[]` — 30 条，每条有 `id / title / url / source / lane`

### 1.2 微信公众号：已全自动，你只需要看结果

**这一步不再需要你动手。** `daily.py` 的 `wechat` 阶段（07:40 那轮）已经跑完了整条
工作流。你要做的只是体检 + 看有没有该报的缺口：

```bash
python scripts/wechat_api.py --status
```

工作流长这样（`scripts/wechat_api.py`）——发现三级、取正文四级，都是先便宜的：

| 级 | 做什么 | 微信配额 |
|---|---|---|
| **A** | 订阅对账：白名单缺谁补谁 | 已订阅时 0 |
| **B1** | 读服务本地缓存 `/api/feed/articles.json` | **0** |
| **B2** | 库里已有的 mp.weixin 条目（aihot 带进来的） | 0 |
| **B3** | 直连 appmsg —— 只在 B1/B2 都空时打 | 每号每天≤1 |
| **C2** | 正文：服务端 `/api/article` | 1/篇 |
| **C3** | 正文兜底：wechat-reader 挂 CDP 的真实 Chrome，间隔 25 秒 | 1/篇 |
| **C4** | 正文兜底：`wechat_resolve.py` 去公开网络找整篇转载 | 0 |

限频时只有发现那一级瘫掉，正文照样能补，所以 C 阶梯可以单独跑：

```bash
python scripts/wechat_api.py --fill-bodies
```

**浏览器这条路你自己就能开**，不用等用户：`PMRadar-Chrome` 计划任务起的是常驻
Chrome，调试端口 **9333**（不是 9222——本机 Tabbit Browser 占着 9222，而且占的不是
DevTools，探 `/json/version` 会回 404，非常像"CDP 坏了"）。掉了就：

```bash
schtasks /Run /TN "PMRadar-Chrome"
```

**别用 `Start-Process` 起 Chrome**：那样起来的是当前会话的子进程，会话一结束就跟着死。

#### 已知的硬限制：虎嗅 / 36氪 的公众号列表读不到

两个号的 appmsg / appmsgpublish 都撞在微信的**账号级**限频上
（`ret=200013 freq control`，实测跨 24 小时未解）。撞上就退避，**绝不重试硬打**——
那个号是用户本人身份注册的，赔不起。

它们的**内容一点不缺**（官网近 14 天各 291 / 231 篇，正文齐全），丢的只是
「公众号今天选了哪篇」这个编辑信号。所以 `score.allocate` 有个替补分支：
公众号渠道没给出主文时，用同一家**官网当日最高分长文**顶上，标注写明「官网渠道」。
简报里照实这么显示，不要说成是公众号主文。

数字生命卡兹克只有公众号一条渠道，没有替补——它缺了就是真缺了，要写进权限清单。

### 1.5 精品必须有原文 —— 这是内容质量的总闸

**不许拿 aihot 的摘要当原文。** aihot 条目是别人文章的摘抄，它自带的 `url` 指向真正的
原文；公众号条目在库里也长期只有 60-150 字的二手摘要。二手摘要算不出深度分，
于是这些精品永远输给有全文的官网稿——8 篇卡兹克曾经一篇都没进过简报，就是这么来的。

跑摘要之前先确认原文在库里：

```bash
python scripts/collect.py --backfill-bodies        # 给只有摘要的行补原文
python scripts/qa_digest.py --check-bodies
python scripts/qa_digest.py --check-fresh-bodies   # 前一日新采的 ≥80%
```

`mp.weixin.qq.com/s/*` 普通 urllib 就能拿到全文（正文在 `<div id="js_content">`，
发布时间在 `var ct`），**不需要 CDP、不需要登录、没有封号风险**。
但它限流：间隔低于 2 秒会返回验证页，那个页面是 200 且正文为空，看起来像抓成功了。
`backfill_bodies` 已经给微信单独设了 2500ms。

x.com / twitter.com 静态层取不到正文，这是环境限制不是 bug；那类条目只进新闻。

### 2. 抓原文

对每篇洞见取正文。**优先 Jina 省 token**（限 20 RPM，串行）：

```bash
curl -s "https://r.jina.ai/<原文URL>" | head -c 20000
```

失败再用 WebFetch。已经有 `body_text` 的（见 DB）可以直接用，不必重抓。

`paywall_resolution` 以 `summary_only:` 开头的，说明已经找过开放渠道且没找到 —— **不要再去尝试绕过付费墙、不要找盗版镜像**，直接基于公开摘要写，并在输出里标注「仅基于公开摘要，未获取全文」。

### 3. 写摘要 —— 这一节的规则不可协商

#### 行业洞见（三段式，缺一不可）

**① 标题** — 中文。英文源在括号内保留原标题。

**② 值不值得看（2-3 句）** — 回答"核心观点是什么 + 谁该读"。
- 禁止"本文探讨了…""文章分析了…"这类空转句式
- 每个论断必须能在原文中定位

**③ 重要内容摘抄（3-6 条）** — **严格基于原文**：

- 摘抄**必须是原文直接引用**，加引号。删节用 `[…]` 标记，**只允许删，不允许改写**
- **不允许方括号插入**。`just 26% of Japanese companies [report the same]` 这种补全
  已经不是引用了 —— 2026-08-01 那期就是这么造出三条搜不到的"原文"。要么把原句
  引全，要么换一句能引全的
- **正文是哪种语言就引哪种语言**。库里只存了某条推文的中文译版，就引中文并在概括里
  说明；把它"还原"成英文属于凭空生成
- 写完必须跑 `qa_digest.py --check-complete`，`excerpt_fabricated` 必须是 0
- **原文有的话优先用原文的话**。只有当表述跨越多段、必须衔接时才允许自己组句，且该句要标为「衔接」而非引用
- 必须保留原文的**具体数字、专有名词、作者的原始论断措辞** —— 这些正是值得读的部分，一改写就没了
- **不得引入原文没有的信息**，包括看似合理的背景补充、行业常识、因果推断
- 交付前自检：每条摘抄能否在原文里 Ctrl+F 定位到？**不能就是幻觉，删掉重写**
- 验收标准：只读摘抄能否替代读全文？不能就重写

三档的承诺不同，写法也不同：

| 档 | 承诺 | 摘抄要求 |
|---|---|---|
| 第一档 · 必读 | 摘抄可代替读全文 | 5-6 条，覆盖全文骨架 |
| 第二档 · 值得读 | 先看概括再决定点开 | 3-4 条，覆盖核心论点 |
| 第三档 · 可扫读 | 扫标题与一句话即可 | 2-3 条 |

#### 新闻（2-3 句，不是标题的复述）

三件事必须都有，缺一条就是没写完：

1. **发生了什么** —— 主体 + 动作 + 原文里的关键数字
2. **背景** —— 这事发生在什么脉络里（前情、对比基准、政策/竞争环境）
3. **对 AI 产品经理的意义** —— 具体到会影响哪个决策：选型、成本、合规、交互设计…

财经/公告类新闻没有直接的产品意义时，**照实写它是什么**（市场情绪信号、监管执行力度、
产业侧观察样本），不要硬凑一个"对 PM 的启示"。硬凑就是编。

事实一律以原文措辞与数字为准。`qa_digest.py --check-complete` 会断言每条至少两句。

### 3.5 交付前必须自检（不做这一步等于没写）

```bash
python scripts/qa_digest.py --check-all
```

必须看到全绿，任一不达标退出码非 0。逐项含义：

| 指标 | 达标 | 不达标说明你漏了什么 |
|---|---|---|
| `前一日新采条目有原文` | ≥80% | **bodies 阶段没跑，或被排到了 quality 后面** |
| `公众号_有正文` | ≥40 | 精品还是二手摘要，选出来的东西会继续偏 |
| 直通漏掉 | 0 | 卡兹克/虎嗅/36氪 的当日主文或当日新增 aihot 精选没进去 |
| 洞见里体裁不符 | 0 | 快讯/聚合稿混进了长文区 |
| 洞见 AI:非AI | 10:10±1 | 配额跑偏 |
| 命中禁区的非 AI 条目 | 0 | 金融投资/房价/生活类混进来了 |
| `insights_headline/verdict/excerpt` | 20/20 | 有洞见只写了一半 |
| `news_verdict` | 30/30 | 有新闻只剩标题 |
| `english_untranslated` | 0 | 英文标题没翻 |
| `excerpt_fabricated` | 0 | **摘抄在原文里搜不到 —— 这是幻觉，必须回原文重写** |
| `excerpt_unverifiable` | 0 | 库里没正文可核对，先抓正文再写 |
| `missing_or_stale` | 0 | 有条目没日期或超出一周 |
| `in_digest`（笼统页） | 0 | SEO 概念页混进来了 |

`excerpt_too_few` 是提醒不是拦截：一档要 5-6 条，但若原文本身只有三句话
（比如一条官方推文），如实在概括里写明「以下摘抄已覆盖原文全部信息量」即可。

### 4. 写回数据库

```python
# scripts 目录已在 sys.path 中（用 _bootstrap）
import json, sys; sys.path.insert(0, "scripts")
import db
conn = db.connect()
conn.execute(
    "UPDATE digests SET headline=?, verdict=?, excerpt=? WHERE date=? AND article_id=?",
    (headline, verdict, json.dumps(quotes, ensure_ascii=False), date, article_id))
conn.commit()
```

`excerpt` 存 JSON 数组（每个元素一条摘抄）。

### 5. 渲染与推送

```bash
python scripts/render.py            # 生成 out/YYYY-MM-DD.html 和 .md
python scripts/permissions.py --check
```

然后确保网页版在跑（**不要加 `--open`**）：

```bash
python scripts/server.py
```

（若已在运行会提示端口占用并自动换端口，这不是错误。）

`--open` 会弹出浏览器标签页。这套流程每天自动跑，用户很可能正在做别的事，
弹窗就是打扰 —— 把地址写进汇报里让用户自己点，不要替他打开。
手动调试时想开就加，自动路径里不许有。

### 6. 汇报

给用户的话里必须包含：
- 今日洞见与新闻条数、AI︰非AI 比例
- **本次未获取的内容 + 需要开启什么权限**（`permissions.py --list` 的输出）—— 绝不因为权限问题默默放弃
- 网页地址 `http://127.0.0.1:8765`

**不要**在给用户的输出里出现：端点路径、raw 参数、SQL、退出码、文件路径以外的实现细节。

## 运维请求

### Notion 同步（两个库，已于 2026-08-01 建好）

| 库 | database_id | data_source_id |
|---|---|---|
| PM Radar 每日简报 | `7b96eb51-0112-4580-81bf-147aad6ae6d5` | `7df09f9a-9e28-439b-88c0-b7efc294cd49` |
| PM Radar 收藏库 | `cd1f5369-a686-4a86-b2ae-64194072bde2` | `65f29870-d6fe-442a-b519-3bb6abe84444` |

两库通过收藏库的「关联简报」双向 relation 连着（简报侧显示为「被收藏」）。
id 已写进 `config/settings.json` 的 `notion.*`，**不要重复建库**。

**每日同步的具体步骤不再写在这里** —— 2026-08-10 之前这份文档是唯一写着
完整步骤的地方，而每日 routine（`~/.claude/scheduled-tasks/pm-radar-daily/
SKILL.md`）只有一句「非空才同步」，没抄步骤过去，结果连续 3 天、170 篇
文章从未同步。**唯一事实源现在是 routine 那份文件的"Notion 同步"一节**，
这里只留库的身份信息（上表）备查，别在这两处各写一套、早晚又岔开。

`notion_sync.py` 本身不联网、不存 token —— 写库这一步只走连接器，
build 失败或没连上连接器都只是 payload 留在磁盘上，不会丢数据；
但**只有真的确认页面建成功之后才能跑 `--mark-synced`**，标记早了
等于把这次修的 bug 换个方式重犯一遍。

要重建库时才需要写回 id：

```bash
python -c "import sys;sys.path.insert(0,'.');from config import update_setting;update_setting('notion.database_id','<ID>')"
```

### 开启公众号抓取

**必须先原样展示风险提示**，用户确认后再执行：

> 温馨提示：部分站点对浏览器自动化操作检测严格，存在账号封禁风险。已内置防护措施但无法完全避免，继续操作即视为接受。

```bash
python scripts/permissions.py --enable-wechat-cdp
```

开启后，公众号抓取由你调用 `web-access` skill 完成（`config/sources.py` 里 `adapter="cdp"` 的源），抓到的条目按 S 层（`auto_pass=1`）入库。失败要降级到官网 + aihot，并在简报里说明，不要静默放弃。

### 看/回滚权重

```bash
python scripts/learn.py --run          # 从点击收藏更新权重
python scripts/learn.py --rollback 7   # 回滚到 v7
```

网页 `/weights` 有可视化面板和一键回滚。

### 深度算法标定（待办）

`textquality.py` 六项子指标的权重目前是先验值。用户给出各 10 篇「认可的好文章 / 觉得没用的文章」后：

```bash
python scripts/textquality.py --compare <好文URL> <差文URL>
python scripts/qa_length_bias.py       # 验收：字数不决定深度
```

按结果调 `config/settings.json` 的 `quality_weights`。当前 r(log字数, quality)=0.34。

## 不要做

- **不要改写原文摘抄**。这是产品的核心承诺，改写等于毁掉它
- **不要绕过付费墙**、不买订阅、不用盗版镜像
- **不要因为权限/登录/反爬受阻就静默跳过** —— 必须写进当日简报的权限清单
- **不要在机器睡眠/锁屏/息屏时跑流水线** —— 先过 `powerguard.py`
- **不要重复推送**：`published` 表是铁闸，不要手工往里塞或删
- **不要把 aihot 的 LLM 摘要当原文引用** —— 引用必须回到原文 URL 核对
