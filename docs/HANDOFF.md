# PM Radar 交接文档

写给接手这个项目的人和 agent。读完这一份应该能独立跑起来、看懂为什么是这样、
并且知道下一步该动哪里。

配套阅读：`AGENTS.md`（红线与验收）、`ops/README.md`（机器相关那一层）、
`BLOCKED.md`（当前卡在哪）、`PROGRESS.md`（逐轮的决策记录）。

---

## 1. 这是什么，为谁做的

**PM Radar** 是一个给 AI 产品经理用的每日资讯筛选与摘要产品。

用户是新加坡的 MSBA 学生，目标岗位是 AI Product Manager。痛点很具体：
AI 领域每天几百条信息，绝大部分是复述和通稿，人工筛选一小时也未必挑得准，
而真正该读的深度长文往往被快讯淹没。

产品要回答的就一个问题：**今天这几百条里，哪 20 篇值得花时间读，为什么。**

产出形态：

- 网页版 `http://127.0.0.1:8765`（可点赞/收藏，反馈回流给权重学习）
- `out/YYYY-MM-DD.html` 与 `.md`
- 可选同步到 Notion

每天定版 **20 篇行业洞见**（AI 10 : 非 AI 10，分三档）+ **30 条新闻**（15:15）。

### 用户定的几条硬规矩

这些是产品定义的一部分，不是可调参数：

- **摘抄必须忠于原文** —— 「原文有的优先原文而非 AI 味总结，不要幻觉」
- **有广告则权重为 0**
- **不绕过付费墙**，拿不到全文就用公开摘要并标注
- **权限受阻要提醒，不许静默放弃**
- **不在电脑睡眠/息屏时工作**，被打断则下次登录续跑
- 非 AI 长文**宁缺勿滥**，凑不满就留空位，不放宽题材

---

## 2. 开发进程：五轮，每轮解决一类问题

29 个 commit，2026-07-30 起。按解决的问题分成五轮，理解这条线索比读代码快得多。

### 第一轮：能跑起来（07-30 ~ 08-01）
搭出「抓取 → 打分 → 分配配额 → 渲染」的骨架，40+ 信源，九维打分。
加上时效闸门（只留最近一周）和笼统页过滤（SEO 概念页混进来过）。

### 第二轮：内容质量（08-01 ~ 08-04）
把「摘抄必须能 Ctrl+F 到」变成**会失败的检查**而不是口头要求。
发现并修掉：`bodies` 阶段排在 `quality` 之后 —— 深度分一直是拿 60-150 字的
二手摘要算出来的，精品长文因此永远输给有全文的官网稿。

### 第三轮：打分信号是空的（08-05 ~ 08-06）
根因诊断：所有打分问题共用一个原因 —— **喂给公式的信号本身是空的或错的**。

| 信号 | 修之前 | 修之后 |
|---|---|---|
| corroboration（几家在报道） | 2315 篇里只有 17 篇有值（0.7%） | 100% |
| 多篇事件簇 | 8 个 | 321 个 |
| 单篇簇占比 | 99.7% | 84.0% |

为此新建了实体抽取（`entities.py`，准确率 0.949 / 召回 0.956）和事件聚类
（`events.py`）。顺带挖出一个真 bug：SimHash 从没做归一化，
「Token奶茶大战」和「Token 奶茶大战」只差一个空格，汉明距却是 16。

### 第四轮：公众号接入（08-06 ~ 08-07）
用户要求把虎嗅、数字生命卡兹克、36氪三个公众号的当日主文自动纳入。
发现公众号文章有两种链接形态，命中率天差地别：

```
mp.weixin.qq.com/s/<hash>                普通 urllib 直接 200 全文     ✅
mp.weixin.qq.com/s?__biz=&mid=&idx=&sn=  恒返 17.7KB 空壳            ❌
```

长链缺 `chksm` 服务端签名，换什么 UA 都没用。最终靠**挂 CDP 的真实浏览器**解决，
卡兹克正文覆盖 29% → 77%。

