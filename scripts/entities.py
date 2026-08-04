# -*- coding: utf-8 -*-
"""实体提取 —— docs/PIPELINE-V2.md §7。

三层，从确定到不确定：

  层 1 词典   config/gazetteer.py 的 534 条种子。拉丁走 norm_key 抹平分隔符，
              中文走最长优先的子串匹配。这一层负责准确率。
  层 2 模式   正则挖新候选（版本号型号、中文机构后缀、述谓词反推人名、书名号）。
              挖出来的只是**候选**，不直接算实体——这一层负责召回。
  层 3 自举   候选要 df≥3 且在标题里出现过至少一次才转正。
              这条门槛是防「Nano Banana 2 Lite」被切成 Nano / Banana 的唯一手段。

准确率优先于召回（≥0.90 vs ≥0.75）：错实体会在聚类里把两件不相干的事焊在一起，
漏实体只是少一条边。宁可漏。

命令：
    python scripts/entities.py --build          # 种子词典写入 entities 表
    python scripts/entities.py --run            # 全库抽取，写 article_entities
    python scripts/entities.py --mine           # 层 2+3：挖新候选并转正
    python scripts/entities.py --explain <id>
    python scripts/entities.py --eval           # 对照 data/eval_entities.json
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict

import _bootstrap  # noqa: F401

import db
from config import gazetteer as gz

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EVAL_PATH = os.path.join(ROOT, "data", "eval_entities.json")

# 拉丁词切分：保留词内的 . 和 -，因为 `llama.cpp` / `GPT-5.6` 靠它们成词
_WORD = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[.\-][A-Za-z0-9]+)*")
# 词典匹配专用：额外收纯数字词。别名 `Opus 5` 归一成 `opus5`，而文本里的
# "5" 若不算一个词，`Opus 5` 就只能拼出 `opus`，永远够不着那条别名——
# Sonnet 5 / GPT 5.6 / Qwen 3.8 Max 全栽在这里。
_WORD_NUM = re.compile(r"[A-Za-z][A-Za-z0-9]*(?:[.\-][A-Za-z0-9]+)*"
                       r"|\d+(?:\.\d+)*")
# 后续词允许数字开头（[A-Z0-9]）：`Qwen 3.8 Max`、`Opus 5`、`Neutrino-1 8B`
# 的版本号是独立一段，只认大写开头的话跨度会在 `Qwen` 就断掉，
# 于是 Qwen3.8-Max 永远匹配不上，只剩一个泛泛的 qwen。
_CAP_SPAN = re.compile(r"[A-Z][A-Za-z0-9]*(?:[.\-][A-Za-z0-9]+)*"
                       r"(?:\s+[A-Z0-9][A-Za-z0-9]*(?:[.\-][A-Za-z0-9]+)*){0,2}")


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------

class Index:
    """词典索引。构建一次，全库复用。"""

    def __init__(self, rows: list[dict]):
        self.meta: dict[str, dict] = {}
        self.latin: dict[str, str] = {}        # norm_key -> eid
        self.latin_multi: set[str] = set()     # 多词别名的 norm_key
        self.bare_caps: set[str] = set()       # 单词别名，要求文本里首字母大写
        cjk_pairs: list[tuple[str, str]] = []

        for r in rows:
            eid = r["id"]
            self.meta[eid] = r
            for key in r.get("latin", ()):
                if key in self.latin and self.latin[key] != eid:
                    continue                    # 先到先得，冲突在 --build 时已报过
                self.latin[key] = eid
            for surf in r.get("cjk", ()):
                cjk_pairs.append((surf, eid))

        # 单词/多词的区分：多词别名（原串含分隔符）可以完全不看大小写；
        # 单词别名必须在文本里首字母大写，否则 `scale`/`figure`/`block`
        # 这种普通英文词会把整篇文章挂到公司实体上。
        for r in rows:
            for raw in r.get("latin_raw", ()):
                k = gz.norm_key(raw)
                if re.search(r"[\s\-.]", raw.strip()):
                    self.latin_multi.add(k)
        for k in self.latin:
            if k not in self.latin_multi:
                self.bare_caps.add(k)

        # 中文最长优先：正则 alternation 从左到右取第一个匹配，
        # 所以必须按长度降序排，否则 `阿里云` 会先被 `阿里` 吃掉。
        cjk_pairs.sort(key=lambda p: -len(p[0]))
        self.cjk_map = dict(cjk_pairs)
        self.cjk_re = (re.compile("|".join(re.escape(s) for s, _ in cjk_pairs))
                       if cjk_pairs else None)

    def kind(self, eid: str) -> str:
        return (self.meta.get(eid) or {}).get("kind", "")

    def display(self, eid: str) -> str:
        return (self.meta.get(eid) or {}).get("display", eid)


def load_index(conn) -> Index:
    rows = []
    for r in conn.execute("SELECT * FROM entities"):
        rows.append(dict(id=r["id"], display=r["display"], kind=r["kind"],
                         parent=r["parent"],
                         latin=json.loads(r["latin"] or "[]"),
                         cjk=json.loads(r["cjk"] or "[]"),
                         latin_raw=json.loads(r["latin_raw"] or "[]")))
    return Index(rows)


# ---------------------------------------------------------------------------
# 层 1：词典匹配
# ---------------------------------------------------------------------------

def match_dict(text: str, idx: Index) -> list[tuple[str, str, int]]:
    """返回 [(entity_id, 命中的原文表面串, 偏移)]，同一实体可多次命中。"""
    if not text:
        return []
    out: list[tuple[str, str, int]] = []

    # --- 拉丁：先按大写连写块切候选，块内再做 1..3 词的最长优先匹配 ---
    for span in _CAP_SPAN.finditer(text):
        words = [(m.group(0), m.start()) for m in _WORD_NUM.finditer(span.group(0))]
        i = 0
        while i < len(words):
            hit = None
            for j in range(min(i + 3, len(words)), i, -1):
                joined = "".join(w for w, _ in words[i:j])
                key = gz.norm_key(joined)
                eid = idx.latin.get(key)
                if not eid and j - i == 1 and re.search(r"[.\-]", words[i][0]):
                    # `DeepSeek-V4-Flash-High` 整串不认识，逐段砍尾巴再试：
                    # 认出 DeepSeek-V4-Flash，剩下的 -High 是版本后缀不是新实体。
                    segs = re.split(r"[.\-]", words[i][0])
                    for k in range(len(segs) - 1, 1, -1):
                        # 砍掉的必须是文字后缀（-High / -Pro / -Flash），不能是数字。
                        # 否则 GPT-5.5 会被砍成 GPT-5 —— 那是另一个模型。
                        if any(seg.isdigit() for seg in segs[k:]):
                            continue
                        eid = idx.latin.get(gz.norm_key("".join(segs[:k])))
                        if eid:
                            break
                if not eid:
                    continue
                if (j - i == 1 and key in idx.bare_caps
                        and not words[i][0][0].isupper()):
                    continue
                hit = (eid, j, key)
                break
            if hit:
                eid, j, _ = hit
                surface = span.group(0)[words[i][1]:
                                        words[j - 1][1] + len(words[j - 1][0])]
                out.append((eid, surface, span.start() + words[i][1]))
                i = j
            else:
                i += 1

    # --- 拉丁补漏：天生小写的别名（vllm / swyx / v0 / llama.cpp）不在大写块里 ---
    for m in _WORD.finditer(text):
        w = m.group(0)
        if w[0].isupper():
            continue                       # 大写的上面已经扫过
        key = gz.norm_key(w)
        eid = idx.latin.get(key)
        if eid and key not in idx.bare_caps:
            out.append((eid, w, m.start()))

    # --- 中文：最长优先子串 ---
    if idx.cjk_re is not None:
        low = text.lower()
        for m in idx.cjk_re.finditer(low):
            eid = idx.cjk_map.get(m.group(0))
            if eid:
                out.append((eid, text[m.start():m.end()], m.start()))

    return out


_MONTHS = ("january february march april may june july august september "
           "october november december jan feb mar apr jun jul aug sep oct "
           "nov dec").split()
_LEADING_STOP = frozenset("in by at on of to with from for and or the a an "
                          "is are was were be been has have had".split())


def name_like(surface: str, cjk_doc: bool) -> bool:
    """这个表面串长得像专名吗？——候选层唯一的闸门，所有路径都必须过它。

    先硬毙，再放行。顺序反了就会漏判：`X90` 带数字，`Day 0` 有两个词，
    在"带数字就放行""中文里多词就放行"这些宽松分支下全都能溜进来。

    硬毙（永远不是专名）
      纯数字 / 无字母        `365`（Microsoft 365 被词典吃掉后剩下的尾巴）、`2026`
      字母部分整个是通用词   `Day 0`、`Vol.06`、`Agent Skill`
      虚词开头               `in 2026`、`by 20`
      月份日期               `July 27`、`MCP 2026-07-28`
      规格码                 `X90`、`A25Q5`
      中文里的短全大写缩写   DPO / KL / GLSL —— 是技术词不是专名

    放行（有"人造名字"的形状证据）
      带数字        Qwen3.8-Max / Olmo 3 / LFM2.5-Encoder-230M
      内部大写      MacBook / StatePlay / TurboVLA / SQLite
      连字符点号    C-Kermit / llama.cpp / Leader.skill
      中文文档里的拉丁串   tldraw / casefold / Decagon —— 中文标题里夹一串
                    拉丁字母，基本只有专名一种可能
    """
    s = surface.strip()
    if gz.is_cjk(s):
        return 2 <= len(s) <= 10 and s not in gz.BLOCK_CJK

    words = [w for w in s.split() if w]
    if not words or len(gz.norm_key(s)) < 3:
        return False
    low = [w.lower() for w in words]
    alpha = "".join(re.findall(r"[A-Za-z]+", s)).lower()

    if not alpha:                                   # 纯数字残渣
        return False
    if alpha in gz.BLOCK or all(w in gz.BLOCK for w in low):
        return False
    if low[0] in _LEADING_STOP:
        return False
    if any(w.strip(".,") in _MONTHS for w in low):
        return False
    if re.fullmatch(r"\d{4}(-\d{2}){0,2}", s):       # 光秃秃的年份/日期
        return False
    if len(s) <= 6 and re.fullmatch(r"[A-Za-z]\d+[A-Za-z]?\d*", s):
        return False

    if re.search(r"\d", s):
        return True
    if re.search(r"[a-z][A-Z]", s):
        return True
    # 分隔符两侧要有大写或数字才算型号：`C-Kermit`/`llama.cpp` 是，
    # `Forward-deployed`（大写-小写复合形容词）不是
    if re.search(r"[A-Za-z0-9][.\-](?:[A-Z0-9]|[a-z]{1,4})", s):
        return True
    if cjk_doc:
        if len(words) == 1 and s.isupper() and len(s) <= 4:
            return False
        return True
    return False


def extract(title: str, body: str, summary: str, idx: Index) -> dict[str, dict]:
    """一篇文章 -> {entity_id: {kind, hits, in_title, surface, offset}}。

    正文只看前 4000 字。文末的"推荐阅读""关注我们"里塞满公司名，
    照单全收会让每篇文章都挂上十几个不相干的实体。
    """
    agg: dict[str, dict] = {}
    for text, in_title in ((title or "", 1),
                           (summary or "", 0),
                           ((body or "")[:4000], 0)):
        taken: list[tuple[int, int]] = []
        for eid, surface, off in match_dict(text, idx):
            e = agg.setdefault(eid, dict(kind=idx.kind(eid), hits=0, in_title=0,
                                         surface=surface, offset=off))
            e["hits"] += 1
            taken.append((off, off + len(surface)))
            if in_title:
                e["in_title"] = 1
                e["surface"], e["offset"] = surface, off

        # 候选层：词典不认识、但长得像专名的串。**只挂在这篇文章上，不进词典**
        # ——转正要 df≥3 且在标题露过面（gazetteer 的死规矩），那条管的是词典。
        # 文档内挂载不写 entities 表，也不参与聚类强键，所以不会把不相干的事焊在一起。
        for surface, off in _candidate_spans(text, idx, taken):
            eid = gz.norm_key(surface) if not gz.is_cjk(surface) else surface
            if not eid or eid in agg or eid in idx.meta:
                continue
            e = agg.setdefault(eid, dict(kind="candidate", hits=0, in_title=0,
                                         surface=surface, offset=off))
            e["hits"] += 1
            if in_title:
                e["in_title"] = 1
    return agg


def _uncovered_runs(span: str, base: int,
                    taken: list[tuple[int, int]]) -> list[tuple[str, int]]:
    """跨度里没被词典认领的连续片段。"""
    marks = [False] * len(span)
    for x, y in taken:
        for i in range(max(0, x - base), min(len(span), y - base)):
            marks[i] = True
    runs, i = [], 0
    while i < len(span):
        if marks[i]:
            i += 1
            continue
        j = i
        while j < len(span) and not marks[j]:
            j += 1
        frag = span[i:j].strip()
        if frag:
            runs.append((frag, base + i + (len(span[i:j]) - len(span[i:j].lstrip()))))
        i = j
    return runs


def _candidate_spans(text: str, idx: Index,
                     taken: list[tuple[int, int]]) -> list[tuple[str, int]]:
    """词典没吃掉的、形状像专名的片段。

    两条铁律，都是被实测打出来的：

    1. **词典碰过的大写块，整块作废。**「Replit Design」里 Replit 已被词典认领，
       剩下的 Design 不许单独立户——否则每个已知实体后面都会拖一个假实体。
    2. **先看整跨度，再看单词；整跨度被否，它的单词也不许补位。**
       「Recursive Superintelligence」被拆成 Recursive + Superintelligence
       就是这条没做，一个真实体变成两个假实体。
    """
    if not text:
        return []
    cjk_doc = gz.is_cjk(text)
    out: list[tuple[str, int]] = []
    seen: set[str] = set()

    def touched(a: int, b: int) -> bool:
        return any(a < y and x < b for x, y in taken)

    covered: list[tuple[int, int]] = []
    for m in _CAP_SPAN.finditer(text):
        covered.append((m.start(), m.end()))
        # 铁律 1：把词典已认领的区间从跨度里挖掉，剩下的整段再判。
        # 「Replit Design」剩 Design（通用词，毙）；「Google MaxText」剩
        # MaxText（内部大写，留）。整块作废会连 MaxText 一起丢。
        for s_, a in _uncovered_runs(m.group(0), m.start(), taken):
            if s_.lower() in gz.BLOCK or s_ in seen:
                continue
            if name_like(s_, cjk_doc):
                seen.add(s_)
                out.append((s_, a))

    for m in gz.VERSIONED.finditer(text):
        s_ = m.group(0).strip()
        # `Vol.06 AI` 这种把后面的通用词也吞进来了，尾部虚词一律剪掉
        while s_ and s_.split()[-1].lower() in gz.BLOCK:
            s_ = " ".join(s_.split()[:-1])
        if not s_ or touched(m.start(), m.start() + len(s_)):
            continue
        if name_like(s_, cjk_doc) and s_ not in seen:
            seen.add(s_)
            out.append((s_, m.start()))

    if cjk_doc:
        for m in _WORD.finditer(text):
            a, b = m.start(), m.end()
            if any(x <= a and b <= y for x, y in covered):
                continue                   # 铁律 2：整跨度已经表过态
            s_ = m.group(0)
            if (s_.lower() not in gz.BLOCK and not touched(a, b)
                    and name_like(s_, True) and s_ not in seen):
                seen.add(s_)
                out.append((s_, a))

    # ORG_SUFFIX 与书名号不进候选层。实测这两条在 100 篇里合计贡献 6 个假实体、
    # 0 个真实体：前者会把「专注自研硬件与芯片」整段吞成公司名，后者认的是
    # 书名栏目名（《第一性思考》），不属于机构/产品/模型/人物任何一类。
    # 它们只留在 mine_candidates 里——那条路上还有 df≥3 且必须在标题露面两道闸。
    for m in gz.PERSON_PREDICATE.finditer(text):
        s_ = m.group(1)
        if s_ not in seen and s_ not in gz.BLOCK_CJK and not touched(
                m.start(), m.start() + len(s_)):
            seen.add(s_)
            out.append((s_, m.start()))

    # 同一片名字被两个正则各切一刀时留最长的：`LFM2.5-Encoder-230M` 会同时
    # 掉出 `LFM2.5-Encoder`，`K-EXAONE 2.0` 会掉出 `K-EXAONE`。
    out.sort(key=lambda p: (p[1], -len(p[0])))
    kept: list[tuple[str, int]] = []
    for surf, off in out:
        a, b = off, off + len(surf)
        if any(x <= a and b <= y for t, o in kept for x, y in ((o, o + len(t)),)):
            continue
        kept.append((surf, off))
    return kept


# ---------------------------------------------------------------------------
# 层 2：模式挖掘（只产候选，不产实体）
# ---------------------------------------------------------------------------

def mine_candidates(title: str, body: str, idx: Index) -> set[str]:
    """从一篇里挖出可能是实体、但词典还不认识的表面串。"""
    cands: set[str] = set()
    head = f"{title}\n{(body or '')[:1500]}"

    for m in gz.VERSIONED.finditer(head):
        s = m.group(0).strip()
        if len(s) >= 3 and re.search(r"\d", s):
            cands.add(s)
    for m in gz.ORG_SUFFIX.finditer(head):
        cands.add(m.group(1) + m.group(2))
    for m in gz.PERSON_PREDICATE.finditer(head):
        cands.add(m.group(1))
    for m in gz.QUOTED_NAME.finditer(head):
        cands.add(m.group(1).strip())
    for m in _CAP_SPAN.finditer(head):
        s = m.group(0).strip()
        if 2 <= len(s) <= 40:
            cands.add(s)

    out = set()
    for c in cands:
        low = c.lower()
        if low in gz.BLOCK or low in gz.BLOCK_CJK:
            continue
        if gz.is_cjk(c):
            if len(c) < 2 or len(c) > 12:
                continue
        else:
            k = gz.norm_key(c)
            if len(k) < 3 or k in gz.BLOCK or k in idx.latin:
                continue
            # 全是虚词拼起来的（"How To Use"）不要
            if all(w.lower() in gz.BLOCK for w in c.split()):
                continue
        out.add(c)
    return out


# ---------------------------------------------------------------------------
# 建表 / 落库
# ---------------------------------------------------------------------------

def build(conn, *, verbose: bool = False) -> int:
    """把种子词典写进 entities 表。已存在的实体只补别名，不覆盖 df。"""
    seeds = gz.seed_entities()
    raw = {}
    for eid, display, kind, parent, aliases in gz._rows():
        raw[eid] = [a.strip() for a in ([display] + aliases.split("|"))
                    if a.strip() and not gz.is_cjk(a)]
    n = 0
    for e in seeds:
        conn.execute(
            """INSERT INTO entities (id, display, kind, parent, latin, cjk,
                                     latin_raw, df, origin, first_seen, last_seen)
               VALUES (?,?,?,?,?,?,?,0,'seed',datetime('now'),datetime('now'))
               ON CONFLICT(id) DO UPDATE SET
                 display=excluded.display, kind=excluded.kind,
                 parent=excluded.parent, latin=excluded.latin,
                 cjk=excluded.cjk, latin_raw=excluded.latin_raw""",
            (e["id"], e["display"], e["kind"], e["parent"],
             json.dumps(e["latin"], ensure_ascii=False),
             json.dumps(e["cjk"], ensure_ascii=False),
             json.dumps(raw.get(e["id"], []), ensure_ascii=False)))
        n += 1
    # 词典里删掉的条目要跟着消失。只删 origin='seed' 的——mined 的是语料
    # 自己长出来的，不归词典管。不做这一步，删掉的 terra_model 会一直在库里
    # 继续制造假阳性，而你在词典里怎么找都找不到它。
    keep = tuple(e["id"] for e in seeds)
    q = ",".join("?" * len(keep))
    cur = conn.execute(f"DELETE FROM entities WHERE origin='seed' AND id NOT IN ({q})", keep)
    if verbose and cur.rowcount:
        print(f"   清理已下架的种子 {cur.rowcount} 条")
    conn.execute(f"DELETE FROM article_entities WHERE entity_id NOT IN "
                 f"(SELECT id FROM entities) AND entity_id IN ({q})", keep)
    conn.commit()
    if verbose:
        print(f"   种子实体 {n} 条")
    return n


def run(conn, *, days: int | None = None, limit: int | None = None,
        verbose: bool = False) -> dict:
    """全库（或近 N 天）抽取，写 article_entities 并更新 df。"""
    idx = load_index(conn)
    where = "1=1"
    args: list = []
    if days:
        where += " AND published_at >= datetime('now', ?)"
        args.append(f"-{days} days")
    sql = (f"SELECT id, title, raw_summary, body_text FROM articles "
           f"WHERE {where} ORDER BY id")
    if limit:
        sql += f" LIMIT {int(limit)}"

    rows = conn.execute(sql, args).fetchall()
    n_art = n_link = 0
    for r in rows:
        agg = extract(r["title"], r["body_text"] or "", r["raw_summary"] or "", idx)
        conn.execute("DELETE FROM article_entities WHERE article_id=?", (r["id"],))
        for eid, e in agg.items():
            conn.execute(
                "INSERT OR REPLACE INTO article_entities "
                "(article_id, entity_id, kind, hits, in_title, surface, offset) "
                "VALUES (?,?,?,?,?,?,?)",
                (r["id"], eid, e["kind"], e["hits"], e["in_title"],
                 e["surface"], e["offset"]))
            n_link += 1
        n_art += 1
        if verbose and n_art % 500 == 0:
            print(f"   ... {n_art}/{len(rows)}")
    conn.execute("""UPDATE entities SET df = COALESCE(
                      (SELECT COUNT(*) FROM article_entities
                        WHERE entity_id = entities.id), 0)""")
    conn.commit()
    hit = conn.execute("SELECT COUNT(DISTINCT article_id) FROM article_entities"
                       ).fetchone()[0]
    return dict(articles=n_art, links=n_link, with_entity=hit)


def promotable(surface: str) -> bool:
    """能不能进词典？——比"能不能挂在这篇文章上"严得多。

    文档内挂载错了只影响一篇；进了词典就是一条永久的边，所有提到它的文章
    从此互相连通。实测放开这道闸的后果：一轮挖矿转正了 225 条，里面有
    `Phone`(df=82)、`Here`(df=35)、`China`、`Now`、`Over`、`人工智能`、
    `聊天机器人` —— 每一条都会把上百篇不相干的文章焊成一个簇。

    所以转正要**结构性证据**，光有词频不够（df 高恰恰说明它可能是通用词）：
      拉丁：带数字 / 内部大写 / 连字符点号 / 多词
      中文：必须带机构后缀（xx公司、xx实验室），裸词一律不认
    """
    s = surface.strip()
    if gz.is_cjk(s):
        return bool(re.fullmatch(gz.ORG_SUFFIX.pattern, s))
    if len(s.split()) >= 2:
        return True
    return bool(re.search(r"\d", s) or re.search(r"[a-z][A-Z]", s)
                or re.search(r"[A-Za-z0-9][.\-][A-Za-z0-9]", s))


def _version_stem(surface: str) -> str:
    """砍掉尾部版本号：`Seedance 2.5` -> `seedance`、`Grok 4.5` -> `grok`。"""
    s = re.sub(r"[\s\-.]*\d+(?:\.\d+)*\s*$", "", surface.strip())
    return gz.norm_key(s)


def mine(conn, *, days: int = 30, min_df: int = 3, verbose: bool = False) -> dict:
    """层 2+3：挖候选 -> 统计 df 与标题出现 -> 够格的转正。

    候选来源与运行时完全同一条路（extract 里 kind='candidate' 的那部分），
    两边用不同的抽法迟早对不上账。
    """
    idx = load_index(conn)
    rows = conn.execute(
        "SELECT id, title, raw_summary, body_text FROM articles "
        "WHERE published_at >= datetime('now', ?)", (f"-{days} days",)).fetchall()

    df: Counter = Counter()
    in_title: Counter = Counter()
    surf_of: dict[str, str] = {}
    for r in rows:
        agg = extract(r["title"], r["body_text"] or "", r["raw_summary"] or "", idx)
        for eid, e in agg.items():
            if e["kind"] != "candidate":
                continue
            df[eid] += 1
            surf_of.setdefault(eid, e["surface"])
            if e["in_title"]:
                in_title[eid] += 1

    promoted, rejected = [], 0
    for eid, n in df.items():
        surf = surf_of[eid]
        if n < min_df or in_title[eid] < 1:
            continue                       # 死规矩：df<3 或没在标题露过面，不转正
        if not name_like(surf, gz.is_cjk(surf)) or not promotable(surf):
            rejected += 1
            continue
        # `Seedance 2.5` 不该和 `Seedance` 分家——同一个产品拆成两个实体，
        # 聚类就再也认不出它们讲的是一回事
        stem = _version_stem(surf)
        if stem and (stem in idx.latin or stem == eid):
            rejected += 1
            continue
        if eid in idx.meta:
            continue
        kind = "org" if gz.is_cjk(surf) else "product"
        conn.execute(
            """INSERT OR IGNORE INTO entities
               (id, display, kind, parent, latin, cjk, latin_raw, df, origin,
                first_seen, last_seen)
               VALUES (?,?,?,NULL,?,?,?,?, 'mined', datetime('now'), datetime('now'))""",
            (eid, surf, kind,
             json.dumps([] if gz.is_cjk(surf) else [gz.norm_key(surf)], ensure_ascii=False),
             json.dumps([surf.lower()] if gz.is_cjk(surf) else [], ensure_ascii=False),
             json.dumps([] if gz.is_cjk(surf) else [surf], ensure_ascii=False), n))
        promoted.append((surf, n))
    conn.commit()
    if verbose:
        for s_, n in sorted(promoted, key=lambda p: -p[1])[:25]:
            print(f"   + {s_}  (df={n})")
    return dict(candidates=len(df), promoted=len(promoted), rejected=rejected)


# ---------------------------------------------------------------------------
# 评测
# ---------------------------------------------------------------------------

def evaluate(conn, path: str = EVAL_PATH) -> int:
    """对照人工标注样本算准确率与召回。

    标注文件里的 `gold` 是实体 id 列表，由人读标题写下，与抽取器输出无关——
    把抽取器的输出存成 gold 就是把答案抄进考卷，那样这个命令一文不值。
    """
    if not os.path.exists(path):
        print(f"❌ 找不到标注样本 {path}")
        return 2
    with open(path, encoding="utf-8") as f:
        data = json.load(f)
    samples = data["samples"]
    idx = load_index(conn)

    tp = fp = fn = 0
    errs: list[str] = []
    for s in samples:
        row = conn.execute(
            "SELECT title, raw_summary, body_text FROM articles WHERE id=?",
            (s["article_id"],)).fetchone()
        if row is None:
            print(f"❌ 样本 {s['article_id']} 已不在库里")
            return 2
        # 标注按标题标，就按标题评；tech 类不入评（标注范围里已声明排除，
        # 理由同 §9：技术词人人都提，聚类强键也不用它）
        got = {e for e in extract(row["title"], "", "", idx)
               if idx.kind(e) != "tech"}
        gold = set(s["gold"])
        tp += len(got & gold)
        fp += len(got - gold)
        fn += len(gold - got)
        if got != gold:
            errs.append("  [%s] %s\n      多: %s\n      漏: %s" % (
                s["article_id"], (row["title"] or "")[:52],
                sorted(got - gold) or "—", sorted(gold - got) or "—"))

    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    print(f"样本 {len(samples)} 篇 · 标注实体 {tp + fn} 个")
    print(f"准确率 = {prec:.4f}   (门槛 ≥0.90)")
    print(f"召回   = {rec:.4f}   (门槛 ≥0.75)")
    print(f"TP={tp} FP={fp} FN={fn}")
    if errs:
        print(f"\n不一致的 {len(errs)} 篇（前 20）:")
        for e in errs[:20]:
            print(e)
    ok = prec >= 0.90 and rec >= 0.75
    print("\n✅ 通过" if ok else "\n❌ 未达标")
    return 0 if ok else 1


def explain(conn, aid: int) -> int:
    idx = load_index(conn)
    r = conn.execute("SELECT title, raw_summary, body_text FROM articles WHERE id=?",
                     (aid,)).fetchone()
    if r is None:
        print("没有这篇")
        return 1
    print(f"标题: {r['title']}")
    agg = extract(r["title"], r["body_text"] or "", r["raw_summary"] or "", idx)
    for eid, e in sorted(agg.items(), key=lambda kv: -kv[1]["hits"]):
        flag = "标题" if e["in_title"] else "正文"
        print(f"  {eid:<26} {idx.kind(eid):<8} {flag} ×{e['hits']:<3} 「{e['surface']}」")
    print(f"\n候选（词典还不认识的）: {sorted(mine_candidates(r['title'], r['body_text'] or '', idx))[:12]}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 实体提取")
    ap.add_argument("--build", action="store_true")
    ap.add_argument("--run", action="store_true")
    ap.add_argument("--mine", action="store_true")
    ap.add_argument("--eval", action="store_true")
    ap.add_argument("--explain", type=int)
    ap.add_argument("--days", type=int)
    ap.add_argument("--limit", type=int)
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)
    try:
        if a.build:
            print(f"✅ 种子入库 {build(conn, verbose=True)} 条")
            return 0
        if a.mine:
            st = mine(conn, days=a.days or 30, verbose=True)
            print(f"✅ 候选 {st['candidates']} 个，转正 {st['promoted']} 个，"
                  f"形状不够挡下 {st['rejected']} 个")
            return 0
        if a.run:
            s = run(conn, days=a.days, limit=a.limit, verbose=a.verbose)
            print(f"✅ 抽取 {s['articles']} 篇，实体链接 {s['links']} 条，"
                  f"至少命中一个实体的 {s['with_entity']} 篇")
            return 0
        if a.eval:
            return evaluate(conn)
        if a.explain:
            return explain(conn, a.explain)
        ap.print_help()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
