"""周报生成：只读本地论文库与新闻归档，不重新抓取、不调用 LLM。"""

from __future__ import annotations

from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path

from . import db, mailer, news_archive


def week_label(when: datetime) -> str:
    iso = when.isocalendar()
    return f"{iso.year}-W{iso.week:02d}"


def _group_by_topic(papers: list[dict]) -> dict[str, list[dict]]:
    groups: dict[str, list[dict]] = {}
    for p in papers:
        groups.setdefault(p.get("topic") or "未分类", []).append(p)
    return groups


def _rank(p: dict) -> tuple:
    return (-(p.get("score") or 0), p.get("published") or "")


def render(papers: list[dict], news: list[dict], start: datetime,
           end: datetime, cfg: dict) -> str:
    weekly_cfg = cfg.get("weekly", {}) or {}
    top_n = int(weekly_cfg.get("top_per_topic", 5))
    news_top = int(weekly_cfg.get("news_top", 10))
    label = week_label(end)

    lines = [
        f"# 多模态安全论文周报 {label}",
        "",
        f"> 统计区间：{start:%m-%d} ~ {end:%m-%d} ｜ "
        f"论文 {len(papers)} 篇 / 新闻 {len(news)} 条 ｜ 本地汇总，未调用 LLM",
        "",
        "---",
        "",
    ]
    if not papers and not news:
        lines.append("本周没有新增内容。")
        return "\n".join(lines) + "\n"

    venue_count = sum(1 for p in papers if p.get("venue_tag"))
    groups = _group_by_topic(papers)

    lines += ["## 本周概览", ""]
    lines.append(f"- 论文 {len(papers)} 篇（重点刊物 {venue_count} 篇）｜ 新闻 {len(news)} 条")
    if groups:
        dist = " ｜ ".join(f"{t} {len(v)}"
                           for t, v in sorted(groups.items(), key=lambda kv: -len(kv[1])))
        lines.append(f"- 主题分布：{dist}")
    if news:
        src = Counter(n.get("source") or "未知" for n in news)
        top_src = " ｜ ".join(f"{s} {c}" for s, c in src.most_common(3))
        lines.append(f"- 新闻来源：{top_src}")
    lines.append("")

    if groups:
        lines += ["## 主题精选", ""]
        for topic, items in sorted(groups.items(), key=lambda kv: -len(kv[1])):
            lines.append(f"### {topic}（{len(items)} 篇）")
            lines.append("")
            for i, p in enumerate(sorted(items, key=_rank)[:top_n], 1):
                badges = ""
                if p.get("score") is not None:
                    badges += f" `score: {p['score']:g}`"
                if p.get("venue_tag"):
                    badges += f" `重点刊物: {p['venue_tag']}`"
                lines.append(
                    f"{i}. [{p.get('title', '')}]({p.get('url', '')}){badges}")
                detail = (p.get("published") or "")[:10]
                if p.get("reason"):
                    detail += f" ｜ {p['reason']}"
                lines.append(f"   - {detail}")
            lines.append("")

    if news:
        lines += ["## 本周动态", ""]
        for n in news[:news_top]:
            lines.append(
                f"- [{n.get('title', '')}]({n.get('url', '')}) ｜ "
                f"{n.get('source', '')} ｜ {(n.get('published') or '')[:10]}")
        lines.append("")

    top_papers = sorted(papers, key=_rank)[:3]
    if top_papers:
        lines += ["## 下周关注", ""]
        for p in top_papers:
            badge = f" `score: {p['score']:g}`" if p.get("score") is not None else ""
            lines.append(f"- [{p.get('title', '')}]({p.get('url', '')}){badge}")
        lines.append("")

    return "\n".join(lines)


def run(cfg: dict, now: datetime | None = None) -> Path:
    """生成周报并（按配置）发送邮件；返回 Markdown 路径。"""
    now = now or datetime.now()
    weekly_cfg = cfg.get("weekly", {}) or {}
    days = int(weekly_cfg.get("days", 7))
    start = now - timedelta(days=days)
    since = start.isoformat(timespec="seconds")

    state_cfg = cfg.get("state", {}) or {}
    conn = db.connect(state_cfg.get("db_file", "state/papers.db"))
    try:
        papers = db.papers_since(conn, since)
    finally:
        conn.close()

    archive = state_cfg.get("news_archive_file", "state/news_archive.jsonl")
    news = news_archive.load_since(archive, since)

    text = render(papers, news, start, now, cfg)
    out_dir = Path(weekly_cfg.get("dir", "output/weekly"))
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{week_label(now)}.md"
    path.write_text(text, encoding="utf-8")
    print(f"  [weekly] 周报已写入 {path}（论文 {len(papers)} / 新闻 {len(news)}）")

    mail_cfg = cfg.get("mail", {}) or {}
    if mail_cfg.get("enabled", False) and (papers or news
                                           or mail_cfg.get("send_when_empty", False)):
        try:
            mailer.send_report(
                mail_cfg, path, week_label(now), len(papers), len(news),
                subject_prefix=mail_cfg.get("weekly_subject_prefix", "[论文周报]"))
        except Exception as e:  # noqa: BLE001 - 邮件失败不阻断周报生成
            print(f"  [mail] {e}")
    return path