### 第五轮：可移植与质量收口（08-07）
- **字数不再决定质量分**：`r(log 字数, quality)` 从 +0.4714 降到 **+0.2326**，首次达标
- **零依赖 CDP 客户端**（`scripts/cdp.py`），解封两个被 WAF/403 挡住的信源
- **把散在 `~/.claude/` 里的规矩搬进仓库**，项目不再绑定单一工具（就是这次）

---

## 3. 架构：两条时间线

```
07:40  Windows 计划任务 ──> daily.py（纯 Python，无模型，不需要 agent 在线）
                             │
                             └─> data/shortlist.json + digests 表（摘要留空）

08:00  编码 agent ──────────> 读 shortlist.json → 抓原文 → 写三段式摘要
                             → render.py → 网页/Markdown/Notion
```

**这个分工是刻意的**：电脑开着就一定有数据，agent 不在线只是当天没有文字分析，
不会丢内容。反过来说，agent 那一段是唯一需要模型的地方 —— 也就是唯一可以换模型的地方。

### 十一个流水线阶段（顺序有依赖，别随手调）

```
collect → wechat → bodies → quality → ads → paywall → dedupe
       → entities → cluster → score → stage_digest
```

顺序上两处最容易踩：

- **`bodies` 必须在 `quality` 之前**。深度分是拿 `body_text` 算的，顺序反了的话
  精品的深度分永远是用摘要算出来的近零值
- **`entities` / `cluster` 必须在 `score` 之前**。corroboration 读的是事件表的
  独立信源数，事件没算出来这一维就退回旧口径 —— 不报错，只是静默把分算错

---

## 4. 目录与文件

### 根目录

| 文件 | 作用 |
|---|---|
| `AGENTS.md` | **工具中立的 agent 契约** —— 红线、判卷文件、验收命令 |
| `README.md` | 面向用户的说明 |
| `PROGRESS.md` | 逐轮的决策记录（为什么这么做，不是做了什么） |
| `BLOCKED.md` | 当前卡住的事项 + 需要用户拍板的问题 |

### `config/` — 数据与规则，不含逻辑

| 文件 | 行数 | 作用 |
|---|---|---|
| `settings.json` | — | 全部可调参数：权重、配额、窗口、阈值、`llm` 段 |
| `sources.py` | 303 | 40+ 信源定义（url / adapter / tier / lane / 是否启用） |
| `lexicon.py` | 453 | 中英文词表：连接词桶、论断标记、广告特征、体裁判据 |
| `gazetteer.py` | 689 | 532 个实体种子（机构/模型/产品/人物）+ 归一化规则 |

### `scripts/` — 流水线

**采集层**

| 文件 | 行数 | 作用 |
|---|---|---|
| `collect.py` | 740 | 采集总控：调度各 adapter、入库、记权限清单 |
| `adapters/rss.py` | 222 | RSS/Atom |
| `adapters/html_site.py` | 613 | 站点 HTML 解析（SiteRule 驱动，含正文抽取） |
| `adapters/aihot_v1.py` | 208 | AI HOT 聚合站 API |
| `adapters/http.py` | 133 | 带重试/限速/解压的取页 |
| `cdp.py` | 224 | **零依赖 CDP 客户端**（手写 WebSocket），供被 WAF 挡住的站用 |

**公众号（三个模块，职责不同）**

| 文件 | 行数 | 作用 |
|---|---|---|
| `wechat_api.py` | 599 | 标准工作流：发现三级（本地缓存/库内已有/直连）+ 取正文四级 |
| `wechat_resolve.py` | 273 | 拿标题去公开网络找整篇转载（带相似度闸，防张冠李戴） |
| `wechat_inbox.py` | 192 | 早期的手工导入通道，公众号渠道放弃后已不用 |
| `zhihu_mirror.py` | 200 | **卡兹克的知乎专栏全量**，公众号的完整镜像 |
| `huxiu_sections.py` | 260 | **虎嗅 m.huxiu 板块采集**，板块头条固定纳入 |

**分析层**

