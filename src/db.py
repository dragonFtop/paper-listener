"""SQLite 持久化：papers 表（论文）+ scans 表（扫描记录）。Web 应用的数据源。"""

from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from pathlib import Path

from .paper import Paper

_SCHEMA = """
CREATE TABLE IF NOT EXISTS papers (
    key        TEXT PRIMARY KEY,
    title      TEXT NOT NULL,
    authors    TEXT DEFAULT '',      -- JSON 数组
    abstract   TEXT DEFAULT '',
    url        TEXT DEFAULT '',
    published  TEXT DEFAULT '',
    source     TEXT DEFAULT '',
    doi        TEXT DEFAULT '',
    arxiv_id   TEXT DEFAULT '',
    score      REAL,
    reason     TEXT DEFAULT '',
    venue_tag  TEXT DEFAULT '',
    topic      TEXT DEFAULT '',
    first_seen TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS scans (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    type        TEXT NOT NULL,       -- daily / backfill
    started_at  TEXT NOT NULL,
    finished_at TEXT DEFAULT '',
    stats       TEXT DEFAULT ''      -- JSON
);
CREATE TABLE IF NOT EXISTS llm_cache (
    hash       TEXT PRIMARY KEY,     -- 主题提示+标题+摘要的指纹
    score      REAL,
    reason     TEXT DEFAULT '',
    created_at TEXT DEFAULT ''
);
"""


