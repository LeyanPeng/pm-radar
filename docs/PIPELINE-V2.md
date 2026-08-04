# 打分之前：九环文本分析流水线

本文是规格，不是随笔。实现以本文为准；本文与代码不一致时，改代码或改本文，不许两边并存。
所有数字均为 2026-08-04 在本机 `data/pmradar.db` 实测，命令附在各节末尾。

---

## 0 为什么要改

现在的流程是：每篇文章独立算 9 维分 → 加权求和 → MMR 选 top-N。
问题不在权重调得对不对，在于**喂进打分公式的信号本身大面积是空的或是错的**。

| 实测事实 | 数字 | 后果 |
|---|---|---|
| `corroboration`（几家报道了）有值的行 | 17 / 2315 = **1%** | 最强的重要度信号 99% 的时间返回 0 |
| 正文 < 400 字的行 | 1753 / 2315 = **76%** | `depth` 是拿 60–150 字二手摘要算的，四分之三是噪声 |
| 近 7 天的簇 | 2296 个单篇簇 + **8 个双篇簇** | 聚类等于没做 |
| Qwen3.8-Max 发布这一件事 | 被 **19 篇**报道，拿到 **4 个以上**不同 `cluster_id` | 当成 19 件事在选；新闻位被同一件事占满 |
| 标题抽不出实体的比例 | 123 / 628 = 20% | —— 意味着 80% 可以靠实体做事件级聚合 |
| 结构性脏数据（重复标题 / 尾部噪声 / 汇总稿） | 各约 **1%** | 清洗不是瓶颈，**别在这里过度投资** |

一句话：**冗余现在是噪声，改完之后冗余变成最强的重要度信号。**
19 家讲同一件事，说明这件事重要——这条信息现在被完整地扔掉了。

复现：

```bash
python -c "import sys;sys.path.insert(0,'scripts');import db;c=db.connect();print(c.execute(\"select count(*),sum(aihot_source_count is not null),sum(length(coalesce(body_text,''))<400) from articles where published_at>=datetime('now','-7 day')\").fetchone()[:])"
```

---

## 1 总体架构

### 1.1 阶段顺序

```
collect
  → normalize   结构化：切块、句子偏移、数值归一化       §3
  → clean       清洗：模板头尾剥离、正文可信度           §4
  → prefilter   预筛：硬门，带原因                      §5
  → bodies      抓原文（只给通过预筛的抓，省网络）
  → annotate    标注：体裁/领域/题材/情报类型/确定性     §6
  → entities    实体提取：词典 + 模式 + 语料自举         §7
  → facts       原子事件分离：(主体,动作,客体,数量,原句)  §8
  → cluster     事件聚类：强键/中键/弱键三级             §9
  → merge       语义合并：代表作、独立信源数、事实并集     §10
  → quality     深度分（此时正文齐了，且只算代表作）
  → ads → paywall → dedupe
  → judge       判断层：不可用连续分表达的硬裁决          §11
  → score       双层打分：事件重要度 × 文章质量           §12
  → stage_digest
```

两处顺序是硬要求，写错就全盘失效：

1. **`bodies` 必须在 `quality` 之前**（已于 2026-08-04 修好，别改回去）。
2. **`prefilter` 必须在 `bodies` 之前**。628 篇里预计砍掉约四成，等于每天省下 250 次网络抓取。

### 1.2 选择单元（已定：后台事件，前台文章）

事件（event）只在**后台**存在，用于三件事：

* 算真实的 `corroboration`（独立信源数）
* 同事件只放一篇进候选（其余 `status='suppressed'` 并写 `related` 表）
* MMR 的多样性项改用事件级实体重叠

**页面呈现不变**，仍是一篇一格。`render.py` / `server.py` / `digests` 表这一期一律不动。

---

## 2 数据模型

新增四张表，全部走 `db.py` 的自动迁移（`DDL` 列表追加即可，已有 `ALTER TABLE ADD COLUMN` 逻辑）。