| 文件 | 行数 | 作用 |
|---|---|---|
| `textquality.py` | 652 | 六维质量分。**长度只作为置信度，绝不作为得分** |
| `entities.py` | 567 | 三层实体抽取：词典 → 候选 → 挖掘转正 |
| `events.py` | 697 | 事件聚类 + 语义合并。**按键分组，不是传递闭包** |
| `dedupe.py` | 248 | SimHash 近重复 + 已发布铁闸 |
| `addetect.py` | 230 | 广告判定（命中则权重归零） |
| `paywall.py` | 170 | 付费墙识别 + 找开放渠道替代 |

**决策层**

| 文件 | 行数 | 作用 |
|---|---|---|
| `score.py` | 819 | 九维打分 + 配额分配 + 直通位 + 探索位。**全项目最该先读的文件** |
| `learn.py` | 604 | 从行为学权重（Beta-Bernoulli + 逻辑回归），带护栏和回滚。**改它之前先读顶部关于「曝光≠不喜欢」的那段** |
| `daily.py` | 242 | 流水线编排、断点续跑、`--restage` |

**输出层**

| 文件 | 行数 | 作用 |
|---|---|---|
| `render.py` | 883 | 生成 HTML / Markdown。零依赖、零 CDN、零构建：页面断网也能从磁盘打开。**改版式前先读文件顶部的 Layout contract** |
| `server.py` | 384 | 本地网页版 + 反馈 API + 权重面板 |
| `notion_sync.py` | 153 | 生成 Notion payload（本身不联网、不存 token） |

**验收（判卷文件，见 AGENTS.md）**

| 文件 | 行数 | 作用 |
|---|---|---|
| `qa_digest.py` | 637 | 十项验收，`--check-all` |
| `qa_length_bias.py` | 88 | 字数不许决定质量分 |

**基础设施**

| 文件 | 行数 | 作用 |
|---|---|---|
| `db.py` | 417 | SQLite 建表 + **自动迁移**（DDL 加列即生效）+ 权限清单 + checkpoint |
| `powerguard.py` | 206 | 睡眠/锁屏/息屏门禁 |
| `install_schedule.py` | 281 | 注册五个 Windows 计划任务 |
| `permissions.py` | 177 | 权限清单的查看与销项 |
| `urlnorm.py` | 103 | URL 归一化（去 utm 等） |
| `_bootstrap.py` | 23 | sys.path + UTF-8 输出，每个脚本第一行 import 它 |

**可选的模型接入（默认关闭）**

| 文件 | 行数 | 作用 |
|---|---|---|
| `llm.py` | 141 | 可换供应商的客户端，OpenAI 兼容 / Anthropic 原生两种形状 |
| `summarize.py` | 161 | 无人值守写摘要。**模型只挑句子编号，引文由我们拼** |

### `agent/` `ops/` `docs/`

| 路径 | 作用 |
|---|---|
| `agent/SKILL-claude-code.md` | Claude Code 专用的完整流程（原本在 `~/.claude/skills/`） |
| `agent/claude-scheduled-task.md` | **每日 08:00 routine 的完整提示词**（与 `~/.claude/scheduled-tasks/pm-radar-daily/SKILL.md` 同源）。换工具时照它改写即可 —— 它就是「标准工作流」本身 |
| `ops/tasks/*.xml` | 五个计划任务定义，已脱敏 |
| `ops/claude-code-settings.json` | Claude Code 命令白名单，仅供参考 |
| `ops/README.md` | 机器相关那一层 + 换平台要改什么 |
| `docs/PIPELINE-V2.md` | 九阶段流水线的完整规格（有两处与实现不符，见 BLOCKED.md） |

---

## 5. 数据模型

SQLite，WAL，`db.py` 里改 DDL 会自动加列（`CREATE TABLE IF NOT EXISTS` 撞名时
静默不做事，所以必须有这个迁移）。

