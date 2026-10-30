"""论文主题规则分类：按 config.yaml 的 topics 表把论文归入关键词命中最多的主题桶。"""

from __future__ import annotations

import re

from .paper import Paper

OTHER = "其他"


def compile_terms(terms: list[str]) -> re.Pattern:
    """短缩写（如 VLM/MLLM）加左词边界防止误命中子串；普通词用子串匹配以兼容复数。"""
    parts = []
    for t in terms:
        t = t.strip().lower()
        if not t:
            continue
        if re.fullmatch(r"[a-z0-9]+", t) and len(t) <= 5:
            parts.append(r"\b" + re.escape(t))
        else:
            parts.append(re.escape(t))
    if not parts:
        return re.compile(r"$^")  # 永不命中
    return re.compile("|".join(parts))


def classify_paper(paper: Paper, topics_cfg: dict) -> str:
    """标题+摘要命中次数最多的主题胜出；标题命中权重 ×2；全不命中归「其他」。"""
    if not topics_cfg:
        return ""
    title = (paper.title or "").lower()
    abstract = (paper.abstract or "").lower()
    best_topic, best_hits = OTHER, 0
    for topic, terms in topics_cfg.items():
        if topic == OTHER:
            continue
        pat = compile_terms(terms or [])
        hits = 2 * len(pat.findall(title)) + len(pat.findall(abstract))
        if hits > best_hits:
            best_topic, best_hits = topic, hits
    return best_topic


def classify_papers(papers: list[Paper], topics_cfg: dict) -> None:
    """原地为每篇论文填充 topic 字段。"""
    for p in papers:
        p.topic = classify_paper(p, topics_cfg)