def connect(db_path: str | Path) -> sqlite3.Connection:
    """打开（必要时创建并初始化）数据库，返回连接。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.executescript(_SCHEMA)
    return conn


def upsert_papers(conn: sqlite3.Connection, papers: list[Paper]) -> int:
    """按 key  upsert；已存在的论文仅补充更全的字段（不覆盖已有 LLM 评分/主题）。"""
    now = datetime.now().isoformat(timespec="seconds")
    rows = []
    for p in papers:
        rows.append((
            p.key, p.title, json.dumps(p.authors, ensure_ascii=False),
            p.abstract, p.url, p.published, p.source, p.doi, p.arxiv_id,
            p.score, p.reason, p.venue_tag, p.topic, now,
        ))
    conn.executemany(
        """INSERT INTO papers (key, title, authors, abstract, url, published,
                              source, doi, arxiv_id, score, reason,
                              venue_tag, topic, first_seen)
           VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
           ON CONFLICT(key) DO UPDATE SET
             title     = excluded.title,
             authors   = excluded.authors,
             abstract  = CASE WHEN excluded.abstract != '' THEN excluded.abstract
                              ELSE papers.abstract END,
             url       = CASE WHEN excluded.url != '' THEN excluded.url
                              ELSE papers.url END,
             published = CASE WHEN excluded.published != '' THEN excluded.published
                              ELSE papers.published END,
             source    = CASE WHEN excluded.source != '' THEN excluded.source
                              ELSE papers.source END,
             score     = COALESCE(papers.score, excluded.score),
             reason    = CASE WHEN papers.reason != '' THEN papers.reason
                              ELSE excluded.reason END,
             venue_tag = CASE WHEN papers.venue_tag != '' THEN papers.venue_tag
                              ELSE excluded.venue_tag END,
             topic     = CASE WHEN papers.topic != '' THEN papers.topic
                              ELSE excluded.topic END
        """, rows)
    conn.commit()
    return len(rows)


def record_scan(conn: sqlite3.Connection, scan_type: str,
                stats: dict, started_at: str | None = None) -> int:
    started = started_at or datetime.now().isoformat(timespec="seconds")
    cur = conn.execute(
        "INSERT INTO scans (type, started_at, finished_at, stats) VALUES (?,?,?,?)",
        (scan_type, started, datetime.now().isoformat(timespec="seconds"),
         json.dumps(stats, ensure_ascii=False)))
    conn.commit()
    return int(cur.lastrowid)


def last_scan(conn: sqlite3.Connection, scan_type: str | None = None) -> dict | None:
    if scan_type:
        row = conn.execute(
            "SELECT * FROM scans WHERE type=? ORDER BY id DESC LIMIT 1",
            (scan_type,)).fetchone()
    else:
        row = conn.execute("SELECT * FROM scans ORDER BY id DESC LIMIT 1").fetchone()
    if not row:
        return None
    d = dict(row)
    try:
        d["stats"] = json.loads(d.get("stats") or "{}")
    except json.JSONDecodeError:
        d["stats"] = {}
    return d


def recent_scans(conn: sqlite3.Connection, limit: int = 14,
                 scan_type: str | None = "daily") -> list[dict]:
    """最近若干次扫描记录（新→旧），stats 已解析为 dict。"""
    if scan_type:
        rows = conn.execute(
            "SELECT * FROM scans WHERE type=? ORDER BY id DESC LIMIT ?",
            (scan_type, limit)).fetchall()
    else:
        rows = conn.execute(
            "SELECT * FROM scans ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["stats"] = json.loads(d.get("stats") or "{}")
        except json.JSONDecodeError:
            d["stats"] = {}
        out.append(d)
    return out


def _rows_to_papers(rows) -> list[dict]:
    out = []
    for r in rows:
        d = dict(r)
        try:
            d["authors"] = json.loads(d.get("authors") or "[]")
        except json.JSONDecodeError:
            d["authors"] = []
        out.append(d)
    return out


def query_papers(conn: sqlite3.Connection, topic: str = "", venue: str = "",
                 limit: int = 200, offset: int = 0) -> list[dict]:
    sql = "SELECT * FROM papers"
    cond, args = [], []
    if topic:
        cond.append("topic = ?")
        args.append(topic)
    if venue:
        cond.append("venue_tag = ?")
        args.append(venue)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    sql += " ORDER BY published DESC, first_seen DESC LIMIT ? OFFSET ?"
    args += [limit, offset]
    return _rows_to_papers(conn.execute(sql, args).fetchall())


def count_papers(conn: sqlite3.Connection, topic: str = "", venue: str = "") -> int:
    sql = "SELECT COUNT(*) c FROM papers"
    cond, args = [], []
    if topic:
        cond.append("topic = ?")
        args.append(topic)
    if venue:
        cond.append("venue_tag = ?")
        args.append(venue)
    if cond:
        sql += " WHERE " + " AND ".join(cond)
    return conn.execute(sql, args).fetchone()["c"]


def papers_since(conn: sqlite3.Connection, since_iso: str,
                 limit: int = 5000) -> list[dict]:
    """取 first_seen >= since_iso 的论文（周报汇总用），按发布时间倒序。"""
    rows = conn.execute(
        "SELECT * FROM papers WHERE first_seen >= ? "
        "ORDER BY published DESC, first_seen DESC LIMIT ?",
        (since_iso, limit)).fetchall()
    return _rows_to_papers(rows)


def stats_all(conn: sqlite3.Connection) -> dict:
    """全库统计：总量、按主题/刊物/月份计数（均按数量降序）。"""
    total = conn.execute("SELECT COUNT(*) c FROM papers").fetchone()["c"]

    def grouped(field: str, n: int = 50) -> list[tuple[str, int]]:
        rows = conn.execute(
            f"SELECT COALESCE(NULLIF({field},''),'未标注') k, COUNT(*) c "
            f"FROM papers GROUP BY k ORDER BY c DESC LIMIT ?", (n,)).fetchall()
        return [(r["k"], r["c"]) for r in rows]

    months = conn.execute(
        "SELECT substr(published,1,7) m, COUNT(*) c FROM papers "
        "WHERE published != '' GROUP BY m ORDER BY m DESC LIMIT 24").fetchall()
    venue_papers = conn.execute(
        "SELECT COUNT(*) c FROM papers WHERE venue_tag != ''").fetchone()["c"]
    return {
        "total": total,
        "venue_papers": venue_papers,
        "arxiv_papers": total - venue_papers,
        "by_topic": grouped("topic"),
        "by_venue": grouped("venue_tag"),
        "by_month": [(r["m"], r["c"]) for r in months],
    }


def update_topics(conn: sqlite3.Connection, updates: dict[str, str]) -> int:
    """批量更新论文主题：{paper_key: topic}。"""
    conn.executemany("UPDATE papers SET topic=? WHERE key=?",
                     [(t, k) for k, t in updates.items()])
    conn.commit()
    return len(updates)


def cache_get(conn: sqlite3.Connection,
              hashes: list[str]) -> dict[str, tuple[float, str]]:
    """按指纹批量取 LLM 打分缓存。"""
    if not hashes:
        return {}
    out: dict[str, tuple[float, str]] = {}
    for i in range(0, len(hashes), 500):        # 避免 SQLite 变量上限
        chunk = hashes[i:i + 500]
        ph = ",".join("?" * len(chunk))
        rows = conn.execute(
            f"SELECT hash, score, reason FROM llm_cache WHERE hash IN ({ph})",
            chunk).fetchall()
        for r in rows:
            if r["score"] is not None:
                out[r["hash"]] = (float(r["score"]), r["reason"] or "")
    return out


def cache_put(conn: sqlite3.Connection,
              items: list[tuple[str, float, str]]) -> None:
    """写入打分缓存：[(hash, score, reason)]。"""
    if not items:
        return
    now = datetime.now().isoformat(timespec="seconds")
    conn.executemany(
        "INSERT OR REPLACE INTO llm_cache (hash, score, reason, created_at) "
        "VALUES (?,?,?,?)",
        [(h, s, r, now) for h, s, r in items])
    conn.commit()


def cache_purge(conn: sqlite3.Connection, days: int = 30) -> int:
    """清理超过 N 天的缓存，防止无限增长。"""
    from datetime import timedelta
    cutoff = (datetime.now() - timedelta(days=max(1, days))).isoformat(timespec="seconds")
    cur = conn.execute("DELETE FROM llm_cache WHERE created_at != '' AND created_at < ?",
                       (cutoff,))
    conn.commit()
    return cur.rowcount


def papers_for_refine(conn: sqlite3.Connection, limit: int = 300) -> list[Paper]:
    """取最近入库的论文用于 LLM 精修分类（优先「其他」类）。"""
    rows = conn.execute(
        "SELECT * FROM papers ORDER BY (topic='其他' OR topic='') DESC, "
        "published DESC LIMIT ?", (limit,)).fetchall()
    papers = []
    for d in _rows_to_papers(rows):
        papers.append(Paper(
            title=d["title"], authors=d["authors"], abstract=d["abstract"],
            url=d["url"], published=d["published"], source=d["source"],
            doi=d["doi"], arxiv_id=d["arxiv_id"], score=d["score"],
            reason=d["reason"], venue_tag=d["venue_tag"], topic=d["topic"]))
    return papers