| 表 | 作用 |
|---|---|
| `articles` | 主表。原文、质量分、实体、事件键、状态机 |
| `digests` | 每日定版：档位、标题、判断、摘抄（JSON 数组）、直通理由 |
| `published` | **永不重复台账**。进过一次就再不出现 |
| `story_events` | 事件簇（注意：不叫 `events`，那个名字被用户反馈台账占了） |
| `entities` / `article_entities` | 实体词典与文章-实体链接 |
| `events` | **用户反馈台账**（曝光/点击/收藏/忽略），是 affinity 学习的输入 |
| `affinity` / `weights` | 学到的信源偏好与九维权重（带版本，可回滚） |
| `permission_issues` | 权限清单，显示在简报页顶部 |
| `checkpoints` | 断点续跑 |
| `meta` | 键值杂项（fakeid 缓存、每日直连预算、当日公众号 pick） |

---

## 6. 快速上手

```bash
# 1. 只要 Python 3.11+，没有依赖要装
python --version

# 2. 建库并跑一遍（首次约 10-20 分钟，主要在抓取）
python scripts/daily.py --skip-guard --no-resume

# 3. 看今天选了什么、为什么
python scripts/score.py --explain

# 4. 验收
python scripts/qa_digest.py --check-all

# 5. 起网页
python scripts/server.py --open
```

`--check-complete` 一开始会是红的 —— 那是「摘要还没写」，正常。
摘要要么由 agent 按 `AGENTS.md` 写，要么 `python scripts/summarize.py`。

### 换模型跑摘要

```bash
# config/settings.json 的 llm.enabled 改成 true，然后：
set DEEPSEEK_API_KEY=sk-...
python scripts/llm.py --check
python scripts/summarize.py --dry-run
```

`base_url` / `model` / `api_key_env` 三项决定用哪家。OpenAI 兼容形状覆盖
DeepSeek、Qwen(DashScope 兼容)、Moonshot、智谱、Ollama、LM Studio、vLLM，
以及 Anthropic 自己的兼容端点；要用 Anthropic 原生就把 `api_style` 改成 `anthropic`。

---

## 7. 当前状态（2026-08-07 收工时）

| 项 | 状态 |
|---|---|
| `qa_digest.py --check-all` | ✅ 十项全绿 |
| `qa_length_bias.py` | ✅ r = +0.2326（阈值 ≤0.34，首次达标） |
| `learn.py --simulate` | ✅ 四项全绿 |
| 库里文章 | 约 5700 篇参与打分 |
| 事件簇 | 2017 个，其中多篇簇 320 个 |
| 今日定版 | 20 洞见 + 30 新闻，摘要已写完 |

### 唯一未解：公众号列表接口被微信限频

`ret=200013 freq control`，已持续约 32 小时。`searchbiz` 正常，只有文章列表
那两个接口被限 —— 不是封号，是这一个接口的额度用光了。

**请求量已降到 1/8 且完全不碰文章页**，等它自己恢复即可，恢复后不需要人工介入。
详见 `BLOCKED.md`。期间虎嗅/36氪的当日主文走**第二级信号**：
媒体自己的榜（虎嗅阅读量、36氪自家热榜），0 次额外请求，标注写明是替补渠道。

---

## 7.5 每日自动化到底是怎么串起来的

```
07:40  PMRadar-Daily（Windows 计划任务）
         └─ daily.py：collect → wechat → bodies → quality → ads → paywall
                      → dedupe → entities → cluster → score → stage_digest
         └─ 产出 data/shortlist.json + digests 表（摘要留空）
         └─ 纯 Python，不需要任何模型或 agent 在线

登录 +3   PMRadar-Resume        补跑被睡眠/关机打断的阶段
每 30 分钟 PMRadar-Chrome/WeChatAPI  两个常驻服务自愈（会不定期自己退出）

08:00  pm-radar-daily（agent routine）
         └─ 读 AGENTS.md → 读 shortlist.json → 抓原文 → 写三段式
         └─ qa_digest --check-all 必须十项全绿 → render → learn → 权限清单
```

### 三个必收号的来源（2026-08-08 定，写死在工作流里）

