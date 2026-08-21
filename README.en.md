# PM Radar

[中文](README.md) · **[English](README.en.md)**

A daily news curation and summarization product for AI product managers. Zero third-party dependencies (Python standard library + curl).

> **New to this project?**
> Read in this order:
> 1. [`docs/HANDOFF.md`](docs/HANDOFF.md) — background, development history, architecture, what each file does *(Chinese)*
> 2. [`AGENTS.md`](AGENTS.md) — the three hard rules, grading files, acceptance commands (**tool-agnostic** — Codex / Cursor / Claude Code all read this one) *(Chinese)*
> 3. [`BLOCKED.md`](BLOCKED.md) — an archive of troubleshooting notes from development (**historical, not current state** — the top of the file has corrections for what's actually true now) *(Chinese)*
>
> For ops (scheduled tasks, external services, what to change when switching platforms), see [`ops/README.md`](ops/README.md) *(Chinese)*.

## Works out of the box — this clone runs on someone else's machine too

```bash
git clone <this repo's URL>
cd pm-radar
python scripts/daily.py --resume     # first run auto-creates a fresh, empty database
python scripts/server.py --open      # start the local web UI, opens in your browser
```

No `pip install` needed — everything under `scripts/` is standard-library Python. No API key required to run it either: the core pipeline (fetch → score → dedupe → web display) never calls an LLM. Writing the summaries is handed to whichever coding agent you're talking to (Claude Code, Codex, etc.) to read the source material and write live; you can also configure an OpenAI-compatible key in `config/settings.local.json` for unattended mode (see below).

**Everyone's preferences start from zero and live only on their own machine.** Clicks, favorites, expand-to-read-more — all of it is written to a local SQLite file (`data/pmradar.db`, `.gitignore`'d, never committed, never uploaded anywhere). `learn.py`'s Beta-Bernoulli posterior always starts from a neutral prior for a source that's never been clicked. Cloning this repo brings none of the original author's reading habits with it — your ranking will diverge from the original author's the moment you start clicking.

### About this GitHub copy

This repo is a **publishing template**: the algorithm, quotas, thresholds, and grading standards are all public and readable. But anything that points to "a specific real person's private account/workspace" — a personal Notion database id, browsing history accumulated in SQLite — is not in here. To wire up your own Notion, create `config/settings.local.json` (not tracked by git) inside `config/`:

```json
{"notion": {"enabled": true, "database_id": "...", "data_source_id": "...",
            "favorites_database_id": "...", "favorites_data_source_id": "..."}}
```

It gets merged over `config/settings.json`'s defaults, overriding matching fields — neither file needs to change to accommodate the other. See the comment block at the top of `scripts/notion_sync.py`.

## What happens every day

