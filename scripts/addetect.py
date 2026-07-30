# -*- coding: utf-8 -*-
"""Advertorial detection — a one-vote veto.

Per the user's rule: 有广告则权重为 0. A hit sets source_authority to 0 and
final_score to 0, removing the item from every pool. The whitelisted 公众号 are
NOT exempt — 公众号 run ads too, and auto_pass must not become a laundering
route for sponsored posts.

Decision rule (from settings.adetect):
    hard >= 2                        -> ad
    hard >= 1 and soft >= 2          -> ad

Hard signals are things an honest article essentially never does:
  * an explicit sponsorship disclosure *phrase* ("本文由 X 赞助")
  * two or more distinct conversion CTAs (立即报名 + 优惠码 + book a demo)
  * a QR-code prompt in the tail together with a CTA
Soft signals are stylistic tells, individually weak:
  * a brand name spanning title + first paragraph + last paragraph
  * one brand dominating >3% of content tokens
  * zero third-party citations anywhere
  * zero negative or trade-off language (real analysis always concedes something)
  * exclamation-mark density well above prose norms

Two calibration lessons are encoded here, both from real false positives:
  * Bare-word disclosure matching ("推广", "广告") convicted every article that
    marketing-industry publications wrote *about* advertising. Disclosure must
    match a phrase.
  * Brand repetition as a HARD signal convicted "Three CLAUDE.md Blocks…"
    (brand=CLAUDE), an Airtable essay titled "Product Management"
    (brand=Product) and a 虎嗅 essay on the seven deadly sins (brand=嫉妒).
    Every article repeats its own subject, so this can only ever be soft.
Articles that both cite third parties and concede downsides face a raised bar,
since sponsored content reliably does neither.

Run:
    python scripts/addetect.py --scan            # score unjudged rows
    python scripts/addetect.py --scan --all
    python scripts/addetect.py --review 12       # eyeball the verdicts
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter

import _bootstrap  # noqa: F401

import db
from config import lexicon, settings
from textquality import content_tokens, sentences

_QR_RE = re.compile(r"(二维码|长按识别图中|扫码添加|扫码报名|扫码购买)", re.I)

# Disclosure must be a *phrase*, never a bare word. 鸟哥笔记 and 人人都是产品经理
# are marketing-industry publications where 推广/广告/投放 are topic vocabulary;
# matching them bare convicted every article they ever wrote about advertising.
_DISCLOSURE_RE = re.compile(
    r"(本文(?:由|为|系)[^\n。]{0,20}(?:赞助|推广|提供|供稿|合作)"
    r"|(?:广告|推广|赞助)(?:声明|说明|内容标识)"
    r"|本(?:文|内容|篇)(?:为|属)(?:商业|付费)(?:推广|广告|内容)"
    r"|以上(?:为|是)(?:广告|推广)"
    r"|sponsored\s+(?:by|content|post)|paid\s+partnership"
    r"|in\s+partnership\s+with|advertorial|promoted\s+by)", re.I)
_EXCLAIM_RE = re.compile(r"[!！]")
_CITE_RE = re.compile(
    r"(据[^\s，。]{2,12}(报道|消息|披露|统计)|根据[^\s，。]{2,14}(报告|数据|研究)|"
    r"援引|来源[:：]|参考资料|according to|per |cited in|as reported by|"
    r"study (?:by|from)|research (?:by|from)|https?://)", re.I)
_NEGATIVE_RE = re.compile(
    r"(但是|然而|不过|缺点|风险|挑战|局限|问题在于|难点|代价|权衡|取舍|质疑|"
    r"争议|下滑|失败|不足|however|but |downside|risk|limitation|trade-?off|"
    r"criticism|caveat|drawback|concern)", re.I)

# Brand-ish tokens: capitalised latin words and 2-6 char CJK runs that look
# like product/company names.
_BRAND_LATIN_RE = re.compile(r"\b[A-Z][A-Za-z0-9]{2,18}\b")
_BRAND_CJK_RE = re.compile(r"[一-鿿]{2,6}")

_GENERIC = {
    "The", "This", "That", "AI", "GPT", "API", "CEO", "CTO", "PM", "SaaS",
    "OpenAI", "Google", "Apple", "Microsoft", "Meta", "Amazon",
    "公司", "用户", "产品", "市场", "行业", "团队", "数据", "技术", "服务",
    "平台", "企业", "模型", "功能", "内容", "时间", "问题", "方式", "中国",
    "美国", "我们", "他们", "自己", "现在", "可以", "已经", "这个", "那个",
}


def _brand_candidates(title: str, body: str) -> list[str]:
    """Brand names are what repeats in the title AND keeps repeating in body."""
    cands = Counter()
    for m in _BRAND_LATIN_RE.findall(title):
        if m not in _GENERIC:
            cands[m] += 1
    for m in _BRAND_CJK_RE.findall(title):
        if m not in _GENERIC:
            cands[m] += 1
    if not cands:
        return []
    body_low = body
    return [c for c in cands if body_low.count(c) >= 3][:6]


def detect(title: str, body: str, summary: str = "", *,
           source_tier: str = "C") -> dict:
    cfg = settings()["adetect"]
    text = body or summary or ""
    full = f"{title}\n{text}"
    low = full.lower()
    hard: list[str] = []
    soft: list[str] = []

    # ---- hard (conviction-capable) -----------------------------------------
    m = _DISCLOSURE_RE.search(full)
    if m:
        hard.append(f"披露式软文标记: 『{m.group(0)[:24]}』")

    # One CTA is noise — site footers say 扫码关注 on every page. Two *distinct*
    # conversion phrases is a funnel.
    ctas = sorted({t for t in lexicon.AD_HARD_CTA if t in low})
    tail = text[-1200:] if len(text) > 1200 else text
    if len(ctas) >= 2:
        hard.append(f"多个转化型 CTA: {ctas[:3]}")
    elif ctas and _QR_RE.search(tail):
        hard.append(f"结尾二维码 + CTA: {ctas[:2]}")

    brands = _brand_candidates(title, text)
    head = text[:600]

    # ---- soft --------------------------------------------------------------
    # Brand repetition is SOFT, never hard. Every article repeats its subject:
    # as a hard signal this convicted "Three CLAUDE.md Blocks…" (brand=CLAUDE),
    # an Airtable essay titled "Product Management" (brand=Product) and a 虎嗅
    # piece on the seven deadly sins (brand=嫉妒).
    for b in brands:
        if b in title and b in head and b in tail:
            soft.append(f"品牌『{b}』贯穿标题+首段+尾段")
            break

    toks = content_tokens(text)
    if toks and brands:
        tc = Counter(toks)
        for b in brands:
            share = sum(v for k, v in tc.items() if b.lower() in k) / len(toks)
            if share > cfg["brand_freq_threshold"]:
                soft.append(f"品牌词频 {share:.1%} 超阈值（{b}）")
                break

    if len(text) > 800 and not _CITE_RE.search(full):
        soft.append("全文无第三方来源引用")

    if len(text) > 800 and not _NEGATIVE_RE.search(full):
        soft.append("全文无任何负面/权衡表述")

    sents = sentences(text)
    if sents:
        density = len(_EXCLAIM_RE.findall(text)) / len(sents)
        if density > 0.28:
            soft.append(f"感叹号密度 {density:.2f}/句")

    hits = [t for t in lexicon.AD_SOFT if t in low]
    if len(hits) >= 3:
        soft.append(f"营销套话: {hits[:3]}")

    # Counter-evidence: sponsored content does not cite third parties and does
    # not concede downsides. When an article does both, require stronger proof.
    cites = bool(_CITE_RE.search(full))
    concedes = bool(_NEGATIVE_RE.search(full))
    analytical = cites and concedes

    need_hard = cfg["hard_required"]
    hp, sp = cfg["hard_plus_soft"]
    if analytical:
        need_hard += 1
        sp += 1
    is_ad = len(hard) >= need_hard or (len(hard) >= hp and len(soft) >= sp)

    return {
        "is_ad": bool(is_ad),
        "hard": hard,
        "soft": soft,
        "brands": brands,
        "analytical": analytical,
        # Recorded so a false positive on a whitelisted 公众号 is easy to audit.
        "source_tier": source_tier,
    }


def run(conn, *, only_unjudged: bool = True, limit: int | None = None) -> tuple[int, int]:
    sql = ("SELECT id, title, body_text, raw_summary, source_tier FROM articles")
    if only_unjudged:
        sql += " WHERE ad_reasons IS NULL OR ad_reasons=''"
    sql += " ORDER BY id"
    if limit:
        sql += f" LIMIT {int(limit)}"

    rows = conn.execute(sql).fetchall()
    n_ad = 0
    for r in rows:
        res = detect(r["title"], r["body_text"] or "", r["raw_summary"] or "",
                     source_tier=r["source_tier"] or "C")
        conn.execute(
            "UPDATE articles SET is_ad=?, ad_reasons=? WHERE id=?",
            (1 if res["is_ad"] else 0,
             json.dumps(res, ensure_ascii=False), r["id"]),
        )
        n_ad += bool(res["is_ad"])
    conn.commit()
    return len(rows), n_ad


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 广告软文识别（一票否决）")
    ap.add_argument("--scan", action="store_true")
    ap.add_argument("--all", action="store_true", help="重判全部，而非仅未判定的")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--review", type=int, default=0, help="抽查 N 条判为广告的")
    ap.add_argument("--review-clean", type=int, default=0,
                    help="抽查 N 条判为非广告但命中过硬信号的（查漏）")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)

    if a.scan:
        n, n_ad = run(conn, only_unjudged=not a.all, limit=a.limit)
        pct = (n_ad / n * 100) if n else 0
        print(f"判定 {n} 篇 · 广告 {n_ad} 篇 ({pct:.1f}%)")
        by_tier = conn.execute(
            "SELECT source_tier t, COUNT(*) c FROM articles WHERE is_ad=1 "
            "GROUP BY source_tier ORDER BY c DESC").fetchall()
        if by_tier:
            print("  按层级:", ", ".join(f"{r['t']}={r['c']}" for r in by_tier))
        top = conn.execute(
            "SELECT source, COUNT(*) c FROM articles WHERE is_ad=1 "
            "GROUP BY source ORDER BY c DESC LIMIT 6").fetchall()
        if top:
            print("  广告最多的信源:",
                  ", ".join(f"{r['source'][:16]}({r['c']})" for r in top))

    if a.review:
        rows = conn.execute(
            "SELECT id,title,source,source_tier,ad_reasons FROM articles "
            "WHERE is_ad=1 ORDER BY RANDOM() LIMIT ?", (a.review,)).fetchall()
        print(f"\n判为广告的 {len(rows)} 条抽查（确认零误杀）:")
        for r in rows:
            d = json.loads(r["ad_reasons"])
            print(f"\n  [{r['id']}] {r['source_tier']} {r['source'][:18]} — {r['title'][:56]}")
            for h in d["hard"]:
                print(f"       硬信号: {h}")
            for s_ in d["soft"]:
                print(f"       软信号: {s_}")

    if a.review_clean:
        rows = conn.execute(
            "SELECT id,title,source,ad_reasons FROM articles "
            "WHERE is_ad=0 AND ad_reasons LIKE '%硬信号%' "
            "ORDER BY RANDOM() LIMIT ?", (a.review_clean,)).fetchall()
        print(f"\n命中硬信号但判为非广告的 {len(rows)} 条（查漏）:")
        for r in rows:
            d = json.loads(r["ad_reasons"])
            print(f"  [{r['id']}] {r['title'][:50]} — hard={len(d['hard'])} soft={len(d['soft'])}")

    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
