# BLOCKED

## 1. 【任务 0 基线对不上】qa_length_bias 的 r 已经是 0.4166，超过验收线 0.34 —— 在我动手之前就超了

**证据（2026-08-01，任何改动之前跑的）**

```
$ python scripts/qa_length_bias.py
样本 521 篇
Pearson r(log 字数, quality) = +0.4166
   🟡 仍有中等长度依赖
```

**根因已定位，不是深度引擎退化，是语料被 662 条空壳行污染：**

```
全量            r=+0.4166 n=521
去掉 aihot_daily r=+0.3286 n=419      ← 去掉后就过线了
aihot_daily: n=102(计入QA) 中位字数=165 中位质量=0.299
其余:        n=419         中位字数=1339 中位质量=0.359
```

`source_key='aihot_daily'` 共 662 行，**`length(body_text)=0`**（正文一个字都没有），
`word_count` 是从 `raw_summary` 数出来的 150~214，刚好越过 qa_length_bias 的
`word_count > 150` 门槛混进样本。给一篇没有正文的存根算"论证结构/概念广度"没有意义，
它们全部落在「短 + 低分」这一角，把整体斜率抬了上去（辛普森效应：
两个子集各自 r=0.38 / r=0.30，合并却是 0.42）。

**为什么我不动手：** 修法只有一条 —— 计算 quality 的地方加一句
「`body_text` 为空就不算 quality_json」。那句话在 `textquality.py` 里，
brief 明写「判卷标准碰都不许碰：qa_length_bias.py、textquality.py」。
`daily.py`（决定哪些行进入 textquality --run）也不在我的可改清单里。

我**能**在 collect.py 里把空正文行的 `word_count` 改成 0，让它们自然掉出 QA 样本 ——
**故意没做**。那等价于给检查加 skip，属于考场纪律禁止的「改松验收」。
宁可这条不达标也不做假。

**请领导拍板（二选一，都是一行的事）：**
- A. 授权改 `textquality.py`：`if not (row["body_text"] or "").strip(): return None`（不写 quality_json）
- B. 认可用「我动手前 vs 动手后 r 无变化」代替绝对值 ≤0.34，作为非回归证据

我按 B 执行并在交付里给出前后对比，A 一旦授权 5 分钟能补上。

---

## 2. 忍住没做的顺手活（brief 点名禁止）

- 重构 `textquality.py`
- 加 `requirements.txt` / 装第三方库（零依赖是硬约束）
- 放松 `qa_digest.py` 阈值

---

## 3. 其余偏差（不影响开工，已在 PROGRESS.md 记录）

- 全库 2924 篇 / 无日期 123 篇 / tier S 8 篇，与 brief 的 1620 / 110 / 7 有差，
  原因是 7/31 07:40 与 8/1 的计划任务又跑了两轮采集，属正常增长，不算矛盾。
- brief 说「洞见有概括 2/12」是 7/31 实测；**8/1 的简报已经是 12/12 概括 + 12/12 摘抄、
  新闻 20/20 概括**（8:00 的 Claude 任务已经补过一轮）。任务 3 因此从「补齐」变成
  「把补齐固化成代码检查，保证明天不会再退回去」，验收标准不变。