```sql
CREATE TABLE entities (
  id          TEXT PRIMARY KEY,   -- 归一 id，小写无空格：alibaba / qwen3.8-max
  display     TEXT,               -- 展示名：阿里巴巴
  kind        TEXT,               -- org | product | model | person | tech | place
  aliases     TEXT,               -- JSON list，含大小写与空格变体
  df          INTEGER DEFAULT 0,  -- 文档频率，用于 IDF 与噪声过滤
  first_seen  TEXT,
  last_seen   TEXT,
  origin      TEXT                -- seed | mined | llm
);

CREATE TABLE facts (
  id          INTEGER PRIMARY KEY AUTOINCREMENT,
  article_id  INTEGER NOT NULL,
  seq         INTEGER NOT NULL,   -- 篇内序号
  subject     TEXT,               -- entities.id
  action      TEXT,               -- 动作类：release|opensource|fund|acquire|hire|…
  object      TEXT,               -- entities.id 或原文片段
  quant       TEXT,               -- JSON {amount,unit,currency,pct,date}
  evidence    TEXT,               -- 原句，逐字
  ev_offset   INTEGER,            -- 原句在 body_text 里的字符偏移
  certainty   REAL DEFAULT 0.7,
  event_key   TEXT,
  UNIQUE(article_id, seq)
);
CREATE INDEX idx_facts_evt ON facts(event_key);
CREATE INDEX idx_facts_art ON facts(article_id);

CREATE TABLE events (
  key             TEXT PRIMARY KEY,
  lead_article_id INTEGER,
  title           TEXT,
  member_ids      TEXT,           -- JSON list
  n_articles      INTEGER,
  n_sources       INTEGER,        -- 独立信源数 ← 真正的 corroboration
  n_tier_s        INTEGER,
  first_seen      TEXT,
  last_seen       TEXT,
  fact_keys       TEXT,           -- JSON list，用于判断"有没有新进展"
  importance      REAL,
  conflict        INTEGER DEFAULT 0
);

CREATE TABLE annotations (
  article_id  INTEGER PRIMARY KEY,
  genre       TEXT, genre_conf REAL, genre_why TEXT,
  domain      TEXT,               -- ai | biz | other
  topic       TEXT,
  intel_type  TEXT,
  certainty   REAL,
  novelty_cls TEXT,               -- first | followup | restate | roundup
  json        TEXT                -- 全部中间证据，供候选池页展示
);
```

`articles` 追加两列：`struct_json`（块结构，只存类型和偏移，不重复存文本）、`reject_reason`。

---

## 3 结构化 normalize

**为什么**：下游每一环都需要块结构。摘抄要能回指原文偏移；原子事件要知道句子在第几段；清洗要知道哪块是页脚。现在 `body_text` 是一根扁平字符串，什么都不知道。

**规则**——把正文切成带类型的块，类型判定按顺序，先命中先算：

| 类型 | 判据 |
|---|---|
| `code` | 段内 `{};()=` 密度 > 0.08，或整段以 4 空格 / Tab 缩进 |
| `table_row` | 含 ≥2 个 `\|` 或 ≥2 个 Tab |
| `list_item` | 以 `\d+[.、)]` 或 `[-•·*]` 开头，且 < 120 字 |
| `quote` | 整段被 `""` `「」` `《》` 包裹，或以 `>` 开头 |
| `figcaption` | < 40 字且含 `图\|来源\|摄\|Source\|Fig` |
| `para` | 其余 |

**实现**：`scripts/structure.py`，纯正则，段落以 `\n\s*\n+` 切。
每块记 `(idx, type, start, end)`，每句额外记 `(block_idx, sent_idx, char_offset)`，复用
`textquality.sentences()` 的切分正则以免两套标准打架。

**数值归一化**（`quant` 的来源，也是「有没有数据支撑」的判据）：

* 中文数字 → 阿拉伯：`两亿三千万` → `2.3e8`；`万/亿/兆` 与 `K/M/B/T` 统一
* 金额带币种：`1.2 亿美元` → `{amount:1.2e8, currency:"USD"}`
* 参数量：`2.4T 参数` → `{param:2.4e12}`
* 相对日期 → 绝对：`下周` → `published_at + 7d`，`昨日` → `-1d`
* 百分比、倍数、排名各一槽

