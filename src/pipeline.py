"""主流程：抓取 → 去重 → 关键词粗筛 → 排除已见 → LLM 精筛 → 输出日报。"""

from __future__ import annotations

import json
import re
from pathlib import Path

from . import db as db_mod
from . import llm, mailer, news_archive, translate as translate_mod
from . import topics as topics_mod, venues as venues_mod
from . import window as window_mod
from .digest import write_digest
from .paper import Paper, normalize_doi, normalize_title, title_hash
from .sources import arxiv, dblp, openalex, rss
from .venue_sources import load_monitored_sources, monitored_venues

_compile_terms = topics_mod.compile_terms  # 兼容测试与旧调用


def fetch_all(cfg: dict, win: window_mod.Window,
              progress_cb=None) -> tuple[list[Paper], list[str]]:
    """按检索窗口抓取全部启用的数据源，返回 (论文列表, 各源失败原因列表)。"""
    papers: list[Paper] = []
    errors: list[str] = []
    src = cfg.get("sources", {})
    max_results = cfg.get("fetch", {}).get("max_results_per_source", 1000)

    ax = src.get("arxiv", {})
    if ax.get("enabled", True):
        try:
            papers += arxiv.fetch(
                ax.get("categories", ["cs.CV", "cs.CL", "cs.CR", "cs.LG", "cs.MM"]),
                win.start, win.end, max_results)
        except Exception as e:
            print(f"  [arxiv] 抓取失败：{e}")
            errors.append(f"arXiv：{e}")

    dl = src.get("dblp", {})
    if dl.get("enabled", False):
        # DBLP 按刊物 TOC 精确抓取（无配额限制），CrossRef 补摘要；TOC 只有年月粒度
        try:
            papers += dblp.fetch(
                monitored_venues(cfg), win.start.date(),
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
            papers += openalex.fetch(oa.get("searches", []),
                                     win.start.date(), win.end.date(),
                                     oa.get("mailto", "") or "", max_results,
                                     source_ids=source_ids)
        except Exception as e:
            print(f"  [openalex] 抓取失败：{e}")
            errors.append(f"OpenAlex：{e}")
    return papers, errors


def oa_mailto(cfg: dict) -> str:
    return (cfg.get("sources", {}).get("openalex", {}) or {}).get("mailto", "") or ""


def fetch_news(cfg: dict, win: window_mod.Window) -> tuple[list[Paper], list[str]]:
    """抓取新闻 RSS（默认关闭）。只消费 feed 的标题/摘要，不读正文页面。"""
    news_cfg = (cfg.get("sources", {}) or {}).get("news", {}) or {}
    if not news_cfg.get("enabled", False):
        return [], []
    return rss.fetch(news_cfg.get("feeds", []), win,
                     max_per_feed=int(news_cfg.get("max_per_feed", 50)),
                     timeout=int(news_cfg.get("timeout", 20)))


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


def keyword_filter(papers: list[Paper], kw) -> list[Paper]:
    """粗筛：组间 AND、组内 OR。

    kw 支持两种写法：
    - dict：多组关键词（如 modality + safety），全部组都要命中；
    - list：单组关键词，命中任一词即可，便于切换任意研究主题。
    """
    if not kw:
        return papers
    if isinstance(kw, list):
        groups = [_compile_terms(kw)]
    else:
        groups = [_compile_terms(v) for v in kw.values() if v]
    if not groups:
        return papers
    out = []
    for p in papers:
        text = f"{p.title}\n{p.abstract}".lower()
        if all(g.search(text) for g in groups):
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


def run(cfg: dict, days: int | None = None, use_llm: bool = True,
        progress_cb=None, now=None, scope: str = "all") -> Path | None:
    """执行抓取：scope=all 论文+新闻，paper 仅论文，news 仅新闻。

    论文与新闻分别记录「上次成功时间」，单独抓取一侧不会压缩另一侧的检索窗口。
    新闻单独抓取只更新归档与已见集合，不生成日报、不发邮件（日报文件按天共用，
    避免覆盖当天已有论文的日报）。
    """
    if scope not in ("all", "paper", "news"):
        raise ValueError(f"未知抓取范围：{scope}")
    do_paper = scope in ("all", "paper")
    do_news = scope in ("all", "news")

    stats: dict[str, int] = {}

    def report(stage: str, done: int = 0, total: int = 0) -> None:
        if progress_cb:
            progress_cb(stage, done, total)

    state_cfg = cfg.get("state", {})
    last_run_file = state_cfg.get("last_run_file", "state/last_run.json")
    news_last_file = state_cfg.get("news_last_run_file", "state/last_run_news.json")
    win = window_mod.resolve(
        cfg, "paper", now=now,
        last_success=(window_mod.load_last_success(last_run_file)
                      if do_paper else None))
    news_win = window_mod.resolve(
        cfg, "news", now=now,
        last_success=(window_mod.load_last_success(news_last_file)
                      if do_news else None))
    if days:  # CLI --days 覆盖窗口配置
        win = win.with_lookback_hours(int(days) * 24)
        news_win = news_win.with_lookback_hours(int(days) * 24)

    papers: list[Paper] = []
    fetch_errors: list[str] = []
    if do_paper:
        report(f"抓取论文（{win.label()}）")
        papers, fetch_errors = fetch_all(cfg, win, progress_cb=report)
        stats["抓取"] = len(papers)

    news: list[Paper] = []
    news_errors: list[str] = []
    if do_news:
        report(f"抓取新闻（{news_win.label()}）")
        news, news_errors = fetch_news(cfg, news_win)
        stats["新闻抓取"] = len(news)

    if do_paper and not papers and not news and fetch_errors:
        raise RuntimeError(
            "所有数据源均抓取失败：" + "；".join(fetch_errors + news_errors)
            + "（OpenAlex 每日配额在北京时间早 8 点重置；arXiv 超时多为临时网络波动，可稍后重试）")
    if do_news and not news and news_errors:
        raise RuntimeError("新闻源均抓取失败：" + "；".join(news_errors))

    # 新闻：跨源去重 + 可选关键词过滤（配置为空则不过滤，避免误杀）
    if do_news:
        news = dedup(news)
        news_keywords = (cfg.get("sources", {}).get("news", {}) or {}).get("keywords") or []
        if news_keywords:
            pat = topics_mod.compile_terms(news_keywords)
            news = [n for n in news if pat.search(f"{n.title}\n{n.abstract}".lower())]

    seen_path = Path(state_cfg.get("seen_file", "state/seen.json"))
    seen = _load_seen(seen_path)
    if do_news:
        news = [n for n in news if n.key not in seen]
        stats["新闻入选"] = len(news)
        try:
            news_archive.append(
                state_cfg.get("news_archive_file", "state/news_archive.jsonl"), news)
        except OSError as e:
            print(f"  [archive] 新闻归档失败：{e}")
        seen.update(n.key for n in news)
        window_mod.save_last_success(news_last_file)

    if not do_paper:
        _save_seen(seen_path, seen)
        try:
            conn = db_mod.connect(
                state_cfg.get("db_file", "state/papers.db"))
            try:
                db_mod.record_scan(conn, "news", stats)
            finally:
                conn.close()
        except Exception as e:  # noqa: BLE001 - 记录失败不影响已完成的抓取
            print(f"  [db] 记录新闻扫描失败：{e}")
        return None

    # 窗口二次过滤：源查询多为日粒度，这里兜住越界条目；
    # 只提供年份/无法解析的条目保留，交给 seen 与数据库去重
    in_window = [p for p in papers if win.contains(p.published)]
    stats["窗口外"] = len(papers) - len(in_window)
    papers = in_window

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

    papers = [p for p in papers if p.key not in seen]
    stats["排除已见后"] = len(papers)

    llm_cfg = dict(cfg.get("llm", {}))
    llm_cfg["research"] = cfg.get("research", {})
    llm_cfg.setdefault("cache_db", state_cfg.get("db_file", "state/papers.db"))
    llm_cfg.setdefault("token_usage_file",
                       state_cfg.get("token_usage_file", "state/token_usage.json"))
    if not use_llm:
        llm_cfg["enabled"] = False
    report("LLM 精筛", 0, len(papers))
    papers = llm.score_and_filter(papers, llm_cfg, progress_cb=report,
                                  stats=stats)
    stats["最终入选"] = len(papers)

    report("摘要翻译", 0, len(papers))
    try:
        stats["摘要中译"] = translate_mod.attach_translations(
            papers, cfg.get("translate", {}) or {}, llm_cfg)
    except Exception as e:  # noqa: BLE001 - 翻译失败不影响日报输出
        print(f"  [translate] 翻译失败：{e}")

    out_path = write_digest(papers, stats, win, cfg.get("output", {}), deadlines,
                            news=news)

    # 邮件推送：失败只记录，不影响本地日报与入库
    mail_cfg = cfg.get("mail", {}) or {}
    if mail_cfg.get("enabled", False):
        if papers or news or mail_cfg.get("send_when_empty", False):
            report("发送邮件")
            try:
                mailer.send_report(mail_cfg, out_path, win.end.date().isoformat(),
                                   len(papers), len(news))
            except Exception as e:  # noqa: BLE001 - 邮件失败不阻断主流程
                print(f"  [mail] {e}")
        else:
            print("  [mail] 今日无新内容，按配置跳过发送")

    # LLM 评分结果回写数据库 + 记录扫描；数据库故障不影响日报输出
    report("写入数据库", 0, len(papers))
    try:
        conn = db_mod.connect(
            cfg.get("state", {}).get("db_file", "state/papers.db"))
        try:
            db_mod.upsert_papers(conn, papers)
            db_mod.record_scan(conn, "daily", {
                **stats, "窗口": win.label(), "窗口小时": win.hours})
        finally:
            conn.close()
    except Exception as e:
        print(f"  [db] 入库失败：{e}")

    seen.update(p.key for p in papers)
    _save_seen(seen_path, seen)
    window_mod.save_last_success(last_run_file)
    return out_path
