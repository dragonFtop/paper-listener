"""paper.py / pipeline.py / venues.py / digest.py 的基础单元测试。"""

from __future__ import annotations

from datetime import date, datetime, timezone
from pathlib import Path

import pytest

from src.digest import write_digest
from src.paper import (Paper, arxiv_id_from_doi, normalize_doi,
                       normalize_title, title_hash)
from src.pipeline import _compile_terms, dedup, keyword_filter
from src.venues import (Venue, _next_ddl, _parse_ddl, load_venues,
                        match_venue, upcoming_deadlines)
from src.window import Window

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
    win = Window(datetime(2026, 11, 26, 8), datetime(2026, 11, 27, 8))
    path = write_digest([p], {"抓取": 1, "最终入选": 1}, window=win,
                        out_cfg={"dir": str(tmp_path)},
                        deadlines=[(v, date(2026, 9, 25))])
    text = path.read_text(encoding="utf-8")
    assert "检索窗口" in text
    assert "近期会议截稿提醒" in text and "ICLR" in text
    assert "`score: 8`" in text and "`重点刊物: S&P`" in text


# ---------- window.py ----------

def test_default_window_aligned_to_anchor():
    from src.window import resolve
    cfg = {"window": {"paper": {"anchor_hour": 8, "lookback_hours": 24}}}
    w = resolve(cfg, now=datetime(2026, 11, 27, 8, 20))
    assert w.start == datetime(2026, 11, 26, 8, 0)
    assert w.end == datetime(2026, 11, 27, 8, 0)
    assert w.hours == 24


def test_window_before_anchor_rolls_back():
    from src.window import resolve
    cfg = {"window": {"paper": {"anchor_hour": 8, "lookback_hours": 24}}}
    w = resolve(cfg, now=datetime(2026, 11, 27, 7, 50))
    assert w.end == datetime(2026, 11, 26, 8, 0)
    assert w.start == datetime(2026, 11, 25, 8, 0)


def test_backfill_extends_window_and_caps():
    from src.window import resolve
    cfg = {"window": {"paper": {"anchor_hour": 8, "lookback_hours": 24,
                                "max_backfill_days": 10}}}
    now = datetime(2026, 11, 27, 8, 20)
    # 停机 7 天：起点前移到上次运行前 1 小时
    w = resolve(cfg, now=now, last_success=datetime(2026, 11, 20, 9, 0))
    assert w.start == datetime(2026, 11, 20, 8, 0)
    # 停机过久：最多回补 10 天
    w2 = resolve(cfg, now=now, last_success=datetime(2026, 1, 1, 9, 0))
    assert w2.start == datetime(2026, 11, 17, 8, 0)


def test_window_contains_handles_granularity():
    from src.window import Window as W
    w = W(datetime(2026, 11, 26, 8), datetime(2026, 11, 27, 8))
    assert w.contains("2026-11-26")
    assert w.contains("2026-11-27")
    assert not w.contains("2026-11-25")
    assert w.contains("2026")                       # 仅年份：保留
    assert w.contains("")                           # 空值：保留
    assert w.contains("2026-11-26T09:00:00")
    assert not w.contains("2026-11-26T07:59:00")


# ---------- sources/rss.py ----------

RSS_XML = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>Feed</title>
  <item>
    <title>Multimodal model news &amp; notes</title>
    <link>https://example.com/a</link>
    <description>&lt;p&gt;Hello &lt;b&gt;world&lt;/b&gt;&lt;/p&gt;</description>
    <pubDate>Thu, 26 Nov 2026 23:30:00 +0000</pubDate>
  </item>
</channel></rss>"""

ATOM_XML = """<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <entry>
    <title>Atom entry</title>
    <link href="https://example.com/b"/>
    <summary>Summary text</summary>
    <updated>2026-11-27T01:00:00Z</updated>
  </entry>
