# PM Radar

**[中文](README.md)** · [English](README.en.md)

面向 AI 产品经理的每日资讯筛选与摘要产品。零第三方依赖（Python 标准库 + curl）。

> **第一次接手这个项目？**
> 按这个顺序读：
> 1. [`docs/HANDOFF.md`](docs/HANDOFF.md) — 背景、开发进程、架构、每个文件干什么
> 2. [`AGENTS.md`](AGENTS.md) — 三条红线、判卷文件、验收命令（**工具中立**，
>    Codex / Cursor / Claude Code 都读这一份）
> 3. [`BLOCKED.md`](BLOCKED.md) — 开发过程中排查记录的存档（**历史文档，不是当前状态**，
>    文件顶部有当前状态的更正）
>
> 运维相关（计划任务、外部服务、换平台要改什么）见 [`ops/README.md`](ops/README.md)。

## 开箱即用：这是别人的电脑也能跑起来的克隆

```bash
git clone <这个仓库的地址>
cd pm-radar
python scripts/daily.py --resume     # 首次运行会自动建一个全新的空数据库
python scripts/server.py --open      # 起本地网页版，浏览器自动打开
```

不需要 `pip install` 任何东西——`scripts/` 下全是标准库代码。也不需要任何 API key
才能跑起来：抓取/打分/去重/网页展示这条主链路本身不调用任何大模型。摘要写作这一步
默认交给正在跟你对话的编码 agent（Claude Code / Codex 等）现读现写，也可以在
`config/settings.local.json` 里配一个 OpenAI 兼容的 key 走无人值守模式（见下）。

**每个人的偏好都是从零开始、只存在自己电脑上的。** 点击、收藏、展开摘抄这些行为
写进本地 SQLite（`data/pmradar.db`，`.gitignore` 排除，从不进 git、从不上传到任何地方）；
`learn.py` 的 Beta-Bernoulli 后验对一个从没被点过的信源永远从中性先验起步。
克隆这个仓库不会带来原作者的任何阅读习惯——你看到的排序会随着你自己的点击、
和原作者的完全不一样。

### 关于这份 GitHub 拷贝

这个仓库是**发布模板**：算法、配额、阈值、判卷标准全部公开可读；但任何指向
"某个真人的私有账号/工作区"的东西——个人 Notion 数据库 id、SQLite 里积累的
浏览历史——都不在这里。想接自己的 Notion，在 `config/` 目录新建
`settings.local.json`（不会被 git 跟踪），写：

```json
{"notion": {"enabled": true, "database_id": "...", "data_source_id": "...",
            "favorites_database_id": "...", "favorites_data_source_id": "..."}}
```

它会和 `config/settings.json` 的默认值合并、覆盖同名字段，两边任何一边都不用改
对方。见 `scripts/notion_sync.py` 顶部注释。

## 每天会发生什么

| 时间 | 谁 | 做什么 |
|---|---|---|
| 07:40 | 计划任务 / cron | 抓取 → 质量分析 → 广告判定 → 付费墙 → 去重 → 打分 → 配额分配 |
| 登录 +3 分钟 | 计划任务 | 补跑被睡眠/关机打断的阶段（已完成阶段不重跑） |
| 08:00 | 编码 agent（本仓库约定 Claude Code） | `brief.py --pack` 取正文 → 写三段式摘要 → `brief.py --write` 按锚点写回 → `brief.py --finish` 渲染/学习/验收 |

睡眠 / 锁屏 / 息屏时**不工作**：每个阶段前都过 `powerguard.py`，不满足就退出码 3 主动跳过，
不唤醒电脑，下次登录自动续跑。

打开 <http://127.0.0.1:8765> 看今天的简报；`/pool` 是当日全部候选（反馈样本量比简报大一个数量级）。

## 筛选算法

**九个维度 × 三套 lane 权重**（各自归一到 1.0，见 `config/settings.json`）：

| 维度 | 洞见 | 新闻 | 长青 |
|---|---|---|---|
| PM 相关性 | 0.20 | 0.08 | 0.16 |
| 版面重要 | 0.15 | 0.16 | 0.00 |
| 信源权威 | 0.15 | 0.12 | 0.10 |
| 深度 | 0.14 | 0.00 | 0.22 |
| 热度 | 0.12 | 0.14 | 0.18 |
| 时效 | 0.10 | 0.26 | 0.00 |
| 多源印证 | 0.08 | 0.20 | 0.00 |
| 独特性 | 0.06 | 0.04 | 0.06 |
| 跨时价值 | 0.00 | 0.00 | 0.28 |

