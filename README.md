# PM Radar

面向 AI 产品经理的每日资讯筛选与摘要产品。零第三方依赖（Python 标准库 + curl）。

> **第一次接手这个项目？**
> 按这个顺序读：
> 1. [`docs/HANDOFF.md`](docs/HANDOFF.md) — 背景、开发进程、架构、每个文件干什么
> 2. [`AGENTS.md`](AGENTS.md) — 三条红线、判卷文件、验收命令（**工具中立**，
>    Codex / Cursor / Claude Code 都读这一份）
> 3. [`BLOCKED.md`](BLOCKED.md) — 当前卡在哪、哪些要用户拍板
>
> 运维相关（计划任务、外部服务、换平台要改什么）见 [`ops/README.md`](ops/README.md)。

## 每天会发生什么

| 时间 | 谁 | 做什么 |
|---|---|---|
| 07:40 | Windows 计划任务 `PMRadar-Daily` | 抓取 → 质量分析 → 广告判定 → 付费墙 → 去重 → 打分 → 配额分配 |
| 登录 +3 分钟 | Windows 计划任务 `PMRadar-Resume` | 补跑被睡眠/关机打断的阶段（已完成阶段不重跑） |
| 08:00 | Claude 定时任务 `pm-radar-daily` | 抓原文 → 写三段式摘要 → 渲染网页与 Markdown → 同步 Notion |

睡眠 / 锁屏 / 息屏时**不工作**：每个阶段前都过 `powerguard.py`，不满足就退出码 3 主动跳过，
不唤醒电脑（`WakeToRun=false`），下次登录自动续跑。

打开 <http://127.0.0.1:8765> 看今天的简报。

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

**信源分层**：S 公众号白名单 1.00（直通）· A 指定信源 0.75 · B 补充优质源 0.45 · C 其他 0.20。
**命中广告 → 权威分归零、总分归零、直接淘汰**，公众号白名单不豁免。

**深度不看字数**（`textquality.py`）。字数只作为置信度乘数，六项子指标各打一种"长而空"：

| 子指标 | 权重 | 抓什么 |
|---|---|---|
| 信息密度 | 0.18 | zlib 压缩率——注水文压缩率高 |
| 词汇丰富度 | 0.15 | MATTR 滑窗，天然抗长度偏差 |
| 论证结构 | 0.22 | 六类逻辑连接词的**桶覆盖** + 主张→证据共现（贝叶斯平滑） |
| 概念广度 | 0.18 | 实体跨领域桶数（每桶需 ≥3 个不同词才算覆盖） |
| 思考深度 | 0.17 | 抽象/机制词 + 段落块间语义漂移落在健康带 |
| 表达独特性 | 0.10 | 相对同语种语料的中位 IDF |

实测 r(log 字数, quality) = **0.34**，1447 词的 HBR 文章（0.657）胜过 4625 词的软文（0.232）。
验收：`python scripts/qa_length_bias.py`

**去重四道闸**：URL 规范化 + 永不重复台账 → SimHash 近重（Hamming ≤6）→ 事件聚类（≤12，同簇只出 1 篇）→ MMR 选榜（λ=0.72，压同质化）。

**配额**：洞见 12 篇（AI 8 : 商业 4）分三档，含长青 1-2 篇、探索位 2 个；新闻 20 条（AI 10 : 商业 10）。

**偏好学习**（`learn.py`）：点击/收藏/停留/标记没用 → ①分 lane 的逻辑回归 SGD 调九维权重
（三重护栏：[0.5x, 2.0x] 夹逼、迭代投影保持和为 1、每版可一键回滚）②Beta-Bernoulli 实体亲和度
（冷启动天然平滑）③15% 探索位防信息茧房。
验收：`python scripts/learn.py --simulate --days 21`

## 常用命令

```bash
python scripts/daily.py --resume              # 手动跑完整流水线
python scripts/server.py --open               # 起网页版并打开
python scripts/permissions.py --list          # 看待开启的权限
python scripts/install_schedule.py --status   # 看计划任务状态
python scripts/learn.py --run                 # 用点击收藏更新权重
python scripts/textquality.py --compare A B   # 对比两篇的六项子分
python scripts/score.py --explain --top 20    # 看每条为什么入选
python scripts/dedupe.py --report             # 看判重与聚类明细
```

## 信源

33 个可用信源（实测 2026-07-30）。RSS：36氪、虎嗅（带 viewCount）、人人都是产品经理、
Stratechery、Intercom、Product Compass、Aakash Gupta、Product Coalition、
Simon Willison、One Useful Thing、Latent Space、Interconnects、Import AI、
OpenAI、DeepMind、Google AI、The Decoder、Lenny's、TechCrunch AI。
HTML 抓取：鸟哥笔记（+快讯）、Mind the Product、Product School、Productboard、
ProductPlan、HBR、Airtable、IGotAnOffer。
aihot `/api/v1`：精选、全部、多源热点、日报存档（长青回溯唯一路径）。

需要浏览器 CDP 才能拿到的（默认关闭，见权限清单）：知乎 Khazix（403）、
虎嗅首页金刚位（阿里云 WAF JS 挑战）、DataCamp（403）、四个白名单公众号原文。
**我们不绕过 WAF / 反爬**，这些走真实浏览器或不取。

## 待办

`config/settings.json` 的 `quality_weights` 目前是先验值。给出各 10 篇
「你认可的好文章 / 你觉得没用的文章」后可以做一轮标定。