</feed>"""


def test_parse_rss_item():
    from src.sources.rss import parse_feed
    items = parse_feed(RSS_XML, "Google News")
    assert len(items) == 1
    it = items[0]
    assert it.title == "Multimodal model news & notes"
    assert it.abstract == "Hello world"          # HTML 标签被清洗
    assert it.url == "https://example.com/a"
    assert it.source == "Google News"
    assert it.published.startswith("2026-11-26T23:30:00")


def test_parse_atom_entry():
    from src.sources.rss import parse_feed
    items = parse_feed(ATOM_XML, "Blog")
    assert len(items) == 1
    assert items[0].title == "Atom entry"
    assert items[0].url == "https://example.com/b"
    assert items[0].published.startswith("2026-11-27T01:00:00")


def test_news_window_filters_by_time():
    from src.sources.rss import parse_feed
    it = parse_feed(RSS_XML, "x")[0]
    w = Window(datetime(2026, 11, 26, 8, tzinfo=timezone.utc),
               datetime(2026, 11, 27, 8, tzinfo=timezone.utc))
    assert w.contains(it.published)


def test_write_digest_includes_news(tmp_path):
    win = Window(datetime(2026, 11, 26, 8), datetime(2026, 11, 27, 8))
    n = Paper(title="News Title", url="http://n", source="HN",
              abstract="news abstract", published="2026-11-26T10:00:00+00:00")
    path = write_digest([], {"新闻入选": 1}, win,
                        {"dir": str(tmp_path)}, news=[n])
    text = path.read_text(encoding="utf-8")
    assert "## 新闻与资讯" in text
    assert "[News Title](http://n)" in text and "news abstract" in text


# ---------- mailer.py ----------

def test_render_html_basic():
    from src.mailer import render_html
    md = ("# 标题\n\n## 小节\n\n"
          "- **[链接](https://x)** ｜ 来源\n  摘要 <b>\n\n---\n")
    html = render_html(md)
    assert "<h1" in html and "标题" in html
    assert '<a href="https://x"' in html
    assert "<li" in html and "摘要" in html
    assert "<hr" in html
    assert "&lt;b&gt;" in html          # HTML 被转义


def test_build_message_has_plain_and_html():
    from src.mailer import build_message
    cfg = {"user": "a@x.com", "to": ["b@y.com"], "cc": [], "from_name": "T"}
    msg, rcpts = build_message(cfg, "[D] s", "# Hi\n\nbody")
    assert msg["Subject"] == "[D] s"
    assert rcpts == ["b@y.com"]
    parts = [p.get_content_type() for p in msg.walk()]
    assert "text/plain" in parts and "text/html" in parts


def test_build_message_requires_recipient():
    from src.mailer import build_message
    with pytest.raises(RuntimeError):
        build_message({"user": "a@x.com", "to": []}, "s", "t")


def test_send_report_with_fake_smtp(tmp_path, monkeypatch):
    import src.mailer as m
    sent = {}

    class FakeSMTP:
        def __init__(self, host, port, timeout=None):
            sent["host"] = host

        def ehlo(self):
            pass

        def login(self, user, password):
            sent["login"] = (user, password)

        def send_message(self, msg, to_addrs=None):
            sent["msg"] = msg
            sent["rcpt"] = to_addrs

        def quit(self):
            pass

    monkeypatch.setattr(m.smtplib, "SMTP_SSL", FakeSMTP)
    monkeypatch.setenv("SMTP_PASSWORD", "pw")
    p = tmp_path / "d.md"
    p.write_text("# Hi", encoding="utf-8")
    cfg = {"host": "smtp.x.com", "port": 465, "ssl": True, "user": "a@x.com",
           "to": ["b@y.com"], "cc": [], "from_name": "T"}
    m.send_report(cfg, p, "2026-11-27", 2, 3)
    assert sent["host"] == "smtp.x.com"
    assert sent["login"] == ("a@x.com", "pw")
    assert sent["rcpt"] == ["b@y.com"]
    assert "论文 2 / 新闻 3" in sent["msg"].get("Subject")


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


# ---------- news_archive.py / weekly.py ----------

def test_news_archive_append_and_window(tmp_path):
    from src.news_archive import append, load_since
    arch = tmp_path / "news.jsonl"
    n = Paper(title="News A", url="http://n", source="量子位",
              published="2026-11-27T01:00:00+00:00")
    assert append(arch, [n]) == 1
    assert append(arch, []) == 0
    assert len(load_since(arch, "2000-01-01T00:00:00")) == 1
    assert load_since(arch, "2999-01-01T00:00:00") == []


def test_weekly_generates_markdown(tmp_path):
    from src import db, news_archive
    from src.weekly import run, week_label

    db_path = tmp_path / "p.db"
    conn = db.connect(db_path)
    db.upsert_papers(conn, [
        Paper(title="Paper A", doi="10.1/a", url="http://a",
              published="2026-11-26", source="IEEE S&P",
              topic="越狱攻击与防御", score=8.0, reason="相关"),
        Paper(title="Paper B", doi="10.1/b", url="http://b",
              published="2026-11-25", source="arXiv (cs.CR)",
              topic="安全对齐与护栏", score=6.0),
    ])
    conn.close()

    arch = tmp_path / "news.jsonl"
    news_archive.append(arch, [Paper(
        title="News A", url="http://n", source="量子位",
        published="2026-11-27T01:00:00+00:00", abstract="动态摘要")])

    cfg = {
        "state": {"db_file": str(db_path), "news_archive_file": str(arch)},
        "weekly": {"days": 7, "dir": str(tmp_path / "out")},
        "mail": {"enabled": False},
    }
    now = datetime.now()
    path = run(cfg, now=now)
    text = path.read_text(encoding="utf-8")

    assert path.name == f"{week_label(now)}.md"
    assert "本周概览" in text and "主题精选" in text
    assert "Paper A" in text and "越狱攻击与防御" in text
    assert "News A" in text and "本周动态" in text
    assert "未调用 LLM" in text


# ---------- 主题自选 / 粗筛兼容 ----------

def test_keyword_filter_accepts_flat_list():
    from src.pipeline import keyword_filter
    a = Paper(title="LLM agent planning", abstract="...")
    b = Paper(title="Cooking recipes", abstract="...")
    assert keyword_filter([a, b], ["llm agent"]) == [a]
    assert keyword_filter([a, b], []) == [a, b]
    assert keyword_filter([a, b], {"x": []}) == [a, b]   # 空组不生效


def test_build_system_prompt_uses_research_cfg():
    from src.llm import DEFAULT_RESEARCH, build_system_prompt
    assert DEFAULT_RESEARCH["name"] in build_system_prompt()
    custom = {"name": "AI 智能体安全", "relevant": "工具调用越权"}
    prompt = build_system_prompt(custom, topic_hint="MCP 协议")
    assert "AI 智能体安全" in prompt and "工具调用越权" in prompt
    assert "MCP 协议" in prompt


# ---------- 批量打分与缓存 ----------

def test_judge_batch_parses_json_array(monkeypatch):
    import src.llm as llm_mod
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "choices": [{"message": {"content":
                    '```json\n[{"i":0,"score":8,"reason":"相关"},'
                    '{"i":1,"score":3,"reason":"无关"}]\n```'}}],
                "usage": {"total_tokens": 321},
            }

    def fake_post(*a, **kw):
        captured["body"] = kw.get("json")
        return FakeResp()

    monkeypatch.setattr(llm_mod.requests, "post", fake_post)
    items = [Paper(title="A", abstract="x" * 1000), Paper(title="B", abstract="y")]
    out, tokens = llm_mod._judge_batch(items, "sys", "http://x/v1", "k", "m", 240)
    assert out[0] == (8.0, "相关") and out[1] == (3.0, "无关")
    assert tokens == 321
    user = captured["body"]["messages"][1]["content"]
    assert "x" * 240 in user and "x" * 241 not in user   # 摘要按配置截断


def test_llm_cache_roundtrip(tmp_path):
    from src.db import cache_get, cache_put, cache_purge, connect
    conn = connect(tmp_path / "t.db")
    cache_put(conn, [("h1", 7.0, "相关"), ("h2", 3.0, "无关")])
    got = cache_get(conn, ["h1", "h2", "h3"])
    assert got["h1"] == (7.0, "相关") and got["h2"] == (3.0, "无关")
    assert "h3" not in got
    assert cache_purge(conn, days=30) == 0        # 刚写入不过期
    conn.close()


def test_score_and_filter_batches_and_caches(tmp_path, monkeypatch):
    import src.llm as llm_mod

    calls = []

    def fake_judge(items, system_prompt, base_url, api_key, model,
                   summary_chars, retries=2):
        calls.append(len(items))
        return ({i: (9.0, "相关") for i in range(len(items))}, 100)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(llm_mod, "_judge_batch", fake_judge)
    papers = [Paper(title=f"P{i}", abstract="abs" * 500) for i in range(60)]
    cfg = {"threshold": 6, "batch_size": 25, "summary_chars": 240,
           "cache_db": str(tmp_path / "c.db"),
           "token_usage_file": str(tmp_path / "usage.json"),
           "token_budget_daily": 100000}

    st: dict = {}
    kept = llm_mod.score_and_filter(papers, cfg, stats=st)
    assert len(kept) == 60
    assert calls == [25, 25, 10]                  # 3 批，而不是 60 次请求
    assert all(p.score == 9.0 for p in kept)
    assert st["LLM打分"] == 60 and st["token本次"] == 300

    # 第二次全部命中缓存，不再请求
    calls.clear()
    papers2 = [Paper(title=f"P{i}", abstract="abs" * 500) for i in range(60)]
    st2: dict = {}
    llm_mod.score_and_filter(papers2, cfg, stats=st2)
    assert calls == []
    assert all(p.score == 9.0 for p in papers2)
    assert st2["LLM缓存命中"] == 60 and st2["token本次"] == 0


# ---------- 摘要中译 ----------

def test_translate_mymemory_parses(monkeypatch):
    import src.translate as tr

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {"responseData": {"translatedText": "中文译文 &amp; 更多"},
                    "quotaFinished": False}

    monkeypatch.setattr(tr.requests, "get", lambda *a, **kw: FakeResp())
    out = tr.translate_texts(["English abstract"], {"provider": "mymemory", "delay": 0})
    assert out == ["中文译文 & 更多"]


def test_translate_keeps_original_on_error(monkeypatch):
    import src.translate as tr

    def boom(*a, **kw):
        raise OSError("network down")

    monkeypatch.setattr(tr.requests, "get", boom)
    out = tr.translate_texts(["keep me"], {"provider": "mymemory", "delay": 0})
    assert out == ["keep me"]


def test_attach_translations_sets_field(monkeypatch):
    import src.translate as tr
    monkeypatch.setattr(tr, "translate_texts",
                        lambda texts, cfg, llm=None: [f"译:{t}" for t in texts])
    p = Paper(title="T", abstract="abc")
    assert tr.attach_translations([p], {"enabled": True}) == 1
    assert p.abstract_zh == "译:abc"


def test_digest_prefers_chinese_abstract(tmp_path):
    win = Window(datetime(2026, 11, 26, 8), datetime(2026, 11, 27, 8))
    p = Paper(title="P", abstract="English abstract", abstract_zh="中文摘要")
    path = write_digest([p], {}, win, {"dir": str(tmp_path)})
    text = path.read_text(encoding="utf-8")
    assert "**摘要（中文）**：中文摘要" in text
    assert "English abstract" not in text


# ---------- 回溯扫描区间 / 自定义关键词组 ----------

def test_parse_month_boundaries():
    from src.scan import parse_month
    assert parse_month("2024-06") == date(2024, 6, 1)
    assert parse_month("2024-06", as_end=True) == date(2024, 6, 30)
    assert parse_month("2024-02", as_end=True) == date(2024, 2, 29)   # 闰年
    assert parse_month("2024-12", as_end=True) == date(2024, 12, 31)
    assert parse_month("2024-13") is None
    assert parse_month("") is None
    assert parse_month("2024/7") == date(2024, 7, 1)


def test_resolve_scan_range_custom():
    from src.scan import resolve_range
    s, e = resolve_range({"scan": {"start": "2023-03", "end": "2024-05"}},
                         today=date(2026, 11, 27))
    assert s == date(2023, 3, 1) and e == date(2024, 5, 31)


def test_resolve_scan_range_default_24_months():
    from src.scan import resolve_range
    s, e = resolve_range({}, today=date(2026, 3, 15))
    assert e == date(2026, 3, 15)
    assert s == date(2024, 3, 1)


def test_scan_range_validation():
    from src.scan import month_range_error
    assert month_range_error("2024-06", "2023-01")        # 起点晚于终点
    assert month_range_error("2024-13", "")               # 非法月份
    assert month_range_error("", "2024-1-1")              # 格式错误
    assert month_range_error("", "") is None              # 留空 = 默认区间
    assert month_range_error("2024-01", "2024-01") is None


def test_write_scan_range_preserves_other_config(tmp_path):
    from src.scan import write_range_to
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        "foo: 1\nscan:\n  start: ''  # 说明\n  end: ''\n  max_results: 10\nweb:\n  port: 5000\n",
        encoding="utf-8")
    write_range_to(cfg, "2024-01", "2024-12")
    text = cfg.read_text(encoding="utf-8")
    assert "start: '2024-01'" in text and "end: '2024-12'" in text
    assert "foo: 1" in text and "web:" in text and "max_results: 10" in text


def test_keyword_filter_custom_group_names():
    from src.pipeline import keyword_filter
    p1 = Paper(title="Multimodal jailbreak", abstract="")
    p2 = Paper(title="Multimodal benchmark", abstract="")
    kw = {"视觉模态": ["multimodal"], "风险行为": ["jailbreak"]}
    assert keyword_filter([p1, p2], kw) == [p1]


# ---------- 日志 / 告警 / 运行记录 ----------

def test_logger_writes_timestamped_lines(tmp_path):
    import sys as _sys
    from src import logger

    out, err = _sys.stdout, _sys.stderr
    try:
        logger.setup(str(tmp_path / "app.log"))
        print("抓取失败：超时")
        print("普通信息")
        _sys.stdout.flush()
    finally:
        _sys.stdout, _sys.stderr = out, err

    text = (tmp_path / "app.log").read_text(encoding="utf-8")
    assert "[ERROR]" in text and "抓取失败" in text
    assert "[INFO]" in text and "普通信息" in text


def test_notify_failure_disabled_is_noop():
    from src.mailer import notify_failure
    assert notify_failure({"enabled": False}, "x") is False
    assert notify_failure({"enabled": True, "alert_on_failure": False}, "x") is False


def test_recent_scans_returns_parsed_stats(tmp_path):
    from src.db import connect, recent_scans, record_scan
    conn = connect(tmp_path / "d.db")
    record_scan(conn, "daily", {"token本次": 123})
    record_scan(conn, "daily", {"token本次": 456})
    rows = recent_scans(conn, 5)
    assert [r["stats"]["token本次"] for r in rows] == [456, 123]
    assert len(recent_scans(conn, 5, "backfill")) == 0
    conn.close()


def test_score_and_filter_respects_budget(tmp_path, monkeypatch):
    import src.llm as llm_mod
    calls = []

    def fake_judge(items, *a, **kw):
        calls.append(len(items))
        return ({i: (5.0, "低") for i in range(len(items))}, 40000)

    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setattr(llm_mod, "_judge_batch", fake_judge)
    papers = [Paper(title=f"P{i}") for i in range(50)]
    cfg = {"threshold": 6, "batch_size": 25,
           "cache_db": str(tmp_path / "c.db"),
           "token_usage_file": str(tmp_path / "usage.json"),
           "token_budget_daily": 30000}
    kept = llm_mod.score_and_filter(papers, cfg)
    assert len(calls) == 1                        # 首批即超预算
    # 已评分的 25 篇低于阈值被过滤，未评分的 25 篇保留
    assert len(kept) == 25 and all(p.score is None for p in kept)