**信源分层**：S 白名单直通 1.00 · A 指定信源 0.75 · B 补充优质源 0.45 · C 其他 0.20。
**命中广告 → 权威分归零、总分归零、直接淘汰**，白名单不豁免。

**深度不看字数**（`textquality.py`）。字数只作为置信度乘数，六项子指标各打一种"长而空"：

| 子指标 | 权重 | 抓什么 |
|---|---|---|
| 信息密度 | 0.18 | zlib 压缩率——注水文压缩率高 |
| 词汇丰富度 | 0.15 | MATTR 滑窗，天然抗长度偏差 |
| 论证结构 | 0.22 | 六类逻辑连接词的**桶覆盖** + 主张→证据共现（贝叶斯平滑） |
| 概念广度 | 0.18 | 实体跨领域桶数（每桶需 ≥3 个不同词才算覆盖） |
| 思考深度 | 0.17 | 抽象/机制词 + 段落块间语义漂移落在健康带 |
| 表达独特性 | 0.10 | 相对同语种语料的中位 IDF |

验收：`python scripts/qa_length_bias.py`（断言短而深的文章质量分要高于长而浅的）。

**去重四道闸**：URL 规范化 + 永不重复台账 → SimHash 近重（Hamming ≤6）→ 事件聚类（同簇只出 1 篇）→ MMR 选榜（压同质化）。

**体裁判据**：essay/news 的分野按内容判、不按字数（`score.genre_of`），但公告词密度
（每千字，不是绝对个数）是合法证据之一——通稿不会写到 1500 字。

**配额**：洞见 24 篇（AI 12 : 商业 12）分三档，含长青、探索位；新闻 36 条（AI 18 : 商业 18）。
默认是"初期放量"档位，等偏好学习收敛后可以调小，见 `config/settings.json` 的 `quota._comment_phase`。

**偏好学习**（`learn.py`）：点击/收藏/展开摘抄/停留/标记没用 → ①分 lane 的逻辑回归 SGD 调九维权重
（三重护栏：[0.5x, 2.0x] 夹逼、迭代投影保持和为 1、每版可一键回滚，且**每 7 天才重拟一次**——
一屏几十条不可能每天读完，「曝光了没点」不是「不喜欢」的证据）②Beta-Bernoulli 实体亲和度
（冷启动天然平滑）③探索位防信息茧房。
验收：`python scripts/learn.py --simulate --days 21`

## 常用命令

```bash
python scripts/daily.py --resume              # 手动跑完整流水线（抓取→打分→定版）
python scripts/brief.py --pack                 # 取当日待写条目 + 正文
python scripts/brief.py --write drafts.json    # 按锚点批量写回摘要（拒绝手敲引文）
python scripts/brief.py --finish               # 渲染 + 学习 + 权限 + 验收，一条命令
python scripts/server.py --open                # 起网页版并打开
python scripts/permissions.py --list           # 看待开启的权限
python scripts/learn.py --run                  # 用点击/收藏/展开更新权重
python scripts/notion_sync.py --build          # 生成待同步 Notion 的 payload（默认关闭）
python scripts/score.py --explain --top 20     # 看每条为什么入选
python scripts/qa_digest.py --check-all        # 全部判卷标准
```

## 信源

RSS：36氪、虎嗅（带 viewCount）、人人都是产品经理、Stratechery、Intercom、
Product Compass、Aakash Gupta、Product Coalition、Simon Willison、
One Useful Thing、Latent Space、Interconnects、Import AI、OpenAI、DeepMind、
Google AI、The Decoder、Lenny's、TechCrunch AI。
HTML 抓取：鸟哥笔记（+快讯）、Mind the Product、Product School、Productboard、
ProductPlan、HBR、Airtable、IGotAnOffer。
aihot `/api/v1`：精选、全部、多源热点、日报存档（长青回溯唯一路径）。

三个必收长文源（固定进工作流，见 `docs/HANDOFF.md` §7.5）：数字生命卡兹克
（知乎专栏镜像，逐日对应）、虎嗅（`m.huxiu.com` 板块头条）、36氪（自家热榜）。

**微信公众号渠道已永久停用**（2026-08-09 起，见 `docs/HANDOFF.md` §7.8）。
限频是账号级而非 token 级，代价由账号所有者承担，所以这不是"暂时的技术限制"，
是设计决定——闸设在 `adapters/http.py` 的唯一出网口上，任何代码路径都绕不过去。
**我们不绕过风控、不用代理转发登录态、不找盗版镜像**，付费墙拿不到全文时基于
公开摘要写并标注「仅基于公开摘要」。
