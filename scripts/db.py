"""PM Radar — SQLite schema and migrations.

Zero third-party dependencies: stdlib sqlite3 only.
All timestamps stored as ISO-8601 UTC strings ending in 'Z'.
"""
from __future__ import annotations

import os
import re
import sqlite3
import sys
from datetime import datetime, timezone

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA_DIR = os.path.join(ROOT, "data")
DB_PATH = os.path.join(DATA_DIR, "pmradar.db")

SCHEMA_VERSION = 1


def utcnow() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------
# DDL
# --------------------------------------------------------------------------

DDL = [
    """
    CREATE TABLE IF NOT EXISTS articles (
        id                  INTEGER PRIMARY KEY AUTOINCREMENT,
        url_canonical       TEXT UNIQUE NOT NULL,
        url_raw             TEXT,
        title               TEXT NOT NULL,
        title_orig          TEXT,
        source              TEXT,
        source_key          TEXT,
        source_tier         TEXT,          -- S | A | B | C
        lane                TEXT,          -- content domain: ai | biz
        weight_lane         TEXT,          -- which weight set applies: main | news | evergreen
        published_at        TEXT,
        discovered_at       TEXT,
        raw_summary         TEXT,
        body_text           TEXT,
        word_count          INTEGER DEFAULT 0,
        body_confidence     REAL DEFAULT 0.0,
        view_count          INTEGER,
        comment_count       INTEGER,
        point_count         INTEGER,
        aihot_id            TEXT,
        aihot_score         INTEGER,
        aihot_source_count  INTEGER,
        aihot_signal_count  INTEGER,
        placement_rank      INTEGER,       -- 0-based position within its feed/page
        placement_slot      TEXT,          -- hero | kingkong | headline | pinned | editor | normal
        quality_json        TEXT,
        is_ad               INTEGER DEFAULT 0,
        ad_reasons          TEXT,
        paywalled           INTEGER DEFAULT 0,
        paywall_resolution  TEXT,          -- open_alt | mp_repost | secondhand | summary_only
        cluster_id          TEXT,
        event_key           TEXT,          -- 事件聚类的归属，见 PIPELINE-V2 §9
        simhash             INTEGER,
        features_json       TEXT,
        base_score          REAL,
        final_score         REAL,
        auto_pass           INTEGER DEFAULT 0,
        tags                TEXT,          -- comma separated
        category            TEXT,
        status              TEXT DEFAULT 'new'   -- new|scored|shortlisted|published|suppressed|rejected
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_articles_pub    ON articles(published_at)",
    "CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status)",
    "CREATE INDEX IF NOT EXISTS idx_articles_lane   ON articles(lane)",
    "CREATE INDEX IF NOT EXISTS idx_articles_src    ON articles(source_key)",
    "CREATE INDEX IF NOT EXISTS idx_articles_clust  ON articles(cluster_id)",
    """
    CREATE TABLE IF NOT EXISTS digests (
        date        TEXT NOT NULL,
        article_id  INTEGER NOT NULL,
        module      TEXT NOT NULL,     -- insight | news
        tier        INTEGER,           -- 1|2|3 for insights, NULL for news
        headline    TEXT,
        verdict     TEXT,              -- "值不值得看" 2-3 sentences
        excerpt     TEXT,              -- 原文摘抄 (JSON list of quotes)
        is_explore  INTEGER DEFAULT 0,
        must_include TEXT,              -- 直通原因，原样显示给用户
        position    INTEGER,
        PRIMARY KEY (date, article_id),
        FOREIGN KEY (article_id) REFERENCES articles(id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS events (
        id          INTEGER PRIMARY KEY AUTOINCREMENT,
        ts          TEXT NOT NULL,
        article_id  INTEGER NOT NULL,
        type        TEXT NOT NULL,     -- impression|click|favorite|dismiss|dwell
        value       REAL DEFAULT 1.0,
        digest_date TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_events_art  ON events(article_id)",
    "CREATE INDEX IF NOT EXISTS idx_events_ts   ON events(ts)",
    "CREATE INDEX IF NOT EXISTS idx_events_type ON events(type)",
    """
    CREATE TABLE IF NOT EXISTS weights (
        version   INTEGER PRIMARY KEY AUTOINCREMENT,
        ts        TEXT NOT NULL,
        lane      TEXT NOT NULL,       -- main | news | evergreen
        json      TEXT NOT NULL,
        note      TEXT,
        active    INTEGER DEFAULT 0
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_weights_lane ON weights(lane, active)",
    """
    CREATE TABLE IF NOT EXISTS affinity (
        kind     TEXT NOT NULL,        -- source | category | tag
        key      TEXT NOT NULL,
        alpha    REAL DEFAULT 1.0,
        beta     REAL DEFAULT 1.0,
        updated  TEXT,
        PRIMARY KEY (kind, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS published (
        article_id  INTEGER PRIMARY KEY,
        first_date  TEXT NOT NULL,
        url_canonical TEXT,
        simhash     INTEGER
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_published_date ON published(first_date)",
    """
    CREATE TABLE IF NOT EXISTS related (
        article_id  INTEGER NOT NULL,   -- the kept article
        other_id    INTEGER NOT NULL,   -- suppressed same-event coverage
        reason      TEXT,
        PRIMARY KEY (article_id, other_id)
    )
    """,
    # --- 事实层（docs/PIPELINE-V2.md §2）。一期只用 entities / article_entities /
    #     events；facts 与 annotations 是二期的，先不建，免得留下永远是空的表。
    """
    CREATE TABLE IF NOT EXISTS entities (
        id          TEXT PRIMARY KEY,   -- 归一键，聚类强键的一部分，改它等于改历史
        display     TEXT,
        kind        TEXT,               -- org | product | model | person | tech
        parent      TEXT,               -- 子公司/产品归属，聚合佐证时往上找
        latin       TEXT,               -- JSON: norm_key 形式的拉丁别名
        cjk         TEXT,               -- JSON: 原样小写的中文别名
        latin_raw   TEXT,               -- JSON: 拉丁别名的原始写法，用来判单词/多词
        df          INTEGER DEFAULT 0,
        origin      TEXT,               -- seed | mined | llm
        first_seen  TEXT,
        last_seen   TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_entities_df ON entities(df)",
    """
    CREATE TABLE IF NOT EXISTS article_entities (
        article_id  INTEGER NOT NULL,
        entity_id   TEXT NOT NULL,
        kind        TEXT,
        hits        INTEGER DEFAULT 1,
        in_title    INTEGER DEFAULT 0,
        surface     TEXT,
        offset      INTEGER,
        PRIMARY KEY (article_id, entity_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ae_ent ON article_entities(entity_id)",
    # 叫 story_events 而不是 PIPELINE-V2 §2 写的 events —— `events` 这个名字
    # 早就被用户反馈台账占了（impression/click/favorite/dismiss，495 行，
    # affinity 学习的输入）。`CREATE TABLE IF NOT EXISTS` 撞名时是静默不做事的，
    # 照规格原样建会让后面的 ALTER TABLE 往反馈台账上加列。规格已记 BLOCKED.md。
    """
    CREATE TABLE IF NOT EXISTS story_events (
        key             TEXT PRIMARY KEY,
        lead_article_id INTEGER,
        title           TEXT,
        member_ids      TEXT,           -- JSON list
        n_articles      INTEGER,
        n_sources       INTEGER,        -- 独立信源数 ← 真正的 corroboration
        n_tier_s        INTEGER,
        tier            TEXT,           -- strong | mid | weak，命名用的是哪级键
        first_seen      TEXT,
        last_seen       TEXT,
        updated         TEXT
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_story_events_seen ON story_events(last_seen)",
    """
    CREATE TABLE IF NOT EXISTS runs (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        ts         TEXT NOT NULL,
        stage      TEXT NOT NULL,
        ok         INTEGER,
        detail     TEXT
    )
    """,
    # Per-source, per-day progress so an interrupted run (sleep / lock / logout)
    # resumes instead of restarting. See powerguard.py and daily.py.
    """
    CREATE TABLE IF NOT EXISTS checkpoints (
        run_date    TEXT NOT NULL,
        stage       TEXT NOT NULL,
        key         TEXT NOT NULL,
        ok          INTEGER,
        n_items     INTEGER DEFAULT 0,
        ts          TEXT,
        detail      TEXT,
        PRIMARY KEY (run_date, stage, key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS permission_issues (
        key        TEXT PRIMARY KEY,
        ts         TEXT NOT NULL,
        title      TEXT,
        impact     TEXT,
        howto      TEXT,
        resolved   INTEGER DEFAULT 0
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS meta (
        key   TEXT PRIMARY KEY,
        value TEXT
    )
    """,
    """
    CREATE VIRTUAL TABLE IF NOT EXISTS articles_fts USING fts5(
        title, raw_summary, body_text, source, tags,
        content='articles', content_rowid='id',
        tokenize="unicode61 remove_diacritics 2"
    )
    """,
    # keep FTS in sync
    """
    CREATE TRIGGER IF NOT EXISTS articles_ai AFTER INSERT ON articles BEGIN
        INSERT INTO articles_fts(rowid, title, raw_summary, body_text, source, tags)
        VALUES (new.id, new.title, new.raw_summary, new.body_text, new.source, new.tags);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS articles_ad AFTER DELETE ON articles BEGIN
        INSERT INTO articles_fts(articles_fts, rowid, title, raw_summary, body_text, source, tags)
        VALUES ('delete', old.id, old.title, old.raw_summary, old.body_text, old.source, old.tags);
    END
    """,
    """
    CREATE TRIGGER IF NOT EXISTS articles_au AFTER UPDATE ON articles BEGIN
        INSERT INTO articles_fts(articles_fts, rowid, title, raw_summary, body_text, source, tags)
        VALUES ('delete', old.id, old.title, old.raw_summary, old.body_text, old.source, old.tags);
        INSERT INTO articles_fts(rowid, title, raw_summary, body_text, source, tags)
        VALUES (new.id, new.title, new.raw_summary, new.body_text, new.source, new.tags);
    END
    """,
]


def connect(path: str | None = None) -> sqlite3.Connection:
    """Open (and lazily initialise) the database."""
    path = path or DB_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def _table_columns(conn: sqlite3.Connection, table: str) -> set[str]:
    try:
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _expected_columns(ddl: str) -> list[tuple[str, str]]:
    """Pull (name, type-ish) pairs out of a CREATE TABLE body."""
    body = ddl[ddl.index("(") + 1: ddl.rindex(")")]
    # Strip `--` line comments BEFORE splitting on commas. Our comments contain
    # commas (e.g. "-- 1|2|3 for insights, NULL for news"), which would
    # otherwise be parsed as a column boundary and invent a column named NULL
    # while swallowing the real columns that followed.
    body = re.sub(r"--[^\n]*", "", body)
    cols: list[str] = []
    depth = 0
    buf = ""
    for ch in body:
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            cols.append(buf)
            buf = ""
        else:
            buf += ch
    cols.append(buf)

    out = []
    for raw in cols:
        line = raw.strip()
        if not line:
            continue
        head = line.split()[0].upper()
        if head in ("PRIMARY", "FOREIGN", "UNIQUE", "CHECK", "CONSTRAINT"):
            continue
        parts = line.split(None, 1)
        name = parts[0].strip('"')
        decl = parts[1].strip() if len(parts) > 1 else "TEXT"
        # SQLite's ALTER TABLE ADD COLUMN rejects PRIMARY KEY and UNIQUE
        # outright, and rejects NOT NULL unless a DEFAULT is supplied. A column
        # added to a populated table cannot honour NOT NULL anyway (existing
        # rows would need a value), so drop those constraints for the ALTER —
        # freshly created tables still get the full DDL above.
        decl = re.sub(r"\bPRIMARY\s+KEY\b", "", decl, flags=re.I)
        decl = re.sub(r"\bAUTOINCREMENT\b", "", decl, flags=re.I)
        decl = re.sub(r"\bUNIQUE\b", "", decl, flags=re.I)
        decl = re.sub(r"\bREFERENCES\s+\w+\s*\([^)]*\)", "", decl, flags=re.I)
        if not re.search(r"\bDEFAULT\b", decl, flags=re.I):
            decl = re.sub(r"\bNOT\s+NULL\b", "", decl, flags=re.I)
        decl = re.sub(r"\s+", " ", decl).strip() or "TEXT"
        out.append((name, decl))
    return out


def _migrate(conn: sqlite3.Connection) -> list[str]:
    """Add columns that exist in DDL but not yet in the live table.

    `CREATE TABLE IF NOT EXISTS` silently does nothing on an existing table, so
    without this a schema change only shows up as a runtime OperationalError on
    the next insert. Data is preserved; nothing is dropped.
    """
    applied = []
    for stmt in DDL:
        s = stmt.strip()
        if not s.upper().startswith("CREATE TABLE"):
            continue
        m = re.search(r"CREATE TABLE IF NOT EXISTS\s+(\w+)", s, re.I)
        if not m:
            continue
        table = m.group(1)
        have = _table_columns(conn, table)
        if not have:
            continue                      # table did not exist; DDL just made it
        for name, decl in _expected_columns(s):
            if name not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {decl}")
                applied.append(f"{table}.{name}")
    if applied:
        conn.commit()
    return applied


def init(conn: sqlite3.Connection, *, verbose: bool = False) -> list[str]:
    for stmt in DDL:
        conn.execute(stmt)
    applied = _migrate(conn)
    if applied and verbose:
        print("migrated: " + ", ".join(applied))
    conn.execute(
        "INSERT OR REPLACE INTO meta(key, value) VALUES ('schema_version', ?)",
        (str(SCHEMA_VERSION),),
    )
    conn.commit()
    return applied


def get_meta(conn: sqlite3.Connection, key: str, default=None):
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?,?)", (key, str(value)))


def log_run(conn: sqlite3.Connection, stage: str, ok: bool, detail: str = "") -> None:
    conn.execute(
        "INSERT INTO runs(ts, stage, ok, detail) VALUES (?,?,?,?)",
        (utcnow(), stage, 1 if ok else 0, detail[:4000]),
    )
    conn.commit()


def record_permission_issue(conn, key: str, title: str, impact: str, howto: str) -> None:
    """Never fail silently: every blocked capability lands here and is shown to the user."""
    conn.execute(
        """INSERT INTO permission_issues(key, ts, title, impact, howto, resolved)
           VALUES (?,?,?,?,?,0)
           ON CONFLICT(key) DO UPDATE SET ts=excluded.ts, title=excluded.title,
                                          impact=excluded.impact, howto=excluded.howto,
                                          resolved=0""",
        (key, utcnow(), title, impact, howto),
    )
    conn.commit()


def clear_permission_issue(conn, key: str) -> None:
    conn.execute("UPDATE permission_issues SET resolved=1 WHERE key=?", (key,))
    conn.commit()


# --------------------------------------------------------------------------
# resume support
# --------------------------------------------------------------------------

def checkpoint_done(conn, run_date: str, stage: str, key: str) -> bool:
    row = conn.execute(
        "SELECT ok FROM checkpoints WHERE run_date=? AND stage=? AND key=?",
        (run_date, stage, key),
    ).fetchone()
    return bool(row and row["ok"])


def checkpoint_set(conn, run_date: str, stage: str, key: str, ok: bool,
                   n_items: int = 0, detail: str = "") -> None:
    conn.execute(
        """INSERT INTO checkpoints(run_date, stage, key, ok, n_items, ts, detail)
           VALUES (?,?,?,?,?,?,?)
           ON CONFLICT(run_date, stage, key) DO UPDATE SET
               ok=excluded.ok, n_items=excluded.n_items,
               ts=excluded.ts, detail=excluded.detail""",
        (run_date, stage, key, 1 if ok else 0, n_items, utcnow(), detail[:1000]),
    )
    conn.commit()


def checkpoint_summary(conn, run_date: str, stage: str) -> dict:
    rows = conn.execute(
        "SELECT key, ok, n_items FROM checkpoints WHERE run_date=? AND stage=?",
        (run_date, stage),
    ).fetchall()
    return {r["key"]: {"ok": bool(r["ok"]), "n": r["n_items"]} for r in rows}


def main() -> int:
    conn = connect()
    init(conn, verbose=True)
    tables = [
        r["name"]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        )
    ]
    print(f"DB ready: {DB_PATH}")
    print(f"schema_version={get_meta(conn, 'schema_version')}")
    print("tables:", ", ".join(tables))
    counts = {}
    for t in ("articles", "digests", "events", "published", "weights", "affinity"):
        counts[t] = conn.execute(f"SELECT COUNT(*) c FROM {t}").fetchone()["c"]
    print("rows:", counts)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
