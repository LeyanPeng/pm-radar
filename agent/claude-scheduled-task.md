---
name: pm-radar-daily
description: 每日 08:00 生成 PM Radar 简报：写行业洞见与新闻摘要、渲染网页与 Markdown、同步 Notion
---

生成今天的 PM Radar 每日简报。项目在 C:\Users\22300\pm-radar。

请加载并严格遵循 pm-radar skill（C:\Users\22300\.claude\skills\pm-radar\SKILL.md）中的全部规则，尤其是"摘要铁律"那一节。

**执行方式**：第一步先单独执行 `cd C:\Users\22300\pm-radar`（不要和后面的命令用 `;` 或 `&&` 拼在同一行），之后的 `python scripts/*.py` 命令各自单独执行。这是为了匹配 settings.json 里的权限白名单（按命令前缀匹配），拼在一起会导致每天仍然弹确认。

执行顺序：

1. 先单独 `cd C:\Users\22300\pm-radar`，再单独执行 `python scripts/powerguard.py --json`。
   如果 active=false，说明机器当时处于睡眠/锁屏/息屏，直接停下并告诉用户，不要强行运行。

2. `python scripts/daily.py --resume`
   这会补跑 07:40 计划任务可能错过的阶段（已完成的会秒过）。这是判断数据是否就绪的唯一依据，不要跳过。

3. 读 `data/shortlist.json`，得到 12 篇行业洞见（分三档）和 20 条新闻。

4. 对每篇洞见抓原文正文：优先 `curl -s "https://r.jina.ai/<原文URL>"` 省 token，串行调用（限 20 RPM），失败再用 WebFetch。
   `paywall_resolution` 以 `summary_only:` 开头的，已经找过开放渠道且没找到——不要尝试绕过付费墙、不要找盗版镜像，直接基于公开摘要写并标注"仅基于公开摘要，未获取全文"。

5. 按三段式写每篇洞见：
   - 标题（中文；英文源在括号内保留原标题）
   - 值不值得看（2-3 句）：核心观点是什么 + 谁该读。禁止"本文探讨了…"这类空转句式
   - 重要内容摘抄（第一档 5-6 条 / 第二档 3-4 条 / 第三档 2-3 条）

   摘抄铁律（不可协商）：
   - 必须是原文直接引用，加引号；删节用 […] 标记，只允许删不允许改写
   - 原文有的话优先用原文的话；必须保留具体数字、专有名词、作者的原始论断措辞
   - 不得引入原文没有的信息，包括看似合理的背景补充、行业常识、因果推断
   - 交付前自检：每条摘抄能否在原文里 Ctrl+F 定位到？不能就是幻觉，删掉重写

   新闻：一两句话说清"发生了什么 + 为什么值得注意"，同样以原文措辞为准。

6. 写回数据库（excerpt 存 JSON 数组）：
   ```python
   import json, sys; sys.path.insert(0, "scripts")
   import db
   conn = db.connect()
   conn.execute("UPDATE digests SET headline=?, verdict=?, excerpt=? WHERE date=? AND article_id=?",
                (headline, verdict, json.dumps(quotes, ensure_ascii=False), date, article_id))
   conn.commit()
   ```

7. `python scripts/render.py` 生成 out/YYYY-MM-DD.html 与 .md

8. `python scripts/learn.py --run` 用昨天的点击收藏更新权重

9. `python scripts/permissions.py --check` 然后 `--list`

10. 如果 config/settings.json 里 notion.database_id 非空，用 Notion 连接器把今天的条目同步过去。为空则跳过（不要自作主张建库）。

11. 确保网页版在运行：后台启动 `python scripts/server.py`，然后告诉用户打开 http://127.0.0.1:8765

汇报给用户时必须包含：
- 今日洞见与新闻条数、AI︰非AI 比例
- permissions.py --list 的结果，即"本次未获取的内容 + 需要你开启什么权限"。绝不因为权限问题默默放弃
- 网页地址

不要在输出里出现 SQL、端点路径、退出码等实现细节。