**成本**：估算 5–8 ms/篇，纯正则，零大模型。
**验收**：`python scripts/structure.py --explain <id>` 打印块表；随机 20 篇，块类型人工核对错误 ≤2 块。

---

## 4 清洗 clean

实测脏数据只有 1%，所以**这一环刻意做小**，只做两件确有收益的事。

**4.1 模板头尾自动剥离**（不手写规则，让它自己学）
对同一 `source_key` 最近 30 篇，取每篇尾部 400 字与头部 200 字，求**最长公共子串集合**；
在 ≥60% 的篇目里出现的块，标记为 `boilerplate` 并从 `body_clean` 剔除。

这样自动学会：

* 人人都是产品经理 —— `本文由 @X 原创发布于人人都是产品经理…题图来自Unsplash，基于CC0协议。`
* 36 氪 —— 开头的 `作者 | X\n编辑 | Y`

手写规则永远追不上新源，后缀统计可以。

**4.2 `body_confidence` 重算**
`= (剥离后正文长度 / 原始长度) × 块结构合理度`。低于 0.5 标记「疑似导航页/摘要页」，进预筛。

**4.3 铁律**

> **`body_text` 永不修改。**清洗结果只写 `body_clean`。
> 摘抄必须逐字来自 `body_text`——这是产品的信誉底线，改了就再也证不清。

不做的事：繁简转换、同义词替换、去停用词（那是 tokenizer 的职责）。

**验收**：对 `woshipm` 与 `36kr` 各抽 10 篇，尾部模板剥离命中率 ≥ 8/10，且**零误删正文**（误删一次即不合格）。

---

## 5 预筛 prefilter（硬门为主，已定）

**位置**：`bodies` 之前。**形式**：布尔门，不打分，第一条命中即出局，原因必须落库。

按顺序：

1. 时效 —— `time_bucket() is None`（超一周 / 日期在未来）
2. 已发布 —— `published` 账本命中
3. 广告 —— `addetect` 的标题级硬判据（有广告则权重为 0，是既定铁律）
4. 笼统页 / 栏目页 —— 现有 `generic_page()` + `bare_category_title()`
5. 题材硬禁区 —— `biz_topic()` 的 `title_deny`（标题即财经/民生）
6. 结构不合格 —— `body_confidence < 0.5` 且 `word_count < 200`
7. 汇总体 —— 标题含 `早报|日报|周报|合集|盘点`：**不走出局，改挂 `roundup` 标记**
   它们是事件的富矿（§8），要拆不要扔

**必须做的配套**：每条出局写 `articles.reject_reason`，候选池页
（`/pool`）底部加一段「今日拦下 N 条」，按原因分组、可展开。
硬门看不见误杀，这段是唯一的纠错入口——**没有它，硬门就是在闭眼砍**。

**成本**：< 1 ms/篇。
**验收**：`--check-prefilter` 断言 (a) 每条 rejected 都有非空 reason；(b) 白名单公众号主文
（卡兹克/虎嗅/36氪/鸟哥笔记）与 `auto_pass=1` 的行**永不被预筛拦下**，命中即报错。

---

## 6 标注 annotate

每篇一行，全部可解释，证据写进 `annotations.json` 供候选池页展示。

| 维度 | 取值 | 方法 |
|---|---|---|
| `genre` | 新闻/快讯/深度分析/方法论/访谈/评测/观点/综述/公告 | 现有 `genre_of()` 的信号 **加** 结构证据：块数、引语块占比（访谈 > 25%）、疑问句率、第一人称率、claim-evidence 率。加权投票出 `genre_conf` |
| `domain` | ai / biz / other | 由实体表判定：命中 ≥2 个 AI 类实体，或标题含 AI 类实体 |
| `topic` | 互联网/科技/快消/电商/内容娱乐/商业方法论 或 拒绝原因 | 沿用现有 `biz_topic()`（标题优先，已验证过） |
| `intel_type` | 产品发布/模型发布/融资并购/人事/监管政策/技术突破/数据报告/方法论/行业观点/事故 | 动作类 × 实体类型联合查表 |
| `certainty` | 0–1 | 官宣 1.0；多源确认 0.85；媒体报道 0.7；`据悉\|消息称\|传闻\|爆料\|有望\|或将\|拟` 0.45；预测 0.3 |