| Time | Who | What |
|---|---|---|
| 07:40 | Scheduled task / cron | Fetch → quality analysis → ad detection → paywall handling → dedupe → score → allocate quota |
| Login +3 min | Scheduled task | Resume any stage interrupted by sleep/shutdown (completed stages aren't re-run) |
| 08:00 | Coding agent (this repo assumes Claude Code) | `brief.py --pack` pulls full text → write the three-part summary → `brief.py --write` writes it back by anchor → `brief.py --finish` renders, learns, and runs acceptance checks |

**Does nothing while the machine is asleep, locked, or screen-off**: every stage checks `powerguard.py` first — if the condition isn't met, it exits with code 3 and skips (no waking the machine), then resumes automatically on next login.

Open <http://127.0.0.1:8765> to see today's digest; `/pool` shows every candidate from that day (an order of magnitude more feedback samples than the digest itself).

## The scoring algorithm

**Nine dimensions × three lane-specific weight sets** (each normalized to 1.0, see `config/settings.json`):

| Dimension | Insights | News | Evergreen |
|---|---|---|---|
| PM relevance | 0.20 | 0.08 | 0.16 |
| Placement importance | 0.15 | 0.16 | 0.00 |
| Source authority | 0.15 | 0.12 | 0.10 |
| Depth | 0.14 | 0.00 | 0.22 |
| Trending | 0.12 | 0.14 | 0.18 |
| Timeliness | 0.10 | 0.26 | 0.00 |
| Cross-source corroboration | 0.08 | 0.20 | 0.00 |
| Uniqueness | 0.06 | 0.04 | 0.06 |
| Cross-time value | 0.00 | 0.00 | 0.28 |

**Source tiering**: S-tier whitelist passes straight through at 1.00 · A-tier designated sources 0.75 · B-tier supplementary quality sources 0.45 · C-tier everything else 0.20.
**Hitting an ad detector → authority score zeroed, total score zeroed, eliminated outright** — no exemption for whitelisted sources.

**Depth doesn't look at word count** (`textquality.py`). Length is only a confidence multiplier; six sub-metrics each catch a different flavor of "long but empty":

| Sub-metric | Weight | What it measures |
|---|---|---|
| Information density | 0.18 | zlib compression ratio — padded filler compresses well |
| Vocabulary richness | 0.15 | MATTR sliding window, naturally length-bias-resistant |
| Argument structure | 0.22 | **bucket coverage** across six classes of logical connectives + claim-evidence co-occurrence (Bayesian-smoothed) |
| Conceptual breadth | 0.18 | cross-domain entity bucket count (each bucket needs ≥3 distinct terms to count) |
| Depth of thought | 0.17 | abstraction/mechanism vocabulary + semantic drift between paragraph blocks falling in a healthy band |
| Expressive distinctiveness | 0.10 | median IDF relative to same-language corpus |

Verify with: `python scripts/qa_length_bias.py` (asserts that a short-but-deep article scores higher than a long-but-shallow one).

**Four dedup gates**: URL normalization + a never-repeat ledger → SimHash near-duplicate detection (Hamming ≤6) → event clustering (only 1 article survives per cluster) → MMR selection (suppresses homogeneity).

**Genre classification**: essay vs. news is judged by content, not length (`score.genre_of`), but press-release phrase density (per thousand characters, not an absolute count) is valid evidence — a wire story won't reach 1,500 characters.

**Quotas**: 24 insight pieces (12 AI : 12 business) split across three tiers, including evergreen and exploration slots; 36 news items (18 AI : 18 business).
Currently set to the "early volume" tier; once preference learning converges this can be turned down — see the `quota._comment_phase` field in `config/settings.json`.

**Preference learning** (`learn.py`): clicks/favorites/expand-to-read/dwell time/marked-not-useful →
① per-lane logistic regression via SGD adjusts the nine dimension weights (three guardrails: clamped to [0.5x, 2.0x], iterative projection keeps the weights summing to 1, one-click rollback available for any version, and **re-fit only every 7 days** — nobody reads through dozens of items in one screen every single day, "shown but not clicked" isn't evidence of "disliked")
② Beta-Bernoulli entity affinity (naturally smooth cold start)
③ exploration slots to guard against filter bubbles.
Verify with: `python scripts/learn.py --simulate --days 21`

## Common commands

```bash
python scripts/daily.py --resume              # manually run the full pipeline (fetch → score → finalize)
python scripts/brief.py --pack                 # pull today's pending items + full text
python scripts/brief.py --write drafts.json    # batch-write summaries back by anchor (no hand-typed quotes)
python scripts/brief.py --finish               # render + learn + permissions + acceptance, one command
python scripts/server.py --open                # start the web UI and open it
python scripts/permissions.py --list           # see permissions pending approval
python scripts/learn.py --run                  # update weights from clicks/favorites/expands
python scripts/notion_sync.py --build           # generate the payload to sync to Notion (off by default)
python scripts/score.py --explain --top 20     # see why each item was selected
python scripts/qa_digest.py --check-all        # run every grading standard
```

## Sources

RSS: 36Kr, Huxiu (with view counts), PMCAFF, Stratechery, Intercom,
Product Compass, Aakash Gupta, Product Coalition, Simon Willison,
One Useful Thing, Latent Space, Interconnects, Import AI, OpenAI, DeepMind,
Google AI, The Decoder, Lenny's, TechCrunch AI.
HTML scraping: NiaoGe Notes (+ flash briefs), Mind the Product, Product School, Productboard,
ProductPlan, HBR, Airtable, IGotAnOffer.
aihot `/api/v1`: curated picks, all items, multi-source trending, daily archive (the only path for evergreen backfill).

Three long-form sources are hardwired into the pipeline (see `docs/HANDOFF.md` §7.5): Khazix (数字生命卡兹克, a day-for-day mirror of the Zhihu column), Huxiu (`m.huxiu.com` section headlines), 36Kr (their own trending list).

**The WeChat Official Account channel has been permanently disabled** (as of 2026-08-09, see `docs/HANDOFF.md` §7.8). Rate limiting is applied per-account rather than per-token, so the cost lands on whoever owns the account — this isn't "a temporary technical limitation," it's a design decision: the gate sits at the single egress point in `adapters/http.py`, and no code path can route around it. **We don't circumvent risk controls, don't proxy a logged-in session, and don't use pirated mirrors** — when a paywall blocks full text, the summary is written from the public excerpt and explicitly labeled "based on public excerpt only."
