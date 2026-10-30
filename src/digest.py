"""Markdown 日报生成。"""

from __future__ import annotations

from datetime import date
from pathlib import Path

from .paper import Paper
from .venues import Venue


def _fmt_authors(authors: list[str]) -> str:
    if not authors:
        return "未知"
    shown = authors[:3]
    s = ", ".join(shown)
    if len(authors) > 3:
        s += " et al."
    return s


def write_digest(papers: list[Paper], stats: dict[str, int], days: int,
                 out_cfg: dict,
                 deadlines: list[tuple[Venue, date]] | None = None) -> Path:
    out_dir = Path(out_cfg.get("dir", "output"))
    out_dir.mkdir(parents=True, exist_ok=True)
    excerpt = out_cfg.get("abstract_excerpt_chars", 400)
    today = date.today().isoformat()
    path = out_dir / f"{today}.md"

    # 有评分的按分数降序，未评分的排在最后（保持原顺序）
    papers = sorted(papers, key=lambda p: (p.score is None, -(p.score or 0)))

    lines = [
        f"# 多模态安全论文日报 {today}",
        "",
        f"时间窗口：近 {days} 天 | "
        + " | ".join(f"{k} {v}" for k, v in stats.items()),
        "",
    ]
    if deadlines:
        lines.append("## 近期会议截稿提醒")
        lines.append("")
        for v, d in deadlines:
            days_left = (d - date.today()).days
            lines.append(
                f"- **{v.abbr}**（{v.category}）：约 {d.isoformat()} 截稿"
                f"（还有 {days_left} 天，{v.ddl_text}）")
        lines.append("")
    lines += [
        "---",
        "",
    ]
    if not papers:
        lines.append("今日没有符合条件的新论文。")
    for i, p in enumerate(papers, 1):
        score_badge = f" `score: {p.score:g}`" if p.score is not None else ""
        venue_badge = f" `重点刊物: {p.venue_tag}`" if p.venue_tag else ""
        lines.append(f"## {i}. [{p.title}]({p.url}){score_badge}{venue_badge}")
        lines.append("")
        lines.append(f"- **作者**：{_fmt_authors(p.authors)}")
        lines.append(f"- **日期**：{p.published or '未知'} | **来源**：{p.source}")
        if p.reason:
            lines.append(f"- **相关理由**：{p.reason}")
        if p.abstract:
            text = p.abstract[:excerpt]
            if len(p.abstract) > excerpt:
                text += "…"
            lines.append(f"- **摘要**：{text}")
        lines.append("")

    path.write_text("\n".join(lines), encoding="utf-8")
    return path