| 号 | 从哪读 | 怎么选 | 模块 |
|---|---|---|---|
| 数字生命卡兹克 | 知乎专栏**全量** | 他的知乎是公众号的完整镜像，逐日一一对应；当日那篇进直通位 | `zhihu_mirror.py` |
| 虎嗅 | **m.huxiu.com 板块** | 每个板块排在最前、版面最大的那篇固定纳入（实测 448-492px vs 其余 174px）；同板块其余进候选池 | `huxiu_sections.py` |
| 36氪 | 它**自己的热榜** | 榜单最靠前的进直通位 | `36kr_hot` 源 |

**微信公众号渠道已放弃。** 列表接口撞账号级限频（拿全新凭证复验仍被限，
说明不是 token 级），免登录替代逐条试过全废 ——
`python scripts/wechat_api.py --diagnose` 存着完整实测表，不要重蹈。

虎嗅**没有**独立的 AI / 互联网 / 深度板块：AI 内容归在前沿科技(105)，
「深度」是文章上的标签而非板块。已收的板块见 `huxiu_sections.SECTIONS`。

**routine 的完整提示词就是 `agent/claude-scheduled-task.md`**，它是自足的
（每次运行都是全新上下文，不记得上一次）。里面有几条来之不易的规矩：

1. **不许重新定版。** 2026-08-08 这条 routine 就是因为触发了 `stage_digest` 重跑，
   把前一天已写好的 20+30 条摘要整个冲掉，换成了另一批文章
2. **条数现读，不要记。** 上一版把「12 篇 + 20 条」写死，配额早改成 20+30 了
3. **摘抄按锚点从库里抽子串，不要手敲。** 全角引号和非断行连字符几乎必然对不上
4. **自动跑时不许弹窗。** 不用 `server.py --open`、子进程带 `no_window()`、
   浏览器标签页用 `Target.createTarget(background=true)`

## 7.6 阅读界面与偏好学习（2026-08-08 改版）

**版式契约**（细节在 `scripts/render.py` 顶部）：**顶栏常驻**放全局导航
（品牌 + 日期 + 页面切换 + 权限角标 + 搜索），左栏只放**本页目录**，
右栏是内容，**阅读区里不放吸顶元素**。两级导航分开是有意的 ——
顶栏答「去哪一页」，左栏答「这页跳到哪一段」，挤在一起时互相稀释。
目录由服务端生成：`_anchor(id, 标签, 层级, 计数)` 写下四个属性，
`_toc()` 用一条严格正则扫出来。新增板块必须用 `_anchor()` 出标题，
手写 `<h2>` 不会进目录（这是有意的），且必须带
`scroll-margin-top:calc(var(--top) + 16px)`，否则锚点跳过去会被顶栏遮住。

**权限提示不在正文里** —— `_perm_chip()` 把它收成顶栏上的一枚常驻角标。
用户要求正文顶部不要那块横幅，但「不许因为权限问题默默放弃」是死规矩，
所以换的是位置不是存在，Markdown 导出里那一段也原样保留。别删。

排版是 Windows 自带字体的编辑部路子：标题 Sitka Heading + Noto Serif SC，
正文 Segoe UI Variable + Noto Sans SC。不引外部字体不是省事，是硬约束：
导出的 HTML 断网也要能看（实测外部资源引用 0 个）。两处是量出来才定的：

- **拉丁字号单独放大 9%。** 同一 px 下汉字视觉比拉丁大一截，混排时英文总显小。
  `@font-face` 的 `size-adjust` + `unicode-range` 只放大拉丁区段。实测拉丁
  +8.8%、汉字宽度纹丝不动（96 → 96）。浏览器不支持时整条 @font-face 失效、
  退回原字号，不会坏。
- **数字必须 `lining-nums`。** 原先用 Sitka Small，它默认是 oldstyle figures，
  3/4/5/7/9 沉到基线下、6/8 冒头，一串数字上下错开。注意 `tabular-nums` 只管
  等宽、管不了这个。实测 default 与 oldstyle 宽度完全一致（149.8）、与 lining
  （152.8）不同，据此确认。

