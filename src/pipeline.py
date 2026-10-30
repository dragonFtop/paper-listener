"""主流程：抓取 → 去重 → 关键词粗筛 → 排除已见 → LLM 精筛 → 输出日报。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import db as db_mod
from . import llm, topics as topics_mod, venues as venues_mod
from .digest import write_digest
from .paper import Paper, normalize_doi, normalize_title, title_hash
from .sources import arxiv, dblp, openalex
from .venue_sources import load_monitored_sources, monitored_venues

_compile_terms = topics_mod.compile_terms  # 兼容测试与旧调用


def fetch_all(cfg: dict, days: int, progress_cb=None) -> tuple[list[Paper], list[str]]:
    """抓取全部启用的数据源，返回 (论文列表, 各源失败原因列表)。"""
    papers: list[Paper] = []
    errors: list[str] = []
    src = cfg.get("sources", {})
    max_results = cfg.get("fetch", {}).get("max_results_per_source", 1000)

    ax = src.get("arxiv", {})
    if ax.get("enabled", True):
        try:
            papers += arxiv.fetch(ax.get("categories", ["cs.CV", "cs.CL", "cs.CR", "cs.LG", "cs.MM"]),
                                  days, max_results)
        except Exception as e:
            print(f"  [arxiv] 抓取失败：{e}")
            errors.append(f"arXiv：{e}")

    dl = src.get("dblp", {})
    if dl.get("enabled", False):
        # DBLP 按刊物 TOC 精确抓取（无配额限制），CrossRef 补摘要
        try:
            from datetime import date as _date, timedelta as _td
            papers += dblp.fetch(
                monitored_venues(cfg), _date.today() - _td(days=days),
                cfg.get("keywords", {}),
                mailto=(oa_mailto(cfg)),
                enrich_max=int(dl.get("enrich_max", 200)),
                progress_cb=progress_cb)
        except Exception as e:
            print(f"  [dblp] 抓取失败：{e}")
            errors.append(f"DBLP：{e}")

    oa = src.get("openalex", {})
    if oa.get("enabled", True):
        # venues.restrict_daily=true 时，OpenAlex 检索限定在监控刊物内
        source_ids: list[str] | None = None
        if cfg.get("venues", {}).get("restrict_daily", False):
            try:
                source_ids = [sid for s in load_monitored_sources(cfg)
                              for sid in s["source_ids"]]
                if not source_ids:
                    print("  [openalex] 监控刊物解析为空，本次跳过 OpenAlex"
                          "（刊物解析失败或配额用完）")
                    errors.append("OpenAlex：监控刊物解析为空，已按 restrict_daily 跳过")
                    return papers, errors
            except Exception as e:
                print(f"  [openalex] 监控刊物解析失败：{e}，本次跳过 OpenAlex")
                errors.append(f"OpenAlex：监控刊物解析失败（{e}），已跳过")
                return papers, errors
        try:
            papers += openalex.fetch(oa.get("searches", []), days,
                                     oa.get("mailto", "") or "", max_results,
                                     source_ids=source_ids)
        except Exception as e:
            print(f"  [openalex] 抓取失败：{e}")
            errors.append(f"OpenAlex：{e}")
    return papers, errors


def oa_mailto(cfg: dict) -> str:
    return (cfg.get("sources", {}).get("openalex", {}) or {}).get("mailto", "") or ""


def dedup(papers: list[Paper]) -> list[Paper]:
    """跨源去重：DOI / arXiv ID（去版本号）/ 标题归一化 任一命中即视为重复。"""
    seen_doi: set[str] = set()
    seen_arxiv: set[str] = set()
    seen_title: set[str] = set()
    out: list[Paper] = []
    for p in papers:
        d = normalize_doi(p.doi)
        a = re.sub(r"v\d+$", "", p.arxiv_id or "")
        t = title_hash(p.title) if p.title else ""
        if (d and d in seen_doi) or (a and a in seen_arxiv) or (t and t in seen_title):
            continue
        if d:
            seen_doi.add(d)
        if a:
            seen_arxiv.add(a)
        if t:
            seen_title.add(t)
        out.append(p)
    return out


def keyword_filter(papers: list[Paper], kw: dict) -> list[Paper]:
    """粗筛：标题+摘要需同时命中模态组与安全组各至少一词。"""
    mod_re = _compile_terms(kw.get("modality", []))
    safe_re = _compile_terms(kw.get("safety", []))
    out = []
    for p in papers:
        text = f"{p.title}\n{p.abstract}".lower()
        if mod_re.search(text) and safe_re.search(text):
            out.append(p)
    return out


def _load_seen(path: Path) -> set[str]:
    if path.exists():
        try:
            return set(json.loads(path.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError):
            return set()
    return set()


def _save_seen(path: Path, seen: set[str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # 只保留最近 20000 条，防止无限膨胀
    path.write_text(json.dumps(sorted(seen)[-20000:], indent=0), encoding="utf-8")


def run(cfg: dict, days: int, use_llm: bool, progress_cb=None) -> Path:
    stats: dict[str, int] = {}

    def report(stage: str, done: int = 0, total: int = 0) -> None:
        if progress_cb:
            progress_cb(stage, done, total)

    report("抓取 arXiv / OpenAlex / DBLP")
    papers, fetch_errors = fetch_all(cfg, days, progress_cb=report)
    stats["抓取"] = len(papers)
    if not papers and fetch_errors:
        raise RuntimeError(
            "所有数据源均抓取失败：" + "；".join(fetch_errors)
            + "（OpenAlex 每日配额在北京时间早 8 点重置；arXiv 超时多为临时网络波动，可稍后重试）")

    papers = dedup(papers)
    stats["去重后"] = len(papers)

    report("关键词粗筛", 0, len(papers))
    papers = keyword_filter(papers, cfg.get("keywords", {}))
    stats["粗筛后"] = len(papers)

    # 重点刊物标注 + 规则主题分类：对全部粗筛结果做，粗筛后即入库（Web 数据源），
    # 与「已见」去重无关——已见排除只影响日报推送，不影响数据库
    report("刊物标注与主题分类", 0, len(papers))
    venue_cfg = cfg.get("venues", {})
    venue_list: list = []
    deadlines: list = []
    if venue_cfg.get("enabled", True):
        venue_list = venues_mod.load_venues(
            Path(venue_cfg.get("file", "重要期刊会议时间表.xlsx")))
        for p in papers:
            v = venues_mod.match_venue(p.source, venue_list)
            if v:
                p.venue_tag = v.abbr
        stats["重点刊物"] = sum(1 for p in papers if p.venue_tag)
        deadlines = venues_mod.upcoming_deadlines(
            venue_list, venue_cfg.get("ddl_remind_days", 60))
    topics_mod.classify_papers(papers, cfg.get("topics", {}))
    try:
        conn = db_mod.connect(
            cfg.get("state", {}).get("db_file", "state/papers.db"))
        try:
            db_mod.upsert_papers(conn, papers)
        finally:
            conn.close()
    except Exception as e:
        print(f"  [db] 入库失败：{e}")

    seen_path = Path(cfg.get("state", {}).get("seen_file", "state/seen.json"))
    seen = _load_seen(seen_path)
    papers = [p for p in papers if p.key not in seen]
    stats["排除已见后"] = len(papers)

    llm_cfg = dict(cfg.get("llm", {}))
    if not use_llm:
        llm_cfg["enabled"] = False
    report("LLM 精筛", 0, len(papers))
    papers = llm.score_and_filter(papers, llm_cfg)
    stats["最终入选"] = len(papers)

    out_path = write_digest(papers, stats, days, cfg.get("output", {}), deadlines)

    # LLM 评分结果回写数据库 + 记录扫描；数据库故障不影响日报输出
    report("写入数据库", 0, len(papers))
    try:
        conn = db_mod.connect(
            cfg.get("state", {}).get("db_file", "state/papers.db"))
        try:
            db_mod.upsert_papers(conn, papers)
            db_mod.record_scan(conn, "daily", {**stats, "days": days})
        finally:
            conn.close()
    except Exception as e:
        print(f"  [db] 入库失败：{e}")

    seen.update(p.key for p in papers)
    _save_seen(seen_path, seen)
    return out_path
