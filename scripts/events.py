# -*- coding: utf-8 -*-
"""事件聚类与语义合并 —— docs/PIPELINE-V2.md §9 / §10。

现在的 `cluster_id` 是标题 simhash 算的，7 天窗口里 2296 个单篇簇、只合并出 8 对。
而实测 Qwen3.8-Max 发布这一件事被 19 篇讲、拿到 4 个以上不同 cluster_id ——
系统在拿 19 件事的名额去装 1 件事，同时把「19 家都在讲」这条最强的重要度信号扔了。

分级键（§9）。**按键分组，不做传递闭包。**

第一版照规格把三级键实现成并查集上的三种边，被单链传递炸了：A~B、B~C 就并出
A~C，一路串下去，Qwen3.8-Max 发布和 MiniMax H3 发布并进了同一个 365 篇、
跨 26 天、什么话题都有的巨簇。相似度边天生不满足传递性，拿并查集去连就是在赌
几万条候选对里没有一条错边——必然有。规格这一处的写法已记 BLOCKED.md。

  强键  主体|动作类|客体。`阿里发布Qwen3.8-Max`、`通义千问发布 Qwen3.8-Max`、
        `Qwen3.8-Max 正式版发布` 三种写法都归一到 alibaba|ship|qwen3.8-max。
  弱键  没有动作词时用标题里最具体的那个实体。取最具体（df 最低）而不是第一个：
        拿 OpenAI 当键会把这家公司一个月的新闻并成一件事。
  独立  连具体实体都没有的，各自成一件事。

同键成员再按时间间隔切一刀：键相同不代表是同一次，一个月里的多次 ChatGPT
更新不该算一次。宁可多分，不可错并——错并会把两件事的佐证数灌到一起，
而佐证数是新公式里权重最高的一维。

§10 合并：选代表作、算独立信源数、把复述压成 related。
**独立信源数按 URL 域名去重，x.com 细化到 @handle** —— 实测 aihot 三天里
415 条来自 x.com，不去重的话单源刷屏会伪装成 19 家佐证，而这一维在新公式里
权重最高，等于伪造整个排序。

命令：
    python scripts/events.py --run [--days 7]
    python scripts/events.py --check
    python scripts/events.py --explain <event_key>
    python scripts/events.py --top [--limit 20]
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
from collections import Counter, defaultdict

import _bootstrap  # noqa: F401

import db
from config import gazetteer as gz

# ---------------------------------------------------------------------------
# 动作词 -> 动作类
# ---------------------------------------------------------------------------
# `ship` 把 发布/推出/上线/开源/官宣 并成一类是刻意的：读者眼里
# 「阿里让 Qwen3.8-Max 面世」是一件事，媒体用哪个动词是文风差异不是事件差异。
# 融资/收购/人事/诉讼这些则必须分开——它们真的是不同的事。
ACTIONS: dict[str, tuple[str, ...]] = {
    "ship": ("发布", "推出", "上线", "开源", "官宣", "亮相", "问世", "面世",
             "正式版", "公测", "内测", "开放", "上架", "首发", "推送",
             "release", "releases", "released", "launch", "launches",
             "launched", "unveil", "unveils", "unveiled", "ship", "ships",
             "introduce", "introduces", "announce", "announces", "announced",
             "open-source", "open sources", "open-sources", "debuts"),
    "update": ("更新", "升级", "迭代", "新增", "支持", "优化", "修复", "适配",
               "接入", "集成", "updates", "upgrade", "adds", "rolls out"),
    "fund": ("融资", "领投", "投资", "估值", "轮融资", "募资", "raises",
             "funding", "valuation", "invests"),
    "acquire": ("收购", "并购", "全资", "acquires", "acquisition", "acquired",
                "buys"),
    "hire": ("加入", "离职", "出任", "跳槽", "挖走", "招聘", "裁员", "解散",
             "转投", "joins", "hires", "leaves", "departs", "layoffs"),
    "legal": ("起诉", "诉讼", "судеб", "裁定", "判决", "败诉", "胜诉", "侵权",
              "禁止", "封禁", "监管", "处罚", "调查", "约谈", "合规",
              "sues", "lawsuit", "ruling", "bans", "investigates"),
    "bench": ("登顶", "夺冠", "超越", "领先", "落后", "刷新", "拿下", "得分",
              "评测", "跑分", "基准", "排名", "beats", "tops", "outperforms",
              "benchmark", "scores"),
    "partner": ("合作", "签署", "达成", "联手", "携手", "战略", "partners",
                "partnership", "signs", "teams up"),
    "price": ("降价", "涨价", "定价", "免费", "收费", "限时", "补贴",
              "price", "pricing", "free tier"),
    "incident": ("故障", "宕机", "泄露", "漏洞", "入侵", "攻击", "事故",
                 "召回", "下架", "停止服务", "崩溃", "outage", "breach",
                 "vulnerability", "hack", "exploit"),
    "report": ("报告", "研究", "论文", "调查显示", "数据显示", "披露",
               "study", "report", "paper", "research finds"),
}

_ACTION_LOOKUP: list[tuple[str, str]] = sorted(
    ((w, cls) for cls, ws in ACTIONS.items() for w in ws),
    key=lambda p: -len(p[0]))

# 聚类只用这四类实体。tech 类（AI / MCP / RAG）人人都提，拿它连边会把全库糊成一坨。
KEY_KINDS = frozenset({"org", "product", "model", "person"})

_TOKEN = re.compile(r"[一-鿿]|[A-Za-z][A-Za-z0-9]*|\d+(?:\.\d+)*")

# 摘要近重复的两道线。定法见 _merge_by_summary 的注释：先量负例分布，
# 99.9 分位是 0.352，安全线取 0.40（比它更严），不是拍出来的。
_SUM_LOW = 0.40      # 相似 + 共享具名主体
_SUM_HIGH = 0.60     # 摘要基本就是同一段，不要求共享主体
# 弱键组（共享实体 + 时间挨着）还要过的组内相似度线。取得比 _SUM_LOW 松，
# 因为这里已经有"共享具体实体"这条独立证据了，两条合起来才是判据。
_WEAK_COHERENCE = 0.18


# ---------------------------------------------------------------------------
# 主体 / 动作 / 客体
# ---------------------------------------------------------------------------

def action_of(title: str) -> tuple[str, int] | tuple[None, None]:
    """标题里的第一个动作词及其位置。长词优先，避免『开放』先于『开源』命中。"""
    low = (title or "").lower()
    best = None
    for word, cls in _ACTION_LOOKUP:
        i = low.find(word.lower())
        if i >= 0 and (best is None or i < best[1]):
            best = (cls, i)
    return best if best else (None, None)


def _root(eid: str, meta: dict) -> str:
    """顺着 parent 找到根主体。

    阿里云发布 Qwen3.8-Max 和阿里发布 Qwen3.8-Max 是同一件事，
    主体不归一到根就会分成两个事件。
    """
    seen = set()
    while True:
        p = (meta.get(eid) or {}).get("parent")
        if not p or p in seen or p not in meta:
            return eid
        seen.add(eid)
        eid = p


def triple(ents: list[dict], title: str, meta: dict) -> tuple[str, str, str] | None:
    """(主体, 动作类, 客体)。ents 已按标题内偏移排序，且只含 KEY_KINDS。

    主体归一化是这里的关键：标题的头一个实体如果是模型/产品，主体取它的母公司、
    客体取它自己。这样
        `阿里发布Qwen3.8-Max`        -> alibaba | ship | qwen3.8-max
        `Qwen3.8-Max 正式版发布`      -> alibaba | ship | qwen3.8-max
        `通义千问发布 Qwen3.8-Max`    -> alibaba | ship | qwen3.8-max
    三种写法落到同一个键。不归一的话它们是三件事。
    """
    cls, _ = action_of(title)
    if not cls or not ents:
        return None

    head = ents[0]
    if head["kind"] in ("model", "product"):
        subj = _root(head["id"], meta)
        # 客体取同一母公司下最具体的那个：`通义千问 Qwen3.8 Max` 两个都在，
        # 要的是 Qwen3.8-Max，不是泛指的通义千问
        same = [e for e in ents if e["kind"] in ("model", "product")
                and _root(e["id"], meta) == subj]
        obj = max(same, key=lambda e: len(e.get("surface") or ""))["id"] if same \
            else head["id"]
        return subj, cls, obj

    subj = _root(head["id"], meta)
    # 客体优先取模型/产品，**不排除自家的**。之前按"根主体不同"过滤，
    # 结果「阿里发布 Qwen3.8-Max」里 Qwen3.8-Max 的根正是 alibaba，被滤掉了，
    # 客体回退成主体自己，键变成 alibaba|ship|alibaba —— 阿里发的每样东西
    # 都挤进同一个键，而真正的 Qwen 发布事件反倒收不到它们。
    rest = [e for e in ents[1:] if e["id"] != head["id"]]
    prefer = [e for e in rest if e["kind"] in ("model", "product")]
    if prefer:
        # 同一母公司下取最具体的那个（通义千问 vs Qwen3.8-Max 取后者）
        own = [e for e in prefer if _root(e["id"], meta) == subj]
        pool = own or prefer
        obj = max(pool, key=lambda e: len(e.get("surface") or ""))["id"]
    else:
        obj = (rest or [head])[0]["id"]
    return subj, cls, obj


def tokens(text: str) -> Counter:
    return Counter(t.lower() for t in _TOKEN.findall(text or ""))


def masked_tokens(title: str, ents: list[dict]) -> Counter:
    """把命中的实体表面串从标题里挖掉之后再分词。

    为什么必须挖：两篇都提「可灵AI」的短标题，光凭共有的那几个实体词就能把
    余弦顶到 0.53，比真正同事件的一对（中位 0.20）还高——
    《可灵AI七月创作者精选》和《可灵AI发现失落的埃及影像》于是被判成一件事。
    挖掉实体后剩下的才是"这篇在说这个实体的什么"，那才是区分事件的部分。
    """
    t = title or ""
    for e in sorted(ents, key=lambda e: -(e.get("offset") or 0)):
        surf = e.get("surface") or ""
        off = e.get("offset")
        if surf and off is not None and 0 <= off <= len(t):
            t = t[:off] + " " + t[off + len(surf):]
    return tokens(t)


# ---------------------------------------------------------------------------
# 取数
# ---------------------------------------------------------------------------

def _load(conn, days: int) -> tuple[list[dict], dict]:
    meta = {r["id"]: dict(parent=r["parent"], kind=r["kind"], df=r["df"] or 0,
                          display=r["display"])
            for r in conn.execute("SELECT * FROM entities")}
    rows = conn.execute(
        "SELECT id, title, url_canonical, source, source_key, source_tier, "
        "       published_at, body_text, word_count, raw_summary, lane "
        "FROM articles WHERE published_at >= datetime('now', ?) "
        "ORDER BY published_at", (f"-{days} days",)).fetchall()

    ents_by_art: dict[int, list[dict]] = defaultdict(list)
    for r in conn.execute(
            "SELECT article_id, entity_id, kind, in_title, surface, offset "
            "FROM article_entities ORDER BY article_id, offset"):
        ents_by_art[r["article_id"]].append(
            dict(id=r["entity_id"], kind=r["kind"], in_title=r["in_title"],
                 surface=r["surface"], offset=r["offset"] or 0))

    docs = []
    for r in rows:
        raw = ents_by_art.get(r["id"], [])
        title_ents = [e for e in raw if e["in_title"]]
        keyed = [e for e in title_ents
                 if (meta.get(e["id"]) or {}).get("kind") in KEY_KINDS
                 or e["kind"] == "candidate"]
        keyed.sort(key=lambda e: e["offset"])
        allset = {e["id"] for e in raw if e["kind"] != "tech"}
        # 具体实体：型号/产品这一类。org 那一层（OpenAI、谷歌）每天几十条，
        # 点名了说明不了什么；点名同一个具体型号才是"同一件事"的证据。
        specific = {e["id"] for e in title_ents
                    if (meta.get(e["id"]) or {}).get("kind") in ("model", "product")
                    or e["kind"] == "candidate"}
        docs.append(dict(
            id=r["id"], title=r["title"] or "", url=r["url_canonical"] or "",
            source=r["source"] or "", source_key=r["source_key"] or "",
            tier=r["source_tier"] or "C", published_at=r["published_at"] or "",
            lane=r["lane"] or "",
            words=r["word_count"] or 0, has_body=bool(r["body_text"]),
            keyed=keyed, ents=allset, specific=specific,
            # 摘要词频：第三级合并用。只取前 600 字，后面多是模板尾巴。
            sm=tokens((r["raw_summary"] or "")[:600]),
            # 具名主体：org/product/model/person，不含 tech 也不含候选。
            # 「共享主体」这条判据要的是"讲的是同一批人/公司/产品"，
            # 候选是一次性碎片，拿它当共享证据等于没有证据。
            named={e["id"] for e in raw
                   if (meta.get(e["id"]) or {}).get("kind") in KEY_KINDS}))
    return docs, meta


def _hours(a: str, b: str) -> float:
    from datetime import datetime
    try:
        fa = datetime.strptime(a, "%Y-%m-%dT%H:%M:%SZ")
        fb = datetime.strptime(b, "%Y-%m-%dT%H:%M:%SZ")
    except ValueError:
        return 1e9
    return abs((fa - fb).total_seconds()) / 3600.0


# ---------------------------------------------------------------------------
# 聚类
# ---------------------------------------------------------------------------

def _primary_specific(d: dict, meta: dict) -> str | None:
    """这篇标题里最具体的那个实体，用作无动作词时的事件键。

    **词典实体优先于候选实体。** 候选是模式层临时挖出来的，不在 entities 表里，
    df 取不到就默认 0——而排序键是"df 越小越具体"，于是候选永远压过词典实体。
    实测 89 篇被这么劫持：
        《80张RTX 5090跑通Kimi K3，速度20 tok/s》 键成了 `tok`（来自 "20 tok/s"）
        《Opus 5 用 Three.js 一次生成飞行模拟器》  键成了 `threejs` 而不是 claude-opus
    键在一次性的碎片上，这篇就注定是个单篇事件，谁也并不进来。

    词典实体之间才比 df：`OpenAI 发布 GPT-5.6` 里 GPT-5.6 比 OpenAI 具体得多，
    拿 OpenAI 当键会把这家公司一个月的新闻并成一件事。
    """
    known = [e for e in d["keyed"]
             if (meta.get(e["id"]) or {}).get("kind") in ("model", "product")]
    if known:
        return min(known, key=lambda e: ((meta.get(e["id"]) or {}).get("df", 0),
                                         -len(e.get("surface") or "")))["id"]
    cands = [e for e in d["keyed"] if e["id"] in d["specific"]]
    if not cands:
        return None
    return max(cands, key=lambda e: len(e.get("surface") or ""))["id"]


def _summary_cos(docs: list[dict]):
    """返回一个摘要余弦函数，idf 在整个窗口上算一次。"""
    n = len(docs)
    df: Counter = Counter()
    for d in docs:
        df.update(set(d["sm"]))
    idf = {t: math.log(n / (1 + k)) + 1.0 for t, k in df.items()}

    def cos(a: Counter, b: Counter) -> float:
        ks = set(a) & set(b)
        if not ks:
            return 0.0
        num = sum(a[t] * b[t] * idf.get(t, 1.0) ** 2 for t in ks)
        na = math.sqrt(sum((v * idf.get(t, 1.0)) ** 2 for t, v in a.items()))
        nb = math.sqrt(sum((v * idf.get(t, 1.0)) ** 2 for t, v in b.items()))
        return num / (na * nb) if na and nb else 0.0
    return cos


def _split_incoherent(part: list[dict], cos) -> list[list[dict]]:
    """弱键组再过一道摘要相似度：组内两两都要够像，否则拆开。

    「共享一个实体 + 48 小时内」只能说明在讲同一个东西，说明不了在讲同一件事。
    Qoder 一周内的黑客松、开源工具、语音智能体是三件事；Robotaxi 下面
    特斯拉转向灯、Zoox 豁免、特斯拉录制是三件事。这一刀专门拆它们。
    """
    if len(part) < 2:
        return [part]
    out: list[list[dict]] = []
    for d in part:
        placed = False
        for g in out:
            if all(cos(d["sm"], m["sm"]) >= _WEAK_COHERENCE for m in g):
                g.append(d)
                placed = True
                break
        if not placed:
            out.append([d])
    return out


def _split_by_gap(members: list[dict], max_gap_h: float) -> list[list[dict]]:
    """同键成员按时间排序，间隔超过 max_gap_h 就断开成两件事。

    没有这一刀，`openai|ship|chatgpt` 会把一个月里每一次 ChatGPT 更新
    并成同一件事——键相同不代表是同一次。
    """
    members.sort(key=lambda d: d["published_at"])
    out: list[list[dict]] = []
    for d in members:
        if out and _hours(out[-1][-1]["published_at"], d["published_at"]) <= max_gap_h:
            out[-1].append(d)
        else:
            out.append([d])
    return out


def cluster(docs: list[dict], meta: dict, *, verbose: bool = False) -> dict:
    """按键分组，**不做传递闭包**。返回 {doc_id: group_id}。

    第一版用并查集把三级键实现成三种边，结果被单链传递炸了：
    A~B、B~C 就并出 A~C，一路串下去，Qwen3.8-Max 发布和 MiniMax H3 发布
    并进了同一个 365 篇、跨 26 天、什么话题都有的巨簇。相似度边天生不满足传递性，
    拿并查集去连就是在赌没有一条错边——几万条候选对里必然有。

    改成按键分组：键相同才同事件，键不同永远不合。宁可多分，不可错并。
      强键  主体|动作类|客体      —— 有动作词的（占 32%）
      弱键  最具体实体|无动作     —— 没有动作词但点名了具体型号的
      独立  连具体实体都没有的，各自成一件事
    同键的再按时间间隔切一刀，防止一个月里的多次更新被算成一次。
    """
    for d in docs:
        d["triple"] = triple(d["keyed"], d["title"], meta)

    buckets: dict[str, list[dict]] = defaultdict(list)
    for d in docs:
        t = d["triple"]
        if t:
            d["_kind"] = "strong"
            buckets["s:" + "|".join(t)].append(d)
            continue
        spec = _primary_specific(d, meta)
        if spec:
            d["_kind"] = "weak"
            buckets[f"w:{spec}"].append(d)
        else:
            d["_kind"] = "single"
            buckets[f"u:{d['id']}"].append(d)

    comp: dict[int, int] = {}
    n_strong = n_weak = 0
    strong_parts: list[tuple[str, int, list[dict]]] = []   # (客体, 组号, 成员)
    weak_parts: list[tuple[str, int, list[dict]]] = []
    cos_w = _summary_cos(docs)
    for base, members in buckets.items():
        gap = 72.0 if base.startswith("s:") else 48.0
        for part0 in _split_by_gap(members, gap):
          # 弱键（只有"共享同一个具体实体 + 时间挨着"）证据太薄，会把同一个产品
          # 当周的几件事并成一件：实测 w:qoder 把黑客松、开源工具、语音智能体
          # 三件事并在一起，w:google_search 并了 5 件。弱键组的组内摘要平均相似度
          # 中位只有 0.15，而强键组是 0.27，最松的几个是 0.00。
          # 所以弱键组还要再过一道摘要相似度的完全连接，过不了的拆回单篇。
          for part in (_split_incoherent(part0, cos_w)
                       if base.startswith("w:") else [part0]):
            gid = min(d["id"] for d in part)
            for d in part:
                comp[d["id"]] = gid
            if len(part) > 1:
                if base.startswith("s:"):
                    n_strong += len(part) - 1
                else:
                    n_weak += len(part) - 1
            if base.startswith("s:"):
                strong_parts.append((part[0]["triple"][2], gid, part))
            elif base.startswith("w:"):
                weak_parts.append((base[2:], gid, part))

    # 弱组挂靠：同一件事里，写了动作词的进强键、没写的进弱键，两边永远碰不到。
    # 「阿里发布 Qwen3.8-Max」和「Qwen3.8-Max 2.4T 参数、单次激活 95B」
    # 讲的是同一次发布，却因为后者标题里没有动作词而各自成事件。
    # 所以：弱组若与某个强组客体相同、时间又挨着，就挂过去。
    # 挂靠只允许挂到**唯一最近**的那个强组，不产生组与组之间的连锁。
    by_obj: dict[str, list[tuple[int, list[dict]]]] = defaultdict(list)
    for obj, gid, part in strong_parts:
        by_obj[obj].append((gid, part))
    n_attach = 0
    for obj, gid, part in weak_parts:
        cands = by_obj.get(obj) or []
        best, best_gap = None, 1e9
        for sgid, spart in cands:
            g = min(_hours(a["published_at"], b["published_at"])
                    for a in part for b in spart)
            # 挂靠也要过一致性：客体相同只说明在讲同一个东西。不加这道闸时
            # 《Google Search 推出 AI Mode 新功能》会把《AI Overviews 占比升至43%》
            # 和《Reddit CEO 质疑 AI Overviews》一起吸进来——三件不同的事。
            sims = [cos_w(a["sm"], b["sm"]) for a in part for b in spart]
            if not sims or sum(sims) / len(sims) < _WEAK_COHERENCE:
                continue
            if g < best_gap:
                best, best_gap = sgid, g
        if best is not None and best_gap <= 48:
            for d in part:
                comp[d["id"]] = best
            n_attach += len(part)

    n_sum = _merge_by_summary(docs, comp, meta)
    n_dup = _merge_near_duplicate_titles(docs, comp)

    if verbose:
        print(f"   键 {len(buckets)} 个 · 强键并 {n_strong} 篇 · 弱键并 {n_weak} 篇"
              f" · 弱组挂靠 {n_attach} 篇 · 摘要近重复并 {n_sum} 篇"
              f" · 标题近重复并 {n_dup} 篇")
    return comp


def _merge_near_duplicate_titles(docs: list[dict], comp: dict[int, int]) -> int:
    """标题归一化后几乎一模一样的，一定是同一件事。

    这是最保守的一条合并判据，之所以到现在才用得上：`fingerprint_text` 原先
    直接拿原始标题做 shingle，插一个空格就让之后每个 3-gram 全部错位——
    《AI大厂，打起了“Token奶茶大战”》和它多一个空格的版本汉明距是 16，
    远在近重复阈值之外。归一化（NFKC + 去空白 + 小写 + 去标点）修好之后是 0。

    汉明距 ≤6 是很紧的一条线，配 72 小时窗口；两两配对不做传递，
    每篇只认最像的那一篇。
    """
    from dedupe import hamming, simhash, normalize_for_hash
    sz = Counter(comp.values())
    singles = [d for d in docs if sz[comp[d["id"]]] == 1]
    if len(singles) < 2:
        return 0
    sh = {d["id"]: simhash(normalize_for_hash(d["title"])) for d in singles}
    pairs = []
    for i in range(len(singles)):
        for j in range(i + 1, len(singles)):
            a, b = singles[i], singles[j]
            if _hours(a["published_at"], b["published_at"]) > 72:
                continue
            h = hamming(sh[a["id"]], sh[b["id"]])
            if h <= 6:
                pairs.append((h, a["id"], b["id"]))
    pairs.sort()
    taken: set[int] = set()
    moved = 0
    for _h, a, b in pairs:
        if a in taken or b in taken:
            continue
        comp[b] = comp[a]
        taken.update((a, b))
        moved += 2
    return moved


# ---------------------------------------------------------------------------
# 第三级：摘要近重复
# ---------------------------------------------------------------------------

def _is_newsflash(d: dict) -> bool:
    """快讯型条目：摘要即全文，句式是模板。判据与 collect.py 跳过抓正文的一致。"""
    u = (d.get("url") or "").lower()
    return "/newsflashes/" in u or "/bulletindetail/" in u


def _is_roundup(d: dict) -> bool:
    """汇总体：早报、日报、周刊、[AINews] 这类。

    它们是**事件的容器**，不是事件本身。两期不同的日报摘要当然像——都是
    "今日 AI 要闻若干条"——但它们讲的根本不是同一件事。实测把
    《[AINews] AI is eating Finance》和《[AINews] Fearing RSI》并成了一件事，
    两期 BestBlogs 早报也被并到一起。词表用 lexicon 里现成的那份，不另起一套。
    """
    from config import lexicon
    t = (d.get("title") or "").lower()
    return any(w.lower() in t for w in
               (*lexicon.GENRE_ROUNDUP_TITLE, *lexicon.GENRE_ROUNDUP_WEEK))


def _merge_by_summary(docs: list[dict], comp: dict[int, int], meta: dict) -> int:
    """标题各说各话、但摘要几乎是同一段的，并成一件事。

    为什么要有这一级：实体键管不到"换个说法讲同一件事"。实测这两条讲的是
    同一份联署声明，却一个实体都不共享——
        《AI 实验室呼吁放缓，但 Amazon 和 SpaceX 仍在加速》
        《Sam Altman 呼吁放缓 AI 开发，Anthropic 也加入支持》
    它们的 raw_summary 余弦是 **1.00**（本来就是同一段摘要）。

    阈值是量出来的：先拿"已被强键判成同事件"的对当正例、随机单篇对当负例，
    负例分布的 99.9 分位是 0.352，所以安全线取 0.40（比它更严）。

    两条判据取其一，不是单看相似度：
      cos ≥ 0.60                       —— 摘要基本是同一段
      cos ≥ 0.40 且共享 ≥1 个具名主体   —— 相似且说的是同一批人/公司/产品

    只有相似度这一条会误并 A 股行情快讯：《创业板指涨超3%》《恒指开盘涨0.31%》
    《交大昂立实施其他风险警示》这类稿子句式高度模板化，摘要天然相似，
    但它们是彼此无关的三件事。加"共享主体"这一条正是拦它们的。

    **完全连接**：两组要合并，组间每一对都得过阈值，且单组不超过 8 篇。
    单链只要一条边就并——那正是第一版串出 365 篇巨簇的原因。
    """
    sz = Counter(comp.values())
    # 快讯不参与这一级。36氪 `/newsflashes/` 是模板生成的行情条目
    # （指数名 + 百分比 + 一句套话），摘要之间天然高度相似，量的是模板重合
    # 而不是事件相同：实测把《恒指午间休盘跌0.49%》和《A股三大指数午间休盘集体上涨》
    # 判成一件事（余弦 0.55），《交大昂立风险警示》和《爱丽家居停牌核查》也被判成
    # 一件事（0.47）。4 组误并的 URL 全是 `/newsflashes/`。
    # 按 URL 排除而不是按 lane 排除：真正的原因是"这类稿子摘要即全文、句式是模板"，
    # 不是"商业新闻不能合并"——collect.py 里也是按同一个判据跳过抓正文的。
    singles = [d for d in docs
               if sz[comp[d["id"]]] == 1
               and not _is_newsflash(d) and not _is_roundup(d)]
    if len(singles) < 2:
        return 0

    n = len(docs)
    df: Counter = Counter()
    for d in docs:
        df.update(set(d["sm"]))
    idf = {t: math.log(n / (1 + k)) + 1.0 for t, k in df.items()}

    def cos(a: Counter, b: Counter) -> float:
        ks = set(a) & set(b)
        if not ks:
            return 0.0
        num = sum(a[t] * b[t] * idf.get(t, 1.0) ** 2 for t in ks)
        na = math.sqrt(sum((v * idf.get(t, 1.0)) ** 2 for t, v in a.items()))
        nb = math.sqrt(sum((v * idf.get(t, 1.0)) ** 2 for t, v in b.items()))
        return num / (na * nb) if na and nb else 0.0

    # 倒排限候选对：只看摘要里 idf 最高的十几个词，不做 O(n²)
    inv: dict[str, list[int]] = defaultdict(list)
    for d in singles:
        for t in sorted(d["sm"], key=lambda t: -idf.get(t, 0.0))[:12]:
            inv[t].append(d["id"])
    idx = {d["id"]: d for d in singles}
    cand: set[tuple[int, int]] = set()
    for ids in inv.values():
        if len(ids) > 300:
            continue
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                cand.add((ids[i], ids[j]) if ids[i] < ids[j] else (ids[j], ids[i]))

    scored: list[tuple[float, int, int]] = []
    for a, b in cand:
        da, db_ = idx[a], idx[b]
        if _hours(da["published_at"], db_["published_at"]) > 72:
            continue                    # 与强键的时间窗一致，不另立一套
        v = cos(da["sm"], db_["sm"])
        if v < _SUM_LOW:
            continue
        if v < _SUM_HIGH and not (da["named"] & db_["named"]):
            continue
        scored.append((v, a, b))
    scored.sort(reverse=True)
    sim = {(a, b): v for v, a, b in scored}

    grp: dict[int, int] = {}
    members: dict[int, list[int]] = {}

    def ok(xs: list[int], ys: list[int]) -> bool:
        if len(xs) + len(ys) > 8:
            return False
        return all(sim.get((x, y) if x < y else (y, x), 0.0) >= _SUM_LOW
                   for x in xs for y in ys)

    for v, a, b in scored:
        ga, gb = grp.get(a), grp.get(b)
        if ga is None and gb is None:
            grp[a] = grp[b] = a
            members[a] = [a, b]
        elif ga is not None and gb is None:
            if ok(members[ga], [b]):
                grp[b] = ga
                members[ga].append(b)
        elif ga is None and gb is not None:
            if ok(members[gb], [a]):
                grp[a] = gb
                members[gb].append(a)
        elif ga != gb and ok(members[ga], members[gb]):
            for m in members[gb]:
                grp[m] = ga
            members[ga] += members[gb]
            del members[gb]

    moved = 0
    for g, ms in members.items():
        root = min(ms)
        for m in ms:
            comp[m] = root
            moved += 1

    # 单篇也可以挂到**已有的多篇事件**上：一篇讲同一件事的稿子，只是标题里
    # 没有能成键的实体。同样要求完全连接——与该事件每一个成员都过阈值，
    # 只跟其中一个像不算数。
    grouped: dict[int, list[dict]] = defaultdict(list)
    for d in docs:
        grouped[comp[d["id"]]].append(d)
    multi = {g: ms for g, ms in grouped.items() if len(ms) > 1}
    loose = [d for d in docs
             if len(grouped[comp[d["id"]]]) == 1 and d["sm"]
             and not _is_newsflash(d) and not _is_roundup(d)]
    for d in loose:
        best, best_v = None, 0.0
        for g, ms in multi.items():
            if any(_hours(d["published_at"], m["published_at"]) > 72 for m in ms):
                continue
            vs = [cos(d["sm"], m["sm"]) for m in ms if m["sm"]]
            if not vs:
                continue
            # 单篇挂到已有事件上用**平均连接**，不是完全连接。
            # 完全连接要求跟每一个成员都够像，而组越大越不可能——一个 50 篇的
            # 事件永远吸不进任何东西，这不是严格，是失效。组与组之间的合并
            # 仍然走完全连接（那里才是连锁风险的来源）；单篇挂靠只挂到唯一
            # 一个最像的组，不会把两个组连起来。
            avg = sum(vs) / len(vs)
            if avg < _SUM_LOW:
                continue
            if avg < _SUM_HIGH and not any(d["named"] & m["named"] for m in ms):
                continue
            if avg > best_v:
                best, best_v = g, avg
        if best is not None:
            comp[d["id"]] = best
            multi[best].append(d)
            moved += 1
    return moved


# ---------------------------------------------------------------------------
# §10 语义合并
# ---------------------------------------------------------------------------

_X_HANDLE = re.compile(r"https?://(?:www\.)?(?:x|twitter)\.com/([^/]+)/", re.I)


def source_identity(doc: dict) -> str:
    """这条内容真正的出处，用来数「几家在讲」。

    按 URL 域名，不按 source_key —— aihot 是聚合器，它下面挂着几十个上游。
    x.com 再细到 @handle：三天 415 条都来自 x.com，只按域名算的话
    41 个不同账号会被压成 1 家，反过来不细分则 1 个账号刷 19 条会冒充 19 家。
    """
    url = doc.get("url") or ""
    m = _X_HANDLE.match(url)
    if m:
        return f"x.com/@{m.group(1).lower()}"
    m = re.match(r"https?://([^/]+)", url)
    if not m:
        return doc.get("source_key") or "?"
    host = m.group(1).lower()
    if host.startswith("www."):
        host = host[4:]
    return host


def pick_lead(members: list[dict]) -> dict:
    """代表作：有正文 > 信源层级 > 篇幅 > 首发早。

    刻意不选分最高的——分高常常只是因为标题党，而代表作要拿去抓摘抄。
    """
    order = {"S": 0, "A": 1, "B": 2, "C": 3}
    return sorted(members, key=lambda d: (
        0 if d["has_body"] else 1,
        order.get(d["tier"], 9),
        -(d["words"] or 0),
        d["published_at"]))[0]


def merge(conn, docs: list[dict], comp: dict[int, int], meta: dict,
          *, verbose: bool = False) -> dict:
    groups: dict[int, list[dict]] = defaultdict(list)
    for d in docs:
        groups[comp[d["id"]]].append(d)

    conn.execute("DELETE FROM story_events")
    # related 也要按窗口清掉再重写。它原先只 INSERT OR IGNORE、从不删，
    # 反复重跑之后累积到 2943 行（真实关系只有 654 条），里面混着历次
    # 试验版本留下的错误配对。story_events 每轮重建，related 不跟着重建
    # 就会和它对不上账。
    ids = [d["id"] for d in docs]
    for i in range(0, len(ids), 400):
        chunk = ids[i:i + 400]
        q = ",".join("?" * len(chunk))
        conn.execute(f"DELETE FROM related WHERE article_id IN ({q}) "
                     f"OR other_id IN ({q})", chunk + chunk)
    n_multi = n_suppressed = 0
    for root, members in groups.items():
        members.sort(key=lambda d: d["published_at"])
        lead = pick_lead(members)
        # 事件键取成员里出现最多的那个三元组。取代表作的会飘：代表作是按
        # 有没有正文挑的，它碰巧只写了「通义千问」，整个事件就被命名成
        # alibaba|ship|qwen，而不是 alibaba|ship|qwen3.8-max。
        votes = Counter(d["triple"] for d in members if d.get("triple"))
        t = votes.most_common(1)[0][0] if votes else None
        key = ("s:" + "|".join(t)) if t else f"w:{root}"
        # 同一个三元组可能在不同分量里出现（时间跨度太大），键要能区分
        if t and conn.execute("SELECT 1 FROM story_events WHERE key=?",
                              (key,)).fetchone():
            key = f"{key}#{root}"
        srcs = {source_identity(d) for d in members}
        conn.execute(
            """INSERT OR REPLACE INTO story_events
               (key, lead_article_id, title, member_ids, n_articles, n_sources,
                n_tier_s, tier, first_seen, last_seen, updated)
               VALUES (?,?,?,?,?,?,?,?,?,?,datetime('now'))""",
            (key, lead["id"], lead["title"],
             json.dumps([d["id"] for d in members]), len(members), len(srcs),
             sum(1 for d in members if d["tier"] == "S"),
             "strong" if t else "weak",
             members[0]["published_at"], members[-1]["published_at"]))
        for d in members:
            conn.execute("UPDATE articles SET event_key=? WHERE id=?",
                         (key, d["id"]))
        if len(members) > 1:
            n_multi += 1
            for d in members:
                if d["id"] == lead["id"]:
                    continue
                conn.execute(
                    "INSERT OR IGNORE INTO related(article_id, other_id, reason) "
                    "VALUES (?,?,?)",
                    (lead["id"], d["id"], f"同一事件 {key}"))
                n_suppressed += 1
    conn.commit()
    return dict(events=len(groups), multi=n_multi, suppressed=n_suppressed)


def run(conn, *, days: int = 7, verbose: bool = False) -> dict:
    docs, meta = _load(conn, days)
    if not docs:
        return dict(docs=0, events=0, multi=0, suppressed=0)
    comp = cluster(docs, meta, verbose=verbose)
    st = merge(conn, docs, comp, meta, verbose=verbose)
    st["docs"] = len(docs)
    sizes = Counter(Counter(comp.values()).values())
    st["singleton_ratio"] = sizes.get(1, 0) / max(1, st["events"])
    return st


# ---------------------------------------------------------------------------
# 验收
# ---------------------------------------------------------------------------

def check(conn, *, days: int = 7) -> int:
    ok = True

    # (a) Qwen3.8-Max 发布这一件事必须收进一个事件。
    #     成员是从库里现查的，不是把 19 个 id 抄进考卷——把答案写死在测试里，
    #     这条检查就永远绿，也就永远不会告诉你聚类坏了。
    # 判据是"这一次发布"，不是"所有提到 Qwen3.8-Max 的稿子"。
    # 《Qwen3.8-Max 登顶前端代码榜》《用 GLSL 复现黑洞》确实是另外的事，
    # 把它们也算进来就成了"所有同名文章必须并成一件"，那是错的标准。
    # 所以按动作类筛：动作是 ship 的才算这次发布。成员现查，不写死 id——
    # 把答案抄进考卷，这条检查就永远绿，也就永远不会告诉你聚类坏了。
    docs, meta = _load(conn, 30)
    by_id = {d["id"]: d for d in docs}
    rows, other = [], []
    for r in conn.execute(
            "SELECT id, title, event_key FROM articles "
            "WHERE published_at >= datetime('now','-30 day') "
            "  AND REPLACE(REPLACE(LOWER(title),' ',''),'-','') LIKE '%qwen3.8max%'"):
        if action_of(r[1] or "")[0] != "ship":
            continue
        d = by_id.get(r[0])
        t = triple(d["keyed"], d["title"], meta) if d else None
        # 事件的身份是「阿里让 Qwen3.8-Max 面世」。主体不是阿里的稿子讲的是
        # 别人的事：《OpenCode Go 上线 Qwen3.8 Max》是 OpenCode 加了支持，
        # 《BestBlogs 早报》是汇总。把它们也要求并进来，等于要求"凡是提到这个
        # 型号的都算同一件事"——那个标准本身是错的，照它做只会逼出过度合并。
        if t and t[0] == "alibaba":
            rows.append(tuple(r))
        else:
            other.append((r[1], t[0] if t else "?"))
    keys = Counter(r[2] for r in rows)
    top_key, top_n = keys.most_common(1)[0] if keys else (None, 0)
    print(f"(a) Qwen3.8-Max 相关 {len(rows)} 篇 · 落在 {len(keys)} 个事件键")
    print(f"    最大的一个 {top_key} 收了 {top_n} 篇")
    if len(rows) < 10:
        print("    ❌ 样本不足 10 篇，用例失效（语料变了？）")
        ok = False
    elif top_n < len(rows):
        for k, n in keys.most_common():
            if k != top_key:
                for i, t, kk in rows:
                    if kk == k:
                        print(f"       落单: [{k}] {t[:46]}")
        print(f"    ❌ 还有 {len(rows) - top_n} 篇没并进来")
        ok = False
    else:
        print("    ✅ 全部落在同一个事件键")
    for t, subj in other:
        print(f"    · 另有主体为「{subj}」的 {t[:40]} —— 是别人的事，不该并进来")

    # (b) 单篇簇占比
    tot = conn.execute(
        "SELECT COUNT(*) FROM story_events").fetchone()[0]
    single = conn.execute(
        "SELECT COUNT(*) FROM story_events WHERE n_articles=1").fetchone()[0]
    ratio = single / tot if tot else 1.0
    print(f"(b) 事件 {tot} 个，其中单篇 {single} 个 = {ratio:.1%}（门槛 <85%，"
          f"改造前 99.7%）")
    if ratio >= 0.85:
        print("    ❌ 基本没合并起来")
        ok = False
    else:
        print("    ✅")

    # (c) 独立信源数不许灌水：声称的 n_sources 必须等于成员真实域名数
    bad = 0
    for key, n, mem in conn.execute(
            "SELECT key, n_sources, member_ids FROM story_events "
            "WHERE n_articles > 1"):
        ids = json.loads(mem)
        q = ",".join("?" * len(ids))
        docs = [dict(url=r[0], source_key=r[1]) for r in conn.execute(
            f"SELECT url_canonical, source_key FROM articles WHERE id IN ({q})", ids)]
        real = len({source_identity(d) for d in docs})
        if real != n:
            bad += 1
            print(f"    ❌ {key} 声称 {n} 家，实际 {real} 家")
    print(f"(c) 多篇事件的独立信源数核对：不一致 {bad} 个")
    ok = ok and bad == 0
    if bad == 0:
        print("    ✅")

    print("\n✅ 通过" if ok else "\n❌ 未通过")
    return 0 if ok else 1


def explain(conn, key: str) -> int:
    r = conn.execute("SELECT * FROM story_events WHERE key=?", (key,)).fetchone()
    if r is None:
        print("没有这个事件")
        return 1
    print(f"{r['key']}  ({r['tier']})")
    print(f"  代表作 #{r['lead_article_id']}  {r['title']}")
    print(f"  {r['n_articles']} 篇 · {r['n_sources']} 个独立信源 · "
          f"{r['first_seen']} → {r['last_seen']}")
    for aid in json.loads(r["member_ids"]):
        a = conn.execute("SELECT title, source, url_canonical FROM articles "
                         "WHERE id=?", (aid,)).fetchone()
        mark = "★" if aid == r["lead_article_id"] else " "
        print(f"   {mark} [{source_identity(dict(url=a['url_canonical'] or ''))}] "
              f"{(a['title'] or '')[:52]}")
    return 0


def top(conn, limit: int = 20) -> int:
    print(f"{'篇':>3} {'源':>3}  事件")
    for r in conn.execute(
            "SELECT * FROM story_events ORDER BY n_sources DESC, n_articles DESC "
            "LIMIT ?", (limit,)):
        print(f"{r['n_articles']:>3} {r['n_sources']:>3}  {(r['title'] or '')[:56]}")
        print(f"          {r['key']}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 事件聚类与合并")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--explain")
    ap.add_argument("--top", action="store_true")
    ap.add_argument("--days", type=int, default=7)
    ap.add_argument("--limit", type=int, default=20)
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)
    try:
        if a.check:
            return check(conn, days=a.days)
        if a.explain:
            return explain(conn, a.explain)
        if a.top:
            return top(conn, a.limit)
        if a.run:
            s = run(conn, days=a.days, verbose=True)
            print(f"✅ {s['docs']} 篇 -> {s['events']} 个事件"
                  f"（多篇事件 {s['multi']} 个，压下复述 {s['suppressed']} 篇，"
                  f"单篇占比 {s['singleton_ratio']:.1%}）")
            return 0
        ap.print_help()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
