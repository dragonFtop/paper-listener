"""回溯扫描：一键抓取近 N 年指定刊物范围内符合主题的论文，分类并入库。"""

from __future__ import annotations

from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable

from . import db, llm, topics as topics_mod
from . import venues as venues_mod
from .pipeline import dedup, keyword_filter
from .sources import dblp, openalex
from .venue_sources import load_monitored_sources, monitored_venues

ProgressCb = Callable[[str, int, int], None]
# progress_cb(阶段描述, 已完成数, 总数)：总数未知时传 0


def backfill_scan(cfg: dict, progress_cb: ProgressCb | None = None) -> dict:
    """执行回溯扫描，返回统计 dict（总量、按主题/刊物/月份计数）。"""
    def report(stage: str, done: int = 0, total: int = 0) -> None:
        if progress_cb:
            progress_cb(stage, done, total)
        print(f"  [scan] {stage} {done}/{total or '?'}")

    started_at = datetime.now().isoformat(timespec="seconds")
    scan_cfg = cfg.get("scan", {})
    years = int(scan_cfg.get("years", 2))
    max_results = int(scan_cfg.get("max_results", 20000))
    end = date.today()
    start = end - timedelta(days=365 * years)

    report(f"解析监控刊物（{start} ~ {end}）")
    oa_cfg = cfg.get("sources", {}).get("openalex", {})
    mailto = oa_cfg.get("mailto", "") or ""
    kw = cfg.get("keywords", {})
    dblp_cfg = cfg.get("sources", {}).get("dblp", {})
    use_dblp = dblp_cfg.get("enabled", False)

    if use_dblp:
        # DBLP 路径：按刊物 TOC 精确抓取，无配额限制；内部已做标题预筛+摘要终筛
        vlist = monitored_venues(cfg)
        if not vlist:
            raise RuntimeError("监控刊物为空，请检查 xlsx 刊物表与 venues.categories 配置")
        papers = dblp.fetch(vlist, start, kw, mailto=mailto,
                            enrich_max=int(dblp_cfg.get("full_enrich_max", 30000)),
                            crossref_fallback=int(dblp_cfg.get("crossref_fallback", 30)),
                            prefilter=False,  # 回溯扫描：全量补摘要后再筛，召回最高
                            progress_cb=progress_cb)
        stats: dict = {"窗口": f"{start} ~ {end}", "监控刊物数": len(vlist),
                       "数据源": "DBLP+CrossRef", "终筛后": len(papers)}
    else:
        # OpenAlex 路径：关键词检索 × 刊物过滤
        sources = load_monitored_sources(cfg)
        source_ids = [sid for s in sources for sid in s["source_ids"]]
        if not source_ids:
            raise RuntimeError(
                "没有可用的监控刊物：刊物名 → OpenAlex 解析全部失败"
                "（多为 OpenAlex 每日配额用完，UTC 零点 / 北京时间 8:00 重置后重试；"
                "也可在 config.yaml 填 sources.openalex.mailto，或改用 DBLP 数据源）")
        report(f"监控刊物 {len(sources)} 个，开始抓取 OpenAlex")

        def page_cb(done: int, query: str) -> None:
            report(f"抓取中（{query}）", done)

        papers = openalex.fetch_range(oa_cfg.get("searches", []), start, end,
                                      source_ids, mailto, max_results, page_cb)
        stats = {"窗口": f"{start} ~ {end}", "监控刊物数": len(sources),
                 "数据源": "OpenAlex", "抓取": len(papers)}

    papers = dedup(papers)
    stats["去重后"] = len(papers)

    if not use_dblp:
        report("关键词粗筛", 0, len(papers))
        papers = keyword_filter(papers, kw)
        stats["粗筛后"] = len(papers)

    # 刊物标注 + 规则主题分类
    venue_list = venues_mod.load_venues(
        Path(cfg.get("venues", {}).get("file", "重要期刊会议时间表.xlsx")))
    for p in papers:
        v = venues_mod.match_venue(p.source, venue_list)
        if v:
            p.venue_tag = v.abbr
    topics_mod.classify_papers(papers, cfg.get("topics", {}))
    stats["重点刊物"] = sum(1 for p in papers if p.venue_tag)

    report("写入数据库", 0, len(papers))
    state_cfg = cfg.get("state", {})
    conn = db.connect(state_cfg.get("db_file", "state/papers.db"))
    try:
        db.upsert_papers(conn, papers)
        db.record_scan(conn, "backfill", stats, started_at)
        final = db.stats_all(conn)
    finally:
        conn.close()
    stats["入库"] = len(papers)
    report("完成", stats["入库"], stats["入库"])
    return {"scan_stats": stats, **final}


def llm_refine(cfg: dict, progress_cb: ProgressCb | None = None) -> dict:
    """用 LLM 对库中论文（优先「其他」类）重新归主题，返回 {处理数, 更新数}。"""
    state_cfg = cfg.get("state", {})
    limit = int(cfg.get("scan", {}).get("llm_refine_limit", 300))
    conn = db.connect(state_cfg.get("db_file", "state/papers.db"))
    try:
        papers = db.papers_for_refine(conn, limit)
        if progress_cb:
            progress_cb(f"LLM 精修分类（{len(papers)} 篇）", 0, len(papers))
        updates = llm.classify_topics(papers, cfg.get("llm", {}),
                                      cfg.get("topics", {}),
                                      progress_cb=progress_cb)
        n = db.update_topics(conn, {k: t for k, t in updates.items() if t})
        return {"处理数": len(papers), "更新数": n}
    finally:
        conn.close()