**配色是两支主题色 + 各自的阴影深色**：朱砂 `--c1` 主、黛青 `--c2` 次，
各配一支 `--c1e/--c2e` 做悬停与按下、一支 `--c1w/--c2w` 做底色块。
标题三级各认领一个色：一级朱砂实底、二级黛青前边框、三级小号标签。
深色主题下 `e` 是**提亮**不是压深 —— 悬停要的是对比度变大。
实心色块（选中的导航、直通标签、已收藏按钮）在深色下必须翻成深色字，
这条规则放在样式表**末尾**：它和各组件自己的 `color` 同优先级，靠后才压得住
（写在前面时 `.chip.mp` 只有 2.75:1，白字压在提亮的橙上）。

**两个和内容有关的取舍**：

- 长文默认只给标题 + 概括，摘抄折在 `<details>` 里。首屏因此能多放约 40% 的判断依据
  （全展开时页面高 ~29000px，收起后 ~17500px）。
- 入场动画**只动 transform，绝不从 `opacity:0` 起步**。带 `both` 填充的
  `opacity:0` 一旦因为任何原因没推进（页面未合成、动画被暂停），整篇简报就永久
  白屏 —— 本地无头环境实测复现过。位移卡住最多低 8px，看不出来。

**偏好学习的四种信号**：`click` / `favorite` / `dismiss` / `expand`（展开摘抄）。
`expand` 是 08-08 新增的，介于「划过」和「点开原文」之间，标定 0.4。

**曝光不等于不喜欢** —— 这是这一版最要紧的一处修正。两个学习器都把「展示了没动作」
当负类，而一屏 60 条时这条假设是错的：08-08 当天 297 次曝光 0 次点击，
`aihot_selected` 于是被压到后验 **0.023**，展示得最多的信源成了模型最不喜欢的。
`seed_from_digests` 早有这道闸，线上两条路径却没有。现在三者统一：

| 闸 | 做法 |
|---|---|
| 可读日 | 只有当天有过点击/收藏/展开/标记没用的日期，其曝光才算负证据 |
| 折算 | 算得上的也只按 `impression_negative_weight`（0.25）计 |
| 周期 | 维度权重每 `weight_update_interval_days`（7）天才重拟，不是每天 |

修完重跑一次 `learn.py --run`（`update_affinity` 是全量重算，会自己把旧账算对）：
忽略了 240 条伪负证据，`aihot_selected` 0.023 → 0.333，24 个信源的后验中位数
回到中性的 0.500。

## 8. 接手后建议先做的三件事

1. **读 `scripts/score.py`**。它是整个产品的判断力所在，819 行里几乎每个阈值旁边
   都有一段「为什么是这个数」的实测记录
2. **把 `docs/PIPELINE-V2.md` 与实现对齐**。规格里有两处已被实现推翻
   （`events` 表名冲突、§9 的单链聚类），`BLOCKED.md` 里记着，但规格文件还没改
3. **给知乎写一条 SiteRule**（如果需要这个信源）。目前缺的是登录态**和**解析规则，
   两件事都没做，权限清单里已如实说明

### 明确不要做的

- 不要加 `requirements.txt` 或任何第三方依赖
- 不要为了让验收变绿而放宽阈值
- 不要重构 `textquality.py` 的六维定义（它有独立的判卷文件盯着）
- 不要手工往 `published` 表里增删

---

## 9. 没有打包的东西（机密，接手方要自备）

| 东西 | 在哪 | 为什么没打包 |
|---|---|---|
| 公众号平台登录凭证 | `~/tools/wechat-download-api/.env` | token + cookie，等同账号密码 |
| Chrome 用户目录 | `~/.wechat-reader/profiles/default` | 内含浏览器登录会话 |
| `data/pmradar.db` | 仓库内，已 gitignore | 437MB 语料，且含用户行为数据 |
| Notion / 模型 API 密钥 | 环境变量 | 从不写进配置文件 |

缺这些不影响项目跑起来，只影响公众号那一路和 Notion 同步。
