# -*- coding: utf-8 -*-
"""Depth / quality engine — the technical core of PM Radar.

Design constraint set by the user: **word count must not be what decides depth.**
A 6000-word listicle is shallow; a 900-word Stratechery note can be deep. So
length enters only as a *confidence* multiplier, never as a positive score.

Six sub-metrics, each attacking a different failure mode of "长而空":

  info_density        zlib compression ratio. Padding and 车轱辘话 compress well;
                      dense prose does not. Length-independent by construction.
  lexical_richness    MATTR (moving-average type-token ratio). Plain TTR falls
                      as text grows, which would smuggle length back in through
                      the side door; a fixed 100-token window does not.
  argument_structure  (a) coverage of six *kinds* of logical connective — not
                      frequency, so hammering "然后" six times scores 1/6, and
                      (b) claim→evidence co-occurrence: does a claim sentence
                      have a number / citation / named case within ±2 sentences?
  conceptual_breadth  distinct entities × how many domain buckets they span.
                      Tech-only reads narrow; tech+business+org reads wide.
  thinking_depth      abstraction/mechanism vocabulary + inter-paragraph
                      semantic drift inside a healthy band. Near-zero drift is
                      an article restating one point; near-one is a scrapbook.
  expressive_novelty  share of low-document-frequency terms against our own
                      corpus. Catches 人云亦云 phrasing.

Everything is stdlib: zlib, re, math, collections. ~10-30 ms per article.

CLI:
    python scripts/textquality.py --compare <URL_A> <URL_B>
    python scripts/textquality.py --run           # score everything unscored
    python scripts/textquality.py --explain <article_id>
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import zlib
from collections import Counter

import _bootstrap  # noqa: F401

import db
from config import lexicon, settings

# ---------------------------------------------------------------------------
# tokenisation (mixed CJK / Latin — every source in this product is mixed)
# ---------------------------------------------------------------------------

_CJK = r"一-鿿㐀-䶿"
_CJK_RE = re.compile(f"[{_CJK}]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z][A-Za-z'’\-]*")
_NUM_RE = re.compile(r"\d[\d,.%]*")
_SENT_SPLIT_RE = re.compile(r"[。！？!?;；\n]+|(?<=[.!?])\s+")
_CLAUSE_RE = re.compile(r"[，,、；;：:—－(（]")
_PARA_SPLIT_RE = re.compile(r"\n\s*\n+|\r\n\s*\r\n+")


def tokens(text: str) -> list[str]:
    """CJK -> character bigrams, Latin -> lowercased words.

    Character bigrams are the standard segmenter-free representation for
    Chinese IR; they keep us dependency-free (no jieba) while still capturing
    multi-character terms well enough for TTR/IDF/cosine purposes.
    """
    if not text:
        return []
    out: list[str] = []
    for chunk in re.findall(f"[{_CJK}]+|[A-Za-z][A-Za-z'’\\-]*|\\d[\\d,.%]*", text):
        if _CJK_RE.match(chunk):
            if len(chunk) == 1:
                out.append(chunk)
            else:
                out.extend(chunk[i:i + 2] for i in range(len(chunk) - 1))
        else:
            low = chunk.lower()
            if low not in lexicon.STOPWORDS and len(low) > 1:
                out.append(low)
    return out


def content_tokens(text: str) -> list[str]:
    return [t for t in tokens(text) if t not in lexicon.STOPWORDS]


def sentences(text: str) -> list[str]:
    return [s.strip() for s in _SENT_SPLIT_RE.split(text or "") if len(s.strip()) > 1]


def paragraphs(text: str) -> list[str]:
    parts = [p.strip() for p in _PARA_SPLIT_RE.split(text or "") if p.strip()]
    if len(parts) < 3:
        # Some extractors join everything with single newlines.
        parts = [p.strip() for p in (text or "").split("\n") if len(p.strip()) > 60]
    return parts


def _clamp01(x: float) -> float:
    return 0.0 if x < 0 else (1.0 if x > 1 else x)


def _norm(x: float, lo: float, hi: float) -> float:
    if hi <= lo:
        return 0.0
    return _clamp01((x - lo) / (hi - lo))


# ---------------------------------------------------------------------------
# 1. information density  — zlib compression ratio
# ---------------------------------------------------------------------------

def info_density(text: str, params: dict) -> float:
    """Low compressibility == high information density.

    Deliberately measured on the raw text: repeated boilerplate, restated
    sentences and keyword stuffing all inflate compressibility regardless of
    how long the piece is.
    """
    if not text:
        return 0.0
    raw = text.encode("utf-8", "ignore")
    if len(raw) < 200:
        return 0.0
    ratio = len(zlib.compress(raw, 6)) / len(raw)
    good = params["compress_ratio_good"]   # dense
    bad = params["compress_ratio_bad"]     # padded
    # ratio near `good` -> 1.0 ; near `bad` -> 0.0
    return _clamp01((bad - ratio) / (bad - good))


# ---------------------------------------------------------------------------
# 2. lexical richness — MATTR
# ---------------------------------------------------------------------------

def lexical_richness(toks: list[str], window: int = 100) -> float:
    """Moving-average type-token ratio: mean TTR over sliding windows.

    Length-independent, which is the whole point — raw TTR decays with length
    and would reintroduce a length bias we were told to avoid.
    """
    n = len(toks)
    if n == 0:
        return 0.0
    if n <= window:
        ttr = len(set(toks)) / n
    else:
        counts = Counter(toks[:window])
        distinct = len(counts)
        total = distinct
        steps = 1
        for i in range(window, n):
            out_tok, in_tok = toks[i - window], toks[i]
            counts[out_tok] -= 1
            if counts[out_tok] == 0:
                del counts[out_tok]
                distinct -= 1
            if in_tok not in counts:
                distinct += 1
            counts[in_tok] += 1
            total += distinct
            steps += 1
        ttr = (total / steps) / window
    # Empirically 0.45 is padded prose and 0.85 is dense varied prose.
    return _norm(ttr, 0.40, 0.85)


# ---------------------------------------------------------------------------
# 3. argument structure — connective-kind coverage + claim/evidence pairing
# ---------------------------------------------------------------------------

_EVIDENCE_RES = [re.compile(p, re.I) for p in lexicon.EVIDENCE_PATTERNS]


def _bucket_coverage(low: str, n_tokens: int = 0) -> tuple[float, list[str]]:
    """六类连接词里，这篇**真正用上**了几类。

    原先写的是 `any(t in low for t in terms)` —— 全文出现过一次就算这一桶命中，
    不随长度归一。于是它测的其实是字数：5000 词的稿子几乎必然把六个桶都蹭到，
    600 词的紧凑论证只能碰到三个。实测 r(log 字数, 本维度) = **+0.60**，
    而本维度权重 0.22、桶覆盖在其中又占 0.45，等于总分里有约 0.10 是纯字数代理，
    是 r(log 字数, quality) 长期卡在 0.45 上下的最大单一来源。

    改成证据门槛随可用文本抬高 —— 这不是新发明，`conceptual_breadth` 早就这么做了，
    那里的注释写的是同一件事：拿 3 个词的标准去要求 400 词的短文，测的是它的长度
    而不是它的广度。改完 r(log 字数, quality) 从 +0.4461 降到 +0.2589，
    而「短而深 > 长而浅」这个关键反例照样成立（0.598 vs 0.152）。

    用 distinct 词数而不是出现次数：同一个「但是」重复二十遍不说明论证更充分，
    一个桶里能用出好几种不同的连接方式才说明。
    """
    need = 1 if n_tokens < 400 else (2 if n_tokens < 1200 else 3)
    hit = [name for name, terms in lexicon.CONNECTIVE_BUCKETS.items()
           if sum(1 for t in set(terms) if t in low) >= need]
    return len(hit) / len(lexicon.CONNECTIVE_BUCKETS), hit


_PRIOR_RATE = 0.40      # what an average article's support rate looks like
_PRIOR_WEIGHT = 3.0     # pseudo-observations backing that prior


def _claim_evidence_rate(sents: list[str]) -> tuple[float, int, float]:
    """Of the sentences that make a claim, how many have hard evidence nearby?

    This is what separates argument from assertion: "AI 会改变定价" alone scores
    nothing; the same claim next to "毛利从 70% 降到 45%" scores.

    Smoothed, because the raw ratio is badly behaved on small denominators — a
    36氪 news roundup contains exactly two claim sentences, both sitting next to
    funding figures, and scored a perfect 1.0 while an actual argued essay
    scored 0.33. The prior pulls low-evidence samples back toward average.

    Also returns claim *density*: an article that barely makes claims at all is
    reporting, not arguing, and should not collect an argument-structure score
    just because its handful of claims happened to be near numbers.
    """
    if not sents:
        return 0.0, 0, 0.0
    claim_idx = [
        i for i, s in enumerate(sents)
        if any(m in s.lower() for m in lexicon.CLAIM_MARKERS)
    ]
    n = len(claim_idx)
    supported = 0
    for i in claim_idx:
        window = " ".join(sents[max(0, i - 2): i + 3])
        if any(rx.search(window) for rx in _EVIDENCE_RES):
            supported += 1
    rate = ((supported + _PRIOR_RATE * _PRIOR_WEIGHT) / (n + _PRIOR_WEIGHT)) if n else 0.0
    # ~1 claim per 12 sentences is a normally argued piece.
    density = _norm(n / max(1, len(sents)) * 12.0, 0.15, 1.0)
    return rate, n, density


def argument_structure(text: str, sents: list[str],
                       n_tokens: int = 0) -> tuple[float, dict]:
    low = (text or "").lower()
    cov, buckets = _bucket_coverage(low, n_tokens)
    rate, n_claims, density = _claim_evidence_rate(sents)
    # Evidence quality only counts to the extent the piece actually argues:
    # gating `rate` by `density` is what stops a link roundup from out-scoring
    # an essay on this dimension.
    score = 0.45 * cov + 0.35 * (rate * density) + 0.20 * density
    return _clamp01(score), {"connective_buckets": buckets,
                             "bucket_coverage": round(cov, 3),
                             "claim_evidence_rate": round(rate, 3),
                             "n_claims": n_claims,
                             "claim_density": round(density, 3)}


# ---------------------------------------------------------------------------
# 4. conceptual breadth — distinct entities x domain-bucket span
# ---------------------------------------------------------------------------

_ACRONYM_RE = re.compile(r"\b[A-Z]{2,6}\b")
_PROPER_RE = re.compile(r"\b[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,}){0,3}\b")
_CJK_PROPER_RE = re.compile(r"[《【]([^》】]{2,20})[》】]|([一-鿿]{2,6})(?:公司|集团|科技|研究院|大学|实验室)")


_BUCKET_MIN_TERMS = 3       # a bucket counts as engaged, not merely grazed


def conceptual_breadth(text: str, n_tokens: int = 0) -> tuple[float, dict]:
    """Distinct entities x how many domain buckets the piece genuinely engages.

    A bucket needs `_BUCKET_MIN_TERMS` *distinct* matching terms to count. With
    a threshold of 1, every article over ~1500 words touched all six buckets and
    this dimension saturated at 1.000 for everything — measuring nothing.
    """
    if not text:
        return 0.0, {}
    low = text.lower()
    # Scale the evidence bar with available text: demanding 3 distinct terms
    # per bucket from a 400-word piece measures its length, not its breadth.
    need = 1 if n_tokens < 400 else (2 if n_tokens < 900 else _BUCKET_MIN_TERMS)
    buckets_hit = {}
    for bucket, terms in lexicon.ENTITY_BUCKETS.items():
        matched = {t for t in terms if t in low}
        if len(matched) >= need:
            buckets_hit[bucket] = len(matched)
    span = len(buckets_hit) / len(lexicon.ENTITY_BUCKETS)

    ents = set(_ACRONYM_RE.findall(text)) | set(_PROPER_RE.findall(text))
    for a, b in _CJK_PROPER_RE.findall(text):
        if a:
            ents.add(a)
        if b:
            ents.add(b)
    ents = {e for e in ents if e.lower() not in lexicon.STOPWORDS}
    # Entity *density* rather than raw count: a raw ceiling hands long articles
    # a free win, which is exactly the length bias we are trying to remove.
    if n_tokens > 0:
        per_1k = len(ents) / (n_tokens / 1000.0)
        richness = _norm(per_1k, 4, 40)
    else:
        richness = _norm(len(ents), 8, 70)

    # Span dominates: 100 entities all inside "tech" is still a narrow piece.
    score = 0.65 * span + 0.35 * richness
    return _clamp01(score), {"domain_buckets": sorted(buckets_hit),
                             "bucket_span": round(span, 3),
                             "bucket_min_terms": need,
                             "distinct_entities": len(ents)}


# ---------------------------------------------------------------------------
# 5. thinking depth — abstraction vocabulary + inter-paragraph drift
# ---------------------------------------------------------------------------

def _cosine(a: Counter, b: Counter, idf: dict[str, float]) -> float:
    if not a or not b:
        return 0.0
    keys = set(a) | set(b)
    num = den_a = den_b = 0.0
    for k in keys:
        wa = a.get(k, 0) * idf.get(k, 1.0)
        wb = b.get(k, 0) * idf.get(k, 1.0)
        num += wa * wb
        den_a += wa * wa
        den_b += wb * wb
    if den_a <= 0 or den_b <= 0:
        return 0.0
    return num / math.sqrt(den_a * den_b)


_DRIFT_BLOCK_CHARS = 400


def _blocks(paras: list[str], size: int = _DRIFT_BLOCK_CHARS) -> list[str]:
    """Merge adjacent paragraphs into blocks of at least `size` characters.

    Raw paragraphs are far too short to compare: a 2000-word essay splits into
    ~70 one-or-two-sentence paragraphs whose bigram vectors are nearly all
    orthogonal, so drift pinned at ~0.8 for every text regardless of coherence
    and the dimension carried no signal. Blocks give cosine enough vocabulary
    overlap to actually distinguish "developing one argument" from "unrelated
    items in a list".
    """
    out, buf = [], ""
    for p in paras:
        buf = f"{buf}\n{p}" if buf else p
        if len(buf) >= size:
            out.append(buf)
            buf = ""
    if buf:
        if out and len(buf) < size // 2:
            out[-1] += "\n" + buf     # avoid a stub tail block
        else:
            out.append(buf)
    return out


def paragraph_drift(paras: list[str], idf: dict[str, float]
                    ) -> tuple[float | None, int]:
    """Mean 1-cosine distance between adjacent text blocks."""
    blocks = _blocks(paras)
    if len(blocks) < 3:
        return None, len(blocks)
    vecs = [v for v in (Counter(content_tokens(b)) for b in blocks) if v]
    if len(vecs) < 3:
        return None, len(vecs)
    dists = [1.0 - _cosine(vecs[i], vecs[i + 1], idf) for i in range(len(vecs) - 1)]
    return sum(dists) / len(dists), len(vecs)


def thinking_depth(text: str, paras: list[str], toks: list[str],
                   idf: dict[str, float], params: dict) -> tuple[float, dict]:
    low = (text or "").lower()
    n_abs = sum(1 for t in lexicon.ABSTRACTION_TERMS if t in low)
    # Distinct abstraction terms, not raw hits: one term repeated 20 times is
    # a tic, twelve different ones is a mode of thinking.
    abstraction = _norm(n_abs, 1, 14)

    drift, n_blocks = paragraph_drift(paras, idf)
    lo, hi = params["drift_healthy_low"], params["drift_healthy_high"]
    if drift is None:
        drift_score = 0.5          # unknown, stay neutral
    elif lo <= drift <= hi:
        drift_score = 1.0
    elif drift < lo:
        drift_score = _clamp01(drift / lo) * 0.8      # 原地打转
    else:
        # 散乱拼贴 / 快讯合集. Penalise hard: above the healthy band the text is
        # a list of unrelated items, which is exactly the failure mode we need
        # to keep out of the insight tiers.
        drift_score = _clamp01((1.0 - drift) / (1.0 - hi)) ** 1.5 * 0.8

    score = 0.55 * abstraction + 0.45 * drift_score
    return _clamp01(score), {
        "abstraction_terms": n_abs,
        "paragraph_drift": None if drift is None else round(drift, 3),
        "drift_score": round(drift_score, 3),
        "n_paragraphs": len(paras),
        "n_blocks": n_blocks,
    }


# ---------------------------------------------------------------------------
# 6. expressive novelty — low document-frequency share against our corpus
# ---------------------------------------------------------------------------

def doc_language(text: str) -> str:
    """'cjk' or 'latin', by character share. Used to keep novelty comparable."""
    if not text:
        return "latin"
    return "cjk" if len(_CJK_RE.findall(text)) / max(1, len(text)) > 0.20 else "latin"


def expressive_novelty(toks: list[str], idf: dict[str, float],
                       corpus_ok: bool,
                       bands: dict[str, tuple[float, float]] | None = None,
                       lang: str = "latin") -> tuple[float, dict]:
    """How unusual is this article's vocabulary relative to same-language peers?

    Two calibration lessons are baked in here:

    1. An absolute "appears in <8% of docs" cutoff marked 99% of terms rare —
       CJK character bigrams are inherently sparse — so every article scored
       1.000 and the dimension measured nothing.
    2. A single corpus-wide band then made the dimension measure *language*
       instead of originality: in a mixed CJK/English corpus, Chinese bigrams
       sit at a structurally higher IDF than English words, so a Chinese news
       roundup scored 1.000 while a dense English essay scored 0.000.

    So bands are computed per language and each article is compared only with
    same-language peers.
    """
    if not corpus_ok or not toks:
        return -1.0, {"skipped": "corpus too small for IDF"}
    uniq = [t for t in set(toks) if t in idf]
    band = (bands or {}).get(lang)
    if len(uniq) < 20 or not band:
        return -1.0, {"skipped": f"no calibration band for lang={lang}"}

    vals = sorted(idf[t] for t in uniq)
    median_idf = vals[len(vals) // 2]
    lo, hi = band                       # same-language p50 .. p85
    return _norm(median_idf, lo, hi), {
        "median_term_idf": round(median_idf, 3),
        "novelty_lang": lang,
        "novelty_band": [round(lo, 3), round(hi, 3)],
        "distinct_terms": len(uniq),
    }


# ---------------------------------------------------------------------------
# syntax modifier (inverted-U) — necessary but not sufficient, so not a weight
# ---------------------------------------------------------------------------

def syntax_modifier(text: str, sents: list[str], params: dict) -> tuple[float, dict]:
    if not sents:
        return 1.0, {}
    cjk_ratio = len(_CJK_RE.findall(text)) / max(1, len(text))
    target = (params["syntax_optimal_sentence_len_cjk"] if cjk_ratio > 0.3
              else params["syntax_optimal_sentence_len_latin"])
    if cjk_ratio > 0.3:
        lengths = [len(s) for s in sents]
    else:
        lengths = [len(_LATIN_WORD_RE.findall(s)) for s in sents]
    avg = sum(lengths) / len(lengths)
    clause = sum(len(_CLAUSE_RE.findall(s)) for s in sents) / len(sents)

    # Inverted U: penalty grows with distance from target in both directions.
    dev = abs(avg - target) / target
    len_adj = 1.0 - _clamp01(dev) ** 1.5
    clause_adj = 1.0 - _clamp01(abs(clause - 2.0) / 4.0)
    combined = 0.6 * len_adj + 0.4 * clause_adj      # in [0,1]

    span = params["syntax_max_adjust"]
    mod = 1.0 - span + (2 * span) * combined         # in [1-span, 1+span]
    return mod, {"avg_sentence_len": round(avg, 1),
                 "clauses_per_sentence": round(clause, 2),
                 "syntax_modifier": round(mod, 4)}


# ---------------------------------------------------------------------------
# IDF corpus
# ---------------------------------------------------------------------------

def build_idf(conn, *, min_docs: int | None = None, limit: int = 4000,
              band_sample: int = 400
              ) -> tuple[dict[str, float], bool, int,
                         dict[str, tuple[float, float]] | None]:
    """Document frequency over our own stored articles.

    Returns (idf, corpus_ok, n_docs, novelty_bands). `corpus_ok` is False until
    we have enough documents, in which case expressive_novelty is skipped and
    its weight is redistributed rather than scoring everything 0.

    `novelty_bands` are the p50/p85 of per-document *median term IDF* measured
    on a sample of the corpus. Calibrating novelty against the corpus's own
    distribution is what keeps the dimension discriminating as the corpus
    grows — an absolute rarity cutoff saturates immediately on CJK bigrams.
    """
    cfg = settings()
    min_docs = min_docs or cfg["quality_params"]["idf_min_corpus"]

    rows = conn.execute(
        """SELECT title, raw_summary, body_text FROM articles
            WHERE (length(COALESCE(body_text,'')) > 300
                   OR length(COALESCE(raw_summary,'')) > 120)
            ORDER BY id DESC LIMIT ?""",
        (limit,),
    ).fetchall()
    n_docs = len(rows)
    if n_docs < min_docs:
        return {}, False, n_docs, None

    sampled: list[tuple[str, set[str]]] = []
    dfc: Counter = Counter()
    step = max(1, n_docs // band_sample)
    for i, r in enumerate(rows):
        text = (r["body_text"] or "") or (r["raw_summary"] or "")
        blob = f"{r['title']} {text}"[:20000]
        toks = set(content_tokens(blob))
        dfc.update(toks)
        if i % step == 0:
            sampled.append((doc_language(blob), toks))

    idf = {t: math.log(n_docs / df) for t, df in dfc.items() if df >= 2}

    per_lang: dict[str, list[float]] = {"cjk": [], "latin": []}
    for lang, toks in sampled:
        vals = sorted(idf[t] for t in toks if t in idf)
        if len(vals) >= 20:
            per_lang[lang].append(vals[len(vals) // 2])

    bands: dict[str, tuple[float, float]] = {}
    for lang, medians in per_lang.items():
        if len(medians) < 15:
            continue
        medians.sort()
        p50 = medians[int(len(medians) * 0.50)]
        p85 = medians[min(len(medians) - 1, int(len(medians) * 0.85))]
        if p85 - p50 > 1e-6:
            bands[lang] = (p50, p85)
    return idf, True, n_docs, (bands or None)


# ---------------------------------------------------------------------------
# public: analyse one document
# ---------------------------------------------------------------------------

def analyse(title: str, body: str, summary: str = "", *,
            idf: dict[str, float] | None = None,
            corpus_ok: bool = False,
            bands: dict[str, tuple[float, float]] | None = None) -> dict:
    cfg = settings()
    params = cfg["quality_params"]
    weights = dict(cfg["quality_weights"])
    idf = idf or {}

    # Prefer the real body; fall back to the summary but say so via confidence.
    text = (body or "").strip()
    used = "body"
    if len(text) < 200:
        text = (summary or "").strip()
        used = "summary"
    full = f"{title}\n\n{text}" if text else (title or "")

    toks = content_tokens(text)
    sents = sentences(text)
    paras = paragraphs(text)
    n_words = len([t for t in tokens(text)])

    sub: dict[str, float] = {}
    detail: dict = {"source_field": used, "n_tokens": len(toks)}

    sub["info_density"] = info_density(text, params)
    sub["argument_structure"], d = argument_structure(full, sents, len(toks))
    detail.update(d)
    sub["conceptual_breadth"], d = conceptual_breadth(full, len(toks))
    detail.update(d)
    sub["thinking_depth"], d = thinking_depth(full, paras, toks, idf, params)
    detail.update(d)

    # Lexical variety is only a virtue inside a coherent piece. Unconstrained,
    # MATTR rewards topic-hopping: a 20-item news roundup maxes it out precisely
    # because consecutive items share no vocabulary. Gating by the coherence
    # already measured above (drift_score) removes that perverse incentive.
    raw_lex = lexical_richness(toks, params["mattr_window"])
    if detail.get("paragraph_drift") is None:
        # Drift is unmeasurable on short texts (needs 3+ blocks). Gating on a
        # neutral 0.5 would tax every short piece for a property we never
        # actually observed — an artefact of length, not a quality judgement.
        gate = 1.0
    else:
        coherence = detail["drift_score"]
        gate = max(0.45, min(1.0, 0.45 + 0.55 * coherence))
    sub["lexical_richness"] = raw_lex * gate
    detail["lexical_raw"] = round(raw_lex, 3)
    detail["lexical_coherence_gate"] = round(gate, 3)

    nov, d = expressive_novelty(toks, idf, corpus_ok, bands,
                                doc_language(full))
    detail.update(d)
    if nov < 0:
        # Cold start: redistribute this weight onto the two metrics that need no
        # corpus, rather than scoring every article 0 on novelty.
        w = weights.pop("expressive_novelty")
        weights["info_density"] += w * 0.5
        weights["argument_structure"] += w * 0.5
        detail["novelty_redistributed"] = round(w, 3)
    else:
        sub["expressive_novelty"] = nov

    quality = sum(sub[k] * weights[k] for k in sub)
    mod, d = syntax_modifier(text, sents, params)
    detail.update(d)
    quality = _clamp01(quality * mod)

    # Length is confidence, never score.
    if n_words < params["short_body_threshold"]:
        confidence = params["short_body_penalty"] * _norm(n_words, 40, params["short_body_threshold"])
        confidence = max(0.25, confidence)
    else:
        confidence = 1.0
    if used == "summary":
        confidence *= 0.6      # we are judging a summary, not the article

    return {
        "quality": round(quality, 4),
        "depth": round(quality * confidence, 4),
        "confidence": round(confidence, 3),
        "word_count": n_words,
        "sub": {k: round(v, 4) for k, v in sub.items()},
        "weights_used": {k: round(v, 4) for k, v in weights.items()},
        "detail": detail,
    }


# ---------------------------------------------------------------------------
# batch
# ---------------------------------------------------------------------------

def run(conn, *, only_unscored: bool = True, limit: int | None = None,
        verbose: bool = False) -> int:
    idf, corpus_ok, n_docs, bands = build_idf(conn)
    print(f"IDF 语料：{n_docs} 篇"
          + ("" if corpus_ok else "（不足，本轮跳过『表达独特性』维度）")
          + (" · 独特性标定带 " + "; ".join(
                f"{k} {v[0]:.2f}~{v[1]:.2f}" for k, v in bands.items()) if bands else ""))

    sql = "SELECT id, title, body_text, raw_summary FROM articles"
    if only_unscored:
        sql += " WHERE quality_json IS NULL OR quality_json=''"
    sql += " ORDER BY id"
    if limit:
        sql += f" LIMIT {int(limit)}"

    rows = conn.execute(sql).fetchall()
    n = 0
    for r in rows:
        res = analyse(r["title"], r["body_text"] or "", r["raw_summary"] or "",
                      idf=idf, corpus_ok=corpus_ok, bands=bands)
        conn.execute(
            "UPDATE articles SET quality_json=?, body_confidence=?, word_count=? WHERE id=?",
            (json.dumps(res, ensure_ascii=False), res["confidence"],
             res["word_count"], r["id"]),
        )
        n += 1
        if n % 200 == 0:
            conn.commit()
            if verbose:
                print(f"  … {n}/{len(rows)}")
    conn.commit()
    print(f"已分析 {n} 篇")
    return n


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _print_report(label: str, res: dict) -> None:
    print(f"\n=== {label} ===")
    print(f"  quality={res['quality']:.4f}  depth={res['depth']:.4f}  "
          f"confidence={res['confidence']}  词数={res['word_count']}  "
          f"（取自 {res['detail'].get('source_field')}）")
    for k, v in res["sub"].items():
        w = res["weights_used"].get(k, 0)
        bar = "█" * int(round(v * 28))
        print(f"    {k:<20} {v:.3f} × w{w:.3f}  {bar}")
    d = res["detail"]
    print(f"    ── 逻辑桶 {d.get('bucket_coverage')} {d.get('connective_buckets')}")
    print(f"    ── 主张·证据共现 {d.get('claim_evidence_rate')}")
    print(f"    ── 领域跨度 {d.get('bucket_span')} {d.get('domain_buckets')} "
          f"/ 实体 {d.get('distinct_entities')}")
    print(f"    ── 抽象词 {d.get('abstraction_terms')} / 段间漂移 "
          f"{d.get('paragraph_drift')} → {d.get('drift_score')} "
          f"（{d.get('n_paragraphs')} 段 → {d.get('n_blocks')} 块）")
    print(f"    ── 论断数 {d.get('n_claims')} / 论断密度 {d.get('claim_density')}")
    print(f"    ── 词汇独特性 中位IDF {d.get('median_term_idf')} 带 {d.get('novelty_band')}"
          f" / 句法修正 ×{d.get('syntax_modifier')} (均句长 {d.get('avg_sentence_len')})")


def _fetch_article(url: str) -> tuple[str, str]:
    from adapters.html_site import extract_body
    from adapters.http import fetch
    cfg = settings()
    res = fetch(url, user_agent=cfg["fetch"]["user_agent"],
                timeout=cfg["fetch"]["timeout_sec"], retries=1,
                accept="text/html,*/*")
    if not res.ok:
        raise SystemExit(f"抓取失败 {url}: {res.error or res.status}")
    body, summary, _pub = extract_body(res.text)
    m = re.search(r"<title[^>]*>(.*?)</title>", res.text, re.S | re.I)
    title = re.sub(r"\s+", " ", m.group(1)).strip() if m else url
    return title, body or summary


def main() -> int:
    ap = argparse.ArgumentParser(description="PM Radar — 深度/质量分析引擎")
    ap.add_argument("--compare", nargs=2, metavar=("URL_A", "URL_B"),
                    help="对比两篇文章的六项子分（核心验收点）")
    ap.add_argument("--run", action="store_true", help="批量分析库内未打分文章")
    ap.add_argument("--all", action="store_true", help="配合 --run：重算全部")
    ap.add_argument("--limit", type=int)
    ap.add_argument("--explain", type=int, metavar="ARTICLE_ID")
    ap.add_argument("--top", type=int, default=0, help="打印质量分最高的 N 篇")
    ap.add_argument("--verbose", "-v", action="store_true")
    a = ap.parse_args()

    conn = db.connect()
    db.init(conn)

    if a.compare:
        idf, corpus_ok, n_docs, bands = build_idf(conn)
        print(f"IDF 语料 {n_docs} 篇（corpus_ok={corpus_ok}, bands={bands}）")
        results = []
        for url in a.compare:
            title, body = _fetch_article(url)
            res = analyse(title, body, idf=idf, corpus_ok=corpus_ok, bands=bands)
            results.append((title, res))
            _print_report(f"{title[:60]}  ←  {url}", res)
        (ta, ra), (tb, rb) = results
        print("\n--- 判定 ---")
        print(f"  A quality {ra['quality']:.4f} (词数 {ra['word_count']})")
        print(f"  B quality {rb['quality']:.4f} (词数 {rb['word_count']})")
        wc_ratio = (max(ra['word_count'], rb['word_count']) /
                    max(1, min(ra['word_count'], rb['word_count'])))
        gap = abs(ra["quality"] - rb["quality"])
        print(f"  字数比 {wc_ratio:.2f}x · 质量分差 {gap:.4f}")
        if wc_ratio < 1.5 and gap < 0.05:
            print("  ⚠️  两篇字数接近但质量分几乎相同 —— 若你认为二者质量差距明显，"
                  "说明子权重需要标定（见 config/settings.json:quality_weights）")
        return 0

    if a.explain:
        r = conn.execute("SELECT title, quality_json FROM articles WHERE id=?",
                         (a.explain,)).fetchone()
        if not r or not r["quality_json"]:
            print("该文章不存在或尚未分析")
            return 1
        _print_report(r["title"], json.loads(r["quality_json"]))
        return 0

    if a.run:
        run(conn, only_unscored=not a.all, limit=a.limit, verbose=a.verbose)

    if a.top:
        rows = conn.execute(
            """SELECT id, title, source, word_count, quality_json FROM articles
                WHERE quality_json IS NOT NULL AND quality_json!=''
                ORDER BY CAST(json_extract(quality_json,'$.quality') AS REAL) DESC
                LIMIT ?""", (a.top,)).fetchall()
        print(f"\n质量分 Top {len(rows)}：")
        for r in rows:
            q = json.loads(r["quality_json"])
            print(f"  {q['quality']:.4f}  [{r['word_count']:>5}词] "
                  f"{r['title'][:52]:<54} — {r['source'][:24]}")
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
