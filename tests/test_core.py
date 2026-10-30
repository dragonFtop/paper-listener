"""paper.py / pipeline.py / venues.py / digest.py 的基础单元测试。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

import pytest

from src.digest import write_digest
from src.paper import (Paper, arxiv_id_from_doi, normalize_doi,
                       normalize_title, title_hash)
from src.pipeline import _compile_terms, dedup, keyword_filter
from src.venues import (Venue, _next_ddl, _parse_ddl, load_venues,
                        match_venue, upcoming_deadlines)

XLSX = Path(__file__).resolve().parent.parent / "重要期刊会议时间表.xlsx"


# ---------- paper.py ----------

def test_normalize_doi():
    assert normalize_doi("HTTPS://DOI.ORG/10.48550/arXiv.2401.00001") == "10.48550/arxiv.2401.00001"
    assert normalize_doi("doi:10.1000/XYZ") == "10.1000/xyz"
    assert normalize_doi("") == ""


def test_arxiv_id_from_doi():
    assert arxiv_id_from_doi("10.48550/arxiv.2401.00001") == "2401.00001"
    assert arxiv_id_from_doi("10.1000/xyz") == ""


def test_paper_key_priority():
    p = Paper(title="T", doi="10.1/a", arxiv_id="2401.00001v2")
    assert p.key == "doi:10.1/a"
    p2 = Paper(title="T", arxiv_id="2401.00001v2")
    assert p2.key == "arxiv:2401.00001"  # 去版本号
    p3 = Paper(title="Hello World!")
    assert p3.key == "title:" + title_hash("Hello World!")


# ---------- pipeline.py ----------

def test_dedup_across_sources():
    a = Paper(title="Same Paper", doi="10.1/x")
    b = Paper(title="Same Paper!", doi="10.1/x")   # DOI 重复
    c = Paper(title="same paper")                   # 标题归一化重复
    d = Paper(title="Different", arxiv_id="2401.00001v1")
    e = Paper(title="Different v2", arxiv_id="2401.00001v2")  # arXiv ID 去版本后重复
    assert len(dedup([a, b, c, d, e])) == 2


def test_compile_terms_word_boundary():
    # 短缩写需左词边界：VLM 不应命中 "XVLM"，但应命中复数 "VLMs"
    pat = _compile_terms(["VLM"])
    assert pat.search("a vlm paper")
    assert pat.search("vlms are")
    assert not pat.search("xvlm")
    # 普通词允许子串（复数）：jailbreaks 命中 jailbreak
    assert _compile_terms(["jailbreak"]).search("jailbreaks")


def test_keyword_filter_requires_both_groups():
    kw = {"modality": ["multimodal"], "safety": ["jailbreak"]}
    hit = Paper(title="Multimodal jailbreak attack", abstract="...")
    only_mod = Paper(title="Multimodal benchmark", abstract="great")
    only_safe = Paper(title="Text jailbreak", abstract="llm only")
    assert keyword_filter([hit, only_mod, only_safe], kw) == [hit]


# ---------- venues.py ----------

@pytest.mark.parametrize("text,expected", [
    ("每年 9 月 20 日前后", (9, 20, "")),
    ("每年 11 月 前后", (11, 1, "")),
    ("每年 2月 前后", (2, 1, "")),
    ("单数年 3月初 前后", (3, 1, "odd")),
    ("每年 10 月 中旬", (10, 15, "")),
    ("每年 5 月下旬 前后", (5, 25, "")),
    ("每年下半年", (0, 0, "")),
    ("", (0, 0, "")),
])
def test_parse_ddl(text, expected):
    assert _parse_ddl(text) == expected


def test_next_ddl_rolls_over_year():
    today = date(2026, 8, 22)
    assert _next_ddl(9, 20, "", today) == date(2026, 9, 20)
    assert _next_ddl(1, 30, "", today) == date(2027, 1, 30)
    # 单数年会议：2026 是偶数年，下一次在 2027
    assert _next_ddl(3, 1, "odd", today) == date(2027, 3, 1)


def test_upcoming_deadlines_window():
    venues = [
        Venue("会议", "人工智能", "CONF-A", "A", ddl_text="每年 9 月 20 日前后"),
        Venue("会议", "人工智能", "CONF-B", "B", ddl_text="每年 6 月 1 日前后"),
        Venue("期刊", "人工智能", "J", "J"),
    ]
    today = date(2026, 8, 22)
    hits = upcoming_deadlines(venues, within_days=60, today=today)
    assert [v.abbr for v, _ in hits] == ["CONF-A"]  # CONF-B 在窗口外，期刊不参与


def test_load_and_match_real_xlsx():
    venues = load_venues(XLSX)
    assert len(venues) > 30
    v = match_venue("IEEE Transactions on Pattern Analysis and Machine Intelligence", venues)
    assert v is not None and v.abbr == "TPAMI"
    assert match_venue("arXiv (cs.CR)", venues) is None
    assert match_venue("Some Random Workshop", venues) is None


# ---------- digest.py ----------

def test_write_digest_with_badges_and_deadlines(tmp_path):
    p = Paper(title="A Paper", url="http://x", source="IEEE S&P",
              score=8.0, reason="相关", venue_tag="S&P", abstract="abs")
    v = Venue("会议", "人工智能", "ICLR", "ICLR", ddl_text="每年 9 月底 前后")
    path = write_digest([p], {"抓取": 1, "最终入选": 1}, days=3,
                        out_cfg={"dir": str(tmp_path)},
                        deadlines=[(v, date(2026, 9, 25))])
    text = path.read_text(encoding="utf-8")
    assert "近期会议截稿提醒" in text and "ICLR" in text
    assert "`score: 8`" in text and "`重点刊物: S&P`" in text


# ---------- topics.py ----------

def test_classify_paper_picks_best_bucket():
    from src.topics import OTHER, classify_paper
    topics = {
        "越狱攻击与防御": ["jailbreak", "prompt injection"],
        "隐私与后门": ["privacy", "backdoor"],
    }
    p = Paper(title="Jailbreak attacks on multimodal models",
              abstract="We study jailbreak and prompt injection.")
    assert classify_paper(p, topics) == "越狱攻击与防御"
    p2 = Paper(title="Backdoor in vision-language models",
               abstract="privacy risk of backdoor attacks")
    assert classify_paper(p2, topics) == "隐私与后门"
    p3 = Paper(title="A survey of cooking recipes", abstract="tasty food")
    assert classify_paper(p3, topics) == OTHER
    assert classify_paper(p3, {}) == ""


def test_classify_paper_title_weight():
    from src.topics import classify_paper
    topics = {"A桶": ["alpha"], "B桶": ["beta"]}
    # 摘要里 beta 出现 2 次，标题里 alpha 出现 1 次（×2），打平后先出现的桶胜出靠更多命中
    p = Paper(title="alpha study", abstract="beta beta alpha alpha")
    assert classify_paper(p, topics) == "A桶"


# ---------- db.py ----------

def _make_db(tmp_path):
    from src.db import connect
    return connect(tmp_path / "t.db")


def test_db_upsert_and_query(tmp_path):
    from src.db import query_papers, stats_all, upsert_papers
    conn = _make_db(tmp_path)
    p1 = Paper(title="Paper A", authors=["X", "Y"], doi="10.1/a",
               published="2026-08-01", source="IEEE S&P",
               venue_tag="S&P", topic="越狱攻击与防御", score=8.0)
    p2 = Paper(title="Paper B", arxiv_id="2401.00001v2",
               published="2026-07-15", topic="其他")
    assert upsert_papers(conn, [p1, p2]) == 2

    # 重复 upsert 不产生新行，且不覆盖已有 topic
    p1b = Paper(title="Paper A", doi="10.1/a", published="2026-08-01")
    upsert_papers(conn, [p1b])
    stats = stats_all(conn)
    assert stats["total"] == 2
    assert dict(stats["by_topic"])["越狱攻击与防御"] == 1

    rows = query_papers(conn, topic="其他")
    assert len(rows) == 1 and rows[0]["title"] == "Paper B"
    assert rows[0]["arxiv_id"] == "2401.00001v2"
    conn.close()


def test_db_record_and_last_scan(tmp_path):
    from src.db import last_scan, record_scan
    conn = _make_db(tmp_path)
    record_scan(conn, "daily", {"抓取": 5})
    record_scan(conn, "backfill", {"抓取": 100})
    assert last_scan(conn, "daily")["stats"]["抓取"] == 5
    assert last_scan(conn)["type"] == "backfill"
    assert last_scan(conn, "nonexist") is None
    conn.close()


def test_db_update_topics_and_refine_order(tmp_path):
    from src.db import papers_for_refine, update_topics, upsert_papers
    conn = _make_db(tmp_path)
    a = Paper(title="A", doi="10.1/a", topic="越狱攻击与防御", published="2026-01-01")
    b = Paper(title="B", doi="10.1/b", topic="其他", published="2025-01-01")
    upsert_papers(conn, [a, b])
    # 「其他」类优先被精修
    papers = papers_for_refine(conn, 10)
    assert papers[0].title == "B"
    update_topics(conn, {b.key: "隐私与后门"})
    conn.close()


# ---------- scan.py（不触网，仅验证空检索式时的早退与错误） ----------

def test_backfill_scan_requires_sources(tmp_path, monkeypatch):
    from src.scan import backfill_scan
    import src.scan as scan_mod
    monkeypatch.setattr(scan_mod, "load_monitored_sources", lambda cfg: [])
    cfg = {"scan": {"years": 2}, "state": {"db_file": str(tmp_path / "x.db")}}
    try:
        backfill_scan(cfg)
        assert False, "应抛出 RuntimeError"
    except RuntimeError as e:
        assert "没有可用的监控刊物" in str(e)


# ---------- venue_sources.py（离线匹配逻辑） ----------

def test_pick_source_ids_series_and_instances():
    from src.venue_sources import pick_source_ids
    results = [
        {"id": "https://openalex.org/S1",
         "display_name": "2022 IEEE/CVF Conference on Computer Vision and Pattern Recognition (CVPR)"},
        {"id": "https://openalex.org/S2",
         "display_name": "2023 IEEE/CVF Conference on Computer Vision and Pattern Recognition (CVPR)"},
        {"id": "https://openalex.org/S3", "display_name": "Journal of Unrelated Topics"},
    ]
    ids = pick_source_ids(
        results, "IEEE/CVF Computer Vision and Pattern Recognition Conference", "CVPR")
    assert ids == ["S1", "S2"]  # 两个年份实例都命中，不相关的排除


def test_pick_source_ids_fallback_first_result():
    from src.venue_sources import pick_source_ids
    results = [{"id": "https://openalex.org/S9", "display_name": "Something Else"}]
    assert pick_source_ids(results, "完全不相关的名字 Xyz", "") == ["S9"]
    assert pick_source_ids([], "X", "") == []


def test_monitored_venues_filters_categories():
    from src.venue_sources import monitored_venues
    cfg = {"venues": {"file": str(XLSX), "categories": ["人工智能"]}}
    vs = monitored_venues(cfg)
    assert vs and all(v.category == "人工智能" for v in vs)
    assert any(v.abbr == "TPAMI" for v in vs)


# ---------- dblp.py / crossref.py（离线解析逻辑） ----------

def test_dblp_venue_key():
    from src.sources.dblp import venue_key
    assert venue_key("http://dblp.uni-trier.de/db/journals/tdsc/") == "streams/journals/tdsc"
    assert venue_key("https://dblp.uni-trier.de/db/conf/iclr/index.html") == "streams/conf/iclr"
    assert venue_key("https://dblp.org/db/conf/ccs/") == "streams/conf/ccs"
    assert venue_key("") == ""
    assert venue_key("https://example.com/foo") == ""


def test_dblp_parse_hit():
    from src.sources.dblp import _parse_hit
    info = {"title": "SoK: Multimodal Safety.",
            "authors": {"author": [{"text": "Alice"}, "Bob"]},
            "year": "2026", "doi": "10.1109/TIFS.2026.1", "ee": "https://doi.org/x"}
    it = _parse_hit(info)
    assert it["title"] == "SoK: Multimodal Safety"  # 去尾部句点
    assert it["authors"] == ["Alice", "Bob"]
    assert it["year"] == "2026" and it["doi"] == "10.1109/tifs.2026.1"
    assert _parse_hit({"title": ""}) is None


def test_crossref_clean_abstract_and_date():
    from src.sources.crossref import _clean_abstract, _date_parts
    assert _clean_abstract("<jats:p>Hello <jats:italic>world</jats:italic>.</jats:p>") \
        == "Hello world ."
    msg = {"published-online": {"date-parts": [[2026, 3, 5]]}}
    assert _date_parts(msg) == "2026-03-05"
    assert _date_parts({"issued": {"date-parts": [[2025]]}}) == "2025-01-01"
    assert _date_parts({}) == ""