`certainty` 是现在**完全没有**的维度。
《消息称韩国芯片独角兽 DeepX 估值飙升 4 倍》这类传闻，现在和官宣同权重——不该。

`novelty_cls` 要等聚类之后才能定，见 §10。

**大模型介入点 1（每日唯一一次）**：`genre_conf < 0.55` 的进兜底队列，
实测约 20 篇/天，一次批量调用，每篇只送标题 + 前 300 字 + 已算出的特征值，返回
`{genre, confidence}`。**不送全文，不让它下别的判断。**

**验收**：随机 60 篇人工标体裁，规则+兜底后准确率 ≥ 0.85；`--check-genre` 保持全绿。

---

## 7 实体提取 entities

零第三方库。三层，从确定到不确定。

**层 1 · 词典（主力，目标覆盖 80%）**
`config/gazetteer.py`，种子约 600 条：AI 公司 / 模型 / 产品 / 人物 + 中国互联网公司，每条带别名。
匹配用 Aho–Corasick（手写约 60 行）或按长度降序的 trie，全文一次扫描 O(n)。

别名要分层，不能一锅烩：`阿里云` 是 `阿里巴巴` 的子公司而非别名——
子公司单独建 id，另存 `parent` 关系，聚类时按 `parent` 归并、展示时按本名。

**层 2 · 模式（发现新实体）**

* 拉丁串：`[A-Z][A-Za-z0-9]*([-. ][A-Z0-9][A-Za-z0-9]*)*`
* 版本号：`\w+[-\s]?\d+(\.\d+)*(-\w+)?` —— 抓 `Qwen3.8-Max`、`GPT-5.6`、`Claude Fable 5`
* 中文机构后缀：`(\S{2,8})(公司|科技|智能|实验室|研究院|集团|资本)`
* 中文人名靠述谓词反推，比人名词表准：`(\S{2,4})(表示|称|认为|说|发文|回应|透露)`
* 书名号/引号内产品名：`《(.{2,20})》`、`「(.{2,20})」`

**层 3 · 语料自举（消歧 + 扩充）**

* 新候选先进 `entities` 记 `df`；**`df ≥ 3` 且在标题里出现过 ≥1 次**才转正
  —— 这条门槛专门用来挡 `Nano Banana 2 Lite` 被切碎成 `Nano` / `Banana` 这类误切
* 别名自动归并：候选 A、B 满足 (a) 字符串包含或编辑距离 ≤2，且 (b) 共现文档 Jaccard > 0.6 → 合并
  —— 实测语料里 `Qwen3.8-Max` / `Qwen3.8 Max` / `Qwen 3.8 Max` 三种写法并存，这条自动收敛它们
* 类型推断：看周边动作词分布（`发布/开源` 之前多为 org，之后多为 product）

**大模型介入点 2（每周一次）**：把当周 `df ≥ 3` 的**新**候选（预计 30–60 个）批量送模型判类型 + 补别名，写回词典。
一周一次，成本可忽略，而词典越滚越准——这是整个方案里唯一的复利项。

**验收**：抽 100 篇人工标，**准确率 ≥ 0.90、召回 ≥ 0.75**。
准确率优先于召回：错实体会污染聚类，漏实体只是少一条边。

---

## 8 原子事件分离 facts

一篇 → 若干条 `(subject, action, object, quant, evidence, offset, certainty)`。

**为什么必须做**

* 汇总稿（早报/日报，约 21 篇/周）本身是 10–20 个事件的容器。整篇进或整篇弃都是错的，拆开后它们成为**佐证源**而非选题。
* 深度长文的观点可以被验证：这个论断底下绑没绑住带数字的 fact？绑住了才算「有实质」。
* 摘抄有了锚点：`ev_offset` 让逐字校验从「全文字符串搜索」变成「按偏移取」，不会再出现引号字符不一致导致的假失败。

**规则**

