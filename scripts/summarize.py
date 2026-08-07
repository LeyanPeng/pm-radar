# -*- coding: utf-8 -*-
"""无人值守写摘要 —— 第二条路，默认不用。

**主路仍然是编码 agent 自己写**（见 AGENTS.md）。agent 能真的把原文读一遍、
判断哪几句最值得摘，质量比让模型隔着 prompt 猜要高。这条路是给两种情况用的：
没有 agent 在场却要把当天简报填完；或者想换 DeepSeek / Qwen / 本地模型来跑。

**关键设计：模型不产出引文，只挑句子编号。**

项目的死规矩是「摘抄必须能在原文里 Ctrl+F 到」（`qa_digest.py --check-complete`
的 `excerpt_fabricated` 必须为 0）。让模型直接输出引文，它必然会顺手改标点、
补全省略、把中文引号敲成英文——这些都会让校验失败，而且看上去像原文。
所以这里把正文按句切开编号交给模型，模型只回句子编号，引文由**我们**从自己的
文本里按编号拼回去。这样伪造在结构上就不可能发生，不是靠事后检查兜住。

同一套办法在 2026-08-07 那期人工写稿时验证过：改成按锚点从库里抽取子串之后，
60 条摘抄的 `excerpt_fabricated` 一次就是 0。

    python scripts/summarize.py --date 2026-08-08 --dry-run
    python scripts/summarize.py --date 2026-08-08 --limit 5
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

import _bootstrap  # noqa: F401

import db
import llm

# 每档要几条摘抄，跟 qa_digest.check_complete 的 need 表保持一致
QUOTES_NEEDED = {1: 5, 2: 3, 3: 2}
MAX_BODY_CHARS = 14000          # 太长的正文截断，省 token 也避开上下文上限

_SENT_SPLIT = re.compile(r"(?<=[。！？!?；;])\s*|\n{2,}")


def sentences(body: str) -> list[str]:
    """切句。保留原字符，不做任何归一化——拼回去的必须是原文那一串。"""
    out = []
    for chunk in _SENT_SPLIT.split(body or ""):
        s = (chunk or "").strip()
        if len(s) >= 12:                    # 太短的多是小标题、"01"、署名
            out.append(s)
    return out


SYSTEM = """你在给一份面向 AI 产品经理的每日简报做筛选，读者时间很贵。
你**不产出任何引文**，只做两件事：写一段判断，然后从给定的编号句子里挑出最值得摘的几句。
严禁编造原文没有的信息，包括看似合理的背景补充、行业常识、因果推断。"""

PROMPT = """下面是一篇文章。

标题：{title}
来源：{source}

正文（已按句编号）：
{numbered}

请输出一个 JSON 对象，不要有别的文字，不要用 markdown 代码块包裹：

{{
  "headline": "中文标题。英文源在括号里保留原标题",
  "verdict": "值不值得看，2-3 句。回答『核心观点是什么 + 谁该读』。禁止『本文探讨了』『文章分析了』这类空转句式。每个论断都必须能在上面的正文里找到依据。",
  "quote_ids": [句子编号, ...]
}}

