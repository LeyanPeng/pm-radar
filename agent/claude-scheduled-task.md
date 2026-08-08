---
name: pm-radar-daily
description: 每日 08:00 生成 PM Radar 简报：补跑流水线 → 按 settings 里的配额写三段式摘要 → 验收 → 渲染
---

生成今天的 PM Radar 每日简报。项目根目录 `C:\Users\22300\pm-radar`。

**唯一事实源是仓库里的 `AGENTS.md`**（三条红线、判卷文件、验收命令）。开工先读它，
以及 `agent/SKILL-claude-code.md`（本工具专用的完整流程）。这两份都在仓库里，
不在 `~/.claude/` —— 那边只剩一个指路牌。

**执行方式**：先单独执行 `cd C:\Users\22300\pm-radar`，不要用 `;` 或 `&&` 跟后面的
命令拼行；之后每条 `python scripts/*.py` 各自单独执行。这是为了匹配权限白名单
（按命令前缀匹配），拼行会导致每天都弹确认。

---

## 1. 门禁

`python scripts/powerguard.py --json`

`active=false` 就停下，告诉用户当时机器在睡眠/锁屏/息屏，**不要强行跑**。

## 2. 数据就绪（重活 07:40 已经做完，这一步通常秒过）

`python scripts/daily.py --resume`

补跑被打断的阶段，已完成的会 `⏭ 今日已完成` 跳过。这是「数据是否就绪」的唯一判据。

常驻浏览器会不定期自己退出。流水线里已内置自动拉起，看到相关告警就手动补一句：
`schtasks /Run /TN "PMRadar-Chrome"`

### 三个必收号的来源已经固定（2026-08-08 定，不要改）

| 号 | 从哪读 | 怎么选 |
|---|---|---|
| 数字生命卡兹克 | **知乎专栏全量**（`scripts/zhihu_mirror.py`） | 他的知乎是公众号的完整镜像，逐日一一对应。当日那篇进直通位 |
| 虎嗅 | **m.huxiu.com 板块**（`scripts/huxiu_sections.py`） | 每个板块**排在最前、版面最大**的那篇（实测 448-492px vs 其余 174px）固定纳入；同板块其余文章进候选池正常评分 |
| 36氪 | **它自己的热榜** `36kr_hot` | 榜单最靠前的进直通位 |

**微信公众号那条路已放弃。** 文章列表接口撞账号级限频，拿全新凭证复验仍被限，
免登录替代逐条试过全废（`python scripts/wechat_api.py --diagnose` 有完整实测表）。
不要再去试，也不要因为「公众号没数据」而报错——那是既定状态。

虎嗅**只取这四个板块**的头条：商业消费 103 / 前沿科技 105（AI 内容在这里）/
出海 114 / 社会文化 106。金融财经、观点、3C数码**不要**（2026-08-08 用户点名删）。
虎嗅没有独立的 AI、互联网、深度板块 —— AI 归在前沿科技，「深度」是文章标签不是板块。

### 当前处于「初期放量」阶段

配额是 24 洞见 + 36 新闻（比常态多约 20%），`explore_slots=4`。
目的是给偏好学习多喂样本：点赞/收藏/忽略都回流 `learn.py`。
等 affinity 收敛、`learn.py --simulate` 稳定之后可以调回 20+30 甚至更少 ——
**调的是 `config/settings.json` 的 quota，不要在提示词里写死条数。**

候选池页 `/pool` 列出当日**全部**候选（几百条），是比简报大得多的反馈面。
汇报时提醒用户：简报只是精选，想让系统更快摸清口味就去候选池点几下。

反馈动作现在有四种，都进 `events` 表：点开原文 / ☆收藏 / ✕没用 /
**展开「精华摘抄」**（`expand`，2026-08-08 新增）。简报页的摘抄默认收起，
点开这个动作本身就是「这条我要细看」的表态，`min_events_to_update` 的计数
把它算在内。

### 偏好学习的周期是刻意拉长的

维度权重**每 7 天才重拟一次**（`learning.weight_update_interval_days`），
不是每天。`learn.py --run` 每天照跑，但没到周期就只刷新亲和度、不动权重，
输出会写明「距上次重拟 N 天」——**那不是错误，不要加 `--force` 去绕过它。**

原因：一屏 60 条，用户没读完是常态。旧规则把「曝光了没点」一律记成负证据，
2026-08-08 当天 297 次曝光 0 次点击，`aihot_selected` 被压到后验 0.023 ——
展示得最多的信源反而被学成最不喜欢的。现在两道闸：当天完全没有互动的日期，
其曝光不算负证据；算得上的也只按 0.25 折算。

## 3. 读候选

读 `data/shortlist.json`，**以里面的实际条数为准**（配额定义在
`config/settings.json` 的 `quota` 段，现读，不要背）。

> 不要把条数写死在心里。这条 routine 上一版写的是「12 篇 + 20 条」，配额改成
> 24+36 了它还在按旧数字办事；这一段自己也曾写死「20+30」，同一个坑踩了两次。
> 数量类的东西一律现读。
每条带 `id / tier / title / url / source / lane / genre / must_include / paywalled / score`。

`must_include` 非空的是直通位（三个必收公众号的当日主文 + aihot 精选），
它们不参与权重竞争，但仍要过广告与去重。

## 4. 取正文

**优先用库里已有的** —— 多数条目 `bodies` 阶段已经抓好，不必重抓。
缺的再用 `curl -s "https://r.jina.ai/<URL>"`（限 20 RPM，串行），失败退 WebFetch。