1. 候选句 = 句中同时含 ≥1 实体 **且** ≥1 动作词。
   `config/actions.py` 约 150 个动作词映射到 18 个动作类（`release / opensource / fund / acquire / hire / leave / sue / ban / price / benchmark / partner / launch / update / shutdown / report / forecast / claim / incident`）。
2. 论元绑定，按中文语序的近邻规则：
   * `S V O`：动作词左侧最近实体 = subject，右侧最近实体或数量 = object
   * 被动 `被…V` / `由 X V`：翻转
   * `据 X 称，…` / `X 表示：…`：X 记为 speaker，冒号后归 `claim` 类且 `certainty ×= 0.8`
3. `quant` 绑定：动作词 ±25 字内的归一化数值，按槽位（金额/参数量/百分比/日期/人数）填。
4. 篇内去重：同 `(subject, action, object)` 只留 `ev_offset` 最小的一条（首次出现通常是核心句）。
5. 每篇最多 8 条，排序键 = (有 quant, 在前 3 段, 主体在标题里)。

**质量闸**：`subject` 与 `action` 任一为空即丢弃，不入库。宁缺勿滥——聚类靠它吃饭。

**大模型**：本环节**不常态调用**。汇总稿若规则产出 < 5 条而正文 > 2000 字，才排进每日那一次批量调用里搭车（预计每周触发几次）。

**验收**：`python scripts/facts.py --explain <id>`；抽 30 篇人工核，
论元绑定准确率 ≥ 0.80，且**每条 evidence 必须能按 offset 从 `body_text` 原样取回**（自动断言，不合格即失败）。

---

## 9 事件聚类 cluster

替换现在的「标题 simhash 单一策略」——它 7 天只合并出 8 对，而真实冗余是 19 篇讲同一件事。

**三级事件键**

1. **强键**：`sha1(subject + action_class + object)`。命中即同事件，不算相似度。
   Qwen 那 19 篇全部落在 `alibaba|release|qwen3.8-max`。
2. **中键**：主体相同 + 动作类相同 + 时间窗 ≤ 72h + 标题 token Jaccard ≥ 0.25。
3. **弱键**（无 fact 的深度长文常见）：实体集合 + TF-IDF 余弦 ≥ 0.62 的单链聚类，窗口 7 天。

**实现**：不做 O(n²)。建 `entity → doc_ids` 倒排，只对**共享至少一个 `df < 200` 实体**的文档对算相似度。
628 篇约产生 8k 对，估算 < 1 s。

**跨天续接**：同 `event_key` 跨天合并，维护 `first_seen / last_seen / fact_keys`。
这比 `published` 账本聪明一档：昨天报过的事今天默认不再上，**但如果出现新的 fact（新动作类或新 quant），允许再上并标「进展」**。现在完全没有这个能力。

**验收**（现成回归用例，别放过）：

* Qwen3.8-Max 那 19 篇必须落进同一个 `event_key`
* 手工标 30 组同事件，pairwise F1 ≥ 0.85
* `--check-cluster` 断言：近 7 天单篇簇占比 **< 85%**（现在 99.7%）

---

## 10 语义合并 merge

一个 event 内部：

**选代表作 lead**：优先级 = 有正文 > 信源层级 S/A > 深度分 > 首发时间早。
**不是**选分最高的——分高常常只是因为标题党。

**算 `n_sources`（真正的 corroboration）**：
按 **URL 域名**去重，不是按 `source_key`。实测 aihot 条目的 `url_canonical` 保留了上游域名：
`x.com` 415、`ithome.com` 105、`the-decoder.com` 19、`mp.weixin.qq.com` 12……
`x.com` 再细化到 `@handle`（`source` 字段形如 `X：Kim (@kimmonismus)`）。

> 这条是防伪造的关键。若不去重，aihot 单源刷屏会伪装成 19 家独立佐证，
> 而 `corroboration` 是新公式里权重最高的一维——伪造它等于伪造整个排序。

**事实并集**：合并成员的 facts 去重。`quant` 冲突（2.4T vs 2.4 万亿）**全部保留并置 `conflict=1`**。
冲突本身是信号：说明消息尚未落定，应当降 `certainty` 而不是挑一个信。