`quote_ids` 挑 {n} 条，要求：
- 覆盖全文骨架，读完这几句应当基本可以代替读全文
- 优先带具体数字、专有名词、作者原始论断措辞的句子
- 只填编号，不要把句子内容抄进来
"""


def build_prompt(row, n: int) -> tuple[str, list[str]]:
    body = (row["body_text"] or "")[:MAX_BODY_CHARS]
    sents = sentences(body)
    numbered = "\n".join(f"[{i}] {s}" for i, s in enumerate(sents))
    return PROMPT.format(title=row["title"], source=row["source"],
                         numbered=numbered, n=n), sents


def parse_reply(text: str) -> dict | None:
    """模型爱把 JSON 包在 ```json 里，也爱在前后加话。把对象抠出来。"""
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    i, j = t.find("{"), t.rfind("}")
    if i < 0 or j <= i:
        return None
    try:
        d = json.loads(t[i:j + 1])
    except ValueError:
        return None
    return d if isinstance(d, dict) else None


def summarize_one(row, tier: int) -> tuple[dict | None, str]:
    """(写好的字段, 说明)。任何一步不达标就返回 None —— 宁可留空给人来写，
    也不要把半成品塞进简报。"""
    need = QUOTES_NEEDED.get(tier or 3, 2)
    body = row["body_text"] or ""
    if len(body) < 400:
        return None, f"正文只有 {len(body)} 字，不够摘"
    prompt, sents = build_prompt(row, need + 1)
    if len(sents) < need:
        return None, f"切出来只有 {len(sents)} 句"
    try:
        raw = llm.complete(prompt, system=SYSTEM)
    except llm.LLMError as e:
        return None, f"模型调用失败：{e}"
    d = parse_reply(raw)
    if not d:
        return None, f"回复不是 JSON：{raw[:80]}"

    ids = [i for i in (d.get("quote_ids") or [])
           if isinstance(i, int) and 0 <= i < len(sents)]
    # 去重且保持原文顺序：模型偶尔会把同一句报两遍
    seen, picked = set(), []
    for i in sorted(ids):
        if i not in seen:
            seen.add(i)
            picked.append(sents[i])
    if len(picked) < need:
        return None, f"有效句子编号只有 {len(picked)} 个（要 {need}）"
    headline = (d.get("headline") or "").strip()
    verdict = (d.get("verdict") or "").strip()
    if not headline or len(verdict) < 20:
        return None, "headline 或 verdict 太短"
    # 句号数量对齐 qa_digest 对新闻的两句要求，洞见同样不该只有一句
    if len(re.findall(r"[。！？.!?]", verdict)) < 2:
        return None, "verdict 不足两句"
    return {"headline": headline, "verdict": verdict, "quotes": picked}, "ok"


def run(conn, date: str, *, limit: int | None = None, module: str = "insight",
        dry_run: bool = False, overwrite: bool = False) -> dict:
    ok, why = llm.available()
    if not ok:
        print(f"❌ 模型未就绪：{why}")
        return {"done": 0, "skipped": 0}
    print(f"模型：{why}")

    sql = """SELECT g.article_id, g.tier, g.module, a.title, a.source,
                    a.body_text, g.verdict
               FROM digests g JOIN articles a ON a.id=g.article_id
              WHERE g.date=? AND g.module=?"""
    if not overwrite:
        sql += " AND (g.verdict IS NULL OR g.verdict='')"
    sql += " ORDER BY g.tier, g.position"
    rows = conn.execute(sql, (date, module)).fetchall()
    if limit:
        rows = rows[:limit]
    print(f"待写 {len(rows)} 条（{module}）")

    done = skipped = 0
    for r in rows:
        res, msg = summarize_one(r, r["tier"] or 3)
        if not res:
            skipped += 1
            print(f"  ⏭  {r['title'][:34]} — {msg}")
            continue
        if dry_run:
            print(f"  📝 {res['headline'][:40]}")
            print(f"      {res['verdict'][:100]}")
            for q in res["quotes"][:2]:
                print(f"      「{q[:64]}」")
        else:
            conn.execute(
                "UPDATE digests SET headline=?, verdict=?, excerpt=? "
                " WHERE date=? AND article_id=?",
                (res["headline"], res["verdict"],
                 json.dumps(res["quotes"], ensure_ascii=False),
                 date, r["article_id"]))
            conn.commit()
            print(f"  ✅ {len(res['quotes'])} 条摘抄  {res['headline'][:40]}")
        done += 1
    print(f"\n完成 {done} · 跳过 {skipped}")
    if skipped:
        print("跳过的留空给人来写——半成品不进简报。")
    return {"done": done, "skipped": skipped}


def main() -> int:
    ap = argparse.ArgumentParser(description="无人值守写摘要（可换模型）")
    ap.add_argument("--date", default=None)
    ap.add_argument("--module", default="insight", choices=["insight", "news"])
    ap.add_argument("--limit", type=int)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--overwrite", action="store_true",
                    help="连已写好的一起重写（默认只补空的）")
    a = ap.parse_args()
    date = a.date or (datetime.now(timezone.utc) + timedelta(hours=8)
                      ).strftime("%Y-%m-%d")
    conn = db.connect()
    db.init(conn)
    try:
        r = run(conn, date, limit=a.limit, module=a.module,
                dry_run=a.dry_run, overwrite=a.overwrite)
        return 0 if r["done"] else 1
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