`paywall_resolution` 以 `summary_only:` 开头的：已经找过开放渠道且没找到 ——
**不要尝试绕过付费墙、不要找盗版镜像**，直接基于公开摘要写，并标注
「仅基于公开摘要，未获取全文」。

## 5. 写三段式

每篇洞见：**标题**（中文，英文源括号内保留原标题）+ **值不值得看**（2-3 句，
「核心观点是什么 + 谁该读」，禁止"本文探讨了"这类空转句式）+ **重要内容摘抄**
（一档 5-6 条 / 二档 3-4 条 / 三档 2-3 条）。

新闻每条 2-3 句：发生了什么（含原文数字）+ 背景 + 对 AI 产品经理的意义。
财经/公告类没有直接产品意义时**照实写它是什么**，不要硬凑启示 —— 硬凑就是编。

### 摘抄铁律 + 一个必须用的技巧

摘抄必须是原文直接引用，能在原文里逐字 Ctrl+F 到。删节用 `[…]`，只允许删不允许改；
不允许方括号补全；正文什么语言就引什么语言；必须保留原文的具体数字与原始论断措辞。

**不要手敲引文。** 手敲全角引号 `“”`、非断行连字符 `‑` 几乎必然对不上。
正确做法是**按锚点从库里抽子串**：给起止锚点，用 `body.find()` 把中间那段原样取出：

```python
def extract(body, start, end):
    i = body.find(start); j = body.find(end, i)
    return body[i:j+len(end)]      # 取到的必然是原文里的那一串
```

2026-08-07 那期 60 条摘抄这样做，`excerpt_fabricated` 一次就是 0。

## 6. 写回数据库

```python
import json, sys; sys.path.insert(0, "scripts")
import db
conn = db.connect()
conn.execute("UPDATE digests SET headline=?, verdict=?, excerpt=? WHERE date=? AND article_id=?",
             (headline, verdict, json.dumps(quotes, ensure_ascii=False), date, article_id))
conn.commit()
```

## 7. 验收（不做等于没写）

`python scripts/qa_digest.py --check-all`

**必须十项全绿。** 尤其 `excerpt_fabricated=0` —— 非 0 就是幻觉，回原文重写。
`excerpt_too_few` 是提醒不是拦截：原文本身只有三句话时，在概括里写明
「以下摘抄已覆盖原文全部信息量」即可。

判卷文件（`qa_digest.py` / `qa_length_bias.py` / `learn.py --simulate`）**可以读，
不要为了通过而改**。发现判据本身写错了可以修，但要说清错在哪、拿什么证据判定的。

## 8. 渲染与收尾

```
python scripts/render.py
python scripts/learn.py --run
python scripts/permissions.py --check
python scripts/permissions.py --list
```

网页版确保在跑：`python scripts/server.py`
（已在运行会提示端口占用并换端口，不是错误）。

**不要加 `--open`** —— 那会弹出浏览器标签页。这套流程每天自动跑，用户很可能
正在做别的事，弹窗就是打扰。把地址写进汇报让用户自己点。
同理：需要浏览器时走 `scripts/cdp.py`（后台标签页，不抢焦点），
起子进程带 `**_bootstrap.no_window()`，否则会闪控制台黑窗。

`config/settings.json` 里 `notion.database_id` 非空才同步 Notion；为空跳过，
**不要自作主张建库**。

页面结构（2026-08-08 改版，改动前先读 `scripts/render.py` 顶部的 Layout contract）：
**顶栏常驻**（品牌 + 日期 + 页面导航 + 权限角标 + 搜索），左栏只放**本页目录**，
右栏是内容，**阅读区里不许放吸顶元素**。目录是服务端从 `_anchor()` 写下的
四个属性扫出来的，新增板块时用 `_anchor()` 生成标题，否则它不会进目录；
标题还要带 `scroll-margin-top:calc(var(--top) + 16px)`，否则跳过去会被顶栏吃掉。
长文默认只显示标题 + 概括，摘抄折在 `<details>` 里。

**权限提示不在正文里了** —— 它是顶栏上的一枚常驻角标（`_perm_chip`），
点开才展开明细。用户要求正文顶部不要那块横幅，但「不许因为权限问题默默放弃」
这条没变：角标常驻、Markdown 导出里那一段原样保留。**不要把它删掉。**

## 9. 汇报

必须包含：

- 今日洞见与新闻条数、AI︰非AI 比例
- **本次未获取的内容 + 需要用户开启什么权限**（`permissions.py --list` 的输出）——
  绝不因为权限问题默默放弃
- 网页地址 http://127.0.0.1:8765
- 偏好学习进度：距 `min_events_to_update` 还差几次（`/weights` 页有现成的数字），
  并提示四种反馈动作里最省力的是去 `/pool` 批量点

不要出现 SQL、端点路径、退出码这类实现细节。

---

## 绝对不要做的

- **不要重新定版**（`daily.py --restage`、或任何会触发 `stage_digest` 重跑的操作）。
  2026-08-08 这条 routine 就是因为重新定版，把前一天已经写好的 20+30 条摘要整个冲掉，
  换成了另一批文章。定版是 07:40 那轮的事，你只负责往已定版的条目里填字。
  如果 `daily.py --resume` 输出里出现 `stage_digest` 真的执行了（而不是 `⏭ 今日已完成`），
  说明当天还没定版，那是正常的；但**不要主动去清 checkpoint 或加 `--no-resume`**。
- 不要改写原文摘抄，不要绕过付费墙，不要把 aihot 的二手摘要当原文引用
- 不要在机器睡眠/锁屏时跑
- 不要手工往 `published` 表增删