**定 `novelty_cls`**：event 内 `first_seen` 那篇 = `first`；带新 fact 的 = `followup`；
无新 fact 的 = `restate` → `status='suppressed'` 并写 `related` 表（页面不展示，符合「前台不变」）。

**预期**：628 篇 → 约 480 个独立事件，约 30 个多篇事件吃掉约 150 篇冗余。

---

## 11 判断层 judge

打分之前，先做四个**不能用连续分表达**的裁决，输出硬标记：

1. **有没有实质** —— event 的事实集里有 ≥1 条带 `quant` 的 fact，或 lead 的 claim-evidence 率 ≥ 0.25。
   两者皆无 → 标 `no_substance`，**洞见位一票否决**（新闻位仍可进）。
2. **值不值得 AI PM 花时间** —— `intel_type × genre × certainty` 查表。
   例：(融资并购, 快讯, 0.45) → 不进洞见，最多进新闻末位。
3. **是不是我已经知道的** —— `event_key` 命中历史 event 且无新 fact → 抑制。
4. **标题自不自洽** —— 标题声称的 `(subject, action)` 是否出现在正文 facts 里。不出现 = 标题党，`×0.6`。
   这正是现在 `clickbait_penalty` 的正则抓不到的那一类（「某某彻底改变了一切」）。

---

## 12 精选打分 score

**事件重要度 E**（每个 event 算一次）

```
E = w1·log1p(n_sources)/log(21)     独立信源数 ← 覆盖率从 1% 到 100%
  + w2·entity_prominence            主体历史权重，由 entities.df + 用户收藏史学
  + w3·intel_type_prior             情报类型先验，由用户反馈学
  + w4·certainty
  + w5·progress                     相对历史事件的新增 fact 数
  − p1·conflict_penalty
```

**文章质量 Q**（只对 lead 算，省掉 76% 的无效计算）
沿用现有维度里仍然可信的几项：`depth`（此时正文齐了）、`expressive_novelty`、`placement`、`popularity`、`affinity`。

**最终分**

```
final = E^0.55 × Q^0.45
```

几何平均而非加权和：任一维塌陷即出局。
避免「事件重要但文章写得烂」和「文章好但事件无关紧要」两头同时拿高分——加权和拦不住这个。

配额与 MMR 结构不变，但 **MMR 的多样性项从 simhash 改为事件级实体重叠**。
现在 MMR 用的相似度和聚类用的是同一个坏信号，等于两处一起错。

---

## 13 大模型介入总账

| 介入点 | 频率 | 量 | 送什么 |
|---|---|---|---|
| 体裁低置信兜底（§6） | **每日 1 次** | 约 20 篇 | 标题 + 前 300 字 + 已算特征 |
| 新实体归类（§7） | **每周 1 次** | 30–60 个词 | 词 + 3 条例句 |
| 汇总稿拆解（§8） | 搭第一次的车 | 每周数次 | 仅触发时 |
| 三段式摘要 | 每日（已存在，不变） | 46 篇 | —— |

即：**每日新增 1 次调用，每周新增 1 次。**其余九环全部规则化。

---

## 14 分期（已定）

| 期 | 内容 | 为什么排这个顺序 |
|---|---|---|
| **一期** | §7 实体 + §9 聚类 + §10 合并 | 收益最大：`corroboration` 从 1% 到 100%，每天砍掉约 150 篇冗余。且不依赖其余任何环节 |
| **二期** | §3 结构化 + §8 原子事件 + §6 确定性 + §11 判断层 | 依赖一期的实体表 |
| **三期** | §4 清洗 + §5 预筛前移 + §12 双层打分 | 打分公式最后动，前面的信号先备齐 |

### 冻结的判卷标准（三期全程不许碰）

```
scripts/textquality.py
scripts/qa_length_bias.py     基线 Pearson r(log 字数, quality) = +0.4492
scripts/learn.py:simulate()   基线 4 项绿 + 1 项黄（末日变化量 0.0668，趋于收敛）
```

每期结束都要复跑这三样，**只许持平或变好**。
